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
