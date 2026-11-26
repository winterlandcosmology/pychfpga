"""RawDataProcessor formats only the capture sources present in a batch (ported from vb/hirax/ct aa33b0bc)."""
from types import SimpleNamespace

import numpy as np

from pychfpga.common.raw_data_packet_processor import RawDataPacketProcessor
from pychfpga.raw_acq.raw_data_processor import RawDataProcessor


def test_raw_data_processor_formats_only_sources_present_in_batch(monkeypatch):
    """A one-frame ADC batch must not be passed to the retained multi-frame FFT formatter."""
    processor = object.__new__(RawDataProcessor)
    processor.n_out = 1
    processor.out_rows = slice(0, 1)
    processor.raw_source = np.zeros((1, 1, 1), dtype=np.uint8)  # ADC (source 0) only
    adc_results = []
    fft_results = []
    processor.adc = SimpleNamespace(consume=adc_results.append)
    processor.fft = SimpleNamespace(consume=fft_results.append)
    formatted_sources = []

    def get_formatted_data(rows, source):
        formatted_sources.append(source)
        if source == 1:
            raise AssertionError("absent FFT source must not be formatted")
        return "ts", "data", "counts"

    processor.get_formatted_data = get_formatted_data
    monkeypatch.setattr(RawDataPacketProcessor, "process_udp_packets",
                        lambda self, verbose=None: None)

    processor.process_udp_packets()

    assert formatted_sources == [0]
    assert len(adc_results) == 1 and adc_results[0][:3] == ("ts", "data", "counts")
    assert fft_results == []
