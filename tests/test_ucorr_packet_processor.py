"""UCorrPacketProcessor correlator-ID decoding on the aggregated (n, nf) record grid.

The UCORR firmware writes CORR_ID + core number into the top five bits of each
record's stream ID (UCMAC44_ARRAY.vhd), and UCORR.init sets CORR_ID to slot - 1.
The receiver must subtract the board's CORR_ID to get the core index, and drop
(count, warn once) records from any other correlator instead of indexing the
accumulator out of range.
"""

import sys
import types

import numpy as np
import pytest

matplotlib_stub = types.ModuleType("matplotlib")
matplotlib_pyplot_stub = types.ModuleType("matplotlib.pyplot")
matplotlib_stub.pyplot = matplotlib_pyplot_stub
sys.modules.setdefault("matplotlib", matplotlib_stub)
sys.modules.setdefault("matplotlib.pyplot", matplotlib_pyplot_stub)

from pychfpga.common.state import State
from pychfpga.common.ucorr_packet_processor import UCorrPacketProcessor

N_BINS = 4  # clock bins per core
_REC_SIZE = 15  # 10 B header + one 5 B product (NCMAC = 1)


class DummyPacketReceiver:
    def __init__(self, n_packets=16, max_packet_size=256):
        self.n_packets = n_packets
        self.max_packet_size = max_packet_size
        self.buf = np.zeros((n_packets, max_packet_size), dtype=np.uint8)
        self.pkt_len = np.zeros((n_packets,), dtype=np.uint32)
        self.n_stored = 0

    def receive_packets(self, verbose=0):
        return int(self.n_stored)

    def flush(self, *args, **kwargs):
        self.pkt_len.fill(0)
        self.n_stored = 0
        return 0


def _config(corr_id=None):
    """Two cores of N_BINS clock bins each, one product lane per bin."""
    bin_map = np.zeros((2, 1, N_BINS, 1), dtype=np.intp)
    bin_map[:, 0, :, 0] = np.arange(2 * N_BINS).reshape(2, N_BINS)
    cfg = dict(
        NCHAN=1,
        NCLK=1,
        NDECIM=1,
        NCORRS=2,
        NPROD_PER_CMAC=N_BINS,
        NCMAC=1,
        NBINS=2 * N_BINS,
        NPROD=1,
        NPROD_PER_ARRAY=2 * N_BINS,
        firmware_integ_period=1,
        bin_map=bin_map,
        prod_map=np.zeros((2, N_BINS, 1), dtype=np.intp),
    )
    if corr_id is not None:
        cfg["CORR_ID"] = corr_id
    return State(**cfg)


def _write_record(row, rec, *, ts, corr_field, bin_, real):
    """Write aggregated record ``rec`` (header + one product) into buffer ``row``."""
    off = rec * _REC_SIZE
    stream_id = (corr_field << 11) | bin_
    row[off] = UCorrPacketProcessor.CORR_PACKET_COOKIE
    row[off + 1] = (stream_id >> 8) & 0xFF
    row[off + 2] = stream_id & 0xFF
    row[off + 3] = 0
    for i in range(6):
        row[off + 9 - i] = (int(ts) >> (8 * i)) & 0xFF
    word = (int(real) & 0x3FFFF) << 18
    for i in range(5):
        row[off + 10 + i] = (word >> (8 * i)) & 0xFF


def _make_processor(corr_id=None):
    pr = DummyPacketReceiver()
    cfg = _config(corr_id)
    proc = UCorrPacketProcessor(pr, config_getter=lambda: cfg, receive_window=3)
    proc.update_config()
    return proc, pr


def _send(pr, datagrams, ts=10):
    """``datagrams``: one list of correlator fields per datagram (record k -> bin k)."""
    for p, fields in enumerate(datagrams):
        for k, field in enumerate(fields):
            _write_record(pr.buf[p], k, ts=ts, corr_field=field, bin_=k, real=100 * field + k)
        pr.pkt_len[p] = len(fields) * _REC_SIZE
    pr.n_stored = len(datagrams)


def test_decode_subtracts_board_corr_id():
    """A slot-9 board (CORR_ID 8) sends fields 8 and 9; they land in cores 0 and 1."""
    proc, pr = _make_processor(corr_id=8)
    _send(pr, [[8] * N_BINS, [9] * N_BINS])
    proc.process_udp_packets(update_config=False)

    assert proc.n_out == 1
    row = proc.out_rows.start
    assert int(proc.raw_data_count[row]) == 2 * N_BINS
    for k in range(N_BINS):
        assert int(proc.acc_re[row, 0, 0, k, 0]) == 800 + k
        assert int(proc.acc_re[row, 0, 1, k, 0]) == 900 + k
    assert proc.foreign_corr_packets == 0


def test_decode_drops_foreign_corr_fields_with_one_warning():
    """Fields outside CORR_ID + 0..NCORRS-1 are dropped and counted, not indexed."""
    proc, pr = _make_processor(corr_id=8)
    _send(pr, [[8, 7, 8, 10], [9] * N_BINS])
    with pytest.warns(UserWarning, match="CORR_ID 8"):
        proc.process_udp_packets(update_config=False)

    assert proc.foreign_corr_packets == 2
    assert int(proc.raw_data_count[0]) == 2 + N_BINS
    assert int(proc.acc_re[0, 0, 0, 0, 0]) == 800
    assert int(proc.acc_re[0, 0, 0, 1, 0]) == 0  # field 7 dropped
    assert int(proc.acc_re[0, 0, 0, 2, 0]) == 802
    assert int(proc.acc_re[0, 0, 0, 3, 0]) == 0  # field 10 dropped
    for k in range(N_BINS):
        assert int(proc.acc_re[0, 0, 1, k, 0]) == 900 + k


def test_decode_without_corr_id_keeps_core_numbers():
    """Configs without CORR_ID (no slot, CRS) decode fields 0 and 1 as before."""
    proc, pr = _make_processor(corr_id=None)
    _send(pr, [[0] * N_BINS, [1] * N_BINS])
    proc.process_udp_packets(update_config=False)

    assert proc.n_out == 1
    row = proc.out_rows.start
    for k in range(N_BINS):
        assert int(proc.acc_re[row, 0, 0, k, 0]) == k
        assert int(proc.acc_re[row, 0, 1, k, 0]) == 100 + k
    assert proc.foreign_corr_packets == 0


def _array_with_boards(corr_ids):
    """Stand-in array-methods provider whose boards carry UCORR configs with ``corr_ids``."""
    from types import SimpleNamespace

    boards = []
    for corr_id in corr_ids:
        cfg = _config(corr_id)
        cfg.update(CT_LEVEL=0, conj_map=None, READOUT_BINS=(0, 512))
        corr = SimpleNamespace(config=cfg, update_config=lambda cfg=cfg: cfg)
        boards.append(SimpleNamespace(fpga=SimpleNamespace(CORR=corr)))
    class _Array:  # hashable: get_corr_data_config keys its change context on self
        ib = boards
        fpga_array = 'FPGAArray()'
        _corr_data_config = None

    return _Array()


def test_corr_data_config_carries_board_corr_id():
    """The array-wide receiver config must carry the board's CORR_ID to the decoder."""
    from pychfpga.fpga_firmware.chfpga.chfpga_array_methods import chFPGAArrayMethods

    config = chFPGAArrayMethods.get_corr_data_config(_array_with_boards([8]))
    assert config.CORR_ID == 8


def test_corr_data_config_rejects_boards_with_different_corr_ids():
    """One receiver decodes one board's correlator fields; differing CORR_IDs are refused."""
    from pychfpga.fpga_firmware.chfpga.chfpga_array_methods import chFPGAArrayMethods

    with pytest.raises(ValueError, match="CORR_ID"):
        chFPGAArrayMethods.get_corr_data_config(_array_with_boards([0, 1]))
