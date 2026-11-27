"""Direct gain calibration on ICE: the scale is derived from the captured data width.

On ICE corr16, compute_direct_gains used post_gain_bits=44 (the CRS full-precision value)
with an fft_2x capture that carries only 16 of the FFT's 24 bits, so every gain was 2^16
too large.
"""
from pychfpga import calculate_gains as cg


def test_post_gain_bits_follow_the_captured_data_width():
    assert cg.post_gain_bits_for_capture(16) == 28   # ICE fft_2x (top 16 of 24 bits)
    assert cg.post_gain_bits_for_capture(24) == 36   # ICE fft_full
    assert cg.post_gain_bits_for_capture(32) == 44   # CRS fft_2x / fft_full
    assert cg.post_gain_bits_for_capture(16, output_bits=8) == 24
