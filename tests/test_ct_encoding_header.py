"""Corner-turn packet-header encoding flags follow the channelizer settings.

Every crossbar stage labels its packet headers with its own FOUR_BITS and USE_OFFSET_BINARY
registers; in the shuffle modes the CROSSBAR3 header is the one that leaves the board. These tests
check that chFPGA.set_offset_binary_encoding() and the CT engine's set_data_width() program every
stage, and that a channel subset that would mix encodings is rejected before any write.
"""
import logging
from types import SimpleNamespace

import pytest

from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA
from pychfpga.fpga_firmware.chfpga.ct_engine.bct_engine import BCTEngine, WiredCrossbar
from pychfpga.fpga_firmware.chfpga.ct_engine.chan_crossbar import ChanCrossbar
from pychfpga.fpga_firmware.chfpga.ct_engine.shuffle_crossbar import ShuffleCrossbar
from pychfpga.fpga_firmware.chfpga.ct_engine.uct_engine import UCTEngine


class _FakeScaler:
    def __init__(self, offset):
        self.USE_OFFSET_BINARY = int(offset)
        self.writes = []

    def set_offset_binary_encoding(self, offset):
        self.writes.append(offset)
        self.USE_OFFSET_BINARY = int(bool(offset))


def _crossbar(cls, n_bin_sel, four_bits=0, offset=0):
    xbar = object.__new__(cls)
    xbar.BIN_SEL = [SimpleNamespace(FOUR_BITS=four_bits, USE_OFFSET_BINARY=offset)
                    for _ in range(n_bin_sel)]
    return xbar


def _bct(cb1_offset=1, cb3_offset=0):
    """A shuffle-capable BCT engine with the power-on header flags (CB1 1, CB2/CB3 0)."""
    ct = object.__new__(BCTEngine)
    ct.CROSSBAR = _crossbar(ChanCrossbar, 8, four_bits=1, offset=cb1_offset)
    ct.CROSSBAR2 = _crossbar(ShuffleCrossbar, 2, offset=cb3_offset)
    ct.CROSSBAR3 = _crossbar(ShuffleCrossbar, 8, offset=cb3_offset)
    return ct


def _crossbars(ct):
    return (ct.CROSSBAR, ct.CROSSBAR2, ct.CROSSBAR3)


def _firmware(ct, scaler_offsets=(1, 1, 1, 1)):
    fw = object.__new__(chFPGA)
    fw.CORR = None
    fw.CT = ct
    fw.logger = logging.getLogger(__name__)
    fw.default_channels = list(range(len(scaler_offsets)))
    fw.chan = {ch: SimpleNamespace(SCALER=_FakeScaler(off)) for ch, off in enumerate(scaler_offsets)}
    return fw


@pytest.mark.parametrize('offset', [True, False])
def test_offset_binary_sets_scalers_and_every_crossbar_header(offset):
    ct = _bct()
    fw = _firmware(ct, scaler_offsets=(not offset,) * 4)

    fw.set_offset_binary_encoding(offset=offset)

    assert all(fw.chan[ch].SCALER.USE_OFFSET_BINARY == int(offset) for ch in fw.default_channels)
    for xbar in _crossbars(ct):
        assert [bs.USE_OFFSET_BINARY for bs in xbar.BIN_SEL] == [int(offset)] * len(xbar.BIN_SEL)


def test_offset_binary_subset_that_would_mix_is_rejected_before_any_write():
    ct = _bct(cb1_offset=1, cb3_offset=0)
    fw = _firmware(ct, scaler_offsets=(0, 0, 0, 0))

    with pytest.raises(ValueError, match=r"channels \[2, 3\] with the other encoding"):
        fw.set_offset_binary_encoding(offset=True, channels=[0, 1])

    assert all(fw.chan[ch].SCALER.writes == [] for ch in fw.default_channels)
    assert [bs.USE_OFFSET_BINARY for bs in ct.CROSSBAR.BIN_SEL] == [1] * 8
    assert [bs.USE_OFFSET_BINARY for bs in ct.CROSSBAR3.BIN_SEL] == [0] * 8


def test_offset_binary_subset_matching_the_other_channels_is_accepted():
    ct = _bct(cb1_offset=1, cb3_offset=0)
    fw = _firmware(ct, scaler_offsets=(0, 0, 1, 1))

    fw.set_offset_binary_encoding(offset=True, channels=[0, 1])

    assert [fw.chan[ch].SCALER.writes for ch in fw.default_channels] == [[True], [True], [], []]
    for xbar in _crossbars(ct):
        assert all(bs.USE_OFFSET_BINARY == 1 for bs in xbar.BIN_SEL)


def test_data_width_sets_four_bits_on_every_crossbar_header():
    ct = _bct()

    ct.set_data_width(4)
    for xbar in _crossbars(ct):
        assert all(bs.FOUR_BITS == 1 for bs in xbar.BIN_SEL)

    ct.set_data_width(8)
    for xbar in _crossbars(ct):
        assert all(bs.FOUR_BITS == 0 for bs in xbar.BIN_SEL)


def test_single_stage_bct_engine_only_programs_cb1():
    ct = object.__new__(BCTEngine)
    ct.CROSSBAR = _crossbar(ChanCrossbar, 4)
    ct.CROSSBAR2 = None
    ct.CROSSBAR3 = None

    ct.set_offset_binary_encoding(True)
    ct.set_data_width(4)

    assert all(bs.USE_OFFSET_BINARY == 1 and bs.FOUR_BITS == 1 for bs in ct.CROSSBAR.BIN_SEL)


def _wired_bct():
    ct = object.__new__(BCTEngine)
    ct.CROSSBAR = object.__new__(WiredCrossbar)
    ct.CROSSBAR2 = None
    ct.CROSSBAR3 = None
    return ct


@pytest.mark.parametrize('make_ct', [_wired_bct, lambda: object.__new__(UCTEngine)],
                         ids=['bct_wired', 'uct_crs'])
def test_engines_without_header_encoding_field_accept_the_setting(make_ct):
    """The wired crossbar (internal correlator) and the CRS UCT engine carry no encoding flag."""
    fw = _firmware(make_ct(), scaler_offsets=(1, 1))

    fw.set_offset_binary_encoding(offset=False)

    assert all(fw.chan[ch].SCALER.USE_OFFSET_BINARY == 0 for ch in fw.default_channels)
