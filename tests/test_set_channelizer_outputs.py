"""Offline unit tests of chFPGA.set_channelizer_outputs.

Restored from vb/hirax/ct tests/test_ct_lane_id_payload.py (the three
set_channelizer_outputs tests). The lane-ID payload helpers those tests borrowed
are replaced by a fixed pattern that covers every 4+4-bit value.
"""

import numpy as np
import pytest

from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA


def _pattern():
    """data[ch, bin]: every real/imag value in -8..7, different on every channel."""
    ch = np.arange(16)[:, None]
    b = np.arange(1024)[None, :]
    return ((ch + b) % 16 - 8) + 1j * ((3 * ch + 5 * b) % 16 - 8)


def _to_byte(value):
    return ((int(value.real) & 0xF) << 4) | (int(value.imag) & 0xF)


class _FakeBoard:
    def __init__(self, capture_type='PROBER'):
        self.CAPTURE_TYPE = capture_type
        self.calls = []

    def set_channelizer(self, **kwargs):
        self.calls.append(('set_channelizer', kwargs))

    def set_funcgen(self, function, channels, **kwargs):
        self.calls.append(('set_funcgen', function, channels, kwargs))

    def sync(self):
        self.calls.append(('sync',))


@pytest.mark.parametrize('local_sync', [True, False])
def test_set_channelizer_outputs_bypasses_fft_and_scaler_and_writes_the_buffers(local_sync):
    data = _pattern()
    mb = _FakeBoard()

    d = chFPGA.set_channelizer_outputs(mb, data, local_sync=local_sync)

    assert mb.calls[0] == ('set_channelizer', dict(
        fft_bypass=1, scaler_bypass=1, scaler_bypass_data_type=0,
        offset_binary_encoding=False, local_sync=False))
    funcgen_calls = mb.calls[1:17]
    assert [c[:3] for c in funcgen_calls] == [('set_funcgen', 'arb', [ch]) for ch in range(16)]
    for ch, (_, _, _, kwargs) in enumerate(funcgen_calls):
        buf = kwargs['data']
        assert buf.dtype == np.uint8 and buf.size == 2048
        assert kwargs['left_shift'] == 0 and kwargs['right_shift'] == 0
        np.testing.assert_array_equal(buf, d[ch].view(np.uint8))
        # With both bypasses the scaler forwards the top nibble of each sample
        out = (buf[0::2] & 0xF0) | (buf[1::2] >> 4)
        np.testing.assert_array_equal(out, [_to_byte(v) for v in data[ch]])
    assert mb.calls[17:] == ([('sync',)] if local_sync else [])


@pytest.mark.parametrize('data', [
    np.zeros((16, 512), complex),
    np.full((16, 1024), 8 + 0j),
    np.full((16, 1024), -9j),
    np.full((16, 1024), 0.5 + 0j),
])
def test_set_channelizer_outputs_rejects_invalid_data_before_any_write(data):
    mb = _FakeBoard()
    with pytest.raises(ValueError):
        chFPGA.set_channelizer_outputs(mb, data)
    assert mb.calls == []


@pytest.mark.parametrize('capture_type, error, match', [
    ('UCAP', NotImplementedError, 'CRS/UCAP'),
    ('OTHER', RuntimeError, "CAPTURE_TYPE='OTHER'"),
])
def test_set_channelizer_outputs_refuses_non_ice_platforms_before_any_write(capture_type, error, match):
    mb = _FakeBoard(capture_type)
    with pytest.raises(error, match=match):
        chFPGA.set_channelizer_outputs(mb, _pattern())
    assert mb.calls == []
