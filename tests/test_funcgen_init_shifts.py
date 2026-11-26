"""FUNCGEN.init restores the output shifts to the firmware defaults (no shift).

The shifts apply to the ADC data too and survive everything but a reprogram. The funcgen-noise
e2e sets right_shift=2; a later prog=1 session on the same bitstream kept it through init, so
the funcgen firmware tests read every pattern divided by 4 (ramp max 31 instead of 127), and an
ADC run would have been attenuated the same way.
"""
from types import SimpleNamespace

import pytest

from pychfpga.common.state import State
from pychfpga.fpga_firmware.chfpga.f_engine.funcgen import FUNCGEN


class _Funcgen(FUNCGEN):
    # Plain attributes in place of the register BitFields, holding a previous session's values.
    LEFT_SHIFT = 3
    RIGHT_SHIFT = 2
    FN_ID = 0
    FUNCTION = 0

    def set_data_source(self, source_name, verbose=0, **kwargs):
        self.source = source_name

    def set_function(self, function_name, verbose=False, **kwargs):
        self.function = function_name


@pytest.mark.parametrize("fmc_present", [True, False])
def test_init_clears_a_previous_sessions_output_shifts(fmc_present):
    fg = object.__new__(_Funcgen)
    fg.instance_number = 0
    fg.config = State()
    fg.fpga = SimpleNamespace(
        _NUMBER_OF_FMC_SLOTS=2,
        is_fmc_present_for_channel=lambda ch: fmc_present,
        config=SimpleNamespace(adc_bytes_per_sample=1, adc_bits_per_sample=8))

    fg.init()

    assert (fg.LEFT_SHIFT, fg.RIGHT_SHIFT) == (0, 0)
    assert (fg.config.left_shift, fg.config.right_shift) == (0, 0)
