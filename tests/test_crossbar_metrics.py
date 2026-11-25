"""chFPGA.get_crossbar_metrics_async skips crossbars that have no metrics.

In corr16 the corner-turn crossbar is a WiredCrossbar (hard-wired, no registers, no
get_metrics), and every fpga_master metrics poll logged an AttributeError traceback.
"""
import asyncio
import logging
from types import SimpleNamespace

from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA


class _MetricsCrossbar:
    async def get_metrics(self, reset=True):
        return ['cb2-metric']


def _board(crossbars):
    board = chFPGA.__new__(chFPGA)
    board.logger = logging.getLogger('test_crossbar_metrics')
    board.mb = SimpleNamespace(get_id=lambda **kwargs: (0, 1, 0), slot=1)  # used by repr()
    board.is_open = lambda: True

    async def _clear():
        return None
    board.clear_fpga_udp_errors = _clear
    board.CT = SimpleNamespace(**crossbars)
    return board


def test_crossbars_without_metrics_are_skipped_without_an_error(caplog, monkeypatch):
    from pychfpga.fpga_firmware.chfpga import chfpga as chfpga_mod
    monkeypatch.setattr(chfpga_mod, 'Metrics', list)
    board = _board(dict(CROSSBAR=SimpleNamespace(), CROSSBAR2=_MetricsCrossbar()))

    with caplog.at_level(logging.ERROR, logger='test_crossbar_metrics'):
        metrics = asyncio.run(board.get_crossbar_metrics_async())

    assert metrics == ['cb2-metric']
    assert not caplog.records
