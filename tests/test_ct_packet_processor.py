"""Corner-turn packet processor: cookie 0xA2, one packet size, nibble unpack."""

import numpy as np

from pychfpga.common.ct_packet_processor import CTPacketProcessor
from pychfpga.common.state import State

from test_raw_data_processor import (
    DummyPacketReceiver,
    config_getter_from_mapping,
    process_and_get,
)


CT_STREAM_ID = 0x015
CT_HEADER_WORDS = 4
CT_DATA_WORDS = 2
CT_WORDS_PER_PACKET = CT_HEADER_WORDS + CT_DATA_WORDS + 1


def make_ct_processor(n_packets=16, frames_per_burst=1, receive_window=3,
                      words_per_packet=CT_WORDS_PER_PACKET, data_words=CT_DATA_WORDS, **kwargs):
    payload_bytes = 4 * words_per_packet
    state = State(
        stream_ids=(CT_STREAM_ID,),
        frames_per_burst=frames_per_burst,
        bytes_per_frame=payload_bytes,
        bytes_per_subframe=payload_bytes,
        subframes_per_frame=1,
        bytes_per_sample=4,
        samples_per_frame=words_per_packet,
        fft_bins_per_word=1,
        capture_bits_per_word=32,
        target_mode=0,
        source=0,
        header_words=CT_HEADER_WORDS,
        data_words=data_words,
        four_bits=True,
        use_offset_binary=False,
        capture_format=[
            State(
                fmt_is_complex=False,
                fmt_bus_width=32,
                fmt_data_width=32,
                fmt_interleave_factor=1,
                use_offset_encoding=False,
            )
        ],
    )
    if kwargs:
        state.update(**kwargs)
    pr = DummyPacketReceiver(n_packets=n_packets, max_packet_size=payload_bytes + 64)
    processor = CTPacketProcessor(
        pr, config_getter=config_getter_from_mapping(state), receive_window=receive_window)
    processor.update_config()
    return processor, pr


def write_ct_packet(
        processor, pr, ix, ts, burst_index=0, stream_id=CT_STREAM_ID,
        data_words=(0, 0), pkt_len=None):
    words = np.zeros(CT_WORDS_PER_PACKET, dtype=np.uint32)
    words[0] = (stream_id << 16) | (1 << 12) | (CT_HEADER_WORDS << 8) | 0xCF
    words[3] = int(ts) & 0xFFFFFFFF
    words[CT_HEADER_WORDS:CT_HEADER_WORDS + CT_DATA_WORDS] = np.asarray(data_words, dtype=np.uint32)
    pr.buf[ix, 0] = CTPacketProcessor.PACKET_COOKIE
    pr.buf[ix, 1] = ((burst_index & 0xF) << 4) | ((stream_id >> 8) & 0xF)
    pr.buf[ix, 2] = stream_id & 0xFF
    pr.buf[ix, 3] = 0
    pr.buf[ix, 4:10] = np.frombuffer(int(ts).to_bytes(6, "big"), dtype=np.uint8)
    payload = words.astype(">u4").view(np.uint8)
    pr.buf[ix, 10:10 + payload.size] = payload
    pr.pkt_len[ix] = processor.PACKET_SIZE if pkt_len is None else pkt_len
    pr.n_stored = max(pr.n_stored, ix + 1)


def test_ct_cookie_accepted_and_decoded():
    processor, pr = make_ct_processor()
    assert processor.PACKET_SIZE == 10 + 4 * CT_WORDS_PER_PACKET
    write_ct_packet(processor, pr, 0, ts=100, data_words=(0x7F8801F0, 0x12345678))
    result = process_and_get(processor)
    assert result is not None
    ts, data, counts = result
    assert data.dtype == np.complex64
    assert data.shape == (1, 1, 4 * CT_DATA_WORDS)
    np.testing.assert_array_equal(ts, [100])
    np.testing.assert_array_equal(counts, [[1]])
    expected = np.asarray([
        -1 + 0j, 0 + 1j, -8 - 8j, 7 - 1j,
        7 - 8j, 5 + 6j, 3 + 4j, 1 + 2j,
    ], dtype=np.complex64)
    np.testing.assert_array_equal(data[0, 0], expected)


def test_ct_offset_binary_decode():
    processor, pr = make_ct_processor(use_offset_binary=True)
    write_ct_packet(processor, pr, 0, ts=100, data_words=(0x00F78888, 0))
    _ts, data, _counts = process_and_get(processor)
    expected_first = np.asarray([0 + 0j, 0 + 0j, 7 - 1j, -8 - 8j], dtype=np.complex64)
    np.testing.assert_array_equal(data[0, 0, :4], expected_first)


def test_ct_format32_returns_raw_words():
    processor, pr = make_ct_processor()
    write_ct_packet(processor, pr, 0, ts=100, data_words=(0x7F8801F0, 0x12345678))
    processor.process_udp_packets()
    _ts, data, _counts = processor.get_formatted_data(
        slice(0, processor.n_out), format="32")
    assert data.shape == (1, 1, CT_WORDS_PER_PACKET)
    words = data[0, 0].astype(np.int64) & 0xFFFFFFFF
    assert words[0] & 0xFF == 0xCF
    assert (words[0] >> 8) & 0xF == CT_HEADER_WORDS
    assert (words[0] >> 12) & 0xF == 1
    assert words[0] >> 16 == CT_STREAM_ID
    assert words[4] == 0x7F8801F0
    assert words[5] == 0x12345678
    assert words[6] == 0


def test_ct_burst_split_rows_and_timestamps():
    processor, pr = make_ct_processor(frames_per_burst=2)
    write_ct_packet(processor, pr, 0, ts=100, burst_index=0, data_words=(0x01010101, 0))
    write_ct_packet(processor, pr, 1, ts=100, burst_index=1, data_words=(0x02020202, 0))
    ts, data, counts = process_and_get(processor)
    np.testing.assert_array_equal(ts, [100, 101])
    assert data.shape == (2, 1, 4 * CT_DATA_WORDS)
    np.testing.assert_array_equal(data[0, 0, :4], np.full(4, 0 + 1j, dtype=np.complex64))
    np.testing.assert_array_equal(data[1, 0, :4], np.full(4, 0 + 2j, dtype=np.complex64))
    np.testing.assert_array_equal(counts, [[1], [1]])


def test_ct_wrong_length_dropped():
    processor, pr = make_ct_processor()
    write_ct_packet(processor, pr, 0, ts=100, pkt_len=processor.PACKET_SIZE - 4)
    processor.process_udp_packets()
    assert processor.n_out == 0


# --- shuffle256 geometry (ported from vb/hirax/ct 81153435, rewritten for CTPacketProcessor) ---
#
# A shuffle256 output packet is a 4-word CT header, fpp x 8 bins x 64 data words (each bin is
# 256 channel bytes, 4 per word, LSB first), fpp x 80 flags words (64 data-flags + 16
# frame-flags) when flags are on, and one packet-flags trailer: 597 words at one frame per
# packet with flags (see CTProber.get_packet_geometry and test_ct_prober_config).

S256_DATA_WORDS_PER_FRAME = 8 * 64
S256_FLAG_WORDS_PER_FRAME = 64 + 16


def s256_words_per_packet(fpp, send_flags=True):
    flags = fpp * S256_FLAG_WORDS_PER_FRAME if send_flags else 0
    return CT_HEADER_WORDS + fpp * S256_DATA_WORDS_PER_FRAME + flags + 1


def make_s256_processor(fpp=1, send_flags=True, frames_per_burst=1, **kwargs):
    return make_ct_processor(
        n_packets=8, frames_per_burst=frames_per_burst,
        words_per_packet=s256_words_per_packet(fpp, send_flags),
        data_words=fpp * S256_DATA_WORDS_PER_FRAME, **kwargs)


def write_s256_packet(processor, pr, ix, ts, fpp=1, send_flags=True, burst_index=0, planted=None):
    """Write one shuffle256 packet.

    ``planted`` maps (frame, bin, word) to a data word; all other data words are zero. Every
    flags word is 0xDEADBEEF, so any flags word that leaks into the decode shows up; the trailer
    stays zero.
    """
    wpp = s256_words_per_packet(fpp, send_flags)
    words = np.zeros(wpp, dtype=np.uint32)
    words[0] = (CT_STREAM_ID << 16) | (1 << 12) | (CT_HEADER_WORDS << 8) | 0xCF
    words[3] = int(ts) & 0xFFFFFFFF
    end_of_data = CT_HEADER_WORDS + fpp * S256_DATA_WORDS_PER_FRAME
    data = words[CT_HEADER_WORDS:end_of_data].reshape(fpp, 8, 64)
    for (frame, bin_number, word), value in (planted or {}).items():
        data[frame, bin_number, word] = value
    if send_flags:
        words[end_of_data:wpp - 1] = 0xDEADBEEF
    pr.buf[ix, 0] = CTPacketProcessor.PACKET_COOKIE
    pr.buf[ix, 1] = ((burst_index & 0xF) << 4) | ((CT_STREAM_ID >> 8) & 0xF)
    pr.buf[ix, 2] = CT_STREAM_ID & 0xFF
    pr.buf[ix, 3] = 0
    pr.buf[ix, 4:10] = np.frombuffer(int(ts).to_bytes(6, "big"), dtype=np.uint8)
    payload = words.astype(">u4").view(np.uint8)
    pr.buf[ix, 10:10 + payload.size] = payload
    pr.pkt_len[ix] = processor.PACKET_SIZE
    pr.n_stored = max(pr.n_stored, ix + 1)


def test_s256_decode_one_frame_per_packet():
    """Data words land at bin*256 + word*4 (+byte, LSB first); flags words never leak in."""
    processor, pr = make_s256_processor(fpp=1)
    assert processor.PACKET_SIZE == 10 + 4 * 597
    planted = {
        (0, 0, 0): 0x7F8801F0,
        (0, 0, 63): 0x12345678,
        (0, 7, 63): 0x0000000F,
    }
    write_s256_packet(processor, pr, 0, ts=100, planted=planted)
    ts, data, counts = process_and_get(processor)
    assert data.shape == (1, 1, 2048)
    np.testing.assert_array_equal(ts, [100])
    np.testing.assert_array_equal(counts, [[1]])
    samples = data[0, 0]
    # bin 0, word 0: wire bytes 7F 88 01 F0, channels decode LSB first
    np.testing.assert_array_equal(
        samples[0:4], np.asarray([-1 + 0j, 0 + 1j, -8 - 8j, 7 - 1j], dtype=np.complex64))
    # bin 0, word 63: channels 252..255 of bin 0
    np.testing.assert_array_equal(
        samples[252:256], np.asarray([7 - 8j, 5 + 6j, 3 + 4j, 1 + 2j], dtype=np.complex64))
    # bin 7, word 63: the last 4 samples of the frame
    last = 7 * 256 + 63 * 4
    np.testing.assert_array_equal(
        samples[last:last + 4], np.asarray([0 - 1j, 0, 0, 0], dtype=np.complex64))
    planted_ix = [0, 1, 2, 3, 252, 253, 254, 255, last, last + 1, last + 2, last + 3]
    np.testing.assert_array_equal(np.delete(samples, planted_ix), 0)


def test_s256_decode_two_frames_per_packet_ignores_flags():
    """With two frames per packet and flags on, frame 1 starts at sample 2048."""
    processor, pr = make_s256_processor(fpp=2)
    assert processor.PACKET_SIZE == 10 + 4 * 1189
    write_s256_packet(processor, pr, 0, ts=100, fpp=2, planted={(1, 2, 5): 0x000000F7})
    _ts, data, _counts = process_and_get(processor)
    assert data.shape == (1, 1, 4096)
    samples = data[0, 0]
    ix = 2048 + 2 * 256 + 5 * 4
    np.testing.assert_array_equal(samples[ix], np.complex64(-1 + 7j))
    np.testing.assert_array_equal(np.delete(samples, [ix]), 0)


def test_s256_decode_without_flags():
    """Flags off (517 words): the data still decodes from the same place."""
    processor, pr = make_s256_processor(fpp=1, send_flags=False)
    assert processor.PACKET_SIZE == 10 + 4 * 517
    write_s256_packet(processor, pr, 0, ts=100, send_flags=False, planted={(0, 7, 63): 0x0000000F})
    _ts, data, _counts = process_and_get(processor)
    np.testing.assert_array_equal(data[0, 0, 7 * 256 + 63 * 4], np.complex64(0 - 1j))


def test_s256_offset_binary():
    """The offset-binary XOR applies at the shuffle256 geometry too."""
    processor, pr = make_s256_processor(fpp=1, use_offset_binary=True)
    # byte 0x88 ^ 0x88 = 0x00 -> 0+0j; byte 0x00 ^ 0x88 = 0x88 -> -8-8j
    write_s256_packet(processor, pr, 0, ts=100, planted={(0, 0, 0): 0x00000088})
    _ts, data, _counts = process_and_get(processor)
    np.testing.assert_array_equal(data[0, 0, 0], np.complex64(0))
    np.testing.assert_array_equal(data[0, 0, 1:4], np.full(3, -8 - 8j, np.complex64))


def test_s256_burst_split():
    """A two-packet shuffle256 burst gives one row per packet, with consecutive timestamps."""
    processor, pr = make_s256_processor(fpp=1, frames_per_burst=2)
    write_s256_packet(processor, pr, 0, ts=100, burst_index=0, planted={(0, 0, 0): 0x01010101})
    write_s256_packet(processor, pr, 1, ts=100, burst_index=1, planted={(0, 0, 0): 0x02020202})
    ts, data, counts = process_and_get(processor)
    np.testing.assert_array_equal(ts, [100, 101])
    assert data.shape == (2, 1, 2048)
    np.testing.assert_array_equal(data[0, 0, :4], np.full(4, 0 + 1j, np.complex64))
    np.testing.assert_array_equal(data[1, 0, :4], np.full(4, 0 + 2j, np.complex64))
    np.testing.assert_array_equal(counts, [[1], [1]])
