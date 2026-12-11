"""Thread safety of the board command links (TCPipe and FPGA UDP).

Each test runs a fake board on localhost and uses one link from several threads, and from tasks on the event loop, at
the same time. Every caller reads addresses whose values it can predict, so a reply delivered to the wrong caller is
detected. A control test removes the lock and checks that the fake board does catch the collisions.
"""
import asyncio
import contextlib
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from pychfpga.hardware.interfaces.fpga_mmi import FPGAMmi
from pychfpga.hardware.interfaces.tcpipe import TCPipe, TCPipe_BSB_MMI

N_THREADS = 8
N_ACCESSES = 150
REPLY_DELAY_S = 0.0002  # widens the window in which requests could overlap


def expected_bytes(addr, n):
    """What the fake board returns for a read of `n` bytes at `addr` (before any write)."""
    return bytes((addr + k) & 0xFF for k in range(n))


def bsb_addr(cmd):
    return ((cmd[0] & 0x07) << 16) | (cmd[1] << 8) | cmd[2]


class FakeBoardMemory:
    """Memory behind the fake BSB bus: reads return the written bytes, or expected_bytes() if never written."""

    def __init__(self):
        self.mem = {}

    def read(self, addr, n):
        return bytes(self.mem.get(addr + k, (addr + k) & 0xFF) for k in range(n))

    def write(self, addr, data):
        for k, b in enumerate(data):
            self.mem[addr + k] = b

    def execute(self, cmd):
        """Execute one BSB command. Returns the reply payload (without the sequence byte)."""
        opcode = cmd[0] >> 5
        addr = bsb_addr(cmd)
        if opcode <= 0b011:  # read
            return self.read(addr, 1 << ((cmd[0] >> 3) & 0x03))
        self.write(addr, bytes(cmd[3:]))
        return b''


# ----------------------------------------------------------------------------------------------------------------
# Fake TCPipe board
# ----------------------------------------------------------------------------------------------------------------

class FakeTCPipeBoard:
    """Answers TCPipe RPCs in order on a localhost TCP port, like the board's ARM processor."""

    def __init__(self):
        self.memory = FakeBoardMemory()
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(('127.0.0.1', 0))
        self.server.listen()
        self.port = self.server.getsockname()[1]
        self.protocol_errors = 0
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _recv_exact(self, conn, n):
        buf = b''
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise ConnectionResetError
            buf += chunk
        return buf

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve_conn, args=(conn,), daemon=True).start()

    def _serve_conn(self, conn):
        try:
            while True:
                prefix, rpc_id, n = struct.unpack('<BBH', self._recv_exact(conn, 4))
                payload = self._recv_exact(conn, n)
                if prefix != TCPipe.RPC_PREFIX:
                    self.protocol_errors += 1
                    conn.sendall(b'\xff')
                    continue
                time.sleep(REPLY_DELAY_S)
                if rpc_id == TCPipe.RPC_GET_RPC_FUNCTIONS:
                    conn.sendall(bytes([TCPipe.RPC_BSB_BATCH_WRITE]) + b'bsb_batch_write\x00doc\x00' + b'\x00\x00\x00')
                elif rpc_id == TCPipe.RPC_BSB_WRITE_READ:
                    conn.sendall(b'\x00' + self.memory.execute(payload))
                elif rpc_id == TCPipe.RPC_BSB_BATCH_WRITE:
                    count = int.from_bytes(payload[:2], 'little')
                    pos = 2
                    for _ in range(count):
                        length = int.from_bytes(payload[pos:pos + 2], 'little')
                        self.memory.execute(payload[pos + 2:pos + 2 + length])
                        pos += 2 + length
                    conn.sendall(b'\x00' * (1 + count))
                else:
                    self.protocol_errors += 1
                    conn.sendall(b'\xff')
        except (ConnectionResetError, OSError):
            conn.close()

    def close(self):
        self.server.close()


@pytest.fixture
def tcpipe_board():
    board = FakeTCPipeBoard()
    yield board
    board.close()


def make_tcpipe(board):
    tcpipe = TCPipe('127.0.0.1', board.port, timeout=2)
    return tcpipe, TCPipe_BSB_MMI(tcpipe)


def blocking_reader(mmi, base, n=N_ACCESSES):
    """Read registers whose values are known in advance. Returns the number of wrong replies."""
    wrong = 0
    for i in range(n):
        addr = base + 8 * (i % 16)
        if mmi.read(addr, int, 4) != int.from_bytes(expected_bytes(addr, 4), 'big'):
            wrong += 1
    return wrong


def test_tcpipe_link_shares_one_lock(tcpipe_board):
    tcpipe, mmi = make_tcpipe(tcpipe_board)
    assert mmi.lock is tcpipe.lock


def test_tcpipe_threads_and_event_loop_take_turns(tcpipe_board):
    """Worker threads, blocking calls on the event loop and async RPCs all use the same link at once."""
    tcpipe, mmi = make_tcpipe(tcpipe_board)

    async def main():
        loop = asyncio.get_running_loop()
        # Worker threads, each reading its own address range
        threads = [loop.run_in_executor(pool, blocking_reader, mmi, 0x1000 * (t + 1)) for t in range(N_THREADS)]

        async def loop_task_blocking():
            # Like fpga_master's metrics: blocking reads on the event loop, no lock taken by the caller
            wrong = 0
            for _ in range(20):
                wrong += blocking_reader(mmi, 0x20000, n=10)
                await asyncio.sleep(0)
            return wrong

        async def loop_task_async():
            # Async RPCs on the same link
            wrong = 0
            for i in range(100):
                addr = 0x30000 + 8 * (i % 16)
                cmd = bytes([(0b000 << 5) | (2 << 3) | ((addr >> 16) & 7), (addr >> 8) & 0xFF, addr & 0xFF])
                reply = await tcpipe.bsb_write_read_async(cmd)
                wrong += reply[1:] != expected_bytes(addr, 4)
            return wrong

        results = await asyncio.gather(*threads, loop_task_blocking(), loop_task_async())
        return results

    with ThreadPoolExecutor(N_THREADS) as pool:
        results = asyncio.run(main())
    assert sum(results) == 0
    assert tcpipe_board.protocol_errors == 0


def test_tcpipe_writes_from_threads_all_arrive(tcpipe_board):
    """Writes from several threads, some inside aggregate_commands(), all land, and reads stay correct."""
    tcpipe, mmi = make_tcpipe(tcpipe_board)

    def writer(t):
        base = 0x40000 + 0x100 * t
        values = bytes((t * 31 + k) & 0xFF for k in range(64))
        with mmi.aggregate_commands():
            for k in range(0, 64, 4):
                mmi.write(base + k, values[k:k + 4])
        # Read back after the batch was sent
        return mmi.read(base, 'u1', 64).tobytes() == values

    with ThreadPoolExecutor(N_THREADS) as pool:
        ok = list(pool.map(writer, range(N_THREADS)))
    assert all(ok)
    assert tcpipe_board.protocol_errors == 0


def test_tcpipe_worker_thread_inside_aggregate_block_does_not_deadlock(tcpipe_board):
    """chFPGA.open_async() waits for a worker thread (IRIG-B setup) inside an aggregate_commands() block."""
    tcpipe, mmi = make_tcpipe(tcpipe_board)

    async def main():
        with mmi.aggregate_commands():
            mmi.write(0x50000, b'\x01\x02\x03\x04')  # queued by this thread
            # Another thread writes and reads while this thread's batch is open
            value = await asyncio.wait_for(
                asyncio.to_thread(lambda: (mmi.write(0x50010, b'\xaa'), mmi.read(0x50000, 'u1', 4).tobytes())[1]),
                timeout=5)
        return value

    # The worker's access flushes the queued write first, so it reads it back
    assert asyncio.run(main()) == b'\x01\x02\x03\x04'
    assert mmi.read(0x50010, 'u1', 1).tobytes() == b'\xaa'


def test_tcpipe_without_the_lock_collisions_are_detected(tcpipe_board):
    """Control: with the lock replaced by a no-op, the same load produces wrong replies or link errors."""
    tcpipe, mmi = make_tcpipe(tcpipe_board)
    no_lock = contextlib.nullcontext()
    tcpipe.lock = mmi.lock = no_lock

    def reader(base):
        try:
            return blocking_reader(mmi, base)
        except (IOError, OSError, socket.timeout):
            return 1

    with ThreadPoolExecutor(N_THREADS) as pool:
        wrong = sum(pool.map(reader, [0x1000 * (t + 1) for t in range(N_THREADS)]))
    assert wrong > 0


# ----------------------------------------------------------------------------------------------------------------
# Fake FPGA UDP board (ICEboard)
# ----------------------------------------------------------------------------------------------------------------

class FakeUdpFPGA:
    """Answers BSB commands over UDP with a sequence number, like the FPGA's command port."""

    def __init__(self):
        self.memory = FakeBoardMemory()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        self.seq = 0
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                cmd, addr = self.sock.recvfrom(4096)
            except OSError:
                return
            self.seq = (self.seq + 1) & 0xFF
            time.sleep(REPLY_DELAY_S)
            self.sock.sendto(bytes([self.seq]) + self.memory.execute(cmd), addr)

    def close(self):
        self.sock.close()


@pytest.fixture
def udp_fpga():
    fpga = FakeUdpFPGA()
    yield fpga
    fpga.close()


def make_fpga_mmi(fpga):
    mmi = FPGAMmi(fpga_ip_addr='127.0.0.1', fpga_port_number=fpga.port, interface_ip_addr='127.0.0.1',
                  local_port_number=0, udp_retries=2, timeout=0.5)
    mmi.open()
    return mmi


def test_udp_threads_and_event_loop_take_turns(udp_fpga):
    mmi = make_fpga_mmi(udp_fpga)

    async def main():
        loop = asyncio.get_running_loop()
        threads = [loop.run_in_executor(pool, blocking_reader, mmi, 0x1000 * (t + 1)) for t in range(N_THREADS)]

        async def loop_task():
            wrong = 0
            for _ in range(20):
                wrong += blocking_reader(mmi, 0x20000, n=10)
                await asyncio.sleep(0)
            return wrong

        return await asyncio.gather(*threads, loop_task())

    with ThreadPoolExecutor(N_THREADS) as pool:
        results = asyncio.run(main())
    assert sum(results) == 0
    assert mmi.error_counter == 0  # no sequence mismatch, no retry
    mmi.close()


def test_udp_reads_of_numpy_arrays_are_not_mixed(udp_fpga):
    """Arrays read through the shared reply buffer must belong to their caller."""
    mmi = make_fpga_mmi(udp_fpga)

    def reader(t):
        addr = 0x2000 * (t + 1)
        expected = np.frombuffer(expected_bytes(addr, 64), dtype='>u4')
        return all(np.array_equal(mmi.read(addr, '>u4', 16), expected) for _ in range(40))

    with ThreadPoolExecutor(N_THREADS) as pool:
        assert all(pool.map(reader, range(N_THREADS)))
    assert mmi.error_counter == 0
    mmi.close()
