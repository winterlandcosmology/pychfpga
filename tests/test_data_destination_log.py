"""The data socket setup logs where the FPGA sends capture data (ported from vb/hirax/ct f5ef656d).

A zeroed destination MAC/IP means the firmware sends to the host that last sent a valid MMI
packet (auto-learn); only raw_acq programs an explicit destination. A capture that stays
silent is a network fault in one regime and a destination fault in the other, so each board
logs its regime once per session.
"""
import asyncio
import logging
import sys
import types

import pytest

matplotlib_stub = types.ModuleType("matplotlib")
matplotlib_stub.pyplot = types.ModuleType("matplotlib.pyplot")
sys.modules.setdefault("matplotlib", matplotlib_stub)
sys.modules.setdefault("matplotlib.pyplot", matplotlib_stub.pyplot)

from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA


class _Socket:
    def getsockname(self):
        return ('10.10.0.1', 41000)


def _board(regs, transport=chFPGA.BSB_TRANSPORT_UDP):
    board = chFPGA.__new__(chFPGA)
    board.BSB_TRANSPORT = transport
    board.logger = logging.getLogger("test_data_destination_log")
    board._data_socket = None
    board.get_id = lambda *args, **kwargs: (0, 9)
    ports = []

    async def set_port(port):
        ports.append(port)

    async def read(addr):
        return regs[addr]

    board.set_local_data_port_number_async = set_port
    board.fpga_core_reg_read_async = read
    return board, ports


def _regs(mac=0, ip=0, port=41000):
    return {chFPGA._FPGA_DATA_DEST_MAC_ADDR_LSW_ADDR: mac & 0xFFFFFFFF,
            chFPGA._FPGA_DATA_DEST_MAC_ADDR_MSW_IP_PORT_ADDR: ((mac >> 32) << 16) | port,
            chFPGA._FPGA_DATA_DEST_IP_ADDR_ADDR: ip}


@pytest.mark.parametrize("regs, level, text", [
    (_regs(), logging.INFO, "MAC=00:00:00:00:00:00 IP=0.0.0.0 -> auto-learn"),
    (_regs(mac=0x0242AC110002, ip=0x0A0A0001), logging.INFO,
     "port=41000 MAC=02:42:ac:11:00:02 IP=10.10.0.1 -> explicit"),
    (_regs(ip=0x0A0A0001), logging.WARNING, "INCONSISTENT"),
])
def test_set_data_socket_logs_the_destination_regime(caplog, regs, level, text):
    board, ports = _board(regs)
    with caplog.at_level(logging.INFO, logger="test_data_destination_log"):
        asyncio.run(board.set_data_socket_async(_Socket()))

    assert ports == [41000]
    record, = [r for r in caplog.records if "FPGA data destination" in r.getMessage()]
    assert record.levelno == level
    assert text in record.getMessage()


def test_non_udp_transport_reads_no_destination_registers(caplog):
    board, _ = _board({}, transport=chFPGA.BSB_TRANSPORT_TCPIPE)
    with caplog.at_level(logging.INFO, logger="test_data_destination_log"):
        asyncio.run(board.set_data_socket_async(_Socket()))

    assert any("MAC/IP are managed by the platform" in r.getMessage() for r in caplog.records)
