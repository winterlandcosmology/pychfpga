"""The gain archive is written from the SCALER cache, which must describe what the RAM holds.

Ported from vb/hirax/ct efb7deda (adapted: this branch already cached the quantised float
gains in natural order). The cache was written before the RAM upload, so a failed upload left
a cache, and so an archive, of gains never applied; ``get_gains(use_cache=True)`` still read the
gain-mode registers; and the uncached readback read 32 pages where 1024 bins fill 4, so it
returned 8x the table, from the wrong pages for bank 1.
"""
import asyncio
import logging
from types import SimpleNamespace

import numpy as np
import pytest

from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA
from pychfpga.fpga_firmware.chfpga.f_engine.scaler import SCALER
from pychfpga.fpga_master import FPGAMaster

NBINS = 1024


class _FakeScaler(SCALER):
    """SCALER with plain attributes instead of registers, recording the gain-RAM pages."""

    USE_COMPLEX_GAINS = 0
    USE_FLOAT_GAINS = 0
    READ_COEFF_BANK = 0

    def __init__(self, fail_on_page=None):
        self.fpga = SimpleNamespace(NUMBER_OF_FREQUENCY_BINS=NBINS)
        self.fft = SimpleNamespace(natural_to_fft_order=lambda x: x,
                                   fft_to_natural_order=lambda x: x)
        self.cached_gain_table = {}
        self.cached_gain_log = {}
        self.cached_gain_timestamp = {}
        self.shift_left = {}
        self.fail_on_page = fail_on_page
        self.ram = {}           # page -> 256 words
        self.read_pages = []

    def set_shift_left(self, bank, value):
        self.shift_left[bank] = value

    def get_shift_left(self, bank=0):
        return self.shift_left.get(bank, 0)

    def set_page(self, page):
        self.page = page

    def write_ram(self, addr, data):
        if self.page == self.fail_on_page:
            raise TimeoutError('gain RAM write timed out')
        self.ram[self.page] = np.frombuffer(data, dtype='<u2').copy()

    def read_ram(self, addr, length, type):
        self.read_pages.append(self.page)
        return self.ram.get(self.page, np.zeros(length, dtype=np.uint16))


def test_failed_ram_write_leaves_the_cache_untouched():
    scaler = _FakeScaler(fail_on_page=2)
    with pytest.raises(TimeoutError):
        scaler.set_gain_table(np.full(NBINS, 1e6), bank=0, log_gain=-1)
    assert scaler.cached_gain_table == {}
    assert scaler.cached_gain_log == {}
    assert scaler.cached_gain_timestamp == {}


def test_cache_records_the_log_gain_written():
    scaler = _FakeScaler()
    scaler.set_gain_table(np.full(NBINS, 1e6), bank=0, log_gain=-1, gain_timestamp=12.0)
    scaler.set_gain_table(np.full(NBINS, 7), bank=1, log_gain=20)
    assert scaler.cached_gain_log == {0: -1, 1: 20}
    assert scaler.cached_gain_timestamp[0] == 12.0


@pytest.mark.parametrize('bank', [0, 1])
def test_uncached_read_uses_the_firmware_bin_count_and_the_written_pages(bank):
    scaler = _FakeScaler()
    gains = np.arange(1, NBINS + 1) * 37.0
    actual = scaler.set_gain_table(gains, bank=bank, log_gain=-1)
    written_pages = sorted(scaler.ram)
    scaler.USE_FLOAT_GAINS = 1

    readback = scaler.get_gain_table(bank=bank, use_cache=False)

    assert scaler.read_pages == written_pages == [4 * bank + p for p in range(4)]
    assert readback.shape == (NBINS,)
    np.testing.assert_array_equal(readback, actual)


def test_cached_get_gains_reads_no_gain_mode_registers():
    class ReadFreeScaler:
        cached_gain_log = {0: -1, 1: 20}

        @property
        def USE_FLOAT_GAINS(self):
            raise AssertionError('USE_FLOAT_GAINS register was read')

        def get_shift_left(self, bank=0):
            raise AssertionError('SHIFT_LEFT register was read')

        def get_gain_table(self, bank, use_cache):
            assert use_cache is True
            return np.array([10.0, 20.0])

    board = chFPGA.__new__(chFPGA)
    board.logger = logging.getLogger('test_gain_archive_cache')
    board.mb = SimpleNamespace(get_id=lambda **kwargs: (0, 9, 0), slot=9)  # used by repr()
    board.get_channelizers = lambda channels=None: [SimpleNamespace(chan_number=3, SCALER=ReadFreeScaler())]

    [[ch, [glin, glog]]] = board.get_gains(bank=0, use_cache=True)
    assert ch == 3 and glog == -1
    np.testing.assert_array_equal(glin, [10.0, 20.0])
    [[_, [_, glog1]]] = board.get_gains(bank=1, use_cache=True)
    assert glog1 == 20


def test_save_gains_archives_the_scaler_cache():
    class FakeFpgas:
        use_cache = None

        async def get_gains_async(self, bank, use_cache):
            self.use_cache = use_cache
            return {(0, 1, 0): (np.array([10.0, 20.0]), -1)}

        async def get_gain_timestamps_async(self, bank):
            return {(0, 1, 0): 123.0}

    class FakeArchive:
        archive_files = ['/tmp/gains.h5']

        def set_gain(self, gains, compute_time):
            self.gains = gains

        def write(self, smp, run_name):
            pass

    master = object.__new__(FPGAMaster)
    master.log = logging.getLogger('test_gain_archive_cache')
    master.fpgas = FakeFpgas()
    master.gain_hdf5 = FakeArchive()
    master.run_name = 'test-run'
    master._chan_id_to_serial_number = lambda cid: f'input-{cid[-1]}'

    asyncio.run(FPGAMaster.save_gains(master, bank=0))

    assert master.fpgas.use_cache is True
    np.testing.assert_array_equal(master.gain_hdf5.gains['input-0'][0], [10.0, 20.0])
