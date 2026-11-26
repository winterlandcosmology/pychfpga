"""measure_crate_health: stalled-counter retries and transmitter naming (ported from vb/hirax/ct
5eadb25c).

The crossbar frame counters are 8-bit and free-running, so a healthy counter matches its
earlier reading by wraparound coincidence 1 time in 256. One confirming re-read still raised a
false "no dataflow" alarm in ~9% of 60-pass soaks on crate 012; the match must now survive two
re-reads. Backplane link failures name the transmitting slot and lane.
"""
import asyncio
import logging
from types import SimpleNamespace

import pytest

from pychfpga.fpga_firmware.chfpga.ct_engine import bct_array_methods
from pychfpga.fpga_firmware.chfpga.ct_engine.bct_array_methods import BCTArrayMethods


class _Crossbar:
    """CROSSBAR2/3 stand-in: clean monitors, frame counters read from a script of values."""

    def __init__(self, input_reads):
        self._input_reads = list(input_reads)
        self.LANE_MONITOR_RESET = 0
        self.LANE_MONITOR_SEL = 0
        self.PACKET_ERROR_CTR = 0
        self.ALIGN_FRAME_CTR_reads = iter(range(10, 1000, 7))
        self.OUTPUT_FRAME_CTR_reads = iter(range(20, 1000, 7))

    @property
    def INPUT_FRAME_CTR(self):
        return self._input_reads.pop(0) if len(self._input_reads) > 1 else self._input_reads[0]

    @property
    def ALIGN_FRAME_CTR(self):
        return next(self.ALIGN_FRAME_CTR_reads)

    @property
    def OUTPUT_FRAME_CTR(self):
        return next(self.OUTPUT_FRAME_CTR_reads)

    async def get_lane_monitor(self, names):
        return [[0] * 8 for _ in names]


class _BackplaneShuffle:
    def __init__(self, err_lane=None):
        self.gtx_map = {'pcb': {lane: SimpleNamespace(BLOCK_LOCK=1) for lane in range(16)}}
        self.err_lane = err_lane

    def reset_stats(self):
        pass

    async def get_rx_lane_monitor(self, names, lane_group):
        err = [0] * 16
        if self.err_lane is not None:
            err[self.err_lane] = 2
        return err, [0] * 16, [1] * 16, [600] * 16, [600] * 16


def _board(slot, input_reads, err_lane=None):
    crate = SimpleNamespace(get_matching_tx=lambda rx: ((rx[0] + rx[1]) % 16, 15 - rx[1]))
    ct = SimpleNamespace(BP_SHUFFLE=_BackplaneShuffle(err_lane),
                         CROSSBAR2=_Crossbar(input_reads), CROSSBAR3=_Crossbar([0, 1]))
    return SimpleNamespace(slot=slot, crate=crate, CT=ct)


def _measure(boards, monkeypatch):
    async def no_sleep(_):
        pass
    monkeypatch.setattr(bct_array_methods.asyncio, 'sleep', no_sleep)
    array = object.__new__(BCTArrayMethods)
    array.require_bct_corner_turn = lambda boards: None
    return asyncio.run(array.measure_crate_health(
        boards, populated=set(range(16)), logger=logging.getLogger('test_crate_health')))


def test_two_coincident_rereads_are_not_a_stall(monkeypatch):
    # before=5, then 5 on the first read and the first re-read, a new value on the second.
    failures = _measure([_board(3, [5, 5, 5, 6])], monkeypatch)
    assert failures == []


def test_a_counter_equal_on_every_read_is_a_stall(monkeypatch):
    failures = _measure([_board(3, [5])], monkeypatch)
    assert failures == ["[slot 3] CROSSBAR2 INPUT_FRAME_CTR static at 5 - no dataflow through this stage"]


@pytest.mark.parametrize('lane, where', [
    (4, "[slot 3] BP pcb lane 4 (fed by slot 7 lane 11)"),
    (0, "[slot 3] BP pcb lane 0 (internal bypass)"),
])
def test_link_errors_name_the_transmitter(monkeypatch, lane, where):
    failures = _measure([_board(3, [5, 6], err_lane=lane)], monkeypatch)
    assert failures == [f"{where}: 2 CRC/frame errors on the backplane link"]

