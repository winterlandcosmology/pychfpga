"""Crate health soak summary and backplane error-rate helpers (ported from vb/hirax/ct fcdc4838).

vb's summary and BER tests are kept as they are, with the functions now in
bct_array_methods (jfc's provider module). measure_link_error_counts is the async provider
method behind test_backplane_error_rate.
"""
import asyncio
from types import SimpleNamespace

import pytest

from pychfpga.fpga_firmware.chfpga.ct_engine import bct_array_methods
from pychfpga.fpga_firmware.chfpga.ct_engine.bct_array_methods import (
    BCTArrayMethods, ber_equivalent, summarize_health_passes, summarize_link_error_rates)

LINK = '[slot 2] BP pcb lane 11 (fed by slot 10 lane 13)'


def test_clean_soak_summarizes_to_empty():
    assert summarize_health_passes({n: [] for n in range(1, 61)}, 60) == ''


def test_flaky_link_is_grouped_by_location_across_passes():
    passes = {n: [] for n in range(1, 61)}
    passes[7] = [f'{LINK}: 2 CRC/frame errors on the backplane link',
                 '[slot 2] CROSSBAR2 lane 2: PACKET_ERROR_CTR=2 (CRC/length/alignment errors)']
    passes[31] = [f'{LINK}: 1 CRC/frame errors on the backplane link']

    summary = summarize_health_passes(passes, 60)

    lines = summary.splitlines()
    assert lines[0] == '2 location(s) reported problems in 2 of 60 health passes:'
    assert lines[1] == (f'  {LINK}: 2/60 passes (7, 31); '
                        'first: 2 CRC/frame errors on the backplane link')
    assert lines[2].startswith('  [slot 2] CROSSBAR2 lane 2: 1/60 passes (7); first: ')


def test_long_pass_lists_are_truncated():
    passes = {n: ['[slot 5] CROSSBAR3 lane 0: PACKET_ERROR_CTR=1 (CRC/length/alignment errors)']
              for n in range(1, 13)}

    summary = summarize_health_passes(passes, 12)

    assert '12/12 passes (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, ...)' in summary


def test_ber_equivalent_matches_the_qc_limit_of_one_error_per_16_s():
    assert ber_equivalent(1, 16) == 1e-10
    assert ber_equivalent(112, 1800) < 1e-10 <= ber_equivalent(113, 1800)


def test_link_error_rates_report_clean_borderline_failing_and_saturated_links():
    totals = {(s, lane): (1, 1, 0, 1800.0, False) for s in range(10, 16) for lane in range(1, 16)}
    totals[(2, 11)] = (10, 13, 90, 1800.0, False)      # borderline pass
    totals[(5, 4)] = (15, 15, 200, 1800.0, False)      # over the limit
    totals[(9, 1)] = (4, 2, 65535, 1800.0, True)       # counter saturated

    failing, lines = summarize_link_error_rates(totals, 1e-10)

    assert sorted(failing) == [(5, 4), (9, 1)]
    assert lines[0] == '93 backplane links: 3 with errors, 2 at or over BER 1e-10, 90 error-free'
    assert lines[2] == ('[slot 5] BP pcb lane 4 (fed by slot 15 lane 15): 200 CRC/frame errors in '
                        '1800 s, BER-equivalent 1.8e-10 - OVER THE LIMIT')
    assert lines[3] == ('[slot 2] BP pcb lane 11 (fed by slot 10 lane 13): 90 CRC/frame errors in '
                        '1800 s, BER-equivalent 8.0e-11')
    assert 'counter saturated' in lines[1] and lines[1].endswith('OVER THE LIMIT')


def test_clean_links_report_no_failures():
    failing, lines = summarize_link_error_rates({(2, 1): (3, 4, 0, 60.0, False)})

    assert failing == []
    assert lines == ['1 backplane links: 0 with errors, 0 at or over BER 1e-10, 1 error-free']


# --- measure_link_error_counts (reimplemented as an async BCTArrayMethods method) ---

class _BackplaneShuffle:
    """BP_SHUFFLE stand-in: ERROR_CTR per pcb lane; records the call order."""

    def __init__(self, slot, errors, calls):
        self.slot, self.errors, self.calls = slot, errors, calls

    def reset_stats(self):
        self.calls.append(('reset', self.slot))

    async def get_rx_lane_monitor(self, names, lane_group=None):
        assert (names, lane_group) == ('ERROR_CTR', 'pcb')
        self.calls.append(('read', self.slot))
        return [self.errors.get(lane, 0) for lane in range(16)]


def _crate_board(slot, errors, calls):
    # Lane L of slot S is fed by slot L + 1 (lane 15 - L), so lane L > 0 reads from slot L + 1.
    crate = SimpleNamespace(get_matching_tx=lambda rx: (rx[1] + 1, 15 - rx[1]))
    return SimpleNamespace(slot=slot, crate=crate,
                           CT=SimpleNamespace(BP_SHUFFLE=_BackplaneShuffle(slot, errors, calls)))


def _count(boards, populated, window, monkeypatch, calls):
    async def fake_sleep(seconds):
        calls.append(('sleep', seconds))
    monkeypatch.setattr(bct_array_methods.asyncio, 'sleep', fake_sleep)
    array = object.__new__(BCTArrayMethods)
    array.require_bct_corner_turn = lambda boards: calls.append(('require_bct', len(boards)))
    return asyncio.run(array.measure_link_error_counts(boards, populated, window))


def test_link_error_counts_clear_once_wait_the_window_then_read(monkeypatch):
    calls = []
    boards = [_crate_board(3, {4: 7}, calls), _crate_board(1, {}, calls)]

    counts = _count(boards, set(range(1, 17)), 45.0, monkeypatch, calls)

    # Every board is cleared before the single window, and read after it, in slot order.
    assert calls == [('require_bct', 2), ('reset', 1), ('reset', 3), ('sleep', 45.0),
                     ('read', 1), ('read', 3)]
    # Lane 0 (internal bypass) is never reported; lanes 1-15 of both boards are.
    assert sorted(counts) == [(slot, lane) for slot in (1, 3) for lane in range(1, 16)]
    tx_slot, tx_lane, errors, seconds = counts[(3, 4)]
    assert (tx_slot, tx_lane, errors) == (5, 11, 7)
    assert seconds >= 0
    assert counts[(1, 4)][2] == 0


def test_link_error_counts_skip_links_fed_by_empty_slots(monkeypatch):
    calls = []
    counts = _count([_crate_board(2, {}, calls)], {2, 3, 4}, 1.0, monkeypatch, calls)

    # Only lanes 1-3 are fed by populated slots (2, 3, 4).
    assert sorted(counts) == [(2, 1), (2, 2), (2, 3)]


def test_link_error_counts_refuse_a_non_bct_board():
    board = SimpleNamespace(slot=1, CT=None, CT_TYPE='UCT')
    array = object.__new__(BCTArrayMethods)
    with pytest.raises(RuntimeError, match='not "BCT"'):
        asyncio.run(array.measure_link_error_counts([board], {1}, 0.0))


def test_gtx_prbs_error_ctr_reads_err_ctr():
    from pychfpga.fpga_firmware.chfpga.ct_engine.xglink import GTX

    class _Gtx(GTX):
        ERR_CTR = 0xFFFFFFFF

        def __init__(self):
            pass

    assert _Gtx().get_prbs_error_ctr() == 0xFFFFFFFF
