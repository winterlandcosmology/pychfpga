#!/usr/bin/env python
"""Hardware tests of the thread-safe board links and of the parallel gain write and read back.

The boards must be powered (the PSU is controlled by hand) and not in use by fpga_master or a notebook. The array is
programmed and opened with FPGAArray, with the settings given on the command line: `--hwm` is required, the others
default to a shuffle8 crate with an IRIG-B sync from the backplane. Every check raises if something is wrong.

    HWM='crs 158:1 160:2 155:3 161:4 147:5 238:6 260:7 269:8 272:9 275:10 258:11 227:12 232:13 241:14 229:15 213:16'
    python tests/link_hw_tests.py --hwm "$HWM"                      # all the checks (crate 013)
    python tests/link_hw_tests.py --hwm "$HWM" --checks reads       # only some of them
    python tests/link_hw_tests.py --hwm "$HWM" --prog 0             # boards already programmed: do not reprogram them

Checks:

    known     Read registers whose values are known, one at a time: core cookie (0xBEEFFACE), application cookie
              (0x42), GPIO cookie (0x42). Store the values that are fixed but board specific (FPGA serial number,
              firmware timestamp and CRC, motherboard IPMI info) for the next checks. Check that the link lock is
              shared by the FPGA registers and the other TCPipe requests.
    reads     For `--seconds`: worker threads on every board (`--threads-per-board`) read those registers and make
              non-register TCPipe requests (motherboard IPMI info), while the event loop reads registers without any
              lock, sends async TCPipe requests and reads the frame number. Every reply must be the expected value.
    writes    One worker thread per channel writes random shifts in its own SCALER shift registers, half the time
              batched (`aggregate_commands`), and reads them back, while the event loop keeps reading known
              registers. The shifts are restored afterwards.
    gains     `--rounds` rounds: different random gains on every channel (zeros and a different range per channel),
              written to the inactive bank on all boards at once and read back, while the FPGA metrics and known
              reads run on the event loop. The active bank must not change. Then the write and read back are timed
              with all boards at once and with one board at a time, and a switch is armed and cancelled.

Warnings and errors logged by the link code during the checks (time-outs, resynchronization, bad replies) make the
check fail; those logged while the array opens are only reported. The bitstream upload, which now runs in a worker thread, is exercised when the array is programmed.
"""
import argparse
import asyncio
import contextlib
import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from pychfpga.fpga_firmware.chfpga.f_engine.scaler import quantize_theoretical_gains

CORE_COOKIE = 0xBEEFFACE
APPLICATION_COOKIE = 0x42


class CheckError(RuntimeError):
    pass


# ----------------------------------------------------------------------------------------------------------------
# Link warnings
# ----------------------------------------------------------------------------------------------------------------

class LinkErrorLog(logging.Handler):
    """Collects the warnings and errors that point to a confused command link."""
    PATTERNS = ('RPC', 'BSB', 'TCPipe', 'timed out', 'timeout', 'Unexpected number of reply bytes',
                'Invalid sequence number', 'Resynchroniz', 'discarded', 'Error getting FPGA', 'reply')

    def __init__(self):
        super().__init__(logging.WARNING)
        self.records = []
        self._seen = set()

    def emit(self, record):
        if id(record) in self._seen:  # attached to two loggers
            return
        self._seen.add(id(record))
        msg = record.getMessage()
        if 'interfaces' in record.name or any(p in msg for p in self.PATTERNS):
            self.records.append(f'{record.name}: {msg}')

    @contextlib.contextmanager
    def watch(self, what):
        """Fail `what` if link warnings are logged inside the block."""
        start = len(self.records)
        yield
        new = self.records[start:]
        if new:
            raise CheckError(f'{what}: {len(new)} link warnings or errors were logged, e.g. {new[:3]}')


# ----------------------------------------------------------------------------------------------------------------
# Known values
# ----------------------------------------------------------------------------------------------------------------

def core_reg(name):
    return lambda ib: ib.fpga_core_reg_read(getattr(ib, name))


# Register reads (through the FPGA's BSB bus) and other TCPipe requests (to the board's ARM processor), all blocking
READS = {
    'core cookie': core_reg('FPGA_CORE_FIRMWARE_COOKIE_ADDR'),
    'application cookie': core_reg('FPGA_APPLICATION_FIRMWARE_COOKIE_ADDR'),
    'gpio cookie': lambda ib: ib.mmi.read(ib.mmi._STATUS_BASE_ADDR + ib._GPIO_COOKIE_ADDR, type=int, length=1) & 0x7F,
    'serial number lsw': core_reg('FPGA_SERIAL_NUMBER_LSW_ADDR'),
    'serial number msw': core_reg('FPGA_SERIAL_NUMBER_MSW_ADDR'),
    'firmware timestamp': core_reg('FPGA_FIRMWARE_TIMESTAMP_ADDR'),
    'firmware crc32': core_reg('FPGA_FIRMWARE_CRC32_ADDR'),
}
REQUESTS = {
    'IPMI info (TCPipe request)': lambda ib: ib.mb.tcpipe.get_motherboard_ipmi_info(),
}


def read_serial_number(ib):
    """Two accesses that must come from the same moment: held as one sequence with the link lock."""
    with ib.link_lock():
        return READS['serial number lsw'](ib) | (READS['serial number msw'](ib) << 32)


class Mismatches:
    """Counts the reads, and keeps the first wrong replies."""

    def __init__(self):
        self.lock = threading.Lock()
        self.count = 0
        self.wrong = []

    def check(self, ib, what, got, expected):
        with self.lock:
            self.count += 1
            if got != expected:
                self.wrong.append(f'{ib!r} {what}: got {got!r}, expected {expected!r}')

    def raise_if_wrong(self, what):
        if self.wrong:
            raise CheckError(f'{what}: {len(self.wrong)} wrong replies out of {self.count}, e.g. {self.wrong[:5]}')


async def check_known(ca):
    """Read the known registers one at a time, and store the board-specific values for the other checks."""
    expected = {}
    for ib in ca.ib:
        lock = ib.link_lock()
        if not (lock is ib.mmi.lock is ib.mb.tcpipe.lock):
            raise CheckError(f'{ib!r}: the FPGA registers and the TCPipe requests do not share one link lock')
        values = {what: fn(ib) for what, fn in {**READS, **REQUESTS}.items()}
        values['serial number'] = read_serial_number(ib)
        for what, want in (('core cookie', CORE_COOKIE), ('application cookie', APPLICATION_COOKIE),
                           ('gpio cookie', APPLICATION_COOKIE)):
            if values[what] != want:
                raise CheckError(f'{ib!r}: {what} is 0x{values[what]:X}, expected 0x{want:X}')
        expected[ib] = values
    serials = [v['serial number'] for v in expected.values()]
    if len(set(serials)) != len(serials):
        raise CheckError(f'Two boards report the same FPGA serial number: {[hex(s) for s in serials]}')
    timestamps = {v['firmware timestamp'] for v in expected.values()}
    print(f'OK: cookies as expected on {len(ca.ib)} boards; one link lock per board; FPGA serial numbers all '
          f'different; {len(timestamps)} firmware timestamp(s)')
    return expected


# ----------------------------------------------------------------------------------------------------------------
# Event loop activity used as background load
# ----------------------------------------------------------------------------------------------------------------

class LoopLoad:
    """Event loop tasks that use the boards' links like fpga_master does: no lock taken by the caller.

    - blocking register reads on the event loop, one board after the other;
    - async TCPipe requests (IPMI info) to all boards at once;
    - frame number reads, which must never go backwards;
    - optionally, the FPGA metrics of the whole array.
    """

    def __init__(self, ca, expected, mismatches, metrics=False):
        self.ca, self.expected, self.mismatches, self.metrics = ca, expected, mismatches, metrics
        self.counts = dict(loop_reads=0, async_requests=0, frame_reads=0, metrics_rounds=0)
        self.done = False
        self.tasks = []

    async def blocking_reads(self):
        names = list(READS)
        while not self.done:
            for ib in self.ca.ib:
                what = random.choice(names)
                self.mismatches.check(ib, f'{what} (event loop)', READS[what](ib), self.expected[ib][what])
                self.counts['loop_reads'] += 1
            await asyncio.sleep(0)

    async def async_requests(self):
        what = 'IPMI info (TCPipe request)'
        while not self.done:
            replies = await asyncio.gather(*(ib.mb.tcpipe.get_motherboard_ipmi_info_async() for ib in self.ca.ib))
            for ib, reply in zip(self.ca.ib, replies):
                self.mismatches.check(ib, f'{what} (async)', reply, self.expected[ib][what])
            self.counts['async_requests'] += len(replies)
            await asyncio.sleep(0)

    async def frame_reads(self):
        last = {}
        while not self.done:
            for ib in self.ca.ib:
                f = await ib.get_frame_number48_async()
                if f < last.get(ib, 0):
                    raise CheckError(f'{ib!r}: the frame number went backwards: {last[ib]} then {f}')
                last[ib] = f
                self.counts['frame_reads'] += 1
            await asyncio.sleep(0.01)

    async def metrics_rounds(self):
        from wtl.metrics import Metrics
        while not self.done:
            await self.ca.get_fpga_metrics_async(Metrics(), reset=False)
            self.counts['metrics_rounds'] += 1
            await asyncio.sleep(0)

    def start(self):
        loops = [self.blocking_reads, self.async_requests, self.frame_reads]
        if self.metrics:
            loops.append(self.metrics_rounds)
        self.tasks = [asyncio.create_task(fn()) for fn in loops]
        return self

    def raise_if_failed(self):
        for task in self.tasks:
            if task.done():
                task.result()

    async def stop(self):
        self.done = True
        results = await asyncio.gather(*self.tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, BaseException):
                raise r

    def summary(self):
        return ', '.join(f'{v} {k.replace("_", " ")}' for k, v in self.counts.items() if v)


async def run_threads_with_load(ca, expected, mismatches, workers, n_threads, metrics=False):
    """Run the blocking functions `workers` in worker threads, with the event loop load, and wait for them."""
    load = LoopLoad(ca, expected, mismatches, metrics=metrics).start()
    loop = asyncio.get_running_loop()
    try:
        with ThreadPoolExecutor(n_threads) as pool:
            futures = [loop.run_in_executor(pool, w) for w in workers]
            results = await asyncio.gather(*futures)
        load.raise_if_failed()
    finally:
        await load.stop()
    return results, load


# ----------------------------------------------------------------------------------------------------------------
# Checks
# ----------------------------------------------------------------------------------------------------------------

async def check_reads(ca, expected, seconds, threads_per_board):
    """Worker threads and the event loop read known values from every board at the same time."""
    mismatches = Mismatches()
    deadline = time.monotonic() + seconds
    calls = {**READS, **REQUESTS, 'serial number': read_serial_number}
    names = list(calls)

    def worker(ib, seed):
        rng = random.Random(seed)
        while time.monotonic() < deadline:
            what = rng.choice(names)
            mismatches.check(ib, f'{what} (worker thread)', calls[what](ib), expected[ib][what])

    workers = [lambda ib=ib, k=k: worker(ib, k) for k in range(threads_per_board) for ib in ca.ib]
    t0 = time.time()
    _, load = await run_threads_with_load(ca, expected, mismatches, workers, len(workers))
    mismatches.raise_if_wrong('reads')
    rate = mismatches.count / (time.time() - t0)
    print(f'OK: {mismatches.count} reads and requests in {time.time() - t0:.0f} s ({rate:.0f}/s), from '
          f'{len(workers)} worker threads and the event loop ({load.summary()}); all as expected')


async def check_writes(ca, expected, rounds=200):
    """One worker thread per channel writes and reads back its own SCALER shift registers."""
    mismatches = Mismatches()
    scalers = [(ib, ch.SCALER) for ib in ca.ib for ch in ib.get_channelizers()]
    old = {id(s): (s.get_shift_left(0), s.get_shift_left(1)) for _, s in scalers}
    batched = [0]

    def worker(ib, s, seed):
        rng = random.Random(seed)
        for k in range(rounds):
            v = (rng.randrange(32), rng.randrange(32))
            batch = k % 2 == 1
            with (ib.mmi.aggregate_commands() if batch else contextlib.nullcontext()):
                s.set_shift_left(0, v[0])
                s.set_shift_left(1, v[1])
            if batch:
                with mismatches.lock:
                    batched[0] += 1
            mismatches.check(ib, f'{s!r} shifts ({"batched" if batch else "one at a time"})',
                             (s.get_shift_left(0), s.get_shift_left(1)), v)

    workers = [lambda ib=ib, s=s, k=k: worker(ib, s, k) for k, (ib, s) in enumerate(scalers)]
    t0 = time.time()
    try:
        _, load = await run_threads_with_load(ca, expected, mismatches, workers, len(workers))
    finally:
        for _, s in scalers:
            for bank in (0, 1):
                s.set_shift_left(bank, old[id(s)][bank])
    mismatches.raise_if_wrong('writes')
    print(f'OK: {len(scalers)} worker threads wrote and read back {rounds} pairs of shifts each '
          f'({batched[0]} batched) in {time.time() - t0:.1f} s, during {load.summary()}; all as expected; '
          f'shifts restored')


def random_gains(ca, seed):
    """Different gains on every channel: a different range per channel, 1% zeros, all within the format's range."""
    rng = np.random.default_rng(seed)
    nbins = ca.ib[0].NUMBER_OF_FREQUENCY_BINS
    gains = {}
    for cid in ca.get_channel_ids():
        g = 2.0 ** (rng.uniform(0, 33) + rng.uniform(0, 8, nbins))
        g[rng.random(nbins) < 0.01] = 0
        gains[cid] = g
    return gains


def compare_gains(written, actual, what):
    bad = [cid for cid, g in written.items() if not np.array_equal(actual[cid], quantize_theoretical_gains(g))]
    if bad:
        raise CheckError(f'{what}: the gains read back from channels {bad} are not those written')


async def check_gains(ca, expected, rounds):
    """Parallel gain write and read back of different gains on every channel, with load on the event loop."""
    mismatches = Mismatches()
    active = await ca.get_common_gain_bank_async()
    bank = active ^ 1
    active_before = await ca.read_gain_bank_async(active)
    load = LoopLoad(ca, expected, mismatches, metrics=True).start()
    w, r = [], []
    try:
        for k in range(rounds):
            gains = random_gains(ca, k)
            t0 = time.time()
            await ca.set_gains_async({cid: (g, 0) for cid, g in gains.items()}, bank=bank, when=None)
            t1 = time.time()
            actual = await ca.read_gain_bank_async(bank)
            r.append(time.time() - t1)
            w.append(t1 - t0)
            compare_gains(gains, actual, f'round {k + 1}')
            load.raise_if_failed()
            print(f'  round {k + 1}/{rounds}: OK, write {w[-1]:.2f} s, read back {r[-1]:.2f} s')
    finally:
        await load.stop()
    mismatches.raise_if_wrong('gains (event loop reads)')
    if load.counts['metrics_rounds'] < 2:
        raise CheckError(f'Only {load.counts["metrics_rounds"]} metrics rounds ran during the gain writes')
    if await ca.get_common_gain_bank_async() != active:
        raise CheckError('The active gain bank changed')
    compare_gains({cid: g for cid, g in active_before.items()}, await ca.read_gain_bank_async(active),
                  'active bank')
    print(f'OK: {rounds} rounds of different gains on {len(gains)} channels written to bank {bank} and read back, '
          f'during {load.summary()}; active bank {active} untouched')

    # Timing: all boards at once, then one at a time
    methods = ca.set_gains_async.__self__  # the object behind the array's gain methods
    cls = type(methods)
    old_limit = cls.MAX_PARALLEL_BOARDS
    gains = random_gains(ca, 1000)
    rows = []
    try:
        for limit in (None, 1):
            cls.MAX_PARALLEL_BOARDS = limit
            t0 = time.time()
            await ca.set_gains_async({cid: (g, 0) for cid, g in gains.items()}, bank=bank, when=None)
            t1 = time.time()
            actual = await ca.read_gain_bank_async(bank)
            rows.append(('all' if limit is None else str(limit), t1 - t0, time.time() - t1))
            compare_gains(gains, actual, f'timing with {rows[-1][0]} board(s) at once')
    finally:
        cls.MAX_PARALLEL_BOARDS = old_limit
    print('  boards at once | write [s] | read back [s]')
    for label, tw, tr in rows:
        print(f'  {label:>14} | {tw:9.2f} | {tr:13.2f}')
    print(f'  speed-up: write {rows[1][1] / rows[0][1]:.1f}x, read back {rows[1][2] / rows[0][2]:.1f}x '
          f'({len(ca.ib)} boards)')

    t0 = time.time()
    frame = await ca.ib[0].get_frame_number48_async() + int(600 * ca.ib[0].FRAME_RATE)
    await ca.switch_gains_async(bank=bank, when=frame)
    t1 = time.time()
    await ca.cancel_gain_switch_async()
    if await ca.get_common_gain_bank_async() != active:
        raise CheckError('The active gain bank changed after cancelling the switch')
    print(f'OK: arming {len(ca.ib)} boards took {t1 - t0:.2f} s (must be well under ARM_MARGIN_S = '
          f'{methods.ARM_MARGIN_S} s), cancelling {time.time() - t1:.2f} s')


# ----------------------------------------------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------------------------------------------

def array_params(a):
    """FPGAArray's arguments, from the command line options."""
    return dict(hwm=a.hwm, mode=a.mode, prog=a.prog, sync_method=a.sync_method, sync_source=a.sync_source,
                frames_per_packet=a.frames_per_packet, max_sync_time_difference=a.max_sync_time_difference,
                fpga_ip_addr_fn=a.fpga_ip_addr_fn, ignore_missing_boards=False)


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    checks = ('known', 'reads', 'writes', 'gains')
    p.add_argument('--checks', nargs='+', choices=checks, default=list(checks),
                   help='checks to run (known always runs: the others need its values)')
    p.add_argument('--hwm', required=True, help="hardware map, e.g. 'crs 158:1 160:2 ...' (see above)")
    p.add_argument('--mode', default='shuffle8', help='FPGAArray mode')
    p.add_argument('--prog', type=int, choices=(0, 1, 2), default=2,
                   help='0: do not program, 1: program if needed, 2: always program')
    p.add_argument('--sync-method', default='irig-b', help='FPGAArray sync_method')
    p.add_argument('--sync-source', default='bp_trig', help='FPGAArray sync_source')
    p.add_argument('--frames-per-packet', type=int, default=1)
    p.add_argument('--max-sync-time-difference', type=float, default=200)
    p.add_argument('--fpga-ip-addr-fn', default='(a,b,c+1,d)',
                   help="FPGA IP address from the board's: one of FPGAArray.FPGA_IP_ADDR_FN_TABLE")
    p.add_argument('--seconds', type=float, default=60, help='duration of the reads check')
    p.add_argument('--threads-per-board', type=int, default=4, help='worker threads per board in the reads check')
    p.add_argument('--rounds', type=int, default=5, help='rounds of the gains check')
    a = p.parse_args()

    from pychfpga.fpga_array import FPGAArray
    params = array_params(a)
    print(f'Opening the array: {params}')
    errors = LinkErrorLog()
    for name in ('', 'pychfpga'):
        logging.getLogger(name).addHandler(errors)
    t0 = time.time()
    ca = await FPGAArray(stderr_log_level='warning', **params)
    await ca.sync_async()
    print(f'OK: {len(ca.ib)} boards programmed (prog={params.get("prog")}), opened and synced in '
          f'{time.time() - t0:.0f} s')
    if errors.records:  # discovery can log harmless time-outs, so these are only reported
        print(f'Note: {len(errors.records)} link warnings while opening, e.g. {errors.records[:3]}')
        errors.records.clear()

    with errors.watch('known'):
        expected = await check_known(ca)
    if 'reads' in a.checks:
        with errors.watch('reads'):
            await check_reads(ca, expected, a.seconds, a.threads_per_board)
    if 'writes' in a.checks:
        with errors.watch('writes'):
            await check_writes(ca, expected)
    if 'gains' in a.checks:
        with errors.watch('gains'):
            await check_gains(ca, expected, a.rounds)
    print('All checks passed')


if __name__ == '__main__':
    asyncio.run(main())
