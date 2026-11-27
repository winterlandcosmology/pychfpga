"""Direct gains are written only from a capture during which no target ADC clipped.

Ported from vb/hirax/ct bff0a4ae (adapted to this branch's compute_direct_gains, without vb's
firmware-order scramble). A clipped ADC gives a wrong RMS, and so wrong gains. Each attempt
clears ADC_OR/ADC_OV on the target boards, captures, and re-reads the flags; flags on a
target channel discard that capture. After 10 flagged attempts nothing is written. All
raw_acq servers' gains are written together, in one call, after every server finished.
"""
import asyncio
import logging
from types import SimpleNamespace

import numpy as np
import pytest
from wtl.namespace import NameSpace

from pychfpga.common.state import State
from pychfpga.fpga_master import FPGAMaster

N_BINS = 16


class _GPIO:
    """ADC flag registers: reads return the next scripted value, clears are recorded."""

    def __init__(self, flags):
        self.flags = list(flags)    # one (adc_or, adc_ov) per attempt
        self.clears = []
        self.reads = 0

    def __setattr__(self, name, value):
        if name in ('ADC_OR_CLEAR', 'ADC_OV_CLEAR'):
            self.clears.append((name, value))
        object.__setattr__(self, name, value)

    @property
    def ADC_OR(self):
        return self.flags[min(self.reads, len(self.flags) - 1)][0]

    @property
    def ADC_OV(self):
        value = self.flags[min(self.reads, len(self.flags) - 1)][1]
        self.reads += 1
        return value


class _Board:
    def __init__(self, slot, flags):
        scaler_config = State(
            capture_format=State(fmt_interleave_factor=1, fmt_data_width=24), eight_bit=False)
        scaler = SimpleNamespace(update_config=lambda: scaler_config)
        self.slot = slot
        self.fpga = SimpleNamespace(
            NUMBER_OF_FREQUENCY_BINS=N_BINS, CAPTURE_TYPE='PROBER',
            _capture_pkt_frames_per_burst=4, chan=[SimpleNamespace(SCALER=scaler)] * 2,
            GPIO=_GPIO(flags))

    def get_id(self):
        return (0, self.slot)


def _master(boards):
    """Two raw_acq servers, one per board, each returning a flat RMS of 100 counts."""
    events = []
    cids = {f'raw{b.slot}': [(0, b.slot, 0), (0, b.slot, 1)] for b in boards}
    sids = {f'raw{b.slot}': [2 * b.slot, 2 * b.slot + 1] for b in boards}

    def server(name):
        async def start_fft_rms(**kwargs):
            events.append(('start', name))

        async def get_fft_rms():
            return sids[name], np.full((2, N_BINS), 100.0)
        return SimpleNamespace(start_fft_rms=start_fft_rms, get_fft_rms=get_fft_rms)

    async def record(name, **kwargs):
        events.append((name, kwargs))

    master = object.__new__(FPGAMaster)
    master.log = logging.getLogger('test_gain_adc_guard')
    master.config = NameSpace({'fpga': {'raw_data_capture': {'capture_rate': 21}}})
    master.fpgas = SimpleNamespace(
        ib=boards,
        get_iceboards=lambda targets, lane_type: {b: [0, 1] for b in boards},
        set_gains_async=lambda **kw: record('set-gains', **kw))
    master._configure_gain_scaler_capture = lambda **kw: record('gain-capture', **kw)
    master._collect_gain_calc_server_maps = lambda ib_chans: (cids, sids, None, None, None)
    master.raw_acq = {name: server(name) for name in cids}
    master.gain_calc_metrics = SimpleNamespace(add=lambda *a, **kw: None)
    master.set_fpga_data_capture = lambda **kw: record('restore-capture', **kw)
    return master, events


def _compute(master):
    asyncio.run(FPGAMaster.compute_direct_gains(
        master, targets=[('*',)], capture_rate=10, number_of_fft_averages=1))


def test_clean_capture_writes_all_servers_gains_in_one_call():
    boards = [_Board(1, [(0, 0)]), _Board(2, [(0, 0)])]
    master, events = _master(boards)

    _compute(master)

    writes = [kw for name, kw in events if name == 'set-gains']
    assert len(writes) == 1
    assert set(writes[0]['gains']) == {(0, 1, 0), (0, 1, 1), (0, 2, 0), (0, 2, 1)}
    assert [e for e in events if e[0] == 'start'] == [('start', 'raw1'), ('start', 'raw2')]
    for b in boards:   # flags cleared (set then released) before the capture
        assert b.fpga.GPIO.clears == [('ADC_OR_CLEAR', 0xff), ('ADC_OR_CLEAR', 0),
                                      ('ADC_OV_CLEAR', 0xff), ('ADC_OV_CLEAR', 0)]


def test_flags_on_a_target_channel_retry_the_capture():
    boards = [_Board(1, [(0x01, 0), (0, 0)]), _Board(2, [(0, 0)])]   # channel 0 overranges once
    master, events = _master(boards)

    _compute(master)

    assert [e for e in events if e[0] == 'start'].count(('start', 'raw1')) == 2
    assert len([1 for name, _ in events if name == 'set-gains']) == 1


def test_flags_on_other_channels_are_ignored():
    master, events = _master([_Board(1, [(0x80, 0x40)])])   # channels 7 and 6 are not targets

    _compute(master)

    assert len([1 for name, _ in events if name == 'set-gains']) == 1
    assert [e for e in events if e[0] == 'start'] == [('start', 'raw1')]


def test_persistent_flags_write_nothing_and_restore_the_capture():
    master, events = _master([_Board(1, [(0, 0x02)])])

    with pytest.raises(RuntimeError, match=r'10 direct gain capture attempts.*ADC_OV=0x02'):
        _compute(master)

    assert not [1 for name, _ in events if name == 'set-gains']
    assert [e for e in events if e[0] == 'start'] == [('start', 'raw1')] * 10
    assert events[-1][0] == 'restore-capture'
