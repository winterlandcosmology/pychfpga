"""Tests of the synchronized digital gain switching. No hardware needed.

The fake SCALER models the behavior of hdl/chan/scaler.vhd: 32-bit frame counter, bank change at the
end of the frame whose number is exactly equal to the target, reset of the counter and bank on SYNC.
"""
import asyncio
import threading
import json
import logging
import time
import types

import numpy as np
import pytest

from pychfpga import fpga_master as fm
from pychfpga.digital_gain import DigitalGainArchive, EmptyGainArchiveError
from pychfpga.common.ccoll import Ccoll
from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA
from pychfpga.fpga_firmware.chfpga.chfpga_array_methods import chFPGAArrayMethods
from pychfpga.fpga_firmware.chfpga.f_engine.scaler import (
    SCALER, GainSwitchError, quantize_theoretical_gains)

NBINS = 1024
RATE = 195312.5
M32 = 2**32


def run(coro):
    return asyncio.run(coro)


def gains_like(rng, lo=1e6, hi=4e9, shape=NBINS):
    return np.exp(rng.uniform(np.log(lo), np.log(hi), shape))


# ------------------------------------------------------------------ quantization


def legacy_encoding(gains):
    """The code that was in SCALER.set_gain_table() before quantize_theoretical_gains()."""
    gains = np.array(gains)
    glog = (np.floor(np.log2(gains)) - 10).astype(np.int32).clip(0, 63)
    glog_common = int(min(glog).clip(0, 31))
    glog -= glog_common
    gains /= 2.0**(glog + glog_common)
    glin = gains.astype(np.int16)
    glog = np.int16(glog)
    return (glog.astype(np.uint16) << 11) | glin, glog_common


@pytest.mark.parametrize('lo,hi', [(1, 10), (1, 1e6), (1e3, 1e9), (1e6, 4e9), (1e9, 1e12)])
def test_quantize_matches_legacy_words(lo, hi):
    g = gains_like(np.random.default_rng(1), lo, hi)
    words, common = legacy_encoding(g)
    _, mant, exp, shift = quantize_theoretical_gains(g, return_encoding=True)
    assert shift == common
    np.testing.assert_array_equal((exp.astype(np.uint16) << 11) | mant.astype(np.uint16), words.astype(np.uint16))


def test_quantize_idempotent_and_survives_complex64():
    g = gains_like(np.random.default_rng(2), 1, 1e10)
    q = quantize_theoretical_gains(g)
    assert np.all(q <= g) and np.all((g - q) / g < 1 / 1024 + (g < 1024))
    np.testing.assert_array_equal(quantize_theoretical_gains(q), q)
    stored = q.astype(np.complex64)
    np.testing.assert_array_equal(stored.real.astype(float), q)
    np.testing.assert_array_equal(quantize_theoretical_gains(stored), q)


def test_quantize_powers_of_two_and_zero():
    g = np.array([1, 2, 1024, 2047, 2048, 4096.0, 0])
    np.testing.assert_array_equal(quantize_theoretical_gains(g), g)


def test_quantize_per_channel_and_input_unchanged():
    g = gains_like(np.random.default_rng(3), shape=(2, 3, NBINS))
    g[1] *= 1000
    before = g.copy()
    q = quantize_theoretical_gains(g)
    np.testing.assert_array_equal(g, before)
    for i in range(2):
        for j in range(3):
            np.testing.assert_array_equal(q[i, j], quantize_theoretical_gains(g[i, j]))


@pytest.mark.parametrize('bad', [np.nan, np.inf, -1.0, 1e30, 1j])
def test_quantize_rejects(bad):
    g = np.full(NBINS, 1e6, dtype=complex if isinstance(bad, complex) else float)
    g[5] = bad
    with pytest.raises(ValueError):
        quantize_theoretical_gains(g)


# ------------------------------------------------------------------ fake hardware


class FakeScaler(SCALER):
    """SCALER with its registers replaced by a model of the firmware."""

    regs = ('CURRENT_GAIN_BANK', 'READ_COEFF_BANK', 'SYNCHRONIZE_GAIN_BANK',
            'GAIN_BANK_SWITCH_FRAME_NUMBER', 'USE_FLOAT_GAINS', 'USE_COMPLEX_GAINS')

    def __init__(self, clock):
        d = self.__dict__
        d.update(_r=dict.fromkeys(self.regs, 0), clock=clock, ram=[None, None], shift=[0, 0],
                 cached_gain_table={}, cached_gain_timestamp={}, log=[], stuck=False,
                 bank_history=[], fail_arm=False)
        d['_r']['USE_FLOAT_GAINS'] = 1
        d['fft'] = types.SimpleNamespace(natural_to_fft_order=lambda x: x[::-1], fft_to_natural_order=lambda x: x[::-1])
        d['fpga'] = types.SimpleNamespace(NUMBER_OF_FREQUENCY_BINS=NBINS)
        d['words'] = bytearray(2 * NBINS * 2)
        d['page'] = 0

    def __repr__(self):
        return 'FakeScaler'

    def set_page(self, page):
        self.__dict__['page'] = page

    def write_ram(self, addr, data):
        bank = self.page // (2 * NBINS // 512)
        self.log.append(('ram', bank))
        self.words[self.page * 512:self.page * 512 + len(data)] = data

    def set_shift_left(self, bank, value):
        self.log.append(('shift', bank))
        self.shift[bank] = value

    def get_shift_left(self, bank=0):
        return self.shift[bank]

    def get_gain_table(self, bank=0, use_cache=False):
        w = np.frombuffer(bytes(self.words[bank * 2 * NBINS:(bank + 1) * 2 * NBINS]), '<u2').astype(int)
        return ((w & 0x7ff).astype(float) * 2.0**((w >> 11) + self.shift[bank]))[::-1]

    def end_of_frame(self, frame):
        """Firmware behavior at TLAST of a frame."""
        r = self._r
        if not r['SYNCHRONIZE_GAIN_BANK'] or frame % M32 == r['GAIN_BANK_SWITCH_FRAME_NUMBER']:
            if not self.stuck and r['CURRENT_GAIN_BANK'] != r['READ_COEFF_BANK']:
                r['CURRENT_GAIN_BANK'] = r['READ_COEFF_BANK']
                self.bank_history.append((frame + 1, r['CURRENT_GAIN_BANK']))

    def reset_by_sync(self):
        self._r['CURRENT_GAIN_BANK'] = 0


def _reg(name):
    def get(self):
        self.clock.access()
        value = self._r[name]
        self.clock.access()  # frames also go by before the value is used
        return value

    def set_(self, value):
        if self.fail_arm and name == 'READ_COEFF_BANK':
            raise IOError('simulated link error')
        self.log.append((name, int(value)))
        self._r[name] = int(value)
        self.clock.access()
    return property(get, set_)


for _n in FakeScaler.regs:
    setattr(FakeScaler, _n, _reg(_n))


class Clock:
    """System frame counter shared by all the boards. Every register access lets frames go by."""

    def __init__(self, frame=1000, per_access=1):
        self.frame = frame
        self.per_access = per_access
        self.scalers = []
        self._lock = threading.RLock()  # the boards are written from several worker threads at once

    def access(self):
        self.advance(self.per_access)

    def advance(self, n):
        with self._lock:
            self._advance(n)

    def _advance(self, n):
        n = int(n)
        end = self.frame + n
        # Only the frames where something can happen need to be simulated
        interesting = {self.frame}
        for s in self.scalers:
            t = s._r['GAIN_BANK_SWITCH_FRAME_NUMBER']
            f = self.frame + (t - self.frame) % M32
            while f < end:
                interesting.add(f)
                f += M32
        for f in sorted(interesting):
            if f < end:
                for s in self.scalers:
                    s.end_of_frame(f)
        self.frame = end

    def sync(self):
        self.frame = 0
        for s in self.scalers:
            s.reset_by_sync()
        self.advance(10)


class FakeBoard:
    FRAME_RATE = RATE
    logger = logging.getLogger('fake')
    mb = None

    def __init__(self, slot, clock, nchan=2):
        self.slot = slot
        self.clock = clock
        self._lock = None
        self.chan = {}
        for ch in range(nchan):
            s = FakeScaler(clock)
            clock.scalers.append(s)
            self.chan[ch] = types.SimpleNamespace(chan_number=ch, SCALER=s)
        self.default_channels = list(self.chan)

    def mmi_lock(self):
        self._lock = self._lock or asyncio.Lock()
        return self._lock

    def link_lock(self):
        self._link_lock = getattr(self, '_link_lock', None) or threading.RLock()
        return self._link_lock

    def get_id(self, ch=None):
        return (0, self.slot) if ch is None else (0, self.slot, ch)

    def get_formatted_id(self):
        return str(self.slot)

    def get_channelizers(self):
        return list(self.chan.values())

    async def get_frame_number48_async(self):
        return self.clock.frame

    def get_stream_id_map(self):
        return {self.get_id(ch): (self.slot << 4) + ch for ch in self.chan}

    for _m in ('set_gains', 'switch_gains', 'get_gain_bank_status', 'cancel_gain_switch', 'finish_gain_switch',
               'get_next_gain_bank', '_get_common_gain_bank', 'get_gains', 'get_gain_timestamps'):
        locals()[_m] = getattr(chFPGA, _m)


class FakeArray(chFPGAArrayMethods):
    def __init__(self, clock, nboards=3):
        self.ib = Ccoll([FakeBoard(i, clock) for i in range(nboards)])
        self.fpga_array = self
        self.logger = logging.getLogger('fake')
        self._gain_switch_armed = False

    def get_channel_ids(self):
        return [ib.get_id(ch) for ib in self.ib for ch in ib.chan]

    def get_iceboard_from_id(self, id_):
        return [ib for ib in self.ib if ib.get_id() == tuple(id_)][0]


@pytest.fixture
def hw():
    clock = Clock()
    array = FakeArray(clock)
    g = quantize_theoretical_gains(gains_like(np.random.default_rng(0)))
    for s in clock.scalers:
        s.set_gain_table(g)
        s.log.clear()
    clock.advance(10)
    return types.SimpleNamespace(clock=clock, array=array, gains=g, scalers=clock.scalers)


def array_gains(hw, factor=0.5):
    return {cid: (hw.gains * factor, 0) for cid in hw.array.get_channel_ids()}


def banks(hw):
    return {s._r['CURRENT_GAIN_BANK'] for s in hw.scalers}


SEC = int(RATE)


# ------------------------------------------------------------------ SCALER and board


def test_set_gain_table_returns_and_caches_quantized(hw):
    s = hw.scalers[0]
    g = gains_like(np.random.default_rng(5))
    q = s.set_gain_table(g, bank=1, activate=False)
    np.testing.assert_array_equal(q, quantize_theoretical_gains(g))
    np.testing.assert_array_equal(q, s.cached_gain_table[1])
    np.testing.assert_array_equal(q, s.get_gain_table(bank=1))


def test_invalid_gains_write_nothing(hw):
    s = hw.scalers[0]
    with pytest.raises(ValueError):
        s.set_gain_table(np.full(NBINS, np.nan), bank=1)
    assert s.log == []
    with pytest.raises(ValueError):
        s.set_gain_table(hw.gains, bank=-1)


def test_writing_inactive_bank_does_not_switch(hw):
    run(hw.array.set_gains_async(array_gains(hw), bank=1, when=None))
    hw.clock.advance(1000)
    assert banks(hw) == {0}
    for s in hw.scalers:
        assert not any(e in (('ram', 0), ('shift', 0)) for e in s.log)
        np.testing.assert_array_equal(s.get_gain_table(bank=0), hw.gains)


def test_bank_minus_one_is_inactive_bank(hw):
    run(hw.array.set_gains_async(array_gains(hw), bank=-1, when='now'))
    hw.clock.advance(10)
    assert banks(hw) == {1}
    run(hw.array.set_gains_async(array_gains(hw), bank=-1, when='now'))
    hw.clock.advance(10)
    assert banks(hw) == {0}


def test_next_bank_while_armed_is_not_live_bank(hw):
    run(hw.array.switch_gains_async(bank=1, when=hw.clock.frame + 10**6))
    assert hw.array.get_next_gain_bank() == 1


def test_arm_order_ignores_stale_target(hw):
    s = hw.scalers[0]
    # A previous target that matches on every register access until it is overwritten
    for k in range(8):
        s._r.update(SYNCHRONIZE_GAIN_BANK=0, READ_COEFF_BANK=0, CURRENT_GAIN_BANK=0,
                    GAIN_BANK_SWITCH_FRAME_NUMBER=(hw.clock.frame + k) % M32)
        s.log.clear()
        s.arm_gain_switch(1, hw.clock.frame + 10**6)
        assert s._r['CURRENT_GAIN_BANK'] == 0
        assert [n for n, _ in s.log] == ['SYNCHRONIZE_GAIN_BANK', 'GAIN_BANK_SWITCH_FRAME_NUMBER', 'READ_COEFF_BANK']


@pytest.mark.parametrize('start', [1000, M32 - 5 * SEC, 5 * M32 - 10 * SEC, 2**40 + 12345])
def test_first_frame_with_new_gains_is_requested_frame(hw, start):
    hw.clock.frame = start
    frame = start + 60 * SEC
    run(hw.array.schedule_gains_async(array_gains(hw), frame, min_lead_frames=30 * SEC))
    assert banks(hw) == {0}
    assert all(s.get_gain_bank_status()['switch_frame'] == frame % M32 for s in hw.scalers)
    hw.clock.advance(frame - hw.clock.frame - 1)
    assert banks(hw) == {0}
    hw.clock.advance(2)
    assert all(s.bank_history == [(frame, 1)] for s in hw.scalers)


@pytest.mark.parametrize('when', [0, -1, 1.5, True, 'later'])
def test_switch_rejects_bad_when(hw, when):
    with pytest.raises(ValueError):
        run(hw.array.switch_gains_async(bank=1, when=when))


def test_switch_now_refused_while_armed(hw):
    run(hw.array.switch_gains_async(bank=1, when=hw.clock.frame + 10**6))
    with pytest.raises(RuntimeError):
        run(hw.array.switch_gains_async(bank=0, when='now'))
    with pytest.raises(RuntimeError):
        hw.scalers[0].arm_gain_switch(1, hw.clock.frame + 10**6)
    with pytest.raises(RuntimeError):
        run(hw.array.switch_gains_async(bank=1, when=hw.clock.frame + 2 * 10**6))
    # The refused requests did not cancel the pending switch
    hw.clock.advance(10**6)
    assert banks(hw) == {1}


def test_missing_channel_raises(hw):
    with pytest.raises(ValueError):
        hw.array.ib[0].set_gains(gain=[(7, (hw.gains, 0))], bank=1)


def test_cancel_keeps_bank_and_disarms(hw):
    frame = hw.clock.frame + 10**6
    run(hw.array.switch_gains_async(bank=1, when=frame))
    run(hw.array.cancel_gain_switch_async())
    hw.clock.advance(2 * 10**6 + M32)
    assert banks(hw) == {0}
    assert not hw.array._gain_switch_armed


def test_cancel_race_never_changes_gains_silently(hw):
    s = hw.scalers[0]
    outcomes = set()
    for offset in range(16):
        s._r.update(SYNCHRONIZE_GAIN_BANK=0, READ_COEFF_BANK=0, CURRENT_GAIN_BANK=0)
        frame = hw.clock.frame + 1000
        s.arm_gain_switch(1, frame)
        hw.clock.advance(frame - offset - hw.clock.frame)
        before = s._r['CURRENT_GAIN_BANK']
        try:
            s.cancel_gain_switch()
            raised = False
        except RuntimeError:
            raised = True
        hw.clock.advance(100)
        after = s._r['CURRENT_GAIN_BANK']
        assert s._r['READ_COEFF_BANK'] == after and not s._r['SYNCHRONIZE_GAIN_BANK']
        # never goes back to the old bank once it has switched
        assert all(b == 1 for f, b in s.bank_history if f >= frame - 1)
        outcomes.add((before, after, raised))
        s.bank_history.clear()
    assert (0, 0, False) in outcomes and (0, 1, True) in outcomes


def test_resync_keeps_bank_after_finish_only(hw):
    def switch_and_sync(finish):
        frame = hw.clock.frame + 10**6
        run(hw.array.switch_gains_async(bank=1, when=frame))
        hw.clock.advance(2 * 10**6)
        if finish:
            run(hw.array.finish_gain_switch_async())
        hw.clock.sync()
        return banks(hw)
    assert switch_and_sync(True) == {1}
    for s in hw.scalers:
        s._r.update(SYNCHRONIZE_GAIN_BANK=0, READ_COEFF_BANK=0)
    hw.clock.advance(10)
    assert switch_and_sync(False) == {0}  # the problem that finish prevents


def test_sync_refused_while_armed(hw):
    run(hw.array.switch_gains_async(bank=1, when=hw.clock.frame + 10**6))
    with pytest.raises(RuntimeError, match='gain switch is pending'):
        run(hw.array.sync_async())


# ------------------------------------------------------------------ schedule (array)


@pytest.mark.parametrize('lead', [-10 * SEC, 0, 29 * SEC, 4000 * SEC, M32 + 60 * SEC])
def test_schedule_lead_window(hw, lead):
    hw.clock.frame = 100 * SEC
    with pytest.raises(RuntimeError, match='not armed'):
        run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + lead,
                                          min_lead_frames=30 * SEC, max_lead_frames=3600 * SEC))
    assert all(s.log == [] for s in hw.scalers)


def test_schedule_write_too_slow_does_not_arm(hw):
    hw.clock.per_access = 10 * SEC
    with pytest.raises(RuntimeError, match='not armed'):
        run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 60 * SEC, min_lead_frames=30 * SEC))
    assert not any(s._r['SYNCHRONIZE_GAIN_BANK'] for s in hw.scalers)
    assert banks(hw) == {0}


def test_schedule_validates_gains(hw):
    frame = hw.clock.frame + 60 * SEC
    g = array_gains(hw)
    g.pop((0, 0, 0))
    with pytest.raises(ValueError):
        run(hw.array.schedule_gains_async(g, frame))
    g = array_gains(hw)
    g[(9, 9, 9)] = (hw.gains, 0)
    with pytest.raises(ValueError):
        run(hw.array.schedule_gains_async(g, frame))
    for logs in ([0, -1], [5], [0, 3]):
        g = {cid: (hw.gains, logs[i % len(logs)]) for i, cid in enumerate(hw.array.get_channel_ids())}
        with pytest.raises(ValueError):
            run(hw.array.schedule_gains_async(g, frame))
    g = array_gains(hw)
    g[(0, 2, 1)] = (np.full(NBINS, np.nan), 0)
    with pytest.raises(ValueError):
        run(hw.array.schedule_gains_async(g, frame))
    assert all(s.log == [] for s in hw.scalers)


def test_schedule_refuses_unquantized_gains(hw):
    # A single bin that the SCALER cannot store exactly: nothing is written or armed
    g = array_gains(hw)
    cid = list(g)[-1]
    glin = g[cid][0].copy()
    glin[100] *= 1 + 2**-20
    assert quantize_theoretical_gains(glin)[100] != glin[100]
    g[cid] = (glin, 0)
    with pytest.raises(ValueError, match=r'not quantized') as e:
        run(hw.array.schedule_gains_async(g, hw.clock.frame + 60 * SEC))
    assert f'{cid}: 1' in str(e.value)
    assert all(s.log == [] for s in hw.scalers)
    assert banks(hw) == {0}


def test_schedule_accepts_old_float_convention(hw):
    g = {cid: (hw.gains.astype(np.complex64), -1) for cid in hw.array.get_channel_ids()}
    run(hw.array.schedule_gains_async(g, hw.clock.frame + 60 * SEC))


def test_schedule_refuses_mixed_banks_and_mode(hw):
    frame = hw.clock.frame + 60 * SEC
    hw.scalers[0]._r['USE_FLOAT_GAINS'] = 0
    with pytest.raises(RuntimeError, match='floating'):
        run(hw.array.schedule_gains_async(array_gains(hw), frame))
    hw.scalers[0]._r['USE_FLOAT_GAINS'] = 1
    hw.scalers[0]._r.update(READ_COEFF_BANK=1, CURRENT_GAIN_BANK=1)
    with pytest.raises(RuntimeError, match='same gain bank'):
        run(hw.array.schedule_gains_async(array_gains(hw), frame))


def test_schedule_refuses_second_switch(hw):
    run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 60 * SEC))
    with pytest.raises(RuntimeError, match='pending'):
        run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 60 * SEC))


def test_read_back_detects_corruption_and_is_optional(hw):
    s = hw.scalers[3]
    original = s.write_ram
    s.__dict__['write_ram'] = lambda addr, data: original(addr, bytes(len(data)))
    with pytest.raises(RuntimeError, match='read back'):
        run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 60 * SEC))
    assert not any(s._r['SYNCHRONIZE_GAIN_BANK'] for s in hw.scalers)
    info = run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 60 * SEC, read_back=False))
    assert info['read_back_time'] is None


def _track_concurrency(hw, delay=0.002):
    """Make every gain RAM write and read take `delay` and record how many boards were busy at once."""
    state = types.SimpleNamespace(busy=set(), max_busy=0, lock=threading.Lock())

    def tracked(fn, board):
        def call(*args, **kwargs):
            with state.lock:
                state.busy.add(board)
                state.max_busy = max(state.max_busy, len(state.busy))
            try:
                time.sleep(delay)
                return fn(*args, **kwargs)
            finally:
                with state.lock:
                    state.busy.discard(board)
        return call

    for mb in hw.array.ib:
        for ch in mb.get_channelizers():
            s = ch.SCALER
            s.__dict__['write_ram'] = tracked(s.write_ram, mb.slot)
            s.__dict__['get_gain_table'] = tracked(s.get_gain_table, mb.slot)
    return state


def test_write_and_read_back_run_all_boards_at_once(hw):
    state = _track_concurrency(hw)
    info = run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 600 * SEC))
    assert state.max_busy == len(hw.array.ib)
    assert info['read_back_time'] is not None
    actual = run(hw.array.read_gain_bank_async(info['bank']))
    for cid, (glin, _) in array_gains(hw).items():
        np.testing.assert_array_equal(actual[cid], glin)


def test_parallel_boards_can_be_limited(hw, monkeypatch):
    monkeypatch.setattr(type(hw.array), 'MAX_PARALLEL_BOARDS', 1)
    state = _track_concurrency(hw)
    run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 600 * SEC))
    assert state.max_busy == 1


def test_failed_board_is_named_and_others_finish(hw):
    bad_board = hw.array.ib[1]
    s = bad_board.chan[0].SCALER

    def broken(addr, data):
        raise IOError('simulated link error')
    s.__dict__['write_ram'] = broken
    before = {id(x): bytes(x.words) for x in hw.scalers}
    with pytest.raises(RuntimeError, match=r'Could not write the gains on 1 of 3 boards: \(0, 1\)'):
        run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 60 * SEC))
    # Nothing was armed, and the other boards were written (their inactive bank changed)
    assert not any(x._r['SYNCHRONIZE_GAIN_BANK'] for x in hw.scalers)
    other = [ch.SCALER for mb in hw.array.ib if mb is not bad_board for ch in mb.get_channelizers()]
    assert all(bytes(x.words) != before[id(x)] for x in other)


def test_read_back_names_the_bad_channel(hw):
    s = hw.array.ib[2].chan[1].SCALER
    original = s.write_ram
    s.__dict__['write_ram'] = lambda addr, data: original(addr, bytes(len(data)))
    with pytest.raises(RuntimeError, match=r'\(0, 2, 1\)'):
        run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 60 * SEC))


def test_partial_arm_is_cancelled(hw):
    hw.scalers[-1].__dict__['fail_arm'] = True
    with pytest.raises(GainSwitchError):  # the bad board cannot be cancelled either
        run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 60 * SEC))
    hw.clock.advance(100 * SEC)
    assert banks(hw) == {0}
    assert hw.array._gain_switch_armed  # SYNC stays refused


def test_partial_arm_recovered(hw):
    s = hw.scalers[-1]

    def fail(bank, frame):
        raise IOError('simulated')
    s.__dict__['arm_gain_switch'] = fail
    with pytest.raises(RuntimeError) as e:
        run(hw.array.schedule_gains_async(array_gains(hw), hw.clock.frame + 60 * SEC))
    assert not isinstance(e.value, GainSwitchError)
    hw.clock.advance(100 * SEC)
    assert banks(hw) == {0} and not hw.array._gain_switch_armed


# ------------------------------------------------------------------ archive


def make_archive(path, gains, exps, nchan=6, max_num=3):
    freq = np.array([(i, 1) for i in range(NBINS)], dtype=DigitalGainArchive._axes['freq']['dtype'])
    inputs = np.array([(i, f'in{i:02d}') for i in range(nchan)], dtype=DigitalGainArchive._axes['input']['dtype'])

    def open_(max_num):
        return DigitalGainArchive(output_dir=str(path), freq=freq, input=inputs, instrument_name='test', max_num=max_num)
    ar = open_(max_num)
    for k, (uid, g) in enumerate(gains.items()):
        ar.set_gain({f'in{i:02d}': (g, exps.get(uid, 0)) for i in range(nchan)}, compute_time=1.7e9)
        ar.write(1.7e9 + 10 * k, update_id=uid)
    ar.close_all()
    return open_(max_num)


@pytest.fixture
def archive(tmp_path, hw):
    g = {'reference': hw.gains, **{f'gnss{i}': quantize_theoretical_gains(hw.gains * f)
                                   for i, f in enumerate((0.75, 0.5, 0.25, 0.125))}}
    g['linear'] = np.full(NBINS, 100.0)
    ar = make_archive(tmp_path, g, {'linear': 7})
    yield ar
    ar.close_all()


def test_first_update_of_last_file(archive, tmp_path, hw):
    # 6 updates with 3 per file: the last file holds gnss2, gnss3 and linear
    assert len({u['filename'] for u in archive.list_updates()}) == 2
    assert archive.first_update_of_last_file() == 'gnss2'
    # An archive with one update per file (older archives) gives the most recent update
    single = make_archive(tmp_path / 'single', {'a': hw.gains, 'b': hw.gains}, {}, max_num=1)
    assert single.first_update_of_last_file() == single.last_update_id == 'b'
    single.close_all()
    # An empty archive raises a clear error (fpga_master then refuses to start rather than run with
    # default gains). It is still a KeyError, for code that catches a missing update.
    empty = make_archive(tmp_path / 'empty', {}, {})
    assert not empty  # falsy: fpga_master must not test the archive's truth value before asking
    for get in (empty.first_update_of_last_file, empty.resolve_update_id):
        with pytest.raises(EmptyGainArchiveError, match='There are no digital gains in the archive') as e:
            get()
        assert isinstance(e.value, KeyError)
        assert str(tmp_path / 'empty') in str(e.value) and not str(e.value).startswith("'")
    empty.close_all()


def test_archive(archive, hw):
    assert [u['update_id'] for u in archive.list_updates()] == ['reference', 'gnss0', 'gnss1', 'gnss2', 'gnss3', 'linear']
    files = {u['update_id']: u['filename'] for u in archive.list_updates()}
    assert files['reference'] == files['gnss1'] != files['gnss2'] == files['linear']  # 3 per file
    g, _ = archive.read_gain('gnss1')
    np.testing.assert_array_equal(g['in00'][0].real, quantize_theoretical_gains(hw.gains * 0.5))
    assert archive.is_float_set('gnss1') and not archive.is_float_set('linear')
    assert archive.resolve_update_id(None) == 'linear'
    assert archive.resolve_update_id(1.7e9 + 11) == 'gnss0'
    for bad in ('nope', 1.0):
        with pytest.raises(KeyError):
            archive.read_gain(bad)


# ------------------------------------------------------------------ fpga_master


class Conf(dict):
    __getattr__ = dict.__getitem__


@pytest.fixture
def master(hw, archive, monkeypatch):
    m = fm.FPGAMaster()
    m.state = 'on'
    m.fpgas = hw.array
    m.gain_hdf5 = archive
    m.run_name = '20260101T000000Z_test'
    m.config = Conf(fpga=Conf())
    cids = hw.array.get_channel_ids()
    m._chan_id_to_serial_number = lambda cid: f'in{cids.index(cid):02d}'
    m.set_reference_gains('reference')
    real_sleep = asyncio.sleep

    async def sleep(t, *a):
        hw.clock.advance(t * RATE)
        await real_sleep(0)
    monkeypatch.setattr(fm.asyncio, 'sleep', sleep)
    return m


def test_master_cycle(hw, master):
    async def go():
        await master.load_gains('reference', bank=0, when='now')
        assert master.gains_uid == 'reference'
        for k in range(10):
            uid = ('gnss0', 'gnss1', 'gnss2', 'gnss3', 'reference')[k % 5]
            frame = hw.clock.frame + 300 * SEC
            info = await master.schedule_gains_with_update_id(uid, frame)
            assert info['bank'] == (k + 1) % 2 and master.gains_pending['update_id'] == uid
            assert master.gains_uid != uid
            st = await master.get_gain_switch_status()
            assert st['state'] == 'armed' and st['pending']['frame'] == frame
            json.dumps(st)
            await master._gain_watcher
            assert master.gain_fault is None and master.gains_uid == uid and master.gains_pending is None
            assert all(s.bank_history[-1] == (frame, info['bank']) for s in hw.scalers)
            assert master.gains_filename == master.gain_hdf5.get_filename(uid)
        # Crosses the 32-bit wrap
        assert (await master.get_gain_switch_status())['state'] == 'idle'
    hw.clock.frame = 7 * M32 - 1000 * SEC
    run(go())


@pytest.mark.parametrize('uid,frame,exc', [
    ('nope', 300, KeyError), (None, 300, ValueError), ('linear', 300, ValueError), ('gnss0', 1, RuntimeError),
    ('gnss0', 4000, RuntimeError), ('gnss0', None, ValueError)])
def test_master_schedule_errors_change_nothing(hw, master, uid, frame, exc):
    async def go():
        await master.load_gains('reference')
        with pytest.raises(exc):
            await master.schedule_gains_with_update_id(uid, frame if frame is None else hw.clock.frame + frame * SEC)
        assert master.gains_uid == 'reference' and not master.gains_pending and not master.gain_fault
        assert master._gain_operation_name is None
    run(go())
    assert banks(hw) == {0}


def test_load_gains_unknown_id_raises(hw, master):
    with pytest.raises(KeyError):
        run(master.load_gains('nope'))
    assert all(s.log == [] for s in hw.scalers)


def test_load_gains_refuses_a_frame(hw, master):
    # Switching at a frame only goes through the schedule_gains_with_* methods
    with pytest.raises(ValueError, match='schedule_gains_with_update_id'):
        run(master.load_gains('gnss0', bank=None, when=hw.clock.frame + 60 * SEC))
    assert all(s.log == [] for s in hw.scalers) and not master.gains_pending


def test_master_blocks_operations_while_pending(hw, master):
    async def go():
        await master.schedule_gains_with_update_id('gnss0', hw.clock.frame + 60 * SEC)
        for coro in (master.load_gains('reference'), master.schedule_gains_with_update_id('gnss1', hw.clock.frame + 90 * SEC),
                     master.set_gains_async([[('*',), (1.0, 2)]]), master.compute_gains()):
            with pytest.raises(RuntimeError, match='pending'):
                await coro
        with pytest.raises(RuntimeError):
            with master.gain_operation('sync', allow_fault=True):
                pass
        await master._gain_watcher
    run(go())


def test_master_cancel(hw, master):
    async def go():
        with pytest.raises(RuntimeError):
            await master.cancel_gain_switch()
        await master.load_gains('reference')
        await master.schedule_gains_with_update_id('gnss0', hw.clock.frame + 60 * SEC)
        await master.cancel_gain_switch()
        assert master.gains_uid == 'reference' and master.gains_pending is None
        await master._gain_watcher
        hw.clock.advance(100 * SEC)
        assert banks(hw) == {0} and not master.gain_fault
        # Too late
        await master.schedule_gains_with_update_id('gnss0', hw.clock.frame + 60 * SEC)
        hw.clock.advance(57 * SEC)
        with pytest.raises(RuntimeError, match='too late'):
            await master.cancel_gain_switch()
        await master._gain_watcher
        assert master.gains_uid == 'gnss0'
    run(go())


def test_master_fault_is_latched(hw, master):
    async def go():
        await master.load_gains('reference')
        await master.schedule_gains_with_update_id('gnss0', hw.clock.frame + 60 * SEC)
        hw.scalers[2].__dict__['stuck'] = True
        await master._gain_watcher
        assert '(0, 1, 0)' in master.gain_fault['message'] and master.gains_uid is None
        assert (await master.get_gain_switch_status())['state'] == 'fault'
        assert not any(s._r['SYNCHRONIZE_GAIN_BANK'] for s in hw.scalers)
        hw.scalers[2].__dict__['stuck'] = False
        hw.clock.advance(2 * M32)  # the channel must not switch later
        assert hw.scalers[2]._r['CURRENT_GAIN_BANK'] == 0
        for coro in (master.load_gains('reference'), master.schedule_gains_with_update_id('gnss1', hw.clock.frame + 60 * SEC)):
            with pytest.raises(RuntimeError, match='fault'):
                await coro
        await master.clear_gain_fault()
        with pytest.raises(RuntimeError, match='same gain bank'):
            await master.load_gains('reference', bank=None)
        # Recovery: explicit bank
        await master.load_gains('reference', bank=0, when='now')
        hw.clock.advance(10)
        assert banks(hw) == {0} and master.gains_uid == 'reference'
        await master.schedule_gains_with_update_id('gnss1', hw.clock.frame + 60 * SEC)
        await master._gain_watcher
        assert master.gains_uid == 'gnss1' and banks(hw) == {1}
    run(go())


def test_master_sync_during_wait_is_a_fault(hw, master):
    async def go():
        await master.schedule_gains_with_update_id('gnss0', hw.clock.frame + 60 * SEC)
        hw.clock.sync()  # behind the back of fpga_master
        for s in hw.scalers:
            s.__dict__['stuck'] = True
        await master._gain_watcher
        assert master.gain_fault
    run(go())


def test_master_save_gains_saves_quantized(hw, master):
    async def go():
        raw = gains_like(np.random.default_rng(9))
        await hw.array.set_gains_async({c: (raw, -1) for c in hw.array.get_channel_ids()}, bank=0, when='now')
        hw.clock.advance(10)
        await master.save_gains(bank=0)
        g, _ = master.gain_hdf5.read_gain()
        np.testing.assert_array_equal(g['in00'][0].real, quantize_theoretical_gains(raw))
        assert master.gain_hdf5.is_float_set() and master.gains_uid == master.gain_hdf5.last_update_id
    run(go())


# ------------------------------------------------------------------ scaling arrays and full gains


def scale_with_gnss(factor=0.5):
    scale = np.ones(NBINS)
    scale[100:200] = factor
    return scale


def written_gains(hw, bank):
    return {mb.get_id(ch.chan_number): ch.SCALER.get_gain_table(bank=bank) for mb in hw.array.ib
            for ch in mb.get_channelizers()}


def test_scaling_array_switch(hw, master):
    async def go():
        await master.load_gains('reference')
        scale = scale_with_gnss(0.5)
        frame = hw.clock.frame + 60 * SEC
        info = await master.schedule_gains_with_scaling_array(scale.tolist(), frame, label='step 1')
        expected = {cid: quantize_theoretical_gains(hw.gains * scale) for cid in hw.array.get_channel_ids()}
        src = info['source']
        assert src['kind'] == 'scaling_array' and src['label'] == 'step 1' and src['gains_read_back'] is True
        assert src['reference_update_id'] == 'reference'
        assert src['scaling_array_checksum'] == fm.scaling_array_checksum(scale)
        assert src['gains_checksum'] == fm.gains_checksum({c: (g, 0) for c, g in expected.items()})
        assert info['update_id'] is None and info['gains_rounded_to_zero'] == {}
        st = await master.get_gain_switch_status()
        assert st['pending']['source'] == src and st['reference']['update_id'] == 'reference'
        json.dumps(st)
        await master._gain_watcher
        for cid, g in written_gains(hw, info['bank']).items():
            np.testing.assert_array_equal(g, expected[cid])
        st = await master.get_gain_switch_status()
        assert st['active']['source'] == src and st['last_switch']['source'] == src and not st['fault']
        # Factors are relative to the reference, not to the gains in use
        info = await master.schedule_gains_with_scaling_array(scale, hw.clock.frame + 60 * SEC)
        await master._gain_watcher
        for g in written_gains(hw, info['bank']).values():
            np.testing.assert_array_equal(g, expected[(0, 0, 0)])
        assert info['source']['label'] is None
    run(go())


@pytest.mark.parametrize('scale,match', [
    (np.ones(NBINS - 1), 'values'), (np.r_[-1, np.ones(NBINS - 1)], '>= 0'), (np.r_[np.nan, np.ones(NBINS - 1)], '>= 0'),
    (np.r_[np.inf, np.ones(NBINS - 1)], '>= 0'), ('abc', 'numbers'), ([[1.0] * NBINS], 'values'),
    # A zero gain in a channel limits the others to < 2**42 (the gains here go up to 4e9)
    (np.r_[0, 1e8, np.ones(NBINS - 2)], 'cannot be represented')])
def test_scaling_array_refused_writes_nothing(hw, master, scale, match):
    with pytest.raises(ValueError, match=match):
        run(master.schedule_gains_with_scaling_array(scale, hw.clock.frame + 60 * SEC))
    assert all(s.log == [] for s in hw.scalers) and not master.gains_pending and master._gain_operation_name is None


def test_scaling_array_zero_factors_and_tiny_gains(hw, master):
    async def go():
        scale = np.ones(NBINS)
        scale[:10] = 0          # allowed: a gain of 0
        scale[10:20] = 1e-10    # gains below 1: stored as 0, reported
        scale[20:30] = 1e-4     # gains below 2**11: stored as whole numbers, allowed
        info = await master.schedule_gains_with_scaling_array(scale, hw.clock.frame + 60 * SEC)
        await master._gain_watcher
        g = written_gains(hw, info['bank'])[(0, 0, 0)]
        assert np.all(g[:20] == 0) and np.all(g[20:30] > 0)
        assert info['gains_rounded_to_zero'] == {str(c): 10 for c in hw.array.get_channel_ids()}
    run(go())


def test_scaling_array_label_and_reference_checks(hw, master):
    with pytest.raises(ValueError, match='label'):
        run(master.schedule_gains_with_scaling_array(np.ones(NBINS), hw.clock.frame + 60 * SEC, label='x' * 201))
    with pytest.raises(ValueError, match='label'):
        run(master.schedule_gains_with_scaling_array(np.ones(NBINS), hw.clock.frame + 60 * SEC, label=5))
    master.gains_reference = None
    with pytest.raises(RuntimeError, match='no reference gains'):
        run(master.schedule_gains_with_scaling_array(np.ones(NBINS), hw.clock.frame + 60 * SEC))
    with pytest.raises(ValueError, match='not floating point'):
        master.set_reference_gains('linear')
        run(master.schedule_gains_with_scaling_array(np.ones(NBINS), hw.clock.frame + 60 * SEC))


def test_min_lead_allows_a_switch_every_20_s(hw, master):
    async def go():
        for _ in range(3):
            info = await master.schedule_gains_with_scaling_array(scale_with_gnss(0.5), hw.clock.frame + 15 * SEC)
            await master._gain_watcher
            assert not master.gain_fault and info['frame_before_arming'] < info['frame']
        with pytest.raises(RuntimeError, match='between'):
            await master.schedule_gains_with_scaling_array(np.ones(NBINS), hw.clock.frame + 5 * SEC)
    run(go())


def full_gains(hw, factor=0.5):
    return [[list(cid), [(hw.gains * factor).tolist(), 0]] for cid in hw.array.get_channel_ids()]


def test_full_gains_switch(hw, master):
    async def go():
        gains = full_gains(hw)
        info = await master.schedule_gains_with_full_gains(gains, hw.clock.frame + 60 * SEC, label='full')
        expected = quantize_theoretical_gains(hw.gains * 0.5)  # quantized by fpga_master
        assert info['source']['kind'] == 'full_gains' and info['source']['label'] == 'full'
        assert info['source']['gains_checksum'] == fm.gains_checksum(
            {cid: (expected, 0) for cid in hw.array.get_channel_ids()})
        await master._gain_watcher
        for g in written_gains(hw, info['bank']).values():
            np.testing.assert_array_equal(g, expected)
    run(go())


@pytest.mark.parametrize('edit,match', [
    (lambda g: g[1:], 'Missing'),
    (lambda g: g + [[[5, 5, 0], g[0][1]]], 'Unknown'),
    (lambda g: g + [g[0]], 'more than once'),
    (lambda g: [[['*', 0, 0], g[0][1]]] + g[1:], 'wildcards'),
    (lambda g: [[[0, 0], g[0][1]]] + g[1:], 'wildcards'),
    (lambda g: [[g[0][0], [g[0][1][0], 22]]] + g[1:], 'glog'),
    (lambda g: [[g[0][0], [g[0][1][0][:-1], 0]]] + g[1:], 'gains, got shape'),
    (lambda g: [[g[0][0], [[-1.0] * NBINS, 0]]] + g[1:], '>= 0'),
    (lambda g: [[g[0][0], [[0.0, 1e13] + [1.0] * (NBINS - 2), 0]]] + g[1:], r'channel \(0, 0, 0\) cannot be represented'),
    (lambda g: 'nope', 'list'),
    (lambda g: [[g[0][0]]] + g[1:], r'\[target, \[glin, glog\]\]')])
def test_full_gains_refused_writes_nothing(hw, master, edit, match):
    with pytest.raises(ValueError, match=match):
        run(master.schedule_gains_with_full_gains(edit(full_gains(hw)), hw.clock.frame + 60 * SEC))
    assert all(s.log == [] for s in hw.scalers) and not master.gains_pending


def test_set_gains_now_unsynchronized_shows_in_status(hw, master, monkeypatch):
    async def no_write(gains):  # the fake array does not resolve wildcard targets
        pass
    monkeypatch.setattr(master, '_set_gains', no_write)

    async def go():
        await master.load_gains('reference')
        assert master.gains_active['source']['kind'] == 'update_id'
        await master.set_gains_async([[('*',), (1e9, 0)]])
        active = (await master.get_gain_switch_status())['active']
        assert active['update_id'] is None and active['source']['kind'] == 'set_gains_now_unsynchronized'
        assert active['source']['targets'] == [['*']]
    run(go())


def test_checksums_are_stable():
    g = {(0, 1, 2): (np.array([1.0, 2.0]), 0), (0, 0, 1): (np.array([3.0]), -1)}
    assert fm.gains_checksum(g) == fm.gains_checksum(dict(reversed(list(g.items()))))
    assert fm.gains_checksum(g) != fm.gains_checksum({**g, (0, 1, 2): (np.array([1.0, 2.5]), 0)})
    assert fm.scaling_array_checksum([1, 2]) == fm.scaling_array_checksum(np.array([1.0, 2.0]))


# ------------------------------------------------------------------ endpoints


def test_new_gain_endpoints(hw, master):
    from aiohttp.test_utils import TestClient, TestServer
    import aiohttp.web

    async def go():
        srv = fm.FPGAMasterAsyncRESTServer.__new__(fm.FPGAMasterAsyncRESTServer)
        srv.address, srv.port, srv.log, srv.fpga_master = '', 0, master.log, master
        async with TestClient(TestServer(srv._create_app())) as c:
            async def post(ep, **kw):
                r = await c.post('/' + ep, json=kw)
                return r.status, await r.json()
            await master.load_gains('reference')
            assert (await post('schedule-gains-with-scaling-array', scale=[1.0] * 3, frame=10**9))[0] == 400
            status, info = await post('schedule-gains-with-scaling-array', scale=scale_with_gnss().tolist(),
                                      frame=hw.clock.frame + 60 * SEC, label='a')
            assert status == 200 and info['source']['label'] == 'a'
            assert info['source']['scaling_array_checksum'] == fm.scaling_array_checksum(scale_with_gnss())
            assert (await post('schedule-gains-with-scaling-array', scale=[1.0] * NBINS,
                               frame=hw.clock.frame + 90 * SEC))[0] == 409  # one switch at a time
            await master._gain_watcher
            # A request larger than aiohttp's default 1 MiB limit
            gains = full_gains(hw)
            body = json.dumps(dict(gains=gains, frame=hw.clock.frame + 60 * SEC, label='x' * 10)).encode()
            body = body[:-1] + b', "padding": "' + b' ' * (2 * 1024 * 1024) + b'"}'
            r = await c.post('/schedule-gains-with-full-gains', data=body, headers={'Content-Type': 'application/json'})
            assert r.status != 413
        # The same body is refused by an application with aiohttp's default limit
        default_app = aiohttp.web.Application()
        default_app.add_routes(srv.get_endpoint_routes())
        async with TestClient(TestServer(default_app)) as c:
            r = await c.post('/schedule-gains-with-full-gains', data=body, headers={'Content-Type': 'application/json'})
            assert r.status == 413
    run(go())


def test_endpoints(hw, master):
    from aiohttp.test_utils import TestClient, TestServer
    import aiohttp.web

    async def go():
        srv = fm.FPGAMasterAsyncRESTServer.__new__(fm.FPGAMasterAsyncRESTServer)
        srv.address, srv.port, srv.log, srv.fpga_master = '', 0, master.log, master
        app = aiohttp.web.Application()
        app.add_routes(srv.get_endpoint_routes())
        async with TestClient(TestServer(app)) as c:
            async def post(ep, **kw):
                r = await c.post('/' + ep, json=kw)
                return r.status, await r.json()
            r = await c.get('/list-gains')
            assert r.status == 200 and len((await r.json())['gains']) == 6
            assert (await post('load-gains', update_id='reference'))[0] == 200
            assert (await post('load-gains', update_id='nope'))[0] == 404
            assert (await post('schedule-gains-with-update-id', update_id='nope', frame=10**9))[0] == 404
            assert (await post('schedule-gains-with-update-id', update_id='gnss0'))[0] == 400
            assert (await post('schedule-gains-with-update-id', update_id='gnss0', frame=5))[0] == 409
            assert (await c.post('/schedule-gains', json=dict(update_id='gnss0', frame=10**9))).status == 404  # renamed
            status, info = await post('schedule-gains-with-update-id', update_id='gnss0', frame=hw.clock.frame + 300 * SEC)
            assert status == 200 and info['update_id'] == 'gnss0' and info['bank'] == 1
            r = await (await c.get('/get-current-gain-filename')).json()
            assert (r['current_update_id'], r['pending_update_id']) == ('reference', 'gnss0')
            assert (await post('cancel-gain-switch'))[0] == 400
            if master.gains_pending:
                assert (await post('cancel-gain-switch', confirm=True))[0] in (200, 409)
            await master._gain_watcher
            assert (await post('clear-gain-fault', confirm=True))[0] == 409
            r = await c.get('/get-gain-switch-status')
            assert r.status == 200 and (await r.json())['consistent']
            assert (await post('set-gains-now-unsynchronized', gains=[]))[0] == 200
            assert (await c.post('/set-gains', json=dict(gains=[]))).status == 404  # renamed
            master.state = 'off'
            assert (await post('load-gains', update_id='reference'))[0] == 503
    run(go())


# ------------------------------------------------------------------ stream ids and raw_acq config


def test_get_stream_id_map(hw, master):
    rows = run(master.get_stream_id_map())
    cids = hw.array.get_channel_ids()
    assert [r['stream_id'] for r in rows] == sorted(r['stream_id'] for r in rows)
    assert len(rows) == len(cids)
    first = rows[0]
    assert (first['crate'], first['slot'], first['channel']) == (0, 1, 0)  # slot is 1-based
    assert first['input_sn'] == 'in00'
    json.dumps(rows)


def test_get_stream_id_map_endpoint(hw, master):
    from aiohttp.test_utils import TestClient, TestServer
    import aiohttp.web

    async def go():
        srv = fm.FPGAMasterAsyncRESTServer.__new__(fm.FPGAMasterAsyncRESTServer)
        srv.address, srv.port, srv.log, srv.fpga_master = '', 0, master.log, master
        app = aiohttp.web.Application()
        app.add_routes(srv.get_endpoint_routes())
        async with TestClient(TestServer(app)) as c:
            r = await c.get('/get-stream-id-map')
            assert r.status == 200 and len(await r.json()) == len(hw.array.get_channel_ids())
            master.state = 'off'
            assert (await c.get('/get-stream-id-map')).status == 503
    run(go())


def test_raw_data_transmission_syncs_raw_acq_config(monkeypatch):
    m = fm.FPGAMaster()
    calls = []

    class IB:
        def get_id(self, default_crate=None, default_slot=None):
            return (0, 3)

        def start_data_capture(self, **kw):
            calls.append(('capture', kw))

    async def sync_config():
        calls.append(('sync',))
    m.config = Conf(fpga=Conf(raw_data_capture=Conf(capture_source='scaler', baseline_capture_rate=1, tmux_factor=960)))
    m.raw_acq_ibs = {'raw_acq0': [IB()]}
    monkeypatch.setattr(m, '_sync_raw_acq_data_config', sync_config)
    run(m.start_fpga_raw_data_transmission())
    assert calls == [('capture', dict(period=1.0, source='scaler', send_delay=2880)), ('sync',)]


def _raw_transmission_master(monkeypatch, calls, **raw_conf):
    m = fm.FPGAMaster()

    class IB:
        def get_id(self, default_crate=None, default_slot=None):
            return (0, 1)

        def start_data_capture(self, **kw):
            calls.append(kw)

    async def sync_config():
        pass
    m.config = Conf(fpga=Conf(raw_data_capture=Conf(baseline_capture_rate=1, tmux_factor=960, **raw_conf)))
    m.raw_acq_ibs = {'raw_acq0': [IB()]}
    monkeypatch.setattr(m, '_sync_raw_acq_data_config', sync_config)
    return m


@pytest.mark.parametrize('data_type', ['fft_4bit', 3])
def test_raw_data_transmission_scaler_data_type(monkeypatch, data_type):
    calls = []
    m = _raw_transmission_master(monkeypatch, calls, capture_source='scaler', scaler_data_type=data_type)
    run(m.start_fpga_raw_data_transmission())
    assert calls == [dict(period=1.0, source='scaler', send_delay=960, data_type=data_type)]


@pytest.mark.parametrize('raw_conf, match', [
    (dict(capture_source='adc', scaler_data_type='fft_4bit'), 'applies only to the scaler source'),
    (dict(capture_source='scaler', scaler_data_type='fft_4bits'), 'Unknown'),
])
def test_raw_data_transmission_bad_scaler_data_type(monkeypatch, raw_conf, match):
    calls = []
    m = _raw_transmission_master(monkeypatch, calls, **raw_conf)
    with pytest.raises(ValueError, match=match):
        run(m.start_fpga_raw_data_transmission())
    assert calls == []  # nothing sent to the boards


# ------------------------------------------------------------------ 48-bit frame counter


class FakeFrameCounterBoard:
    """Registers used by chFPGA.get_frame_number48_async; records the thread of every access."""
    _IRIGB_SAMPLE2_ADDR = chFPGA._IRIGB_SAMPLE2_ADDR
    _IRIGB_TARGET1_ADDR = chFPGA._IRIGB_TARGET1_ADDR
    _IRIGB_EVENT_CTR_ADDR = chFPGA._IRIGB_EVENT_CTR_ADDR
    _IRIGB_EVENT_CTR_ADDR2 = chFPGA._IRIGB_EVENT_CTR_ADDR2

    def __init__(self, frame, frame_ready_after=2, never_ready=False):
        import threading
        self.threads, self._threading = set(), threading
        self.frame, self.polls, self.ready_after, self.never_ready = frame, 0, frame_ready_after, never_ready
        self.lock = asyncio.Lock()

    def mmi_lock(self):
        return self.lock

    def fpga_core_reg_read(self, addr):
        self.threads.add(self._threading.get_ident())
        if addr == self._IRIGB_TARGET1_ADDR:
            self.polls += 1
            return 0 if self.never_ready or self.polls < self.ready_after else 1 << 30
        if addr == self._IRIGB_EVENT_CTR_ADDR:
            return self.frame & 0xFFFFFFFF
        if addr == self._IRIGB_EVENT_CTR_ADDR2:
            return self.frame >> 32
        return 0

    def fpga_core_reg_write(self, addr, value):
        self.threads.add(self._threading.get_ident())


def test_frame_number48_runs_on_the_event_loop_thread(monkeypatch):
    import threading
    board = FakeFrameCounterBoard(frame=(0x1234 << 32) + 0x89ABCDEF)

    async def no_threads(*a, **k):
        raise AssertionError('get_frame_number48_async must not use a worker thread')
    monkeypatch.setattr(asyncio, 'to_thread', no_threads)

    async def go():
        return await chFPGA.get_frame_number48_async(board), threading.get_ident()
    frame, loop_thread = asyncio.run(go())
    assert frame == (0x1234 << 32) + 0x89ABCDEF
    assert board.threads == {loop_thread}


def test_frame_number48_waits_for_the_board_lock():
    board = FakeFrameCounterBoard(frame=5)
    order = []

    async def holder():
        async with board.lock:
            order.append('holder start')
            await asyncio.sleep(0.01)
            order.append('holder end')

    async def reader():
        await asyncio.sleep(0)  # let the holder take the lock first
        order.append(await chFPGA.get_frame_number48_async(board))

    async def go():
        await asyncio.gather(holder(), reader())
    asyncio.run(go())
    assert order == ['holder start', 'holder end', 5]


def test_frame_number48_timeout():
    board = FakeFrameCounterBoard(frame=5, never_ready=True)
    with pytest.raises(RuntimeError, match='Timeout while waiting for a Frame'):
        asyncio.run(chFPGA.get_frame_number48_async(board, timeout=0.01))
