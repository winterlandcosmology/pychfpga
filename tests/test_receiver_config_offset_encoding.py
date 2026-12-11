"""Offset-binary decoding applies only to the scaler output captures (cap_data_type 0 and 3).

The scaler applies offset binary in its output stage (scaler.vhd stage 3c). The raw,
post-gain, dual- and full-resolution captures tap the data before it and are always two's
complement. Until 2026-12-08 get_receiver_config passed the scaler's use_offset_binary to
the decoder for every capture type, so with offset binary on (crate 012 shuffle256) the
fft_full gain capture decoded as a constant -2**31 and every computed gain came out as 48.
"""
from types import SimpleNamespace

import numpy as np
import pytest

from pychfpga.common.state import State
from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA
from pychfpga.fpga_firmware.chfpga.f_engine.fft import FFT_INFO

from test_raw_data_processor import make_processor


class FakeIceBoard:
    """Just enough of an ICE chFPGA (HIRAX_3DSP FFT, prober capture) for get_receiver_config."""
    get_receiver_config = chFPGA.get_receiver_config
    _normalize_channels = chFPGA._normalize_channels
    CAPTURE_TYPE = 'PROBER'
    PLATFORM_ID = chFPGA._PLATFORM_ID_MGK7MB_REV2
    _PLATFORM_ID_CRS = chFPGA._PLATFORM_ID_CRS
    FFT_INFO = FFT_INFO
    FFT_TYPE = 5  # HIRAX_3DSP: 24+24-bit bins, 2 bins per word
    FFT_BINS_PER_WORD = 2
    ADC_BITS_PER_SAMPLE = 8
    ADC_BYTES_PER_SAMPLE = 1
    ADC_SAMPLES_PER_FRAME = 2048
    CT_PROBER = None
    CORR = None
    _capture_pkt_frames_per_burst = 4
    default_channels = (0,)

    def __init__(self, cap_data_type, use_offset_binary=True, scaler_bypass=False):
        self.config = State()
        self.config.add('chan').add(0).add(
            'scaler', cap_data_type=cap_data_type, use_offset_binary=use_offset_binary)
        self.chan = [SimpleNamespace(
            PROBER=SimpleNamespace(SOURCE_SEL=1, SUB_PERIOD=0),
            SCALER=SimpleNamespace(CAP_DATA_TYPE=cap_data_type, USE_OFFSET_BINARY=int(use_offset_binary),
                                   BYPASS=int(scaler_bypass), DATA_TYPE=0),
            FFT=SimpleNamespace(BYPASS=0, get_bin_map=lambda flatten, reverse: np.arange(1024)),
            FUNCGEN=SimpleNamespace(get_data_source=lambda: 'adc', LEFT_SHIFT=0, RIGHT_SHIFT=0),
        )]

    def get_stream_id(self, ch):
        return 10 + ch


def _offset_flags(raw):
    return raw.fft_offset_encoding, raw.offset_encoding, raw.capture_format[1].use_offset_encoding


@pytest.mark.parametrize('cap_data_type, scaler_bypass, expected', [
    (0, False, True),    # main scaler output
    (3, False, True),    # 4+4 scaled values (stage 3, encoded even under bypass)
    (3, True, True),
    (0, True, False),    # scaler bypass sends the raw FFT MSBs
    (1, False, False),   # raw FFT MSBs
    (2, False, False),   # post-gain MSBs
    (4, False, False),   # dual resolution
    (5, False, False),   # full resolution (fft_full, the gain capture)
])
def test_offset_encoding_follows_capture_type(cap_data_type, scaler_bypass, expected):
    raw = FakeIceBoard(cap_data_type, use_offset_binary=True,
                       scaler_bypass=scaler_bypass).get_receiver_config(channels=[0]).raw
    assert _offset_flags(raw) == (expected,) * 3


@pytest.mark.parametrize('cap_data_type', [0, 3])
def test_scaler_output_without_offset_binary(cap_data_type):
    raw = FakeIceBoard(cap_data_type, use_offset_binary=False).get_receiver_config(channels=[0]).raw
    assert _offset_flags(raw) == (False,) * 3


def test_fft_full_with_offset_binary_decodes_exact_values():
    """The receiver config of an fft_full capture, with offset binary on, decodes the
    two's-complement 24-bit components exactly (layout of
    test_full_resolution_complex_ice_interleave4)."""
    raw = FakeIceBoard(5, use_offset_binary=True).get_receiver_config(channels=[0]).raw
    cf = raw.capture_format[1]
    assert (cf.fmt_bus_width, cf.fmt_data_width, cf.fmt_interleave_factor) == (32, 24, 4)

    processor, _pr = make_processor(
        n_packets=4,
        frames_per_burst=4,
        bytes_per_sample=1,
        samples_per_frame=24,
        bytes_per_frame=24,
        bytes_per_subframe=24,
        packets_per_channel_per_burst=4,
        packets_per_logical_frame=4,
        logical_frames_per_burst=1,
        fft_bins_per_word=2,
        capture_bits_per_word=32,
        source='scaler',
        stream_ids=(10,),
        channels=(0,),
        capture_format=[raw.capture_format[0], cf],
        fft_offset_encoding=raw.fft_offset_encoding,
        offset_encoding=raw.offset_encoding,
        fft_bin_map=np.array([0, 2, 4, 6, 8, 10, 1, 3, 5, 7, 9, 11], dtype=np.intp),
    )
    re = np.array([0, -1, 2**23 - 1, -2**23, 12345, -54321, 7, -7, 100000, -100000, 1, -2])
    im = re[::-1].copy()
    lane_order = [0, 2, 4, 1, 3, 5, 6, 8, 10, 7, 9, 11]  # transport order of the 12 bins
    payload = np.column_stack([re[lane_order], im[lane_order]]).ravel().astype(np.int32)
    processor.raw_data[0, 0, :] = (payload << 8).astype('>i4').view(np.uint8)  # 24 bits in the MSBs
    processor.ts_array[0] = 20
    processor.raw_data_count[0, 0, :] = 1
    processor.raw_source[0, 0, :] = 1
    processor.n_out = 1

    _ts, data, _counts = processor.get_formatted_data(slice(0, 1), source=1)

    np.testing.assert_array_equal(data, (re + 1j * im).reshape(1, 1, -1).astype(np.complex64))
