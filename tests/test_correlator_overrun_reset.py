"""The sticky UCORR overrun flag can be cleared once startup is done.

The raw-capture start and the final sync follow start_correlators within about a second;
when one lands during a correlator readout it latches the overrun flag, which the firmware
then copies into every packet until OVERRUN_RESET. start_correlator cleared it before those
steps only, so every packet of the run was flagged (SN0516, 2026-11-25).
"""
import asyncio
from types import SimpleNamespace

from pychfpga.fpga_firmware.chfpga.chfpga_array_methods import chFPGAArrayMethods
from pychfpga.fpga_firmware.chfpga.x_engine.UCORR import UCORR


def test_reset_overrun_pulses_the_overrun_reset_bit():
    corr = UCORR.__new__(UCORR)
    pulses = []
    corr.pulse_bit = lambda name, bit=0: pulses.append(name)

    corr.reset_overrun()

    assert pulses == ['OVERRUN_RESET']


class _UCorr:
    def __init__(self, overrun=0):
        self.resets = 0
        self.OVERRUN = overrun

    def reset_overrun(self):
        self.resets += 1
        self.OVERRUN = 0


def _board(slot, corr):
    return SimpleNamespace(CORR=corr, get_id=lambda: (0, slot))


def test_array_reset_clears_every_board_with_an_overrun_flag():
    ucorr_a, ucorr_b = _UCorr(), _UCorr()
    boards = [
        _board(1, ucorr_a),
        _board(2, SimpleNamespace()),   # CORR44: no overrun flag
        _board(3, None),                # no correlator in this firmware
        _board(4, ucorr_b),
    ]
    array = SimpleNamespace(ib=boards)

    asyncio.run(chFPGAArrayMethods.reset_correlator_overrun_async(array))

    assert (ucorr_a.resets, ucorr_b.resets) == (1, 1)


def test_array_reset_reports_the_boards_whose_flag_was_set():
    """fpga_master logs these, so every run shows which step latched the flag."""
    boards = [_board(1, _UCorr(overrun=0)), _board(2, _UCorr(overrun=1)), _board(3, SimpleNamespace())]
    array = SimpleNamespace(ib=boards)

    assert asyncio.run(chFPGAArrayMethods.reset_correlator_overrun_async(array)) == [(0, 2)]
    assert asyncio.run(chFPGAArrayMethods.reset_correlator_overrun_async(array)) == []
