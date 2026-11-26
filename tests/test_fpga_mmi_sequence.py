"""MMI replies and data packets must not be confused (ICE UDP).

Ported from vb/hirax/ct (2179f39f): a delayed reply is waited for instead of flushed, and the
data socket never shares the MMI control port. Adapted to this branch's async
get_data_socket_async.
"""
import asyncio
import logging
import socket
import __main__
from types import SimpleNamespace

import pytest

from pychfpga.fpga_firmware.chfpga import chfpga as chfpga_module
from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA
from pychfpga.hardware.interfaces.fpga_mmi import FPGAMmi


class FakeUDP:
    TimeoutException = socket.timeout

    def __init__(self, replies):
        self.replies = iter(replies)
        self.sent = []
        self.timeout = 0.5

    def send(self, data):
        self.sent.append(data)

    def recv(self):
        reply = next(self.replies)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def get_timeout(self):
        return self.timeout

    def set_timeout(self, timeout):
        self.timeout = timeout


def test_send_command_waits_for_matching_reply_after_stale_packet():
    mmi = FPGAMmi("10.10.3.103", 41000)
    mmi.send_counter = 0xCF
    mmi.udp = FakeUDP([
        bytes([0xCF, 0x00]),  # stale: the reply to the previous command, or a data packet
        bytes([0xD0, 0x42]),
    ])

    result = mmi._send_command(b"\x41\x06\x00", expected_reply_length=1, retry=1)

    assert result == b"\x42"
    assert mmi.udp.sent == [b"\x41\x06\x00"]  # not resent
    assert mmi.recv_counter == 2


def test_send_command_resynchronizes_only_when_no_matching_reply_arrives():
    mmi = FPGAMmi("10.10.3.103", 41000)
    mmi.send_counter = 0x10
    mmi.udp = FakeUDP([bytes([0x05, 0x00]), socket.timeout(), bytes([0x06, 0x42])])

    result = mmi._send_command(b"\x41\x06\x00", expected_reply_length=1, retry=2, resync=True)

    assert result == b"\x42"
    assert len(mmi.udp.sent) == 2  # resent once, after the timeout, from the resynchronised count


class FakeBoard:
    interface_ip_addr = "127.0.0.1"
    logger = logging.getLogger(__name__)
    _data_socket = None
    UDP_DATA_RCVBUF = 2**20
    BSB_TRANSPORT = "udp"
    BSB_TRANSPORT_UDP = "udp"

    def __init__(self, control_port, programmed_port=None):
        self.local_control_port_number = control_port
        self.programmed_port = control_port if programmed_port is None else programmed_port
        self.data_socket = None

    async def get_local_data_port_number_async(self):
        return self.programmed_port

    async def set_data_socket_async(self, sock, force=False):
        self.data_socket = sock


class FakeSocket:
    def __init__(self, *args):
        self.address = None

    def setsockopt(self, *args):
        pass

    def getsockopt(self, *args):
        return 2**20

    def bind(self, address):
        ip_addr, port = address
        self.address = (ip_addr, port or 50000)

    def getsockname(self):
        return self.address

    def close(self):
        pass


@pytest.fixture
def fake_sockets(monkeypatch):
    monkeypatch.setattr(chfpga_module, "socket", SimpleNamespace(
        socket=FakeSocket, AF_INET=socket.AF_INET, SOCK_DGRAM=socket.SOCK_DGRAM,
        SOL_SOCKET=socket.SOL_SOCKET, SO_RCVBUF=socket.SO_RCVBUF))
    previous = getattr(__main__, "__opened_sockets__", None)
    __main__.__opened_sockets__ = {}
    yield
    if previous is None:
        del __main__.__opened_sockets__
    else:
        __main__.__opened_sockets__ = previous


def test_stale_programmed_data_port_equal_to_the_mmi_port_is_not_reused(fake_sockets):
    """port_number=None reads the FPGA's programmed destination, which may be a stale MMI port."""
    board = FakeBoard(control_port=41000)

    data_socket = asyncio.run(chFPGA.get_data_socket_async(board, port_number=None))

    assert data_socket.getsockname()[1] != 41000
    assert board.data_socket is data_socket


def test_explicit_data_socket_rejects_mmi_control_port(fake_sockets):
    board = FakeBoard(control_port=41000)

    with pytest.raises(ValueError, match="MMI control socket"):
        asyncio.run(chFPGA.get_data_socket_async(board, port_number=41000))
