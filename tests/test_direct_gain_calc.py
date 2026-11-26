"""Tests for DirectGainCalc and FFT RMS acquisition used by direct gain computation."""

import asyncio

import numpy as np
import pytest

from pychfpga.calculate_gains import (
    DirectGainCalc,
    GainCalc,
    _ensure_scaler_float_encodable,
    _sanitize_float_gains,
)
from pychfpga.common.raw_data_packet_processor import RawDataPacketProcessor
from pychfpga.common.state import State
from pychfpga.raw_acq.fft_data_processor import FFTDataProcessor


NBINS = GainCalc.NBINS


@pytest.fixture
def two_channel_calc():
    channel_ids = [(0, 1, 0), (0, 1, 1)]
    stream_ids = [256, 257]
    return DirectGainCalc(
        channel_ids=channel_ids,
        stream_ids=stream_ids,
        target_rms=1.5 * np.sqrt(2),
        post_gain_bits=44,
    )


def test_direct_gain_formula(two_channel_calc):
    gc = two_channel_calc
    target_full = gc.target_full
    rms = np.full((1, NBINS), 1000.0, dtype=np.float32)
    rms[0, 0] = 1e6  # DC bin — masked in gain table

    gains = gc.update_gains(np.array([256]), rms)
    assert gc.is_done() is False
    assert gc.percent_done() == 50.0

    gain_vec, glog = gains[(0, 1, 0)]
    assert glog == -1
    assert gain_vec.shape == (NBINS,)
    assert np.isnan(gain_vec[0])
    np.testing.assert_allclose(gain_vec[1], target_full / 1000.0, rtol=1e-5)


def test_direct_gain_completes_all_channels(two_channel_calc):
    gc = two_channel_calc
    rms = np.full((2, NBINS), 500.0, dtype=np.float32)

    gc.update_gains(np.array([256, 257]), rms)
    assert gc.is_done()
    assert gc.percent_done() == 100.0

    for cid in gc.channel_ids:
        gain_vec, glog = gc.get_gains()[cid]
        assert glog == -1
        assert gain_vec.shape == (NBINS,)


def test_direct_gain_skips_already_done_channels(two_channel_calc):
    gc = two_channel_calc
    rms = np.full((1, NBINS), 1000.0, dtype=np.float32)
    gc.update_gains(np.array([256]), rms)

    rms2 = np.full((2, NBINS), 2000.0, dtype=np.float32)
    gc.update_gains(np.array([256, 257]), rms2)

    assert gc.gains[0, 1] == pytest.approx(gc.target_full / 1000.0)
    assert gc.gains[1, 1] == pytest.approx(gc.target_full / 2000.0)


def test_direct_gain_get_filtered_gains(two_channel_calc):
    gc = two_channel_calc
    rms = np.full((1, NBINS), 1000.0, dtype=np.float32)
    gc.update_gains(np.array([256]), rms)

    filtered, mask = gc.get_filtered_gains()
    assert (0, 1, 0) in filtered
    gain_vec, glog = filtered[(0, 1, 0)]
    assert glog == -1
    assert gain_vec.shape == (NBINS,)
    assert mask.shape == (1, NBINS)


class _MockRawProcessor:
    NCHAN = 1
    stream_ids = (10,)
    NUMBER_OF_SUBFRAMES = 1
    config = State(
        capture_format=[
            None,
            State(fmt_bus_width=32, fmt_data_width=32, fmt_is_complex=True, fmt_interleave_factor=2),
        ],
    )


def _fft_processor(mock_raw):
    """FFTDataProcessor as RawDataProcessor builds it: it reads the raw processor's config."""
    proc = FFTDataProcessor(_DummyPacketReceiver(), mock_raw, config_getter=lambda: mock_raw.config)
    proc.update_config()
    return proc


@pytest.fixture
def fft_processor():
    mock_raw = _MockRawProcessor()
    return _fft_processor(mock_raw)


def _start_fft_rms(proc, n_bins, n_frames):
    """Pre-size RMS buffers so the first frame does not reset acquisition state."""
    proc._alloc_fft_rms_buffers(proc.NCHAN, n_bins)
    asyncio.run(proc.start_fft_rms_async(list(proc.stream_ids), target_gain_bank=0, number_of_frames=n_frames))


def _emit_complex_frames(proc, spectra, counts_val=1):
    """Feed complex spectra shaped (n_frames, nchan, n_bins) into the processor."""
    n_frames, nchan, n_bins = spectra.shape
    ts = np.arange(n_frames, dtype=np.uint64)
    counts = np.full((n_frames, nchan), counts_val, dtype=np.int64)
    indices = np.arange(n_frames)
    proc.consume((ts, spectra, counts, indices))


def test_fft_rms_accumulation(fft_processor):
    proc = fft_processor
    n_bins = 8
    n_frames = 5

    _start_fft_rms(proc, n_bins, n_frames)

    re = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0], dtype=np.float32)
    im = np.array([0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0], dtype=np.float32)
    spectrum = re + 1j * im
    expected_power = re * re + im * im
    expected_rms = np.sqrt(expected_power)

    spectra = np.tile(spectrum, (n_frames, 1, 1))
    _emit_complex_frames(proc, spectra)

    assert proc.fft_rms_done[0]
    np.testing.assert_allclose(proc.fft_rms[0], expected_rms, rtol=1e-5)


def test_fft_rms_averages_multiple_frames(fft_processor):
    proc = fft_processor
    n_bins = 4
    n_frames = 3

    _start_fft_rms(proc, n_bins, n_frames)

    frame0 = np.array([1 + 0j, 2 + 0j, 3 + 0j, 4 + 0j], dtype=np.complex64)
    frame1 = np.array([3 + 0j, 4 + 0j, 5 + 0j, 6 + 0j], dtype=np.complex64)
    frame2 = np.array([5 + 0j, 6 + 0j, 7 + 0j, 8 + 0j], dtype=np.complex64)
    spectra = np.stack([frame0, frame1, frame2])[:, np.newaxis, :]
    _emit_complex_frames(proc, spectra)

    power_sum = frame0.real**2 + frame1.real**2 + frame2.real**2
    expected_rms = np.sqrt(power_sum / n_frames)
    np.testing.assert_allclose(proc.fft_rms[0], expected_rms, rtol=1e-5)


def test_start_fft_rms_rejects_non_complex_decoder():
    mock_raw = _MockRawProcessor()
    mock_raw.config = State(
        capture_format=[
            State(fmt_bus_width=16, fmt_data_width=16, fmt_is_complex=False, fmt_interleave_factor=1),
            State(fmt_bus_width=16, fmt_data_width=16, fmt_is_complex=False, fmt_interleave_factor=1),
        ],
    )
    proc = _fft_processor(mock_raw)
    with pytest.raises(RuntimeError, match='complex capture_format'):
        asyncio.run(proc.start_fft_rms_async([10], target_gain_bank=0, number_of_frames=2))


def test_direct_gain_interpolates_zero_rms_bins():
    """Bins with no measured RMS are marked bad like DC (572d8712) and filled by the filter."""
    n_bins = 1024
    gc = DirectGainCalc(channel_ids=[(0, 1, 0)], stream_ids=[0], n_bins=n_bins, post_gain_bits=28)
    rms = np.full((1, n_bins), 40.0) * (1 + 0.05 * np.random.default_rng(0).standard_normal(n_bins))
    empty = [100, 101, 400, 700]
    rms[0, empty] = 0.0
    gc.update_gains(np.array([0]), rms)

    gain_vec, glog = gc.get_gains()[(0, 1, 0)]
    assert glog == -1
    assert np.flatnonzero(np.isnan(gain_vec)).tolist() == [0] + empty  # DC and the empty bins
    filtered, mask = gc.get_filtered_gains()
    filt_vec, _ = filtered[(0, 1, 0)]
    assert mask[0, [0] + empty].all()
    assert np.all(np.isfinite(filt_vec)) and np.all(filt_vec > 0)
    np.testing.assert_allclose(filt_vec[empty], gc.target_full / 40.0, rtol=0.05)
    _ensure_scaler_float_encodable(filt_vec)  # must not raise


def test_sanitize_float_gains_handles_all_zero():
  row = _sanitize_float_gains(np.zeros(8))
  assert np.all(row == 1.0)


def test_direct_gain_accepts_full_resolution_rms():
    n_bins = 8192
    gc = DirectGainCalc(
        channel_ids=[(0, 1, 0)],
        stream_ids=[0],
        n_bins=n_bins,
    )
    rms = np.full((1, n_bins), 500.0, dtype=np.float32)
    gc.update_gains(np.array([0]), rms)
    assert gc.is_done()
    gain_vec, glog = gc.get_gains()[(0, 1, 0)]
    assert gain_vec.shape == (n_bins,)
    assert glog == -1


def test_fft_rms_accepts_ucap_split_frame_counts():
    """Split complex rows carry per-frame counts (4), not burst totals (8)."""
    mock_raw = _MockRawProcessor()
    mock_raw.NUMBER_OF_SUBFRAMES = 4
    mock_raw.config = State(
        capture_format=[
            None,
            State(fmt_bus_width=32, fmt_data_width=32, fmt_is_complex=True, fmt_interleave_factor=2),
        ],
    )
    proc = _fft_processor(mock_raw)
    n_bins = 8
    n_frames = 2

    _start_fft_rms(proc, n_bins, n_frames)

    spectrum = np.arange(1, n_bins + 1, dtype=np.float32) + 0j
    # Incomplete subframe count must be ignored.
    _emit_complex_frames(proc, spectrum.reshape(1, 1, n_bins), counts_val=2)
    assert not proc.fft_rms_done[0]
    # Full per-frame subframe count (NUMBER_OF_SUBFRAMES) accumulates.
    for _ in range(n_frames):
        _emit_complex_frames(proc, spectrum.reshape(1, 1, n_bins), counts_val=4)

    assert proc.fft_rms_done[0]
    np.testing.assert_allclose(proc.fft_rms[0], np.abs(spectrum), rtol=1e-5)


def test_fft_rms_rejects_non_complex():
    with pytest.raises(TypeError, match='complex spectra'):
        FFTDataProcessor._bin_power(np.arange(8, dtype=np.float32))


class _DummyPacketReceiver:
    def __init__(self, n_packets=4, max_packet_size=256):
        self.n_packets = n_packets
        self.max_packet_size = max_packet_size
        self.buf = np.zeros((n_packets, max_packet_size), dtype=np.uint8)
        self.pkt_len = np.zeros((n_packets,), dtype=np.uint32)
        self.n_stored = 0

    def flush(self, **kwargs):
        self.pkt_len.fill(0)
        self.n_stored = 0
        return 0


def test_formatter_bin_map_and_offset_encoding():
    """Formatter unscrambles bins and removes offset-binary bias from the format flag."""
    proc = object.__new__(RawDataPacketProcessor)
    proc.config = State(
        capture_format=[
            None,
            State(
                fmt_bus_width=16,
                fmt_data_width=16,
                fmt_is_complex=True,
                fmt_interleave_factor=1,
                use_offset_encoding=True,
            ),
        ],
        fft_bin_map=np.array([2, 0, 3, 1], dtype=np.intp),
    )
    proc.FRAMES_PER_BURST = 1
    proc.CAPTURE_BITS_PER_WORD = 16
    bias = 1 << 15
    components = np.array(
        [
            100, 0,
            200, 0,
            300, 0,
            400, 0,
        ],
        dtype=">i2",
    )
    proc.raw_data = components.view(np.uint8).reshape(1, 1, -1)
    proc.ts_array = np.array([1], dtype=np.uint64)
    proc.raw_data_count = np.ones((1, 1, 1), dtype=np.int64)
    proc.raw_source = np.ones((1, 1, 1), dtype=np.uint8)
    proc.fmt_cdata1 = [None, np.empty((1, 1, 4), dtype=np.complex64)]
    proc.fmt_cdata2 = [None, np.empty((1, 1, 4), dtype=np.complex64)]

    ts, data, counts = proc.get_formatted_data(source=1)
    expected = np.array(
        [
            (300 - bias) - 1j * bias,
            (100 - bias) - 1j * bias,
            (400 - bias) - 1j * bias,
            (200 - bias) - 1j * bias,
        ],
        dtype=np.complex64,
    )
    np.testing.assert_array_equal(ts, np.array([1], dtype=np.uint64))
    np.testing.assert_array_equal(counts, np.array([[1]], dtype=np.int64))
    np.testing.assert_allclose(data[0, 0], expected, rtol=0, atol=1e-3)


def test_full_resolution_complex_formatter_reconstructs_lanes():
    """Mode-5/full-resolution rows are reconstructed from Re/Im lane frames."""
    proc = object.__new__(RawDataPacketProcessor)
    proc.config = State(
        capture_format=[
            None,
            State(
                fmt_bus_width=32,
                fmt_data_width=29,
                fmt_is_complex=True,
                fmt_interleave_factor=4,
                use_offset_encoding=False,
            ),
        ],
        fft_bin_map=np.array([0, 2, 1, 3], dtype=np.intp),
    )
    proc.FRAMES_PER_BURST = 4
    proc.CAPTURE_BITS_PER_WORD = 32
    payload = np.array(
        [
            [
                [
                    10, 1,   # frame 0: bin 0 Re/Im
                    20, 2,   # frame 1: bin 1 Re/Im
                    30, 3,   # frame 2: bin 2 Re/Im
                    40, 4,   # frame 3: bin 3 Re/Im
                ],
            ],
        ],
        dtype=np.int32,
    )
    proc.raw_data = (payload << 3).astype(">i4").view(np.uint8)
    proc.ts_array = np.array([100], dtype=np.uint64)
    proc.raw_data_count = np.ones((1, 1, 4), dtype=np.int64)
    proc.raw_source = np.ones((1, 1, 4), dtype=np.uint8)
    proc.fmt_cdata1 = [
        None,
        np.empty((4, 1, 1), dtype=np.complex64),
    ]
    proc.fmt_cdata2 = [
        None,
        np.empty((1, 1, 4), dtype=np.complex64),
    ]

    ts, data, counts = proc.get_formatted_data(source=1)

    np.testing.assert_array_equal(ts, np.array([100], dtype=np.uint64))
    np.testing.assert_array_equal(counts, np.array([[1]], dtype=np.int64))
    expected = np.array([10 + 1j, 20 + 2j, 30 + 3j, 40 + 4j], dtype=np.complex64)
    np.testing.assert_allclose(data[0, 0], expected, rtol=0, atol=0)


def test_end_to_end_direct_gain_from_fft_rms(two_channel_calc, fft_processor):
    """DirectGainCalc consumes RMS values produced by FFTDataProcessor."""
    gc = two_channel_calc
    proc = fft_processor
    n_bins = NBINS
    n_frames = 4
    re_val = 1000.0

    _start_fft_rms(proc, n_bins, n_frames)
    spectrum = np.full(n_bins, re_val + 0j, dtype=np.complex64)
    spectra = np.tile(spectrum, (n_frames, 1, 1))
    _emit_complex_frames(proc, spectra)

    sid, rms = asyncio.run(proc.get_fft_rms_async())
    assert sid[0] == 10
    np.testing.assert_allclose(rms[0, 1], re_val, rtol=1e-5)

    # Wire stream 10 to first channel in gain calc for this smoke test
    gc.stream_id_map = {10: 0}
    gc.stream_ids = [10]
    gc.channel_ids = [(0, 1, 0)]
    gc.nchan = 1
    gc.gains = np.zeros((1, NBINS), dtype=np.float64)
    gc.done = np.zeros(1, dtype=bool)

    gc.update_gains(np.array([10]), rms)
    assert gc.is_done()
    gain_vec, glog = gc.get_gains()[(0, 1, 0)]
    assert glog == -1
    assert gain_vec[1] == pytest.approx(gc.target_full / re_val, rel=1e-5)


def _filtered_gain(rms, post_gain_bits=28):
    """Filtered DirectGainCalc gains (as fpga_master applies them) for one channel's RMS."""
    gc = DirectGainCalc(channel_ids=[(0, 1, 0)], stream_ids=[0], n_bins=rms.size,
                        post_gain_bits=post_gain_bits)
    gc.update_gains(np.array([0]), rms[np.newaxis, :])
    filtered, _ = gc.get_filtered_gains()
    return gc, filtered[(0, 1, 0)][0]


def _output_rms_over_target(gc, gains, signal_rms):
    """Scaler output RMS (in output counts) of a signal with per-bin signal_rms, over the target."""
    out = gains * signal_rms / 2.0**gc.post_gain_bits
    return np.sqrt(np.mean(out[1:]**2)) / gc.target_rms


def _averaged_noise_rms(rng, n_bins=1024, sigma=30.0, n_frames=100):
    x = sigma * (rng.standard_normal((n_frames, n_bins)) + 1j * rng.standard_normal((n_frames, n_bins)))
    return np.sqrt(np.mean(np.abs(x / np.sqrt(2))**2, axis=0))


def test_filtered_gains_are_unbiased_on_averaged_noise():
    rms = _averaged_noise_rms(np.random.default_rng(1))
    gc, gains = _filtered_gain(rms)
    assert _output_rms_over_target(gc, gains, rms) == pytest.approx(1.0, abs=0.02)


def test_near_empty_bins_do_not_raise_the_whole_channel_gain():
    """A bin with a tiny RMS gets a gain far above the fit; it must be masked, not smoothed in.

    With only low gains masked, two such bins in 1024 raised the mid-band gains ~38x.
    """
    rms = _averaged_noise_rms(np.random.default_rng(2))
    _, clean = _filtered_gain(rms)
    rms[[200, 600]] = 0.05
    _, gains = _filtered_gain(rms)
    ratio = (gains / clean)[80:-80]  # against the same spectrum without the near-empty bins
    assert ratio.min() > 0.95 and ratio.max() < 1.05


@pytest.mark.parametrize('seed', [3, 4, 5])
def test_single_frame_spectrum_gives_the_target_output_rms(seed):
    """One fixed frame (funcgen arb replay): every bin's |X| is a single Rayleigh draw.

    The small draws give gains far above the fit; with only low gains masked the output RMS
    was ~5.6x the target (5.16x measured on SN0516 with --funcgen-arb noise).
    """
    rng = np.random.default_rng(seed)
    n_bins = 1024
    rms = np.abs(30.0 * (rng.standard_normal(n_bins) + 1j * rng.standard_normal(n_bins)) / np.sqrt(2))
    gc, gains = _filtered_gain(rms)
    assert _output_rms_over_target(gc, gains, rms) == pytest.approx(1.0, abs=0.15)


def test_fft_rms_keeps_full_precision_for_large_values(fft_processor):
    """Power sums are float64 (ported from vb/hirax/ct 774d180b): with float32 sums, 100 frames
    of a 3,000,001-count bin (CRS 32-bit capture range) came out several counts off."""
    proc = fft_processor
    n_bins, n_frames = 4, 100
    _start_fft_rms(proc, n_bins, n_frames)
    value = 3_000_001.0
    spectra = np.full((n_frames, 1, n_bins), value + 0j, dtype=np.complex64)
    _emit_complex_frames(proc, spectra)

    assert proc.fft_rms_done[0]
    np.testing.assert_allclose(proc.fft_rms[0], value, rtol=0, atol=0.5)
