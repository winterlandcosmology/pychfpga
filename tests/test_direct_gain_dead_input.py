"""Direct gain calibration with an input that has no usable RMS (dead input, no signal).

Every bin of such a channel is masked, and the RFI fit crashed with
"TypeError: expected non-empty vector for x" for all channels of the raw_acq server; with only
a few usable bins the fit was garbage and the channel silently got gain 1.0. The exception
also skipped restoring the normal raw-data capture, leaving the boards in the gain capture.
"""
import asyncio
import logging
from types import SimpleNamespace

import numpy as np
import pytest

from pychfpga.calculate_gains import DirectGainCalc
from pychfpga.common.state import State
from pychfpga.fpga_master import FPGAMaster

N_BINS = 1024


def _noise_rms(rng, n_bins=N_BINS):
    return 40.0 * (1 + 0.05 * rng.standard_normal(n_bins))


def _calc(n_bins=N_BINS, nchan=2):
    return DirectGainCalc(channel_ids=[(0, 1, c) for c in range(nchan)],
                          stream_ids=list(range(nchan)), n_bins=n_bins, post_gain_bits=28)


def test_dead_channel_is_rejected_by_name():
    gc = _calc()
    rms = np.stack([_noise_rms(np.random.default_rng(0)), np.zeros(N_BINS)])
    gc.update_gains(np.array([0, 1]), rms)

    with pytest.raises(ValueError, match=r'\(0, 1, 1\)') as e:
        gc.get_filtered_gains()
    assert '(0, 1, 0)' not in str(e.value)


def test_too_few_usable_bins_is_rejected_instead_of_a_silent_unit_gain():
    """5 usable bins of 16: the old path returned gain 1.0 on every bin."""
    gc = _calc(n_bins=16, nchan=1)
    rms = np.zeros((1, 16))
    rms[0, 5:10] = 500.0
    gc.update_gains(np.array([0]), rms)

    with pytest.raises(ValueError, match='usable'):
        gc.get_filtered_gains()


def test_good_channels_still_filter():
    gc = _calc()
    rng = np.random.default_rng(1)
    gc.update_gains(np.array([0, 1]), np.stack([_noise_rms(rng), _noise_rms(rng)]))
    gains, mask = gc.get_filtered_gains()
    assert set(gains) == {(0, 1, 0), (0, 1, 1)}
    assert mask.shape == (2, N_BINS)


class _Board:
    """One ICE board with two channels (hashable, as get_iceboards() returns a dict)."""

    def __init__(self):
        scaler_config = State(
            capture_format=State(fmt_interleave_factor=2, fmt_data_width=16), eight_bit=False)
        scaler = SimpleNamespace(update_config=lambda: scaler_config)
        self.fpga = SimpleNamespace(
            NUMBER_OF_FREQUENCY_BINS=N_BINS, CAPTURE_TYPE='PROBER',
            _capture_pkt_frames_per_burst=2, chan=[SimpleNamespace(SCALER=scaler)] * 2)

    def get_id(self):
        return (0, 1)


def _master(rms):
    """FPGAMaster with fake boards and one raw_acq server that returns ``rms`` at once."""
    events = []
    board = _Board()
    cids, sids = [(0, 1, 0), (0, 1, 1)], [0, 1]

    async def record(name, **kwargs):
        events.append((name, kwargs))

    async def get_fft_rms():
        return sids, rms

    async def start_fft_rms(**kwargs):
        pass

    master = object.__new__(FPGAMaster)
    master.log = logging.getLogger('test')
    master.fpgas = SimpleNamespace(
        ib=[board],
        get_iceboards=lambda targets, lane_type: {board: [0, 1]},
        get_iceboard_from_id=lambda board_id: board,
        set_gains_async=lambda **kw: record('set-gains', **kw))
    master._configure_gain_scaler_capture = lambda **kw: record('gain-capture', **kw)
    master._collect_gain_calc_server_maps = lambda ib_chans: (
        {'raw0': cids}, {'raw0': sids}, cids, sids, {sid: i for i, sid in enumerate(sids)})
    master.raw_acq = {'raw0': SimpleNamespace(start_fft_rms=start_fft_rms, get_fft_rms=get_fft_rms)}
    master.gain_calc_metrics = SimpleNamespace(add=lambda *a, **kw: None)
    master.set_fpga_data_capture = lambda **kw: record('restore-capture', **kw)
    return master, events


def _compute(master):
    asyncio.run(FPGAMaster.compute_direct_gains(
        master, targets=[('*',)], capture_rate=10, number_of_fft_averages=1))


def test_direct_gains_write_and_restore_the_capture():
    rng = np.random.default_rng(2)
    master, events = _master(np.stack([_noise_rms(rng), _noise_rms(rng)]))

    _compute(master)

    assert [name for name, _ in events] == ['gain-capture', 'set-gains', 'restore-capture']
    assert events[-1][1] == dict(targets=[('*',)], source=None)


def test_dead_input_writes_no_gains_and_restores_the_capture():
    master, events = _master(np.stack([_noise_rms(np.random.default_rng(3)), np.zeros(N_BINS)]))

    with pytest.raises(ValueError, match=r'\(0, 1, 1\)'):
        _compute(master)

    assert [name for name, _ in events] == ['gain-capture', 'restore-capture']
    assert events[-1][1] == dict(targets=[('*',)], source=None)
