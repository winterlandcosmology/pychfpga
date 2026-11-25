"""fpga_master gain capture must clear the PROBER user flags on ICE.

PROBER_USER_FLAGS is 1 at power-up and replaces the low nibble of every captured scaler
byte with TUSER flags, which corrupts the 24-bit FFT values the gain calculation measures
(on vb/hirax/ct: gains ~25x too low, all-zero corr16 visibilities; fixed there in 7d90b616).
The checks follow vb's tests: the flag is cleared before the capture is (re)configured,
each channel's 4/8-bit mode is passed back unchanged, and UCAP boards are not touched.
"""
import asyncio
from types import SimpleNamespace

from pychfpga.fpga_master import FPGAMaster


class _FakeFPGA:
    def __init__(self, capture_type, calls):
        self.CAPTURE_TYPE = capture_type
        self.calls = calls
        # channel 0 in 4-bit mode, channel 1 in 8-bit mode
        self.chan = {
            0: SimpleNamespace(SCALER=SimpleNamespace(FOUR_BITS=1)),
            1: SimpleNamespace(SCALER=SimpleNamespace(FOUR_BITS=0)),
        }

    def set_scaler_eight_bit(self, scaler_eight_bit, prober_user_flags=None, channels=None):
        self.calls.append(('set_scaler_eight_bit', scaler_eight_bit, prober_user_flags, channels))


class _FakeBoard:
    def __init__(self, capture_type):
        self.calls = []
        self.fpga = _FakeFPGA(capture_type, self.calls)

    def set_scaler_output_modes(self, **kwargs):
        self.calls.append(('set_scaler_output_modes', kwargs))

    def set_data_capture(self, **kwargs):
        self.calls.append(('set_data_capture', kwargs))


def _configure(board):
    fm = FPGAMaster.__new__(FPGAMaster)
    fm.fpgas = SimpleNamespace(get_iceboards=lambda targets, lane_type: {board: [0, 1]})

    async def _sync():
        board.calls.append(('sync_raw_acq_data_config',))
    fm._sync_raw_acq_data_config = _sync
    asyncio.run(fm._configure_gain_scaler_capture(
        targets=None, scaler_cap_data_type='fft_full', capture_rate=12))


def test_prober_gain_capture_clears_user_flags_before_the_capture_and_keeps_the_mode():
    board = _FakeBoard('PROBER')
    _configure(board)

    flag_calls = [c for c in board.calls if c[0] == 'set_scaler_eight_bit']
    assert flag_calls == [
        ('set_scaler_eight_bit', False, False, [0]),  # 4-bit channel stays 4-bit
        ('set_scaler_eight_bit', True, False, [1]),   # 8-bit channel stays 8-bit
    ]
    names = [c[0] for c in board.calls]
    assert names.index('set_scaler_eight_bit') < names.index('set_data_capture')


def test_ucap_gain_capture_does_not_touch_the_user_flags():
    board = _FakeBoard('UCAP')
    _configure(board)

    assert not [c for c in board.calls if c[0] == 'set_scaler_eight_bit']
    assert [c[0] for c in board.calls] == [
        'set_scaler_output_modes', 'set_data_capture', 'sync_raw_acq_data_config']
