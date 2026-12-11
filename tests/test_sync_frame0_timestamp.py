"""An IRIG-B sync publishes the frame 0 time on the FPGAArray.

fpga_master reads ``FPGAArray.sync_timestamp`` for raw_acq's ``frame0_irigb_time``,
``/get-frame0-time`` and ``/get-gps-time``. Since sync() moved to the array-methods provider
(2026-04-28), it stored the time on the provider instead, so the array kept the ``None`` set at
init: raw_acq got ``irigb_time=0`` and both endpoints returned ``{}``.
"""
import datetime
import time
from types import SimpleNamespace

import pytest

from pychfpga.fpga_firmware.chfpga.chfpga_array_methods import chFPGAArrayMethods

FRAME0_NANO = 2_064_457_462_000_000_000          # IRIG-B frame 0 (2035, TM-4 without GPS)
CAPTURE_NANO = FRAME0_NANO + 30_000_000_000      # a later IRIG-B capture
HOST_OFFSET_NS = -267_541_107_058_500_096         # host - IRIG-B, as measured on 2026-12-10


class _Stamp:
    def __init__(self, nano):
        self.nano = nano

    def isoformat(self):
        return f'{self.nano} ns'


class _Stamps(list):
    @property
    def nano(self):
        return [s.nano for s in self]


class _Board:
    def __repr__(self):
        return 'FakeBoard'

    def get_irigb_time_sync(self, format='datetime'):
        if format == 'raw':  # a fresh capture, IRIG-B ahead of the host clock by -HOST_OFFSET_NS
            stamp = _Stamp(CAPTURE_NANO)
            stamp.system_time_before = (CAPTURE_NANO + HOST_OFFSET_NS) / 1e9
            return stamp
        return datetime.datetime(2026, 12, 7, 16, 31, 40, 500000)

    def reset_scaler_overflow_flags(self):
        pass


class _Boards(list):
    """The array-wide calls sync() makes on FPGAArray.ib."""

    def __init__(self, n, spread_ns=0):
        super().__init__(_Board() for _ in range(n))
        self.spread_ns = spread_ns

    def set_irigb_trigger_time_sync(self, dt, delay):
        return _Stamps(_Stamp(FRAME0_NANO) for _ in self)

    def is_irigb_before_trigger_time_async(self):
        return [False] * len(self)

    def get_irigb_time_sync(self, trig=False, format='raw'):
        return _Stamps(_Stamp(FRAME0_NANO + i * self.spread_ns) for i in range(len(self)))


def _methods(boards, sync_method='irig-b'):
    array = SimpleNamespace(ib=boards, ic=[], sync_timestamp=None, max_sync_time_difference=20)
    methods = chFPGAArrayMethods(array)
    methods.sync_method = sync_method
    return array, methods


def test_irigb_sync_sets_the_array_frame0_time():
    array, methods = _methods(_Boards(3))
    methods.sync(delay=0, check=False)
    assert array.sync_timestamp.nano == FRAME0_NANO


def test_failed_sync_leaves_no_stale_frame0_time():
    array, methods = _methods(_Boards(3))
    methods.sync(delay=0, check=False)
    methods.sync_method = 'unknown'
    with pytest.raises(RuntimeError):
        methods.sync(delay=0, check=False, max_trials=1)
    assert array.sync_timestamp is None


def test_local_sync_has_no_frame0_time():
    boards = _Boards(3)
    boards.sync = lambda: None
    array, methods = _methods(boards, sync_method='local')
    array.sync_timestamp = 'from an earlier sync'
    methods.sync(check=False)
    assert array.sync_timestamp is None


def test_frame0_time_from_host_reports_host_time_and_keeps_irigb_stamps():
    array, methods = _methods(_Boards(3))
    methods.sync(delay=0, check=False, frame0_time_from_host=True)
    frame0 = array.sync_timestamp
    # host time has float (~240 ns) resolution at this epoch
    assert abs(frame0.nano - (FRAME0_NANO + HOST_OFFSET_NS)) < 1000
    assert frame0.time == frame0.nano / 1e9
    assert frame0.time_struct[:6] == list(time.gmtime(frame0.nano // 10**9)[:6])
    assert frame0.time_struct[6] == frame0.nano % 10**9 / 1000.0
    assert frame0.datetime.year == 2026
    # the sync stamps used for triggering and the timing metrics stay in IRIG-B time
    assert methods.sync_timestamps.nano == [FRAME0_NANO] * 3


def test_frame0_time_defaults_to_irigb():
    array, methods = _methods(_Boards(3))
    methods.sync(delay=0, check=False, frame0_time_from_host=False)
    assert array.sync_timestamp.nano == FRAME0_NANO
