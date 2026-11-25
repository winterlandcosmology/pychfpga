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
