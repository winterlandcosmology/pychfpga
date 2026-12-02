#!/usr/bin/env python
"""Hardware tests of the synchronized digital gain switching.

Run by hand, on boards that are not used by fpga_master (except `soak`, which talks to a running
fpga_master). Every test raises if something is not as expected.

    python tests/dynamic_gains_hw_tests.py shift  --hwm 'crs 228:1'
    python tests/dynamic_gains_hw_tests.py timing --hwm 'crs 228:1 244:2 214:3 221:4'
    python tests/dynamic_gains_hw_tests.py frame  --hwm 'crs 228:1 244:2'
    python tests/dynamic_gains_hw_tests.py soak   --updates reference gnss_a gnss_b --hours 6.5

The functions can also be used from a notebook, with an existing FPGAArray.
"""
import argparse
import asyncio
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
    """Measure the time needed to write, read back and arm, as a function of the number of boards."""
    boards = list(ca.ib)
    rng = np.random.default_rng(0)
    nbins = boards[0].NUMBER_OF_FREQUENCY_BINS
    bank = (await ca.get_common_gain_bank_async()) ^ 1
    g = np.exp(rng.uniform(np.log(1e7), np.log(4e9), nbins))
    q = quantize_theoretical_gains(g)
    sizes = sorted({n for n in (1, 2, 4, 8, 16, len(boards)) if n <= len(boards)})
    print('boards | write mean/max [s] | read back mean/max [s]')
    for n in sizes:
        w, r = [], []
        for _ in range(trials):
            gains = {ib.get_id(ch): (g, 0) for ib in boards[:n] for ch in ib.chan.keys()}
            t0 = time.time()
            await ca.set_gains_async(gains, bank=bank, when=None)
            w.append(time.time() - t0)
            t0 = time.time()
            for ib in boards[:n]:
                for ch in ib.get_channelizers():
                    if not np.array_equal(ch.SCALER.get_gain_table(bank=bank, use_cache=False), q):
                        raise RuntimeError(f'Gains read back from {ch!r} differ from quantize_theoretical_gains()')
            r.append(time.time() - t0)
        print(f'{n:6d} | {np.mean(w):7.2f} / {max(w):7.2f}  | {np.mean(r):7.2f} / {max(r):7.2f}')
    t0 = time.time()
    await ca.switch_gains_async(bank=bank, when=await ca.ib[0].get_frame_number48_async() + int(600 * ca.ib[0].FRAME_RATE))
    t1 = time.time()
    await ca.cancel_gain_switch_async()
    print(f'Arming {len(boards)} boards took {t1 - t0:.2f} s (must be well under ARM_MARGIN_S = {ca.schedule_gains_async.__self__.ARM_MARGIN_S} s), '
          f'cancelling took {time.time() - t1:.2f} s')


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
            info = await call('POST', '/schedule-gains', update_id=uid, frame=frame)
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


async def open_array(hwm):
    from pychfpga.fpga_array import FPGAArray
    n = len(hwm.split()) - 1
    return await FPGAArray(hwm=hwm, mode='shuffle8', stderr_log_level='warning', sync_method='irig-b',
                           sync_source='bp_trig', prog=2, open=True, ignore_missing_boards=n != 16)


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('test', choices=('shift', 'timing', 'frame', 'soak'))
    p.add_argument('--hwm')
    p.add_argument('--host', default='localhost:54321')
    p.add_argument('--updates', nargs='+')
    p.add_argument('--hours', type=float, default=6.5)
    p.add_argument('--interval', type=float, default=300)
    a = p.parse_args()
    if a.test == 'soak':
        if not a.updates:
            p.error('--updates is required')
        return await soak(a.host, a.updates, a.hours, a.interval)
    if not a.hwm:
        p.error('--hwm is required')
    ca = await open_array(a.hwm)
    await ca.sync_async()
    if a.test == 'shift':
        await check_bank_shift(ca)
    elif a.test == 'timing':
        await check_timing(ca)
    else:
        await check_exact_frame(ca, await ca.get_data_receiver_async())


if __name__ == '__main__':
    asyncio.run(main())
