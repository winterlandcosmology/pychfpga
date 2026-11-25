"""Float (glog = -1) scaler gains must read back as set, and be reported with glog = -1.

The float-gain cache was computed in int16 (2**(glog + glog_common) overflowed to 0 for
exponents >= 15), and get_gains reported glog = 0 in float mode, so the gain archive stored
zeros or an exponent that a reload would treat as integer gains.
"""
import logging
from types import SimpleNamespace

import numpy as np

from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA
from pychfpga.fpga_firmware.chfpga.f_engine.scaler import SCALER


class _FakeScaler(SCALER):
    """SCALER with plain attributes instead of registers (no MMI access)."""

    USE_COMPLEX_GAINS = 0
    USE_FLOAT_GAINS = 0

    def __init__(self):
        self.fpga = SimpleNamespace(NUMBER_OF_FREQUENCY_BINS=1024)
        self.fft = SimpleNamespace(natural_to_fft_order=lambda x: x)
        self.cached_gain_table = {}
        self.cached_gain_timestamp = {}
        self.shift_left = {}
        self.written = []

    def set_shift_left(self, bank, value):
        self.shift_left[bank] = value

    def get_shift_left(self, bank=0):
        return self.shift_left.get(bank, 0)

    def write_ram(self, *args, **kwargs):
        self.written.append((args, kwargs))

    def __getattr__(self, name):
        # register writes/reads used around the table upload are irrelevant here
        if name.isupper():
            return 0
        raise AttributeError(name)


def test_large_float_gains_are_cached_as_set():
    scaler = _FakeScaler()
    gains = 2.2e8 * np.linspace(0.9, 1.1, 1024)   # combined exponent 17
    try:
        scaler.set_gain_table(gains.copy(), bank=0, log_gain=-1)
    except Exception:  # the register upload after the cache update may need more fakes
        pass
    cached = scaler.cached_gain_table[0]
    np.testing.assert_allclose(cached, gains, rtol=2**-10)


def test_get_gains_reports_float_mode_with_glog_minus_one():
    board = chFPGA.__new__(chFPGA)
    board.logger = logging.getLogger('test_float_gain_readback')
    board.mb = SimpleNamespace(get_id=lambda **kwargs: (0, 9, 0), slot=9)  # used by repr()
    table = np.full(1024, 4.0e6)
    chan = SimpleNamespace(
        chan_number=0,
        SCALER=SimpleNamespace(USE_FLOAT_GAINS=1, get_gain_table=lambda bank=0, use_cache=True: table,
                               get_shift_left=lambda bank=0: 11))
    board.get_channelizers = lambda channels=None: [chan]

    [[ch, [glin, glog]]] = board.get_gains(bank=0, use_cache=True)

    assert ch == 0 and glog == -1
    np.testing.assert_array_equal(glin, table)
