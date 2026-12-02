"""Tests of the raw_acq FFT integration API (start_fft / get_fft), with no network or hardware."""

import asyncio

import numpy as np
import pytest

from pychfpga.common.state import State
from pychfpga.raw_acq.fft_data_processor import FFTDataProcessor

N_BINS = 16
STREAM_IDS = (16, 17)


class _MockRawProcessor:
    NCHAN = len(STREAM_IDS)
    stream_ids = STREAM_IDS
    NUMBER_OF_SUBFRAMES = 1
    config = State(capture_format=[
        None,
        State(fmt_bus_width=32, fmt_data_width=4, fmt_is_complex=True, fmt_interleave_factor=1),
    ])


@pytest.fixture
def proc():
    raw = _MockRawProcessor()
    config = State()
    p = FFTDataProcessor(None, raw, config_getter=lambda: config)
    p.update_config()
    p._alloc_fft_rms_buffers(p.NCHAN, N_BINS)
    return p


def _feed(proc, spectra, counts=None):
    """Feed spectra of shape (n_frames, nchan, n_bins); `counts` (n_frames, nchan) defaults to complete."""
    n_frames, nchan, _ = spectra.shape
    if counts is None:
        counts = np.ones((n_frames, nchan), dtype=np.int64)
    proc.consume((np.arange(n_frames, dtype=np.uint64), spectra, counts, np.arange(n_frames)))


def _random_spectra(n_frames, seed=0):
    rng = np.random.default_rng(seed)
    return (rng.integers(-7, 8, (n_frames, len(STREAM_IDS), N_BINS))
            + 1j*rng.integers(-7, 8, (n_frames, len(STREAM_IDS), N_BINS))).astype(np.complex64)


def test_both_quantities_match_numpy(proc):
    spectra = _random_spectra(10)
    asyncio.run(proc.start_fft_async(list(STREAM_IDS), target_gain_bank=0, number_of_frames=10))
    _feed(proc, spectra)
    out = asyncio.run(proc.get_fft_async('both'))
    assert list(out['stream_ids']) == list(STREAM_IDS)
    np.testing.assert_allclose(out['mean_mag'], np.mean(np.abs(spectra), axis=0), rtol=1e-5)
    np.testing.assert_allclose(out['rms'], np.sqrt(np.mean(np.abs(spectra)**2, axis=0)), rtol=1e-5)


@pytest.mark.parametrize('quantity, keys', [('rms', {'stream_ids', 'rms'}), ('mean_mag', {'stream_ids', 'mean_mag'})])
def test_single_quantity(proc, quantity, keys):
    asyncio.run(proc.start_fft_async(list(STREAM_IDS), target_gain_bank=0, number_of_frames=3))
    _feed(proc, _random_spectra(3))
    assert set(asyncio.run(proc.get_fft_async(quantity))) == keys


def test_one_shot(proc):
    asyncio.run(proc.start_fft_async(list(STREAM_IDS), target_gain_bank=0, number_of_frames=2))
    _feed(proc, _random_spectra(2))
    assert asyncio.run(proc.get_fft_async('mean_mag'))['stream_ids'].size == 2
    assert asyncio.run(proc.get_fft_async('mean_mag'))['stream_ids'].size == 0


def test_frames_before_start_are_not_counted(proc):
    _feed(proc, 100*np.ones((5, len(STREAM_IDS), N_BINS), dtype=np.complex64))
    spectra = _random_spectra(4)
    asyncio.run(proc.start_fft_async(list(STREAM_IDS), target_gain_bank=0, number_of_frames=4))
    _feed(proc, spectra)
    out = asyncio.run(proc.get_fft_async('both'))
    np.testing.assert_allclose(out['mean_mag'], np.mean(np.abs(spectra), axis=0), rtol=1e-5)
    np.testing.assert_allclose(out['rms'], np.sqrt(np.mean(np.abs(spectra)**2, axis=0)), rtol=1e-5)


def test_incomplete_frames_are_skipped(proc):
    asyncio.run(proc.start_fft_async(list(STREAM_IDS), target_gain_bank=0, number_of_frames=3))
    counts = np.ones((3, 2), dtype=np.int64)
    counts[1, 1] = 0  # second channel loses packets in the second frame
    _feed(proc, _random_spectra(3), counts=counts)
    out = asyncio.run(proc.get_fft_async('mean_mag'))
    assert list(out['stream_ids']) == [STREAM_IDS[0]]
    assert int(proc.fft_n_frames[1]) == 2


def test_bad_quantity_raises(proc):
    with pytest.raises(ValueError, match='quantity'):
        asyncio.run(proc.get_fft_async('power'))
    with pytest.raises(ValueError):
        asyncio.run(proc.get_fft_async(None))
