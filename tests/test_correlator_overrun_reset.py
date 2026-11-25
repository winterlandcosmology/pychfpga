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
    def __init__(self):
        self.resets = 0

    def reset_overrun(self):
        self.resets += 1


def test_array_reset_clears_every_board_with_an_overrun_flag():
    ucorr_a, ucorr_b = _UCorr(), _UCorr()
    boards = [
        SimpleNamespace(CORR=ucorr_a),
        SimpleNamespace(CORR=SimpleNamespace()),   # CORR44: no overrun flag
        SimpleNamespace(CORR=None),                # no correlator in this firmware
        SimpleNamespace(CORR=ucorr_b),
    ]
    array = SimpleNamespace(ib=boards)

    asyncio.run(chFPGAArrayMethods.reset_correlator_overrun_async(array))

    assert (ucorr_a.resets, ucorr_b.resets) == (1, 1)
