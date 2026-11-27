"""Direct gain calibration on the board: exact gains bring the 4-bit output to the target RMS.

Ported from vb/hirax/ct 47774135 and 9646fba5 (firmware_tests/test_gain.py), adapted to this
branch: TestModule fixtures, DirectGainCalc(target_rms, post_gain_bits), and natural-order
gains (SCALER.set_gain_table reorders them, so vb's firmware-order scramble is not applied).

Each test captures the full-resolution FFT (fft_full), computes the exact per-bin gains as
fpga_master does, writes them, then captures the 4-bit scaler output and checks its RMS against
the target. The noise test replays one fixed frame of simulated noise through the funcgen, so
every bin has its own fixed amplitude: a gain applied to the wrong bin would put the output far
from the target, so the test checks the bin order too.
"""
import logging
from pathlib import Path

import numpy as np
import pytest
from wtl.namespace import NameSpace

from pychfpga.calculate_gains import DirectGainCalc, post_gain_bits_for_capture
from pychfpga.fpga_array import FPGAArray

from .casper_simulations.caspersimtools import InputSignal
from .module_test import TestModule


class TestGain(TestModule):
    SIM_DATA_DIR = Path(__file__).resolve().parent / 'casper_simulations' / 'sim_data' / 'ice'
    NOISE_INPUT = SIM_DATA_DIR / 'inputs' / 'noise.bin'
    FFT_FULL_CAPTURE_MODE = 'fft_full'
    FFT_SHIFT = 1984
    FULLRES_NCAP = 100
    SCALER_NCAP = 16
    ADC_NCAP = 4
    CAPTURE_PERIOD = 0.01
    FOUR_BIT_OUTPUT_WIDTH = 4
    ADC_SIGNAL_MIN_FRACTION = 0.25
    RMS_ATOL = 0.35   # vb measured 2.16 against the 2.12 target (gain quantisation, 4-bit rounding)

    def get_logger(self):
        return self.logger

    def get_constants(_, board):
        constants = NameSpace()
        constants.PLATFORM = board.mb.part_number
        constants.INPUT_WIDTH = board.ADC_BITS_PER_SAMPLE
        constants.MIN_INPUT = -2 ** (constants.INPUT_WIDTH - 1)
        constants.MAX_INPUT = 2 ** (constants.INPUT_WIDTH - 1) - 1
        constants.NUM_SAMPLES = int(board.ADC_SAMPLES_PER_FRAME)
        constants.NUM_BINS = int(board.NUMBER_OF_FREQUENCY_BINS)
        return constants

    @pytest.fixture(scope='function', autouse=True)
    async def setup(self, xr, request):
        self.test_config = xr.config.test_config
        self.connection_config = xr.config.connection_config
        self.data = xr.data
        self.board = await self.board_conn(xr, request)
        conn_logger_name = FPGAArray.__name__.rsplit('.', 1)[0] if '.' in __name__ else ''
        self.logger = logging.getLogger(conn_logger_name)
        self.logger.setLevel(xr.config.test_config.logleveltest)

        self.board.stop_data_capture()
        self.board.reset_scaler_overflow_flags()
        assert all(ch.SCALER.CHAN_FIFO_OVERFLOW == 0 for ch in self.board.chan)
        yield
        self.board.stop_data_capture()
        self.board.reset_scaler_overflow_flags()
        assert all(ch.SCALER.CHAN_FIFO_OVERFLOW == 0 for ch in self.board.chan)

    @pytest.fixture(scope='function')
    async def setup_gain(self, setup):
        if self.board.CAPTURE_TYPE == 'PROBER':
            pass
        elif self.board.CAPTURE_TYPE == 'UCAP':
            pytest.skip('The direct gain firmware test targets ICE (PROBER fft_full capture); '
                        'CRS (UCAP) gain capture uses fft_2x and is not covered here')
        else:
            raise RuntimeError(f'Unsupported capture engine {self.board.CAPTURE_TYPE!r}')
        if int(getattr(self.board, 'FFT_TYPE', 0)) == 0:
            pytest.skip('Firmware reports no FFT implementation')
        if int(self.board.ADC_BITS_PER_SAMPLE) != 8:
            pytest.skip(f'Direct gain firmware test expects 8-bit ADC input, got {self.board.ADC_BITS_PER_SAMPLE}')
        if int(getattr(self.board, 'SAMPLES_PER_WORD', 0)) != 4:
            pytest.skip(f'Direct gain firmware test expects 4 ADC lanes, got {self.board.SAMPLES_PER_WORD}')
        if any(chan.SCALER.USE_COMPLEX_GAINS for chan in self.board.chan):
            pytest.skip('DirectGainCalc writes floating-point gains; this firmware uses complex gains')

    def load_noise_input(self):
        if not self.NOISE_INPUT.exists():
            raise FileNotFoundError(self.NOISE_INPUT)
        signal = InputSignal.from_binary(
            self.NOISE_INPUT, adc_bits=int(self.board.ADC_BITS_PER_SAMPLE),
            n_inputs=int(self.board.SAMPLES_PER_WORD))
        if signal.data.size < self.data.NUM_SAMPLES:
            raise ValueError(
                f'{self.NOISE_INPUT} contains {signal.data.size} samples, expected at least one '
                f'{self.data.NUM_SAMPLES}-sample ADC frame')
        return signal.data.T.ravel()[:self.data.NUM_SAMPLES].astype(np.int64, copy=False)

    def fft_bins_per_word(self):
        fft_info = self.board.FFT_INFO[int(self.board.FFT_TYPE)]
        return int(fft_info.get('bins_per_word') or 1)

    def configure_channelizer(self, ch, cap_data_type, eight_bit, rounding_mode, data_source=None):
        self.board.stop_data_capture()
        self.board.reset_scaler_overflow_flags(channels=[ch])
        self.board.set_channelizer(
            fft_bypass=False,
            scaler_bypass=False,
            data_source=data_source,
            funcgen_left_shift=0 if data_source is not None else None,
            funcgen_right_shift=0 if data_source is not None else None,
            scaler_bypass_data_type=0,
            scaler_cap_data_type=cap_data_type,
            offset_binary_encoding=False,
            scaler_eight_bit=eight_bit,
            prober_user_flags=False,   # the flags overwrite the low nibble of fft_full captures
            scaler_rounding_mode=rounding_mode,
            symmetric_saturation=False,
            channels=[ch],
        )
        self.board.set_scaler_output_modes(bypass=False, cap_data_type=cap_data_type, channels=[ch])
        self.board.chan[ch].FFT.FFT_SHIFT = self.FFT_SHIFT
        self.board.chan[ch].FFT.reset_fft_overflow_count()

    async def capture_fullres_fft(self, funcgen_input, ch):
        self.board.sync()
        if funcgen_input is not None:
            self.board.set_funcgen(function='arb', channels=[ch], left_shift=0, right_shift=0,
                                   reset_chan=True, data=funcgen_input)
        frames_per_burst = 2 * self.fft_bins_per_word()
        self.board.start_data_capture(period=self.CAPTURE_PERIOD, frames_per_burst=frames_per_burst,
                                      mode=0, channels=[ch], source='scaler',
                                      data_type=self.FFT_FULL_CAPTURE_MODE)
        self.board.sync()
        receiver = await self.get_data_receiver(port_number=0, verbose=self.test_config.loglevelrecv)
        receiver.flush()
        ts, data, count = receiver.read_raw_frames(ncap=self.FULLRES_NCAP, source=1, chan_first=False)
        spectra = np.asarray(data[:, 0, :], dtype=np.complex64)
        overflow_count = int(self.board.chan[ch].FFT.get_fft_overflow_count())
        self.logger.debug(
            f'capture_fullres_fft: ch={ch} frames_per_burst={frames_per_burst} '
            f'data_shape={data.shape} overflow_count={overflow_count}')
        return spectra, overflow_count, data.shape

    async def check_external_adc_input(self, ch):
        self.board.stop_data_capture()
        self.board.set_channelizer(fft_bypass=True, scaler_bypass=True, data_source='adc',
                                   funcgen_left_shift=0, funcgen_right_shift=0, channels=[ch])
        self.board.start_data_capture(period=self.CAPTURE_PERIOD, frames_per_burst=1, mode=0,
                                      channels=[ch], source='funcgen')
        self.board.sync()
        receiver = await self.get_data_receiver(port_number=0, verbose=self.test_config.loglevelrecv)
        receiver.flush()
        _, adc_data, _ = receiver.read_raw_frames(ncap=self.ADC_NCAP, split=True, source=0, chan_first=False)
        adc_data = np.asarray(adc_data)
        threshold = max(abs(self.data.MIN_INPUT), abs(self.data.MAX_INPUT)) * self.ADC_SIGNAL_MIN_FRACTION
        peak = float(np.max(np.abs(adc_data.astype(np.float64))))
        if peak < threshold:
            pytest.skip(
                f'External ADC gain test needs an external input on channel {ch}; the ADC peak '
                f'{peak:.6g} is below {self.ADC_SIGNAL_MIN_FRACTION:.0%} of the ADC range ({threshold:.6g})')
        return adc_data.shape, peak, threshold

    def calculate_direct_gains(self, fullres_spectra, ch):
        """Compute and write the exact gains as fpga_master does (natural bin order)."""
        stream_id = int(self.board.get_stream_id(ch))
        channel_id = tuple(self.board.get_channel_ids([ch])[0])
        capture_width = self.board.chan[ch].SCALER.update_config().capture_format.fmt_data_width
        post_gain_bits = post_gain_bits_for_capture(capture_width, output_bits=self.FOUR_BIT_OUTPUT_WIDTH)
        spectra = fullres_spectra.astype(np.complex128)
        rms = np.sqrt(np.mean(spectra.real**2 + spectra.imag**2, axis=0))
        calc = DirectGainCalc(channel_ids=[channel_id], stream_ids=[stream_id],
                              post_gain_bits=post_gain_bits, n_bins=self.data.NUM_BINS)
        calc.update_gains(np.array([stream_id]), rms[np.newaxis, :])
        gains, mask = calc.get_filtered_gains()
        gain_vec, glog = gains[channel_id]
        valid_window = ~np.asarray(mask[0], dtype=bool)
        valid_window[0] = False   # DC
        if not np.any(valid_window):
            raise AssertionError('Direct gain calculation left no bin above the one-count floor')
        self.board.set_gains({ch: (gain_vec, glog)}, bank=0, when='now', channels=[ch])
        self.logger.debug(
            f'calculate_direct_gains: ch={ch} post_gain_bits={post_gain_bits} glog={glog} '
            f'rms_median={float(np.median(rms[valid_window])):.6g} '
            f'gain_median={float(np.median(gain_vec[valid_window])):.6g}')
        return calc.target_rms, valid_window, post_gain_bits

    async def capture_scaler_mode0(self, ch):
        self.board.start_data_capture(period=self.CAPTURE_PERIOD, mode=0, channels=[ch],
                                      source='scaler', data_type=0)
        self.board.sync()
        receiver = await self.get_data_receiver(port_number=0, verbose=self.test_config.loglevelrecv)
        receiver.flush()
        _, data, _ = receiver.read_raw_frames(ncap=self.SCALER_NCAP, source=1, chan_first=False)
        return np.asarray(data[:, 0, :], dtype=np.complex64), data.shape

    async def run_gain_check(self, ch, funcgen_input, data_source, title):
        self.configure_channelizer(ch, self.FFT_FULL_CAPTURE_MODE, eight_bit=True, rounding_mode=0,
                                   data_source=data_source)
        fullres_spectra, fullres_overflows, fullres_shape = await self.capture_fullres_fft(funcgen_input, ch)
        assert fullres_overflows == 0

        target_rms, valid_window, post_gain_bits = self.calculate_direct_gains(fullres_spectra, ch)
        self.configure_channelizer(ch, 0, eight_bit=False, rounding_mode=2, data_source=data_source)
        scaler_spectra, scaler_shape = await self.capture_scaler_mode0(ch)
        scaler_overflows = int(self.board.chan[ch].FFT.get_fft_overflow_count())
        scaler_valid = scaler_spectra[:, valid_window].astype(np.complex128)
        observed_rms = float(np.sqrt(np.mean(scaler_valid.real**2 + scaler_valid.imag**2)))

        print(f'\n{title}')
        print(f'FFT_SHIFT:          {self.FFT_SHIFT}')
        print(f'post_gain_bits:     {post_gain_bits}')
        print(f'target RMS:         {target_rms:.6f}')
        print(f'observed RMS:       {observed_rms:.6f}')
        print(f'valid bins:         {int(np.count_nonzero(valid_window))}/{valid_window.size}')
        print(f'full-res shape:     {fullres_shape}, scaler shape: {scaler_shape}')
        print(f'FFT overflows:      fullres={fullres_overflows}, scaler={scaler_overflows}')

        assert scaler_overflows == 0
        rms_error = abs(observed_rms - target_rms)
        assert rms_error <= self.RMS_ATOL, (
            f'observed_rms={observed_rms:.6f}, target_rms={target_rms:.6f}, '
            f'abs_error={rms_error:.6f}, atol={self.RMS_ATOL:.6f}')

    @pytest.mark.gain
    @pytest.mark.floating
    @pytest.mark.parametrize('ch', (0,))
    async def test_direct_gain_noise_rms(self, ch, setup_gain):
        await self.run_gain_check(ch, self.load_noise_input(), None, 'Direct gain noise RMS')

    @pytest.mark.gain
    @pytest.mark.floating
    @pytest.mark.external
    @pytest.mark.parametrize('ch', (0,))
    async def test_direct_gain_external_adc_rms(self, ch, setup_gain):
        await self.check_external_adc_input(ch)
        await self.run_gain_check(ch, None, 'adc', 'Direct gain external ADC RMS')
