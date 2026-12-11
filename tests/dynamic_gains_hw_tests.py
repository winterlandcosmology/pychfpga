#!/usr/bin/env python
"""Hardware tests of the synchronized digital gain switching.

Run by hand, on boards that are not used by fpga_master (except `soak`, which talks to a running
fpga_master). Every test raises if something is not as expected.

    python tests/dynamic_gains_hw_tests.py shift   --hwm 'crs 228:1'
    python tests/dynamic_gains_hw_tests.py timing  --hwm 'crs 228:1 244:2 214:3 221:4'
    python tests/dynamic_gains_hw_tests.py threads --hwm 'crs 228:1 244:2 214:3 221:4'
    python tests/dynamic_gains_hw_tests.py frame   --hwm 'crs 228:1 244:2'
    python tests/dynamic_gains_hw_tests.py soak    --updates reference gnss_a gnss_b --hours 6.5
    python tests/dynamic_gains_hw_tests.py soak-scaling --minutes 30 --interval 20

The functions can also be used from a notebook, with an existing FPGAArray.
"""
import argparse
import asyncio
import hashlib
import logging
import time

import numpy as np

from pychfpga.fpga_firmware.chfpga.f_engine.scaler import quantize_theoretical_gains


def make_gains(ca, value):
    nbins = ca.ib[0].NUMBER_OF_FREQUENCY_BINS
    return {cid: (np.full(nbins, float(value)), 0) for cid in ca.get_channel_ids()}


async def check_bank_shift(ca):
    """The left shift of a bank must not affect the other bank."""
    for ib in ca.ib:
        for ch in ib.get_channelizers():
            s = ch.SCALER
            old = [s.get_shift_left(b) for b in (0, 1)]
            try:
                for v0, v1 in ((3, 17), (17, 3), (0, 31), (31, 0)):
                    s.set_shift_left(0, v0)
                    s.set_shift_left(1, v1)
                    got = (s.get_shift_left(0), s.get_shift_left(1))
                    if got != (v0, v1):
                        raise RuntimeError(f'{s!r}: wrote shifts {(v0, v1)}, read {got}. The firmware has no shift for each bank.')
            finally:
                for b in (0, 1):
                    s.set_shift_left(b, old[b])
    print('OK: both banks have their own shift register on all channels')


async def check_timing(ca, trials=3):
    """Time the write and read back of a full set of gains: all boards at once, then one board at a time.

    Also checks that the gains read back are the quantized gains, and times arming and cancelling a switch.
    """
    rng = np.random.default_rng(0)
    nbins = ca.ib[0].NUMBER_OF_FREQUENCY_BINS
    bank = (await ca.get_common_gain_bank_async()) ^ 1
    g = np.exp(rng.uniform(np.log(1e7), np.log(4e9), nbins))
    q = quantize_theoretical_gains(g)
    gains = {cid: (g, 0) for cid in ca.get_channel_ids()}
    methods = ca.set_gains_async.__self__  # the object behind the array's gain methods
    cls = type(methods)
    old_limit = cls.MAX_PARALLEL_BOARDS
    print(f'{len(ca.ib)} boards, {len(gains)} channels, {nbins} bins')
    print('boards at once | write mean/max [s] | read back mean/max [s]')
    try:
        for limit in (None, 1):
            cls.MAX_PARALLEL_BOARDS = limit
            w, r = [], []
            for _ in range(trials):
                t0 = time.time()
                await ca.set_gains_async(gains, bank=bank, when=None)
                w.append(time.time() - t0)
                t0 = time.time()
                actual = await ca.read_gain_bank_async(bank)
                r.append(time.time() - t0)
                bad = [cid for cid, a in actual.items() if not np.array_equal(a, q)]
                if bad:
                    raise RuntimeError(f'Gains read back from channels {bad} differ from quantize_theoretical_gains()')
            label = 'all' if limit is None else str(limit)
            print(f'{label:>14} | {np.mean(w):7.2f} / {max(w):7.2f}  | {np.mean(r):7.2f} / {max(r):7.2f}')
    finally:
        cls.MAX_PARALLEL_BOARDS = old_limit
    t0 = time.time()
    await ca.switch_gains_async(bank=bank, when=await ca.ib[0].get_frame_number48_async() + int(600 * ca.ib[0].FRAME_RATE))
    t1 = time.time()
    await ca.cancel_gain_switch_async()
    print(f'Arming {len(ca.ib)} boards took {t1 - t0:.2f} s (must be well under ARM_MARGIN_S = {methods.ARM_MARGIN_S} s), '
          f'cancelling took {time.time() - t1:.2f} s')
    print('OK: gains read back as written')


class _LinkErrorLog(logging.Handler):
    """Collects warnings and errors that point to a confused command link."""
    PATTERNS = ('RPC', 'BSB', 'timed out', 'Unexpected number of reply bytes', 'Invalid sequence number',
                'Resynchronizing', 'discarded', 'Error getting FPGA')

    def __init__(self):
        super().__init__(logging.WARNING)
        self.records = []

    def emit(self, record):
        msg = record.getMessage()
        if any(p in msg for p in self.PATTERNS):
            self.records.append(msg)


async def check_threads(ca, rounds=10):
    """Write and read back gains on all boards at once while the FPGA metrics read the same boards.

    This is what fpga_master does when a switch is scheduled: the metrics run on the event loop without any lock,
    and the gain write and read back run in worker threads. With the link lock, the metrics and the gains take
    turns on each board's link: no wrong reply, no link error, and the gains read back as written.
    """
    from wtl.metrics import Metrics
    errors = _LinkErrorLog()
    logging.getLogger().addHandler(errors)
    rng = np.random.default_rng(1)
    nbins = ca.ib[0].NUMBER_OF_FREQUENCY_BINS
    bank = (await ca.get_common_gain_bank_async()) ^ 1
    done = False
    counts = dict(metrics=0, frames=0)

    async def metrics_loop():
        while not done:
            await ca.get_fpga_metrics_async(Metrics(), reset=False)
            counts['metrics'] += 1
            await asyncio.sleep(0)

    async def frame_loop():
        last = 0
        while not done:
            f = await ca.ib[0].get_frame_number48_async()
            if f < last:
                raise RuntimeError(f'The frame number went backwards: {last} then {f}')
            last = f
            counts['frames'] += 1
            await asyncio.sleep(0.01)

    background = [asyncio.create_task(metrics_loop()), asyncio.create_task(frame_loop())]
    try:
        t0 = time.time()
        for k in range(rounds):
            g = np.exp(rng.uniform(np.log(1e7), np.log(4e9), nbins))
            q = quantize_theoretical_gains(g)
            await ca.set_gains_async({cid: (g, 0) for cid in ca.get_channel_ids()}, bank=bank, when=None)
            actual = await ca.read_gain_bank_async(bank)
            bad = [cid for cid, a in actual.items() if not np.array_equal(a, q)]
            if bad:
                raise RuntimeError(f'Round {k}: gains read back from channels {bad} differ from those written')
            print(f'round {k + 1}/{rounds}: OK ({counts["metrics"]} metrics rounds, {counts["frames"]} frame reads so far)')
            for task in background:
                if task.done():
                    task.result()  # raises the error of a background loop
        elapsed = time.time() - t0
    finally:
        done = True
        await asyncio.gather(*background, return_exceptions=True)
        logging.getLogger().removeHandler(errors)
    if counts['metrics'] < 2:
        raise RuntimeError(f'Only {counts["metrics"]} metrics rounds ran during the test: it did not test anything')
    if errors.records:
        raise RuntimeError(f'{len(errors.records)} link warnings or errors were logged, e.g. {errors.records[:3]}')
    print(f'OK: {rounds} writes and read backs in {elapsed:.1f} s, during {counts["metrics"]} metrics rounds and '
          f'{counts["frames"]} frame reads, with no link error')


async def check_fft_delay(ca):
    """The FFT delay set in the firmware must be the measured one, otherwise frames are misnumbered."""
    for ib in ca.ib:
        for ch in ib.get_channelizers():
            prog, meas = int(ch.FFT.PIPELINE_DELAY), int(ch.FFT.MEASURED_PIPELINE_DELAY)
            if prog != meas:
                raise RuntimeError(f'{ch!r}: FFT delay is set to {prog} but was measured to be {meas}')
    print(f'OK: the FFT delay is {prog} clocks on all channels, as measured')


async def check_exact_frame(ca, receiver, period=0.2, value=4e9, lead=None, send_delay_per_slot=12 * 80):
    """Check the exact frame at which the gains change, on all the channels.

    Switches between large gains and zero gains, so there is no ambiguity. Captures are periodic, so
    the switch is scheduled first on a captured frame (which must use the new gains), and then on the
    frame after a captured frame (which must still use the old gains). Together, they pin the frame.
    The inputs must not be silent.
    """
    rate = ca.ib[0].FRAME_RATE
    await ca.set_channelizers_async(data_source='adc', fft_bypass=False, scaler_bypass=False,
                                    offset_binary_encoding=False, sync=False)
    await ca.start_data_capture_async(period, source='scaler', mode=0, channels=list(range(8)),
                                      data_type='fft_4bit', send_delay_per_slot=send_delay_per_slot)
    await ca.set_gains_async(make_gains(ca, value), bank=0, when='now')
    await ca.sync_async()
    await asyncio.sleep(1)
    await check_fft_delay(ca)

    def capture(flush=False):
        t, d, c = receiver.read_raw_frames(ncap=1, format='16+16', split=True, source=1, flush=flush)
        if np.any(c != c.max()) or c.max() == 0:
            return None  # dropped packets look like zero gains
        return int(np.ravel(t)[-1]), np.any(d.reshape(d.shape[0], -1) != 0, axis=1)

    def good_captures(n):
        out, first = [], True
        for _ in range(20 * n):
            cap = capture(flush=first)
            first = False
            if cap is not None:
                out.append(cap)
            if len(out) == n:
                return out
        raise RuntimeError('Cannot get captures without dropped packets')

    caps = good_captures(8)
    if not all(np.all(nz) for _, nz in caps):
        raise RuntimeError('Some channels have no signal. Increase `value` or connect inputs.')
    ts = np.array([t for t, _ in caps])
    steps = np.diff(ts)
    step = int(np.gcd.reduce(steps))
    if step < 2:
        raise RuntimeError(f'Captures are too close: {ts}')
    print(f'One frame is captured every {step} frames')

    old_nonzero = True
    for offset, expect_new in ((0, True), (1, False), (0, True), (1, False)):
        now = await ca.ib[0].get_frame_number48_async()
        lead_frames = int((lead or 60) * rate)
        captured = int(ts[-1]) + ((now + lead_frames - int(ts[-1])) // step + 1) * step
        frame = captured + offset
        new_value = 0 if old_nonzero else value
        info = await ca.schedule_gains_async(make_gains(ca, new_value), frame)
        first, found = True, None
        while True:
            cap = capture(flush=first)
            first = False
            if cap is None:
                continue
            if cap[0] >= captured:
                found = cap
                break
        if found[0] != captured:
            await asyncio.sleep(1)
            await ca.finish_gain_switch_async()
            raise RuntimeError(f'The capture of frame {captured} was lost. Run the test again.')
        use_new = found[1] == (not old_nonzero)
        if not np.all(use_new == expect_new):
            raise RuntimeError(
                f'Switch scheduled at frame {frame}: frame {captured} was expected to use the {"new" if expect_new else "old"} '
                f'gains, but that is not the case for streams {np.flatnonzero(use_new != expect_new).tolist()}. '
                f'GAIN_SWITCH_FRAME_OFFSET is wrong.')
        await asyncio.sleep(1)
        await ca.finish_gain_switch_async()
        old_nonzero = not old_nonzero
        print(f'OK: switch at frame {frame}: frame {captured} used the {"new" if expect_new else "old"} gains on all channels '
              f'(write took {info["write_time"]:.1f} s, read back {info["read_back_time"]:.1f} s)')
    print('OK: the first frame with the new gains is exactly the requested frame on all channels')


async def soak(host, updates, hours, interval):
    """Cycle between archived sets of gains through a running fpga_master."""
    import aiohttp
    t_end = time.time() + hours * 3600
    k = 0
    async with aiohttp.ClientSession(f'http://{host}') as session:
        async def call(method, endpoint, **kw):
            async with session.request(method, endpoint, json=kw if method == 'POST' else None) as resp:
                reply = await resp.json()
                if resp.status != 200 or (isinstance(reply, dict) and 'error' in reply):
                    raise RuntimeError(f'{endpoint}: HTTP {resp.status}: {reply}')
                return reply
        timing = await call('GET', '/get-frame-time')
        if not timing:
            raise RuntimeError('fpga_master did not return the frame time')
        rate = timing['frame_number'] / (timing['gps_ctime'] - timing['frame0_ctime'])
        st = await call('GET', '/get-gain-switch-status')
        frame = st['frame']
        while time.time() < t_end:
            uid = updates[k % len(updates)]
            frame = max(frame, st['frame']) + int(interval * rate)
            info = await call('POST', '/schedule-gains-with-update-id', update_id=uid, frame=frame)
            print(f'{time.ctime()}: {uid} scheduled at frame {frame} (2**32 * {frame / 2**32:.4f}), write {info["write_time"]:.1f} s')
            while True:
                await asyncio.sleep(5)
                st = await call('GET', '/get-gain-switch-status')
                if st['state'] == 'fault':
                    raise RuntimeError(f'Gain fault: {st["fault"]}')
                if st['state'] == 'idle':
                    break
            if st['active']['update_id'] != uid or not st['consistent']:
                raise RuntimeError(f'Unexpected state after switching to {uid}: {st}')
            k += 1
    print(f'OK: {k} switches')


async def soak_scaling(host, minutes, interval, nbins=8192, lead=12.0):
    """Switch through a running fpga_master with scaling arrays, one switch every `interval` seconds.

    Each switch uses a different array (random factors of 0.5, 1 or 2 over one band of bins) and a label. Checks the
    checksums and the label returned and shown in the status, and that every switch completes without a fault.
    Reports the write and read back times.
    """
    import aiohttp
    t_end = time.time() + minutes * 60
    rng = np.random.default_rng(2)
    write, read = [], []
    k = 0
    async with aiohttp.ClientSession(f'http://{host}') as session:
        async def call(method, endpoint, **kw):
            async with session.request(method, endpoint, json=kw if method == 'POST' else None) as resp:
                reply = await resp.json()
                if resp.status != 200 or (isinstance(reply, dict) and 'error' in reply):
                    raise RuntimeError(f'{endpoint}: HTTP {resp.status}: {reply}')
                return reply
        # Frame rate measured from the frame counter (works without GPS time, e.g. with local sync)
        st0, t0 = await call('GET', '/get-gain-switch-status'), time.time()
        await asyncio.sleep(3)
        st, t1 = await call('GET', '/get-gain-switch-status'), time.time()
        rate = (st['frame'] - st0['frame']) / (t1 - t0)
        print(f'Frame rate: about {rate:.0f} frames/s')
        if st['state'] != 'idle':
            raise RuntimeError(f'fpga_master is not idle: {st["state"]}')
        print(f'Reference gains: {st.get("reference")}')
        frame = st['frame'] + int(lead * rate)
        while time.time() < t_end:
            scale = np.ones(nbins)
            scale[1000:1500] = rng.choice([0.5, 1.0, 2.0])
            label = f'soak {k}'
            frame = max(frame + int(interval * rate), st['frame'] + int(lead * rate))
            info = await call('POST', '/schedule-gains-with-scaling-array', scale=scale.tolist(), frame=frame,
                              label=label)
            checksum = hashlib.sha256(np.ascontiguousarray(scale, dtype='<f8').tobytes()).hexdigest()
            if info['source']['scaling_array_checksum'] != checksum or info['source']['label'] != label:
                raise RuntimeError(f'Unexpected source for {label}: {info["source"]}')
            write.append(info['write_time'])
            read.append(info['read_back_time'])
            print(f'{time.ctime()}: {label} (x{scale[1000]}) at frame {frame}, lead {(frame - info["frame_at_start"]) / rate:.1f} s, '
                  f'write {info["write_time"]:.2f} s, read back {info["read_back_time"]:.2f} s')
            while True:
                await asyncio.sleep(1)
                st = await call('GET', '/get-gain-switch-status')
                if st['state'] == 'fault':
                    raise RuntimeError(f'Gain fault: {st["fault"]}')
                if st['state'] == 'idle':
                    break
            last = st['last_switch']['source']
            if last['label'] != label or last['scaling_array_checksum'] != checksum or not st['consistent']:
                raise RuntimeError(f'Unexpected state after {label}: {st}')
            k += 1
    print(f'OK: {k} switches. Write {np.mean(write):.2f} s mean, {max(write):.2f} s max; '
          f'read back {np.mean(read):.2f} s mean, {max(read):.2f} s max')


async def open_array(hwm, sync_method='irig-b', sync_source='bp_trig'):
    from pychfpga.fpga_array import FPGAArray
    n = len(hwm.split()) - 1
    kw = dict(sync_method=sync_method)
    if sync_source:
        kw['sync_source'] = sync_source
    return await FPGAArray(hwm=hwm, mode='shuffle8', stderr_log_level='warning', prog=2, open=True,
                           ignore_missing_boards=n != 16, **kw)


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('test', choices=('shift', 'timing', 'threads', 'frame', 'soak', 'soak-scaling'))
    p.add_argument('--hwm')
    p.add_argument('--host', default='localhost:54321')
    p.add_argument('--updates', nargs='+')
    p.add_argument('--hours', type=float, default=6.5)
    p.add_argument('--interval', type=float, default=300)
    p.add_argument('--minutes', type=float, default=30, help='duration of soak-scaling')
    p.add_argument('--rounds', type=int, default=10, help='rounds of the threads test')
    p.add_argument('--sync-method', default='irig-b', help="e.g. 'irig-b' or 'local'")
    p.add_argument('--sync-source', default='bp_trig', help="e.g. 'bp_trig'; empty for none")
    a = p.parse_args()
    if a.test == 'soak-scaling':
        return await soak_scaling(a.host, a.minutes, a.interval)
    if a.test == 'soak':
        if not a.updates:
            p.error('--updates is required')
        return await soak(a.host, a.updates, a.hours, a.interval)
    if not a.hwm:
        p.error('--hwm is required')
    ca = await open_array(a.hwm, a.sync_method, a.sync_source)
    await ca.sync_async()
    if a.test == 'shift':
        await check_bank_shift(ca)
    elif a.test == 'timing':
        await check_timing(ca)
    elif a.test == 'threads':
        await check_threads(ca, a.rounds)
    else:
        await check_exact_frame(ca, await ca.get_data_receiver_async())


if __name__ == '__main__':
    asyncio.run(main())
