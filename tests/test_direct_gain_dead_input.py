"""compute_direct_gains always restores the normal raw-data capture, and a dead input
(no signal) gets the one-count floor gain instead of failing the whole calibration.

A failure used to skip restoring the capture, leaving the boards in the gain capture. With
exact gains (ported from vb/hirax/ct bff0a4ae/f5b95d58), a dead input is written with the
floor gain on every bin and a warning, as on vb/hirax/ct.
"""
import asyncio
import logging
from types import SimpleNamespace

import numpy as np
import pytest
from wtl.namespace import NameSpace

from pychfpga.calculate_gains import DirectGainCalc
from pychfpga.common.state import State
from pychfpga.fpga_master import FPGAMaster

N_BINS = 1024


def _noise_rms(rng, n_bins=N_BINS):
    return 40.0 * (1 + 0.05 * rng.standard_normal(n_bins))


def _calc(n_bins=N_BINS, nchan=2):
    return DirectGainCalc(channel_ids=[(0, 1, c) for c in range(nchan)],
                          stream_ids=list(range(nchan)), n_bins=n_bins, post_gain_bits=28)


class _Board:
    """One ICE board with two channels (hashable, as get_iceboards() returns a dict)."""

    def __init__(self):
        scaler_config = State(
            capture_format=State(fmt_interleave_factor=2, fmt_data_width=16), eight_bit=False)
        scaler = SimpleNamespace(update_config=lambda: scaler_config)
        self.fpga = SimpleNamespace(
            NUMBER_OF_FREQUENCY_BINS=N_BINS, CAPTURE_TYPE='PROBER',
            _capture_pkt_frames_per_burst=2, chan=[SimpleNamespace(SCALER=scaler)] * 2,
            GPIO=SimpleNamespace(ADC_OR=0, ADC_OV=0, ADC_OR_CLEAR=0, ADC_OV_CLEAR=0))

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
    master.config = NameSpace({'fpga': {'raw_data_capture': {'capture_rate': 21}}})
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
    assert events[-1][1] == dict(targets=[('*',)], capture_rate=21, source=None)


def test_dead_input_writes_floor_gains_and_restores_the_capture():
    master, events = _master(np.stack([_noise_rms(np.random.default_rng(3)), np.zeros(N_BINS)]))

    _compute(master)

    assert [name for name, _ in events] == ['gain-capture', 'set-gains', 'restore-capture']
    gains = events[1][1]['gains']
    np.testing.assert_array_equal(gains[(0, 1, 1)][0], np.full(N_BINS, 1.5 * np.sqrt(2) * 2.0**28))
    assert events[-1][1] == dict(targets=[('*',)], capture_rate=21, source=None)


def test_a_failed_calibration_still_restores_the_capture():
    master, events = _master(np.stack([_noise_rms(np.random.default_rng(4)), np.full(N_BINS, np.nan)]))

    with pytest.raises(ValueError, match='non-finite'):
        _compute(master)

    assert [name for name, _ in events] == ['gain-capture', 'restore-capture']
