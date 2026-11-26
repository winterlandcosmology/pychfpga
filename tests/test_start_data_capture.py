"""chFPGA.start_data_capture must not leave a PROBER board frozen or half-configured.

start_data_capture holds every channelizer in reset while it reconfigures the PROBERs and
restores the reset at the end. A request the PROBER cannot honour (frames_per_burst outside
1..4) must be refused before any register write, and an error part-way through must still
restore the channelizer reset; otherwise every later capture on the board waits forever.
"""

import logging
import sys
import types
from types import SimpleNamespace

import pytest

matplotlib_stub = types.ModuleType("matplotlib")
matplotlib_pyplot_stub = types.ModuleType("matplotlib.pyplot")
matplotlib_stub.pyplot = matplotlib_pyplot_stub
sys.modules.setdefault("matplotlib", matplotlib_stub)
sys.modules.setdefault("matplotlib.pyplot", matplotlib_pyplot_stub)

from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA
from pychfpga.fpga_firmware.chfpga.f_engine.ucap import UCAP

N_CHAN = 4


class FakeProber:
    """Records the register writes start_data_capture makes on one channel's PROBER."""

    def __init__(self, chan_number, fail=False):
        self.chan_number = chan_number
        self.fail = fail
        self.RESET = 1
        self.SOURCE_SEL = 1
        self.writes = []

    def set_sub_period(self, sub_period):
        self.writes.append(("sub_period", sub_period))

    def set_data_source(self, source):
        self.SOURCE_SEL = 0 if source == "funcgen" else 1
        self.writes.append(("source", source))

    def config_capture(self, **kwargs):
        if self.fail:
            raise RuntimeError("simulated register write failure")
        self.writes.append(("config_capture", kwargs))


def _board(fail_chan=None):
    board = chFPGA.__new__(chFPGA)
    board.FRAME_PERIOD = 2.56e-6
    board.FRAME_LENGTH = 2048
    board.CAPTURE_TYPE = "PROBER"
    board.mb = SimpleNamespace(get_id=lambda **kwargs: (0, 1, 0), slot=1)  # used by repr()
    board.default_channels = list(range(N_CHAN))
    board.logger = logging.getLogger("test_start_data_capture")
    board.GPIO = SimpleNamespace(ANT_RESET=0, GLOBAL_TRIG=0, HOST_FRAME_READ_RATE=0)
    board.config = SimpleNamespace(channels=None)
    board.chan = {
        ch: SimpleNamespace(
            chan_number=ch,
            PROBER=FakeProber(ch, fail=(ch == fail_chan)),
            SCALER=SimpleNamespace(set_capture_data_type=lambda data_type: None),
        )
        for ch in range(N_CHAN)
    }
    return board


def test_frames_per_burst_out_of_range_is_refused_before_any_write():
    board = _board()
    with pytest.raises(ValueError, match="frames_per_burst must be in range"):
        board.start_data_capture(source="funcgen", period=0.1, frames_per_burst=16)

    assert board.GPIO.ANT_RESET == 0
    for chan in board.chan.values():
        assert chan.PROBER.writes == []
        assert chan.PROBER.SOURCE_SEL == 1


def test_error_while_configuring_restores_channelizer_reset():
    board = _board(fail_chan=2)
    with pytest.raises(RuntimeError, match="simulated"):
        board.start_data_capture(source="funcgen", period=0.1, frames_per_burst=2)

    assert board.GPIO.ANT_RESET == 0


def test_valid_capture_configures_every_channel_and_releases_reset():
    board = _board()
    board.start_data_capture(source="funcgen", period=0.1, frames_per_burst=2)

    assert board.GPIO.ANT_RESET == 0
    assert board.GPIO.GLOBAL_TRIG == 1
    for chan in board.chan.values():
        assert chan.PROBER.RESET == 0
        assert ("source", "funcgen") in chan.PROBER.writes


# Validation before any write, ported from vb/hirax/ct (4d0533f9, 9d84c23a): each of these
# requests used to reach the hardware (or fail part-way through the channels).
@pytest.mark.parametrize("kwargs, match", [
    (dict(period=0.1, burst_period_in_seconds=0.1), "only one of period"),
    (dict(period=-0.1), "period must be non-negative"),
    (dict(burst_period_in_frames=2**24), "burst period must be less than"),
    (dict(period=0.1, offset=8192), "offset must be between zero and 8191"),
    (dict(period=0.1, offset=-1), "offset must be between zero and 8191"),
    (dict(period=0.1, send_delay=70000), "send_delay must be between zero and 65535"),
    (dict(period=0.1, mode=4), "mode must be between zero and three"),
    (dict(period=0.1, channels=[0, 0]), "must not contain duplicates"),
    (dict(period=0.1, channels=[0, 9]), "Unknown capture channel: 9"),
    (dict(period=0.1, channels=[]), "At least one capture channel"),
    (dict(period=0.001, send_delay=60000), "PROBER capture-buffer capacity"),
])
def test_invalid_capture_request_is_refused_before_any_write(kwargs, match):
    board = _board()
    scaler_writes = []
    for chan in board.chan.values():
        chan.SCALER = SimpleNamespace(set_capture_data_type=scaler_writes.append)

    with pytest.raises(ValueError, match=match):
        board.start_data_capture(source="scaler", data_type=2, **kwargs)

    assert scaler_writes == []
    assert board.GPIO.ANT_RESET == 0
    for chan in board.chan.values():
        assert chan.PROBER.writes == []


def test_prober_capture_without_send_delay_is_refused_before_any_write():
    """start_data_capture_async passes send_delay=None when no delay is given; the PROBER
    used to fail with a TypeError inside config_capture, after the channelizer reset."""
    board = _board()
    with pytest.raises(ValueError, match="send_delay must be specified for PROBER"):
        board.start_data_capture(source="funcgen", period=0.1, send_delay=None)

    for chan in board.chan.values():
        assert chan.PROBER.writes == []


class FakeUCAP:
    normalize_source = UCAP.normalize_source
    get_default_channels = UCAP.get_default_channels

    def __init__(self):
        self.calls = []
        self.USER_RESET = 1

    def start_data_capture(self, **kwargs):
        self.calls.append(kwargs)


def _ucap_board():
    board = _board()
    board.CAPTURE_TYPE = "UCAP"
    board.chan = {ch: board.chan[0].__class__(chan_number=ch, SCALER=board.chan[0].SCALER)
                  for ch in range(8)}
    board.UCAP = FakeUCAP()
    return board


@pytest.mark.parametrize("kwargs, match", [
    (dict(mode=1, channels=[0, 1, 2]), "UCAP mode 1 requires 4 channels"),
    (dict(mode=0, channels=[1, 0, 2, 3, 4, 5, 6, 7]), "UCAP mode 0 requires channels 0-7 in order"),
])
def test_invalid_ucap_channels_are_refused_before_any_write(kwargs, match):
    board = _ucap_board()
    with pytest.raises(ValueError, match=match):
        board.start_data_capture(source="funcgen", period=0.1, **kwargs)

    assert board.UCAP.calls == []
    assert board.GPIO.ANT_RESET == 0


def test_ucap_capture_keeps_send_delay_none():
    """None leaves the UCAP readout delay unchanged, as before."""
    board = _ucap_board()
    board.start_data_capture(source="funcgen", period=0.1, mode=2, channels=[3, 5], send_delay=None)

    assert board.UCAP.calls[0]["send_delay"] is None
    assert board.UCAP.calls[0]["channels"] == [3, 5]
    assert board.UCAP.USER_RESET == 0
