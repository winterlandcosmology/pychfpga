"""One gain calculation at a time, and REST gain runs use the configured parameters.

Ported from vb/hirax/ct f13a0497 (adapted: this branch has no runtime_compute_gains; the lock
sits in compute_gains). A gain calculation switches the raw-data capture to the gain capture
and back; a second calculation, or a set-data-capture request, in the middle of it would leave
the capture in the wrong state. REST compute-gains ran with the method defaults (capture
rate 23, ~43 s per capture) instead of the config's values, and a failed background run was
never logged.
"""
import asyncio
import logging
from types import SimpleNamespace

import pytest
from wtl.namespace import NameSpace

from pychfpga.fpga_master import FPGAMaster, FPGAMasterAsyncRESTServer


def _master():
    master = object.__new__(FPGAMaster)
    master.log = logging.getLogger('test_gain_runtime_safety')
    master._gain_operation_lock = asyncio.Lock()
    return master


def test_a_second_gain_calculation_is_rejected_while_one_runs():
    async def run():
        master = _master()
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_direct_gains(**kwargs):
            assert master._gain_operation_lock.locked()
            started.set()
            await release.wait()
        master.compute_direct_gains = slow_direct_gains

        first = asyncio.create_task(master.compute_gains(targets=None))
        await started.wait()
        with pytest.raises(RuntimeError, match='already in progress'):
            await master.compute_gains(targets=None)
        with pytest.raises(RuntimeError, match='already in progress'):
            await master.compute_gains(targets=None, method='iterative')
        release.set()
        await first
        assert not master._gain_operation_lock.locked()
        await master.compute_gains(targets=None)   # free again afterwards
    asyncio.run(run())


def test_serial_direct_gains_run_as_one_gain_operation():
    master = _master()
    calls = []

    async def direct(**kwargs):
        calls.append(kwargs)
    master.compute_direct_gains = direct
    master.fpgas = SimpleNamespace(ic=[SimpleNamespace(crate_number=0), SimpleNamespace(crate_number=1)])

    asyncio.run(master.serial_compute_gains(capture_rate=10))

    assert len(calls) == 1
    assert calls[0]['serial'] is True
    assert calls[0]['targets'] == [[0, '*', '*'], [1, '*', '*']]
    assert calls[0]['capture_rate'] == 10


def test_serial_iterative_gains_still_run_group_by_group():
    master = _master()
    groups = []

    async def iterative(**kwargs):
        groups.append(kwargs['targets'])
    master.compute_iterative_gains = iterative

    asyncio.run(master.compute_gains(targets=[[0, 1], [0, 2]], method='iterative', serial=True))

    assert groups == [[[0, 1]], [[0, 2]]]


def test_serial_direct_gains_set_up_and_restore_the_capture_once():
    """compute_direct_gains(serial=True): one gain capture phase, one calibration per group."""
    events = []
    master = _master()
    master.config = NameSpace({'fpga': {'raw_data_capture': {'capture_rate': 21}}})
    scaler_config = SimpleNamespace(
        capture_format=SimpleNamespace(fmt_interleave_factor=4, fmt_data_width=24), eight_bit=False)

    class _Board:   # hashable, as get_iceboards() returns a dict
        fpga = SimpleNamespace(
            CAPTURE_TYPE='PROBER', NUMBER_OF_FREQUENCY_BINS=8, _capture_pkt_frames_per_burst=4,
            chan={0: SimpleNamespace(SCALER=SimpleNamespace(update_config=lambda: scaler_config))},
            GPIO=SimpleNamespace(ADC_OR=0, ADC_OV=0))

        def get_id(self):
            return (0, 1)
    board = _Board()

    async def record(name, **kwargs):
        events.append((name, kwargs))
    master.fpgas = SimpleNamespace(get_iceboards=lambda targets, lane_type: {board: [0]}, ib=[board],
                                   set_gains_async=lambda **kw: record('set-gains', **kw))
    master._configure_gain_scaler_capture = lambda **kw: record('gain-capture', **kw)
    master.set_fpga_data_capture = lambda **kw: record('restore-capture', **kw)
    master._collect_gain_calc_server_maps = lambda ib_chans: ({}, {}, None, None, None)
    master.raw_acq = {}   # no server: each group's calibration writes its (empty) gains

    asyncio.run(master.compute_direct_gains(targets=[[0, 1], [0, 2]], serial=True))

    assert [e[0] for e in events] == ['gain-capture', 'set-gains', 'set-gains', 'restore-capture']
    assert events[0][1]['targets'] == events[-1][1]['targets'] == [[0, 1], [0, 2]]
    assert events[-1][1]['capture_rate'] == 21   # the configured rate, not the default 23


def _server(locked=False, compute_gains_config=None):
    server = object.__new__(FPGAMasterAsyncRESTServer)
    server.log = logging.getLogger('test_gain_runtime_safety')
    server.address, server.port = 'localhost', 54321  # used by repr()
    calls = []

    async def compute_gains(**params):
        calls.append(('compute_gains', params))

    async def serial_compute_gains(**params):
        calls.append(('serial_compute_gains', params))

    async def set_fpga_data_capture(**params):
        calls.append(('set_fpga_data_capture', params))

    lock = asyncio.Lock()
    server.fpga_master = SimpleNamespace(
        state='on', fpgas=object(), _gain_operation_lock=lock,
        config=NameSpace({'fpga': {'compute_gains': compute_gains_config or {}}}),
        compute_gains=compute_gains, serial_compute_gains=serial_compute_gains,
        set_fpga_data_capture=set_fpga_data_capture)
    return server, calls


def test_compute_gains_endpoint_uses_the_config_defaults():
    async def run():
        server, calls = _server(compute_gains_config={
            'enable': True, 'capture_rate': 10, 'number_of_fft_averages': 100, 'targets': [['*']]})
        assert await server.compute_gains(capture_rate=12) == dict(message='Gains update in progress')
        await server.compute_gains_future
        return calls
    [(name, params)] = asyncio.run(run())
    assert name == 'compute_gains'
    assert params == dict(enable=True, capture_rate=12, number_of_fft_averages=100, targets=[['*']])


@pytest.mark.parametrize('endpoint', ['compute_gains', 'serial_compute_gains'])
def test_gain_endpoints_return_409_while_a_gain_task_runs(endpoint):
    async def run():
        server, calls = _server()
        server.compute_gains_future = asyncio.get_running_loop().create_future()  # still running
        response = await getattr(server, endpoint)()
        server.compute_gains_future.cancel()
        return response, calls
    response, calls = asyncio.run(run())
    assert response.status == 409 and b'already in progress' in response.body
    assert calls == []


def test_set_data_capture_returns_409_during_a_gain_calculation():
    async def run():
        server, calls = _server()
        async with server.fpga_master._gain_operation_lock:
            busy = await server.set_data_capture(source='adc')
        free = await server.set_data_capture(source='adc')
        return busy, free, calls
    busy, free, calls = asyncio.run(run())
    assert busy.status == 409 and b'gain calculation' in busy.body
    assert free == dict(message='Data capture updated')
    assert calls == [('set_fpga_data_capture', dict(source='adc'))]


def test_a_failed_background_gain_run_is_logged(caplog):
    async def run():
        server, _ = _server()

        async def failing(**params):
            raise RuntimeError('ADC flags remained set')
        server.fpga_master.compute_gains = failing
        await server.compute_gains()
        await asyncio.gather(server.compute_gains_future, return_exceptions=True)
        await asyncio.sleep(0)   # let the done-callback run
    with caplog.at_level(logging.ERROR, logger='test_gain_runtime_safety'):
        asyncio.run(run())
    assert 'background gain calculation failed' in caplog.text
    assert 'ADC flags remained set' in caplog.text
