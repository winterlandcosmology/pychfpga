"""fpga_master gain calibration needs capture bursts long enough for the capture mode.

Dual resolution (fft_2x) needs 2 consecutive frames per burst and fft_full 4 on ICE. The
static capture profile was always started with 1 frame per burst
(raw_data_capture.frames_per_burst was ignored), so raw_acq built the gain-calibration
spectra from unrelated frames: zero bins and an RMS ~55x too low on SN0516.
"""
import asyncio
import logging
from types import SimpleNamespace

import pytest
from wtl.namespace import NameSpace

from pychfpga.fpga_master import FPGAMaster


class _Board:
    def __init__(self, burst=1, interleave=2):
        self.calls = []
        scaler = SimpleNamespace(update_config=lambda: SimpleNamespace(
            capture_format=SimpleNamespace(fmt_interleave_factor=interleave, fmt_data_width=16),
            eight_bit=False))
        self.fpga = SimpleNamespace(CAPTURE_TYPE='PROBER', NUMBER_OF_FREQUENCY_BINS=1024,
                                    _capture_pkt_frames_per_burst=burst,
                                    chan={0: SimpleNamespace(SCALER=scaler)})

    def get_id(self, *args, default_crate=0, default_slot=0, **kwargs):
        return (0, 9)

    def start_data_capture(self, **kwargs):
        self.calls.append(kwargs)


def _master(board, raw_data_capture):
    fm = FPGAMaster.__new__(FPGAMaster)
    fm.log = logging.getLogger('test_fpga_master_gain_burst')
    fm.config = NameSpace({'fpga': {'raw_data_capture': raw_data_capture}})
    fm.raw_acq_ibs = {'raw_acq0': [board]}
    fm.fpgas = SimpleNamespace(get_iceboards=lambda targets, lane_type: {board: [0]}, ib=[board])
    return fm


def test_static_capture_profile_uses_the_configured_frames_per_burst():
    board = _Board()
    fm = _master(board, {'capture_source': 'adc', 'baseline_capture_rate': 10,
                         'tmux_factor': 0, 'frames_per_burst': 2})
    asyncio.run(fm.start_fpga_raw_data_transmission())
    assert board.calls and board.calls[0]['frames_per_burst'] == 2


def test_static_capture_profile_defaults_to_one_frame_per_burst():
    board = _Board()
    fm = _master(board, {'capture_source': 'adc', 'baseline_capture_rate': 10, 'tmux_factor': 0})
    asyncio.run(fm.start_fpga_raw_data_transmission())
    assert board.calls[0]['frames_per_burst'] == 1


def test_gain_capture_refuses_a_burst_shorter_than_the_capture_mode_needs():
    board = _Board(burst=1, interleave=2)
    fm = _master(board, {})

    async def _noop(**kwargs):
        return None
    fm._configure_gain_scaler_capture = _noop
    fm._collect_gain_calc_server_maps = lambda ib_chans: ({}, {}, None, None, {})
    restored = []

    async def _restore(**kwargs):
        restored.append(kwargs)
    fm.set_fpga_data_capture = _restore

    with pytest.raises(ValueError, match='frames_per_burst to 2'):
        asyncio.run(fm.compute_direct_gains(targets=None, scaler_cap_data_type='fft_2x'))
    assert restored == [dict(targets=None, capture_rate=23, source=None)]  # the gain capture is undone


def _fpga(capture_type, bins_per_word=2):
    return SimpleNamespace(CAPTURE_TYPE=capture_type, FFT_BINS_PER_WORD=bins_per_word)


def test_gain_capture_mode_defaults_per_platform():
    """ICE captures the full-resolution FFT for exact gains (vb/hirax/ct), CRS fft_2x."""
    assert FPGAMaster._gain_capture_data_type(_fpga('PROBER')) == 'fft_full'
    assert FPGAMaster._gain_capture_data_type(_fpga('UCAP')) == 'fft_2x'
    assert FPGAMaster._gain_capture_data_type(_fpga('PROBER'), 'fft_2x') == 'fft_2x'  # explicit wins
    with pytest.raises(RuntimeError, match="capture engine 'XYZ'"):
        FPGAMaster._gain_capture_data_type(_fpga('XYZ'))


@pytest.mark.parametrize('frames_per_burst, ok', [(2, False), (3, False), (4, True)])
def test_startup_check_rejects_a_burst_too_short_for_fft_full(frames_per_burst, ok):
    """Runs at startup before the bring-up, so a config error does not surface after the sync."""
    fm = FPGAMaster.__new__(FPGAMaster)
    fm.fpgas = SimpleNamespace(ib=[SimpleNamespace(fpga=_fpga('PROBER'))])
    if ok:
        fm._check_gain_capture_burst(None, frames_per_burst)
    else:
        with pytest.raises(ValueError, match="'fft_full' needs 4 frames per burst.*frames_per_burst to 4"):
            fm._check_gain_capture_burst(None, frames_per_burst)


def test_startup_check_ignores_ucap_and_honours_an_explicit_mode():
    fm = FPGAMaster.__new__(FPGAMaster)
    fm.fpgas = SimpleNamespace(ib=[SimpleNamespace(fpga=_fpga('UCAP'))])
    fm._check_gain_capture_burst(None, 1)            # CRS sends no frame bursts
    fm.fpgas = SimpleNamespace(ib=[SimpleNamespace(fpga=_fpga('PROBER'))])
    fm._check_gain_capture_burst('fft_2x', 2)        # an explicit fft_2x needs only 2
