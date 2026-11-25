#!/usr/bin/python

"""
calculate_gains.py: Digital gain computation engine.

Computes and sets ideal gain for 4bit gaussian noise.
"""
# import logging

# Standard library packages
import time
import traceback

# PyPy external packages

import numpy as np
# Private external packages

# from wtl.rest import RunSyncWrapper  # For testing
from wtl import log

# local imports
from . import raw_acq # this assumed that '..' has been put into the search path

class GainCalc(object):

    # States
    SET_GAINS = 'set_gains'  # call get_gains() and set the gains of the fpga to the specified values
    SEND_DATA = 'send_data'  # call process_data() with a new set of data that has the new gains
    DONE = 'done'
    NBINS = 1024

    def __init__(
            self,
            channel_ids,
            stream_ids,
            n_iterations=18,
            target_rms=1.5*np.sqrt(2),
            weight=0.2,
            initial_gains=[('*', (1.0, 22))]):
        """ Computes the frequency-dependent digital gains of the specified
            channels to bring the signals within the target RMS values across
            the band.

            GainCalc does not care about stream IDs.

        Parameters:

            channel_ids (list): list of channel_ids that identify the channels
                for which we wish to compute gains. These will be used as a
                key of the resulting gain result map, which is meant to be
                passed to set_gains().

            stream_ids (list): list of stream_ids of the channels
                for which we will to compute gains. Will be used by
                update_gains() to identify which gain entries to update in the
                buffer.

            initial_gains (list or dict): describes the initial gains to be used for the computation. In the format::

                [ (target, (glin, log)), ...]

                where target is a crte/board/channel tuple that can include wildcards
                glin is a scalar of a 1024-element vector
                glog is an integer

        """
        self.log = log.get_logger(self)
        self.channel_ids = channel_ids
        self.stream_ids = stream_ids

        # Compute a map that allow us to convert a stream id into an index in the buffer
        self.stream_id_map = {sid: i for i, sid in enumerate(self.stream_ids)}
        # self.stream_id_to_index_map = {sid:index for index, sid in enumerate(self.channel_ids)}
        self.nchan = len(self.channel_ids)
        # self.n_rms_samples = n_frames
        self.n_target_iterations = n_iterations

        self.weight = weight

        # for 4 bit number *sqrt2 since real and imag, check this
        self.target_rms = target_rms  # 2.83 is 1.5bits  1.5 is 0.6bits

        # Buffer in which we'll accumulate the incoming data
        self.temp_gains = np.zeros((self.nchan, self.NBINS), dtype=np.float32)  # temp buffer
        self.mask = np.zeros((self.nchan, self.NBINS), dtype=np.int8)  # We store  abs(x)**2

        self.gains = np.zeros((self.nchan, self.NBINS), dtype=np.float32)
        self.glin = np.zeros((self.nchan, self.NBINS), dtype=np.int16)
        self.glog = np.zeros((self.nchan), dtype=np.int8)

        # Set initial default gains of (glin, glog)
        # We will start converging towards the final value from there
        if isinstance(initial_gains, dict):
            initial_gains = list(initial_gains.items())

        self.initial_gains = initial_gains
        for ix, cid in enumerate(self.channel_ids):
            for target, (glin, glog) in initial_gains:
                if all(((target[i] == '*') or target[i] == cid[i]) for i in range(len(target))):
                    self.glin[ix] = glin
                    self.glog[ix] = glog
                    self.gains[ix] = np.array(glin) * 2.0**glog
                    self.temp_gains[ix] = np.array(glin) * 2.0**glog

        # self.state = self.SET_GAINS

        # useful constants
        # channels = range(16)

        # RMS averaging
        # keep track of the iteration number
        self.frame_count = np.zeros((self.nchan), dtype=np.int8)
        self.iteration_number = np.zeros((self.nchan), dtype=np.int8)
        self.done = np.zeros((self.nchan), dtype=bool)

    def __repr__(self):
        return f'{self.__class__.__name__}()'

    def get_gains(self, ix=None):
        """ Return the gains from the current iteration in a format compatible with the FPGAArray.set_gains().

        Parameters:

            ix (ndarray or None): indices of the gains to be returned. If None, all gains are returned.

        Returns:

        """
        if ix is None:
            ix = np.arange(self.nchan)
        # return self.channel_ids, self.glin.astype(np.int16), self.glog.astype(np.int8)
        # return [(ch, (glin,glog)) for ch, glin, glog in zip(*g.get_gains())]

        return {tuple(self.channel_ids[i]): (self.glin[i].astype(np.int16), self.glog[i].astype(np.int8)) for i in ix}

    def get_filtered_gains(self, ix=None):
        """ Compute and return a filtered version of the gains along with a RFI mask.

        Parameters:

            ix (ndarray or None): indices of the gains to be returned. If
                None, all completed gains are returned.

        Returns:

            (gains, mask), there `gains` is the channel-id-indexed gain table
                for ALL freqencies of selected channel indices, and `mask`
                indicates whether each of the frequancy is flagged as RFI.
        """
        if ix is None:
            ix = np.arange(self.nchan)

        # Select the only the gains that are done
        ix_done = ix[self.done[ix]]

        # Get a filtered version of the linear gains as a Masked Array, with RFI spikes masked.
        filtered_masked_glin = self.filter_gains(self.glin[ix_done])

        gains = {tuple(self.channel_ids[j]): (filtered_masked_glin[i].astype(np.int16), self.glog[j].astype(np.int8))
                 for i, j in enumerate(ix_done)}
        mask = filtered_masked_glin.mask
        return gains, mask

    def update_gains(self, stream_ids, rms):
        """ Process incoming data, and return gains that need to be applied to the pipleine as the algorithm converges.


        Parameters:

            ix (ndarray): list of channel indices that correspond to each row of the fft data.

            rms (ndarray, dtype=float32): array of RMS values meaured at the output of the scaler .

        Returns:

            (ids, glin, glog, done): Gains (glin, glog) that need to be
            set on the specified ids before new data is sent form those
            channels. `done` is a vector that indicates if the stream_id gain
            computation is complete, in which case the specified gain is the
            final solution.

        """
        try:

            ######################
            # Phase 1: iteratively converge the gain until we reach the target RMS
            ######################
            # Accumulate square of FFT values

            # get the buffer index of the provided ids
            t1 = time.time()

            # Find the input index of valid stream_ids
            ix = np.array([i for i, sid in enumerate(stream_ids) if sid in self.stream_id_map], dtype=np.int16)

            # find the buffer index of the channels with the specified stream IDs
            bix = np.array([self.stream_id_map[sid] for sid in stream_ids[ix]], dtype=np.int16)

            # remove channels that are already completed
            ix_done = ~self.done[bix]  # ~ is equivalent to logical not only if the array is bool

            ix = ix[ix_done]
            bix = bix[ix_done]

            # Scale the current gain to the value that would get us the target RMS
            # new_gain = ideal_rms / (data / current_gain)

            # Compute current linear gain from glin/glog
            # print 'CG: Gain Iteration', self.iteration_number[ix]
            # print 'CG: RMS is ', np.median(rms[ix, 1:], axis=-1)
            # N=np.array([0,13,313,513])
            N = 6
            self.log.info(f'{self!r}: Received RMS data from {rms.shape[0]} channels. Processing {bix.size} of those.')
            self.log.debug(f'{self!r}: Got Stream IDs. First {N} are: {stream_ids[ix[:N]]}')
            self.log.debug(f'CG: Median Actual/target RMS ratio are {np.median(rms[ix[:N], 1:] / self.target_rms, axis=-1)}')
            self.log.debug(f'CG: Median RMS are {np.median(rms[ix[:N], 1:], axis=-1)}')
            # Compute new gain base don the ratio of the acrual rms vs target rms
            # We want to slowly ease into that gain to avoid being affected too much by transients,
            # so just take 20% of thhat target and 80% of the old gain
            # self.temp_gains[ix][...] = (20.0 * target_gains + 80.0 * self.temp_gains[ix]) / 100.0
            # self.temp_gains[ix][...] = 0.2 * target_gains + 0.8 * self.temp_gains[ix]
            # self.temp_gains[ix][...] = 0.2 * target_gains + 0.8 * self.temp_gains[ix]
            a = self.weight
            gmax = 4.0
            self.log.debug(f'{self!r}: temp gains.shape={self.temp_gains[bix].shape}')
            self.log.debug(f'{self!r}: rms.shape={rms[ix].shape}')

            # Compute new gains. Equivalent to idealRMS*glin*(2**(glog-4))/outrms (?)
            self.temp_gains[bix] = np.clip(
                self.temp_gains[bix] * np.clip(
                    (1-a) + a*self.target_rms / rms[ix], 1/gmax, gmax),
                1, 2**(31+16))  # g[j].shape=(1024)

            # Debugging code: prints rms and gain for selected stream ID.
            S = 16*10 + 0
            if S in stream_ids[ix]:
                x = np.where(stream_ids[ix] == S)[0][0]
                bx = self.stream_id_map[S]
                # print 'CG: Stream 0 Median Actual/target RMS ratio is ', rms[ix[0]] / self.target_rms
                median_rms_info = ',  '.join(f'{rms[x, i]:7.3f}' for i in range(10))
                gain_info = ',  '.join(f'{self.temp_gains[bx, i]:7.3e}' for i in range(10))
                self.log.debug(f'{self!r}: Stream 0 Median RMS is {median_rms_info}')
                self.log.debug(f'{self!r}: Stream 0 Gain is {gain_info}')

            # print 'CG: new_gain is ', self.temp_gains[ix]

            # Convert linear gain into (glin, glog) values
            # glin.shape=(16,1024), glog.shape=(16)
            self.glin[bix], self.glog[bix] = self.calc_gains(self.temp_gains[bix])

            # #####################################
            # Keep track of how many iteration we have done
            # #####################################

            # increment iteration counter for all processed channels
            self.iteration_number[bix] += 1

            # Identifies which channels reached the target RMS, and return the corresponding gains
            # Here, we just stop when we reached a fixed iteration number
            bix_done = bix[self.iteration_number[bix] == self.n_target_iterations]
            self.done[bix_done] = True
            # print 'Done indices:', ix_done
            # print self.iteration_number[ix]
            # print 'Gain is glin=%i, glog=%i, g=%f' % (self.glin[ix[0]][0], self.glog[ix[0]], self.glin[ix[0]][0] * 2**self.glog[ix[0]])
            t2 = time.time()
            self.log.info(f'{self!r}: Gain updating time: {(t2 - t1) * 1000:0.3f} ms for {bix.size} channels')

            return self.get_gains(bix)

        except Exception as e:
            self.log.error(f'{self!r}: Exception:\n{e!r}')
            traceback.print_exc()
            raise

    def is_done(self):
        return all(self.done)

    def percent_done(self):
        """ Returns the number of channels that have reached the target number of gain calculation iterations.

        Returns:

            float from 0 to 100.

        """
        return float(sum(self.done)) / self.done.size * 100.0

    def calc_gains(self, g, target_glin=2**13):
        """ Convert an array of linear gain into a (glin, glog) gain format.

        Parameters:

            g:  is a linear global complex gain array, with the last dimension corresponding to the frequency bin axis.

        Returns:

            (glin, glog):

                - `glin` is an array with the same shape than `g`, containing
                  complex gains that are around 2**13.

                - `glog` is an array with one less dimension than 'g', and
                  contain a power-of-two scaling factor that is needed to
                  express the target gain `g` such as g = glin* 2**glog.


        The maximum ``glin`` positive gain values is (2**15 - 1) (int16). We
        normalize the gain to aim for a median gain of 2**13 so we have the
        maximum resolution (13 bits) in the gain value but still keep a dynamic
        range headroom of about 4.


        #2**14 is max for linear gain
        #ignore dc component
        #check for nans

        benchmark:
            2019-03-29: 776 ms on TP520 with gains(2048, 1024). original version

        """
        # print g

        # Eliminate gains that would be too high from the computations by creating
        # a masked array
        bad_values = (g > 2**(31+16)) | ~ np.isfinite(g)
        # ignore bin 0, which has a DC components that is way larger than the signal in other bins
        bad_values[:, 0] = True
        g = np.ma.array(g, mask=bad_values)

        # ############
        # Compute glog
        # ############
        # np.abs(g) / 2**13 is the postscaler gain that needs to be applied to have ``glin`` be 2**13
        #
        # we take the median of that postscaler across all frequencies (the last
        # dimension of `g`) to be less sensitive to outliers, and take the log2 of
        # it, which is rounded up so we keep our headroom of at least 4.
        #
        # glog has one less dimension than `g`.
        glog = np.clip((np.ceil(np.log2(np.ma.median(np.abs(g) / target_glin, axis=-1)))).astype(np.int32), 0, 31)
        # ma.median will result in a masked value if all elements are masked. In
        # these cases, give to glog the the median glog from all channels
        # (hopefully there is at lease one good glog) .
        #
        # glog will also be masked if log2 is invalid (zero or negative gain)
        glog[glog.mask] = np.ma.median(glog)

        # ############
        # Compute glin
        # ############

        glin = g / (2.**glog[..., None])  # glog is broadcasted along the last dimension of g.
        glin[bad_values] = 2**14  # Set a high gain the saturated gains (should probably be 2**15-1)
        # saturate gains that are getting too close to the maximum range
        glin[glin > 2**14] = 2**14
        # truncate to integer, and convert to complex (necessary?)
        # np.floor(glin, out=glin)
        # glin = glin.astype(int).astype(complex)

        return glin, glog

    def filter_gains(self, signal, filter_type='hybrid', num_components=50, zero=False):
        """ Create a filtered version of a signal that excludes spikes.

        Parameters:

            signal (ndarray): signal to filter across the last dimension.

            filter_type (str): type of filtering.

                - 'fourier' : Applies low pass filter, with a bandpass
                  frequency of `num_components` frequency samples. No sample is masked.

                - 'poly' : Use an iteratively higher order polynomial fit to
                  mask outliers and generate a smoothed version of the signal.
                  masked values are replaced by the original signal samples.

                - 'hybrid': Applies the 'poly' filtr to mask RFI samples, but
                  return 'fourier'-filter data using that mask.

            num_components (int): Bandpass of the Fourier low pass filter,
                expressed in number of frequency samples

            zero: if True, masked values identified by the 'poly' filter are zeroed out.

        Returns:
            np.MaskedArray

        """
        signal = np.array(signal)
        # mask = np.ma.make_mask_none((len(signal),))
        # The first bin is always bad for some reason
        # mask[0] = True
        # self.masked = np.ma.array(np.log(signal), mask=mask)

        if filter_type == 'fourier':
            filtered_mask_signal = np.ma.array(self.fourier_filter(signal, num_components))

        elif filter_type == 'poly' or filter_type == 'hybrid':
            filtered_mask_signal = self.iterative_poly_filter(signal)
            if filter_type == 'hybrid':
                # Take a copy of the signal and replacce the values that were masked due to RFI by interpolated values
                in_arr = signal.copy()
                in_arr[filtered_mask_signal.mask] = filtered_mask_signal[filtered_mask_signal.mask]
                # Apply fourir filter
                filtered_mask_signal.data[:] = self.fourier_filter(in_arr, num_components)
            if zero:
                filtered_mask_signal[filtered_mask_signal.mask] = 0
            else:
                filtered_mask_signal[filtered_mask_signal.mask] = signal[filtered_mask_signal.mask]
        else:
            raise ValueError
        filtered_mask_signal = (filtered_mask_signal.real).astype(np.int32).astype(np.complex64) #
        return filtered_mask_signal

    def fourier_filter(self, signal, num_components):
        """ Apply an ideal low-pass filter in the Fourier domain across the last dimension.

        The signal is padded on each end with mirror of itself to improve edge behavior.


        Parameters:

            signal (ndarray): signal(s) to filter. The array can contain any
                dimensions. Filtering is done on each signal individually
                across the last dimension.

        Should extend to other windows.

        Not assured to maintain signal size
        """
        signal = np.array(signal)
        signal_length = signal.shape[-1]  # length of the last dimension
        # Pad. If we represent the signal by 0123, we build the array 21+0123+ 3
        padded_signal = np.concatenate((
            signal[..., signal_length//2: 0: -1],
            signal,
            signal[..., -1: -signal_length//2: -1]), axis=-1)
        f_signal = np.fft.fft(padded_signal, axis=-1)  # FFT across the last axis
        # We eliminate all high frequency beyond num_components
        f_signal[..., num_components: -num_components] = 0
        filtered = np.fft.ifft(f_signal, axis=-1)[..., signal_length // 2: -signal_length // 2 + 1]
        # int64, not int32: DirectGainCalc float gains exceed 2**31 (up to the scaler's
        # float maximum ~4.5e15), and an int32 cast wrapped them negative, which made
        # _sanitize_float_gains replace the whole channel with the minimum gain.
        filtered = (filtered.real).astype(np.int64).astype(np.complex64)
        return filtered

    def mask_rfi(self, signal, filtered_signal, threshold):
        """
        Set the mask flag of the element of `signal` that deviate from
        `filtered_signal` by a factor that exceeds `threshold`.

        Parameters:

            signal (numpy.MaskedArray): Signal to mask

            filtered_signal (ndarray): Smoothed out version of signal.

            threshold (float): threshold for flagging the data points as bad

        Returns:

             None, but the mask of the masked array `signal` is modified in-place.
        """
        signal.mask |= abs(signal) < abs(filtered_signal / threshold)

    def poly_filter(self, signal, threshold, degree):
        """ Filters signal using a polynomial fit across the last dimension of
        the array, ignoring masked values, AND masks in-place the values of
        `signal` that deviate too much from its filtered version

        Parameters:

            signal (MaskedArray): 2D masked array. Fit is perforemed across the last dimension

            threshold (float): Threshold used to flag `signal` data

            degree (int): degree of the polynomial fit


        Returns:

            (ndarray): filtered signal. `signal` mask is modified in-place.
        """

        x = np.arange(signal.shape[-1])
        filtered_signal = np.empty(signal.shape)

        # Unfortunately, ma.polyfit() does not treat the masks of each
        # seriesin a 2D array individually. It somehow combines them, which is
        # useless to us. So we need to process the data line by line.
        for i in range(signal.shape[0]):
            # Compute fit coefficients. ma.polyfit does not use masked data
            # points in signal to compute the polynomial coefficients
            fit_coeff = np.ma.polyfit(x, signal[i], degree)
            filtered_signal[i, :] = np.poly1d(fit_coeff)(x)
        self.mask_rfi(signal, filtered_signal, threshold)
        return filtered_signal

    def iterative_poly_filter(self, signal):
        """ Compute a filtered version `signal` using iteratively more refined
        polynomial fits and also return a array that indicate which of
        'signal' data points deviate too much from its filtered verison.


        A polynomial fit of increasing order is iteratively fitted to the
        signal. At each iteration, part of the signal that exceed the fit by a
        threshold factor are masked in `signal`. More and more of `signal`
        gets flagged by each iteration. The final polynomial fitted signal and
        the final mask are then returned.

        Parameters:

            signal (ndarray): 2D array of signals to process. Filtering is done across the second dimension.

        Returns:

            (filtered_signal, mask) tuple, where:

                - filtered_signal  (ndarray): filtered version of `signal`. The array has the same dimension as `signal`

                - mask (ndarray) : array of booleans indicating whether
                  `signal` samples have deviated too much from the filtered
                  version during the iterative filtering process.
        """
        # The first bin is always bad for some reason
        degree = 1
        threshold = 1.2
        # Create a copy of the signal as a masked array with nothing initially
        # masked. Masks will be addes gradually as we iterate. We wil work on the log of the signal.
        log_signal = np.log(signal)
        # Bins without a usable value (NaN/inf, e.g. bins with no measured RMS) are left out
        # of the fit, so it interpolates over them; unmasked, a single NaN made every fit NaN.
        masked_signal = np.ma.array(log_signal, mask=~np.isfinite(log_signal))
        masked_signal.mask[..., 0] = True  # the first bin is always bad because of DC component in bin 0
        # Pre-allocate storage for the poly-filtered results to save time
        filtered_signal = np.empty(signal.shape)

        # Fit with radually higher order polynomial and mask RFI with gradually lower thresholds
        while threshold > 1.01:
            # Compute filtered signal. This masked_signal mask is modified to mask RFI
            filtered_signal[...] = self.poly_filter(masked_signal, threshold, degree)
            threshold = 1 + (threshold - 1) * 0.8
            if degree < 15:
                degree += 2
        np.exp(filtered_signal, out=filtered_signal)
        np.floor(filtered_signal, out=filtered_signal)
        # filtered_signal = (filtered.real).astype(int).astype(complex)
        return np.ma.array(filtered_signal, mask=masked_signal.mask)


# SCALER float-gain encoding limits (f_engine/scaler.py set_gain_table).
_SCALER_FLOAT_MANTISSA_MAX = 2**11
_SCALER_FLOAT_GAIN_MIN = 1.0
_SCALER_FLOAT_GAIN_MAX = 2.0 ** 52


def _ensure_scaler_float_encodable(row):
    """Clip a 1-D gain vector so SCALER float encoding succeeds."""
    row = np.asarray(row, dtype=np.float64)
    for _ in range(8):
        glog = (np.floor(np.log2(row)) - 10).astype(np.int32).clip(0, 63)
        glog_common = int(np.min(glog).clip(0, 31))
        glog_adj = glog - glog_common
        denom = 2.0 ** (glog_adj + glog_common)
        mantissa = row / denom
        bad = mantissa >= _SCALER_FLOAT_MANTISSA_MAX
        if not np.any(bad):
            return row
        row = row.copy()
        row[bad] = (_SCALER_FLOAT_MANTISSA_MAX - 1) * denom[bad]
    return np.clip(row, _SCALER_FLOAT_GAIN_MIN, _SCALER_FLOAT_GAIN_MAX)


def _sanitize_float_gains(g):
    """Make gains positive, finite, and encodable by SCALER float mode."""
    g = np.asarray(g, dtype=np.float64)
    single_row = g.ndim == 1
    rows = g[np.newaxis, :] if single_row else g.reshape(g.shape[0], -1)
    out = rows.copy()
    for row in out:
        bad = ~np.isfinite(row) | (row <= 0)
        if np.all(bad):
            row[:] = _SCALER_FLOAT_GAIN_MIN
            continue
        fill = float(np.median(row[~bad]))
        row[bad] = np.clip(fill, _SCALER_FLOAT_GAIN_MIN, _SCALER_FLOAT_GAIN_MAX)
        row[:] = np.clip(row, _SCALER_FLOAT_GAIN_MIN, _SCALER_FLOAT_GAIN_MAX)
        row[:] = _ensure_scaler_float_encodable(row)
    return out[0] if single_row else out.reshape(g.shape)


def post_gain_bits_for_capture(data_width, output_bits=4, gain_bits=16):
    """Return the ``post_gain_bits`` that maps a captured FFT RMS to the scaler output.

    The scaler output is ``fft * gain / 2**(fft_width + gain_bits - output_bits)``, and the
    gain-calibration capture carries the top ``data_width`` bits of the FFT, so the RMS
    measured on it needs ``data_width + gain_bits - output_bits``. For example ICE fft_2x
    (16 of 24 bits) gives 28, ICE fft_full 36 and CRS (32-bit captures) 44.
    """
    return int(data_width) + int(gain_bits) - int(output_bits)


class DirectGainCalc(GainCalc):
    """One-shot digital gain calculator using full-resolution FFT RMS and float gains.

    Computes linear floating-point gains directly from averaged RMS spectra
    (``gain = target_full / rms``). Gains are returned in the format expected
    by ``set_gains_async`` as ``(float_vector, -1)`` where ``-1`` selects
    floating-point gain mode on the SCALER (no separate post-scaler tracking).
    """

    MIN_USABLE_BINS = 16  # iterative_poly_filter fits up to degree 15

    def __init__(
            self,
            channel_ids,
            stream_ids,
            target_rms=1.5 * np.sqrt(2),
            post_gain_bits=44,
            n_bins=None):
        self.log = log.get_logger(self)
        self.channel_ids = channel_ids
        self.stream_ids = stream_ids
        self.stream_id_map = {sid: i for i, sid in enumerate(self.stream_ids)}
        self.nchan = len(self.channel_ids)
        self.target_rms = target_rms
        self.post_gain_bits = post_gain_bits
        self.target_full = float(target_rms) * 2.0**post_gain_bits
        self.n_bins = int(n_bins) if n_bins is not None else None
        # Linear floating-point gain table (natural frequency bin order)
        self.gains = None
        self.done = np.zeros((self.nchan), dtype=bool)
        if self.n_bins is not None:
            self._alloc_gain_buffers(self.n_bins)

    def _alloc_gain_buffers(self, n_bins):
        n_bins = int(n_bins)
        if self.n_bins is not None and n_bins != self.n_bins and self.done.any():
            raise ValueError(
                f'Cannot resize DirectGainCalc from {self.n_bins} to {n_bins} bins '
                'after channels are already complete')
        self.n_bins = n_bins
        self.gains = np.zeros((self.nchan, self.n_bins), dtype=np.float64)

    def _ensure_n_bins(self, rms):
        n_bins = int(np.asarray(rms).shape[-1])
        if self.gains is None:
            self._alloc_gain_buffers(n_bins)
        elif self.n_bins is None:
            if self.gains.shape[-1] != n_bins:
                raise ValueError(
                    f'RMS spectrum has {n_bins} bins but gain buffer has '
                    f'{self.gains.shape[-1]} bins')
            self.n_bins = n_bins
        elif n_bins != self.n_bins:
            raise ValueError(
                f'RMS spectrum has {n_bins} bins but DirectGainCalc expects '
                f'{self.n_bins} bins')
        return n_bins

    def __repr__(self):
        return f'{self.__class__.__name__}()'

    def get_gains(self, ix=None):
        """Return float linear gains for ``set_gains_async`` (glog=-1)."""
        if ix is None:
            ix = np.arange(self.nchan)
        return {
            tuple(self.channel_ids[i]): (self.gains[i].astype(np.float64), -1)
            for i in ix
        }

    def mask_rfi(self, signal, filtered_signal, threshold):
        """Mask gains that deviate from the fit by more than ``threshold`` in either direction.

        ``GainCalc.mask_rfi`` masks only gains below the fit: RFI raises a bin's RMS and so
        lowers its gain. A direct gain is target/RMS, so a bin with a tiny RMS (a quantised
        low level, a filtered band edge, or a near-zero draw in a single frame) gets a gain far
        above the fit. Left unmasked, the Fourier low-pass spreads it across the band: two such
        bins in 1024 raised the whole channel's gains ~38x, and a single repeated frame
        (funcgen arb replay) gave an output RMS ~5x the target.
        """
        super().mask_rfi(signal, filtered_signal, threshold)
        signal.mask |= abs(signal) > abs(filtered_signal * threshold)

    def get_filtered_gains(self, ix=None):
        """Return RFI-filtered float gains and a per-bin mask."""
        if ix is None:
            ix = np.arange(self.nchan)

        ix_done = ix[self.done[ix]]
        signal = self.gains[ix_done].astype(np.float64)

        # Validate every channel before filtering: the RFI fit reaches polynomial degree 15, so
        # it needs at least 16 usable bins. With none (a dead input) np.ma.polyfit raised a
        # TypeError for all channels at once; with a few the fit was garbage and the channel
        # silently got gain 1.0.
        n_usable = np.isfinite(signal).sum(axis=-1)
        unusable = [tuple(self.channel_ids[j]) for j, n in zip(ix_done, n_usable)
                    if n < self.MIN_USABLE_BINS]
        if unusable:
            raise ValueError(
                f'{self!r}: no usable RMS on channel(s) {unusable}: fewer than '
                f'{self.MIN_USABLE_BINS} of {signal.shape[-1]} bins have a measurable RMS. '
                f'Check that these inputs carry a signal (ADC, cabling, funcgen); no gains '
                f'were computed.')

        filtered_masked = self.iterative_poly_filter(signal)
        in_arr = signal.copy()
        in_arr[filtered_masked.mask] = filtered_masked[filtered_masked.mask]
        filtered = self.fourier_filter(in_arr, num_components=50)
        filtered = _sanitize_float_gains(filtered)
        gains = {
            tuple(self.channel_ids[j]): (filtered[i].astype(np.float64), -1)
            for i, j in enumerate(ix_done)
        }
        return gains, filtered_masked.mask

    def update_gains(self, stream_ids, rms):
        """Compute final float gains from one RMS measurement per channel."""
        try:
            t1 = time.time()
            ix = np.array([i for i, sid in enumerate(stream_ids) if sid in self.stream_id_map], dtype=np.int16)
            bix = np.array([self.stream_id_map[sid] for sid in stream_ids[ix]], dtype=np.int16)
            ix_done = ~self.done[bix]
            ix = ix[ix_done]
            bix = bix[ix_done]
            if bix.size == 0:
                return {}

            self._ensure_n_bins(rms)
            self.log.info(
                f'{self!r}: Received RMS data from {rms.shape[0]} channels. '
                f'Processing {bix.size} of those.')
            rms_raw = np.asarray(rms[ix], dtype=np.float64)
            min_rms = self.target_full / _SCALER_FLOAT_GAIN_MAX
            n_capped = int(np.sum(rms_raw < min_rms))
            rms_in = np.maximum(rms_raw, min_rms)
            g = np.array(self.target_full / rms_in, dtype=np.float64)
            # A bin with no measurable RMS has no gain information: mark it bad like the DC
            # bin, so the filters interpolate it, instead of handing them the maximum gain
            # (~1e9 times the real level), which made the polynomial fit diverge.
            bad_values = (g > _SCALER_FLOAT_GAIN_MAX) | ~np.isfinite(g) | (rms_raw < min_rms)
            bad_values[:, 0] = True  # DC bin
            g[bad_values] = np.nan
            finite = np.isfinite(g)
            g[finite] = np.clip(g[finite], _SCALER_FLOAT_GAIN_MIN, _SCALER_FLOAT_GAIN_MAX)
            if n_capped:
                self.log.warning(
                    f'{self!r}: floored RMS on {n_capped} bin(s) to avoid '
                    f'unbounded gains (min_rms={min_rms:.3g})')
            self.gains[bix] = g
            self.done[bix] = True
            t2 = time.time()
            self.log.info(
                f'{self!r}: Direct gain update time: {(t2 - t1) * 1000:0.3f} ms '
                f'for {bix.size} channels')
            return self.get_gains(bix)
        except Exception as e:
            self.log.error(f'{self!r}: Exception:\n{e!r}')
            traceback.print_exc()
            raise

    def is_done(self):
        return all(self.done)

    def percent_done(self):
        return float(sum(self.done)) / self.done.size * 100.0
