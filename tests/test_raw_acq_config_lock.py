"""raw_acq applies REST config patches between packet batches, never during one.

update-config runs on the REST (event-loop) thread while the receive thread decodes batches.
Unlocked, a patch could land mid-batch: get_formatted_data read the new fft_2x capture format
while its buffers were still sized for the old one ("could not broadcast (2,16,512) into
(2,16,1024)", SN0516 2026-11-25), and the whole batch, correlator packets included, was dropped.
"""
import threading

from pychfpga.raw_acq.receiver import RawAcqReceiver


def _receiver(processors):
    rx = RawAcqReceiver()
    rx.processors = processors
    rx.n_stored = 96
    rx.received_packets = 0
    rx.packet_max_processing_time = 0
    rx.packet_current_processing_time = 0
    return rx


class _BlockingRaw:
    """Raw processor whose batch holds until released, recording the format it sees."""

    def __init__(self, rx):
        self.rx = rx
        self.started = threading.Event()
        self.release = threading.Event()
        self.seen = []

    def update_config(self):
        pass

    def process_udp_packets(self):
        self.seen.append(self.rx.data_config.raw.capture_format)
        self.started.set()
        assert self.release.wait(5)
        self.seen.append(self.rx.data_config.raw.capture_format)


def test_config_patch_waits_for_the_batch_in_progress():
    rx = _receiver({})
    rx.data_config.raw.update(capture_format='old')
    raw = _BlockingRaw(rx)
    rx.processors = {'raw': raw}

    batch = threading.Thread(target=rx.process_packets)
    batch.start()
    assert raw.started.wait(5)
    patch = threading.Thread(target=rx.update_config, args=({'raw': {'capture_format': 'new'}},))
    patch.start()
    patch.join(0.2)
    patched_during_batch = not patch.is_alive()
    raw.release.set()
    batch.join(5)
    patch.join(5)

    assert not patched_during_batch, 'update_config applied while a batch was being decoded'
    assert raw.seen == ['old', 'old']
    assert rx.data_config.raw.capture_format == 'new'


class _FailingRaw:
    def update_config(self):
        pass

    def process_udp_packets(self):
        raise ValueError('could not broadcast input array from shape (2,16,512) into shape (2,16,1024)')


class _Corr:
    def __init__(self):
        self.consumed = []

    def update_config(self):
        pass

    def process_udp_packets(self):
        pass

    def after_process_udp_packets(self, dt):
        pass

    def get_formatted_data(self):
        return 'corr-rows'

    def consume(self, data):
        self.consumed.append(data)


def test_raw_decode_failure_still_processes_the_correlator_batch():
    corr = _Corr()
    rx = _receiver({'raw': _FailingRaw(), 'corr': corr})

    rx.process_packets()

    assert corr.consumed == ['corr-rows']
    assert rx.processing_errors == 1
    assert 'could not broadcast' in rx.last_processing_error
