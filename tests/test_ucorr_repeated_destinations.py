"""A receive batch holding two firmware integrations of the same software integration must
accumulate both (ported from vb/hirax/ct b9f1d4bd).

With soft_integ_period > 1 several firmware integrations land in one output row, so one batch
(up to RawAcqReceiver.BUF_SIZE = 2048 packets, two corr16 firmware integrations of 1024) can
hold the same (row, bin_set, corr, bin) destination twice. Fancy-index ``+=`` keeps only one of
the repeated writes, so the row's counts were complete while its products were short.
"""
import numpy as np

from test_ucorr_stray_packets import SOFT, START, make_processor, put_packet, ts_of


def _put(rx, proc, row, ts, corr, bin_, real):
    put_packet(rx, proc, row, ts, corr, bin_)
    word = (int(real) & 0x3FFFF) << 18  # real part in bits 35:18 of each 5-byte product
    for k in range(proc.NCMAC):
        off = 10 + 5 * k
        rx.buf[row, off:off + 5] = np.frombuffer(word.to_bytes(5, 'little'), dtype=np.uint8)


def _batch(rx, proc, integ, firmware_integrations, real, emitted):
    """One receive batch holding the given firmware integrations of `integ`; collect emitted rows."""
    row = 0
    for fw in firmware_integrations:
        for corr in range(proc.NCORRS):
            for bin_ in range(proc.NPROD_PER_CMAC):
                _put(rx, proc, row, ts_of(integ, fw), corr, bin_, real)
                row += 1
    rx.n_stored = row
    proc.process_udp_packets()
    result = proc.get_formatted_data()
    if result is not None:
        ts, data, counts, _ = result
        emitted.update({int(t): (d.copy(), int(c)) for t, d, c in zip(ts, data, counts)})


def test_two_firmware_integrations_in_one_batch_are_both_accumulated():
    rx, proc = make_processor()
    emitted = {}
    _batch(rx, proc, START, [0, 1], 3, emitted)  # one batch, the same destinations twice
    _batch(rx, proc, START, [2], 3, emitted)
    _batch(rx, proc, START, [3], 3, emitted)
    for integ in (START + 1, START + 2):
        for fw in range(SOFT):
            _batch(rx, proc, integ, [fw], 1, emitted)

    data, count = emitted[START]
    assert count == SOFT * proc.NPROD_PER_ARRAY  # every record counted, before and after the fix
    # Each product of START received 3 from each of the SOFT firmware integrations.
    real = data.real
    assert np.unique(real[real != 0]).tolist() == [3 * SOFT]
