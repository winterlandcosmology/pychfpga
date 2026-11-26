"""RawAcqReceiver.flush() must not recurse through its processors (ported from vb/hirax/ct 677877bd).

Every processor's flush() drains its packet receiver first (``self.pr.flush(...)``), and the
receiver's flush() used to flush every processor, so either call recursed without end.
"""
import numpy as np

from pychfpga.raw_acq.receiver import RawAcqReceiver


class _Processor:
    """Flushes like RawDataPacketProcessor / UCorrPacketProcessor: receiver first, then itself."""

    def __init__(self, receiver):
        self.pr = receiver
        self.flushes = 0

    def flush(self, flush_timeout=None):
        self.pr.flush(timeout=flush_timeout)
        self.flushes += 1


def test_processor_flush_does_not_recurse_through_the_receiver():
    rx = RawAcqReceiver()
    rx.n_stored = 5
    rx.pkt_len = np.full(8, 690, dtype=np.uint16)  # allocated when the receiver starts
    proc = _Processor(rx)
    rx.processors = {'raw': proc}

    proc.flush()  # RecursionError before the fix

    assert proc.flushes == 1
    assert rx.n_stored == 0
    assert not rx.pkt_len.any()
