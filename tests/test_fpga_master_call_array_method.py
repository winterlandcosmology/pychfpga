import asyncio
from types import SimpleNamespace

import numpy as np

from pychfpga.fpga_master import FPGAMasterAsyncRESTServer


class _FakeArray:
    def __init__(self):
        self.calls = []

    def get_frequency_map(self, format='l:bb'):
        self.calls.append(('get_frequency_map', format))
        return {'format': format, 'bins': np.arange(3)}

    async def get_gains_async(self, bank=0):
        self.calls.append(('get_gains_async', bank))
        return [bank]

    def _private(self):
        self.calls.append(('_private',))


def _server(fpgas):
    server = object.__new__(FPGAMasterAsyncRESTServer)
    server.fpga_master = SimpleNamespace(fpgas=fpgas)
    return server


def test_calls_a_sync_method_with_kwargs_only():
    fpgas = _FakeArray()

    result = asyncio.run(_server(fpgas).call_fpga_array_method(
        'get_frequency_map', kwargs={'format': 'l:cscb'}))

    assert fpgas.calls == [('get_frequency_map', 'l:cscb')]  # method_name is not forwarded
    assert result == {'format': 'l:cscb', 'bins': [0, 1, 2]}


def test_awaits_an_async_method():
    fpgas = _FakeArray()

    result = asyncio.run(_server(fpgas).call_fpga_array_method('get_gains_async', kwargs={'bank': 1}))

    assert result == [1]
    assert fpgas.calls == [('get_gains_async', 1)]


def test_refuses_private_attributes():
    fpgas = _FakeArray()

    result = asyncio.run(_server(fpgas).call_fpga_array_method('_private'))

    assert 'error' in result
    assert fpgas.calls == []


def test_reports_a_missing_array():
    result = asyncio.run(_server(None).call_fpga_array_method('get_frequency_map'))

    assert result == dict(error='FPGA array is not created yet')


def test_set_funcgen_function_endpoint_calls_set_funcgen():
    """The endpoint kept its name when chFPGA.set_funcgen_function was renamed set_funcgen
    (626d4d3b); it called the removed name and always failed."""
    import logging
    calls = []
    board = SimpleNamespace(set_funcgen=lambda function, **kwargs: calls.append((function, kwargs)),
                            get_id=lambda: (0, 0))
    server = _server(SimpleNamespace(ib=[board]))
    server.fpga_master.state = 'on'
    server.log = logging.getLogger('test_set_funcgen_function')  # not 'test': shared with caplog tests
    server.address, server.port = '', 54321  # used by repr()

    result = asyncio.run(server.set_funcgen_function(function='ab', a=0, b=1))

    assert calls == [('ab', {'a': 0, 'b': 1})]
    assert result.startswith('Function generator function set to ab')
