"""Direct gain calibration on ICE: scale derived from the capture, no int32 wrap in the filter.

On ICE corr16, compute_direct_gains used post_gain_bits=44 (the CRS full-precision value)
with an fft_2x capture that carries only 16 of the FFT's 24 bits, so every gain was 2^16
too large. GainCalc.fourier_filter then cast the gains to int32, which wrapped, and
_sanitize_float_gains set every channel to the minimum gain 1.0: all-zero visibilities.
"""
import logging

import numpy as np

from pychfpga import calculate_gains as cg


def test_post_gain_bits_follow_the_captured_data_width():
    assert cg.post_gain_bits_for_capture(16) == 28   # ICE fft_2x (top 16 of 24 bits)
    assert cg.post_gain_bits_for_capture(24) == 36   # ICE fft_full
    assert cg.post_gain_bits_for_capture(32) == 44   # CRS fft_2x / fft_full
    assert cg.post_gain_bits_for_capture(16, output_bits=8) == 24


def test_filtered_gains_keep_their_level_with_zero_rms_bins():
    logging.disable(logging.WARNING)
    try:
        rng = np.random.default_rng(1)
        nchan, nbins = 4, 1024
        # fft_2x RMS of a broadband input: ~140 counts, with a few truncated-to-zero bins
        rms = rng.uniform(120.0, 160.0, size=(nchan, nbins))
        rms[:, rng.choice(nbins, 60, replace=False)] = 0.0
        gc = cg.DirectGainCalc(channel_ids=[(0, 8, c) for c in range(nchan)],
                               stream_ids=list(range(nchan)), n_bins=nbins,
                               post_gain_bits=cg.post_gain_bits_for_capture(16))
        gc.update_gains(np.arange(nchan), rms)
        filtered, _ = gc.get_filtered_gains()
    finally:
        logging.disable(logging.NOTSET)

    expected = 1.5 * np.sqrt(2) * 2.0**28 / 140.0   # ~4e6, vb's verified ICE gain level
    for c in range(nchan):
        g = filtered[(0, 8, c)][0]
        assert np.median(g) > 0.5 * expected, f'channel {c} collapsed to {np.median(g):.3g}'
        assert np.median(g) < 2.0 * expected
