"""CTProber.update_config must publish what the hardware stamps on the packets.

The corner-turn receiver config (get_ct_data_config) is rebuilt only when a probe config
changes. The hardware writes the live LANE_SEL into stream-id bits 3:0 and sends
BURST_LENGTH + 1 packets per burst, so update_config must publish both; otherwise a live
lane switch or a new burst length leaves the receiver on the old stream id / burst size.
"""

import sys
import types

matplotlib_stub = types.ModuleType("matplotlib")
matplotlib_pyplot_stub = types.ModuleType("matplotlib.pyplot")
matplotlib_stub.pyplot = matplotlib_pyplot_stub
sys.modules.setdefault("matplotlib", matplotlib_stub)
sys.modules.setdefault("matplotlib.pyplot", matplotlib_pyplot_stub)

from pychfpga.common.state import State
from pychfpga.fpga_firmware.chfpga.ct_engine.ct_prober import CTProber


class FakeProbe(CTProber):
    """CTProber with plain attributes instead of registers (no MMI access)."""

    LANE_SEL = 0
    BURST_LENGTH = 0

    def __init__(self, stream_id):
        self.config = State(stream_id=stream_id)

    def get_packet_geometry(self, lane=None):
        return dict(data_words=512, four_bits=True, use_offset_binary=False)


CRATE_SLOT = (1 << 8) | (9 << 4)  # crate 1, slot 9; lane in bits 3:0


def test_stream_id_follows_a_live_lane_switch():
    probe = FakeProbe(CRATE_SLOT | 0)
    probe.update_config()
    probe.config.ack(context="t")

    probe.LANE_SEL = 3
    cfg = probe.update_config()
    assert cfg.stream_id == CRATE_SLOT | 3
    assert cfg.has_changed(context="t")


def test_frames_per_burst_follows_burst_length():
    probe = FakeProbe(CRATE_SLOT)
    probe.BURST_LENGTH = 0
    assert probe.update_config().frames_per_burst == 1
    probe.config.ack(context="t")

    probe.BURST_LENGTH = 2
    cfg = probe.update_config()
    assert cfg.frames_per_burst == 3
    assert cfg.has_changed(context="t")


def test_unchanged_registers_do_not_mark_the_config_changed():
    probe = FakeProbe(CRATE_SLOT | 2)
    probe.LANE_SEL = 2
    probe.update_config()
    probe.config.ack(context="t")

    probe.update_config()
    assert not probe.config.has_changed(context="t")


# --- shuffle256 packet geometry (ported from vb/hirax/ct 81153435) ---
#
# Register values as init_crossbars programs them in mode 'shuffle256'
# (bct_engine.py): CB1 4-bit with flags; CB3 not bypassed, each output gathers
# 8 bins from input lanes 0-7, 8 data words per bin per lane (2 CB2 sublanes x 4
# words), 1 data-flags word per bin per lane and 2 frame-flags words per lane.

class _BinSel:
    def __init__(self, **registers):
        self.__dict__.update(registers)

    def get_selected_bins(self):
        return list(range(0, 1024, 128))  # 8 bins


class _Crossbar:
    def __init__(self, bin_sel):
        self.BIN_SEL = [bin_sel] * 8


class _GeometryProbe(CTProber):
    def __init__(self, fpp, send_flags):
        cb1 = _BinSel(FOUR_BITS=1, USE_OFFSET_BINARY=0, SEND_FLAGS=int(send_flags), BYPASS=0)
        cb3 = _BinSel(BYPASS=0, NUMBER_OF_FRAMES_PER_PACKET=fpp, FIRST_LANE=0, LAST_LANE=7,
                      NUMBER_OF_WORDS_PER_BIN=8, NUMBER_OF_DATA_FLAGS_WORDS_PER_BIN=1,
                      NUMBER_OF_FRAME_FLAGS_WORDS_PER_FRAME=2)
        self.fpga = types.SimpleNamespace(
            CT=types.SimpleNamespace(CROSSBAR=_Crossbar(cb1), CROSSBAR3=_Crossbar(cb3)))


def test_shuffle256_packet_sizes():
    """The CB3-derived geometry gives the documented shuffle256 packet sizes."""
    sizes = {(fpp, flags): _GeometryProbe(fpp, flags).get_packet_geometry(lane=0)
             for fpp in (1, 2) for flags in (True, False)}
    assert {key: g['words_per_packet'] for key, g in sizes.items()} == {
        (1, True): 597, (2, True): 1189, (1, False): 517, (2, False): 1029}
    one_frame = sizes[(1, True)]
    assert one_frame['geometry_source'] == 'CB3'
    assert one_frame['data_words'] == 512
    assert one_frame['flags_words'] == 80
    assert one_frame['channels_per_bin'] == 256
