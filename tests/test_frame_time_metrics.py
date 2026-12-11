"""Frame-time metrics survive a failed capture on the reference (first) board.

get_fpga_metrics_async() reports each board's frame time relative to the first board. When the
first board's capture timed out, the reference was never set and the next board raised
UnboundLocalError ('ts0'), losing the FPGA metrics of the whole pass.
"""
import asyncio
from types import SimpleNamespace

from wtl.metrics import Metrics

from pychfpga.fpga_firmware.chfpga.chfpga_array_methods import chFPGAArrayMethods


class _FakeBoard:
    def __init__(self, slot, fail=False):
        self.slot = slot
        self.fail = fail

    def __repr__(self):
        return f'FakeBoard(slot {self.slot})'

    def get_id(self):
        return (0, self.slot - 1)

    async def capture_frame_time_async(self, format='raw'):
        if self.fail:
            raise RuntimeError('Timeout while waiting for a Frame (0.5 s, re-armed once).')
        return 1000 + self.slot, SimpleNamespace(nano=10_000_000 + self.slot)

    async def _metrics(self, reset=True):
        return Metrics()

    get_bp_shuffle_metrics_async = get_crossbar_metrics_async = get_channelizer_metrics_async = _metrics


def _methods(boards):
    array = SimpleNamespace(ib=boards, ic=[])
    methods = chFPGAArrayMethods(array)
    methods.sync_timestamps = [SimpleNamespace(nano=0) for _ in boards]
    return methods


def _labelled(metrics, name):
    entries = metrics.metrics.get(name, {}).get('entries', {})
    return sorted(int(dict(labels)['slot']) for labels in entries)


class _LogRecorder:
    def __init__(self):
        self.lines = []

    def __getattr__(self, level):
        return lambda msg, *args, **kwargs: self.lines.append((level, msg))


def test_failed_reference_capture_skips_only_the_deltas():
    methods = _methods([_FakeBoard(1, fail=True), _FakeBoard(2), _FakeBoard(3)])
    log = methods.logger = _LogRecorder()

    metrics = asyncio.run(methods.get_fpga_metrics_async(Metrics()))

    assert _labelled(metrics, 'fpga_time_delta') == []
    assert _labelled(metrics, 'fpga_frame_number_delta') == []
    assert _labelled(metrics, 'fpga_time_error') == [1, 2]
    assert [level for level, msg in log.lines if 'Frame time capture failed' in msg] == ['error']
    assert [level for level, msg in log.lines
            if 'No reference frame time in this metrics pass' in msg] == ['info']


def test_reference_capture_ok_reports_deltas_and_skips_failed_board():
    methods = _methods([_FakeBoard(1), _FakeBoard(2, fail=True), _FakeBoard(3)])

    metrics = asyncio.run(methods.get_fpga_metrics_async(Metrics()))

    assert _labelled(metrics, 'fpga_time_delta') == [0, 2]
    assert _labelled(metrics, 'fpga_frame_number_delta') == [0, 2]
