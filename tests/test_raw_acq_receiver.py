"""raw_acq receiver without a firmware correlator, and reporting of a dead receive thread (no network)."""

import asyncio
import types

import pytest

from pychfpga.raw_acq import receiver as receiver_mod
from pychfpga.raw_acq.receiver import RawAcqReceiver
from pychfpga.raw_acq.server import RawAcqAsyncRESTServer


class FakeRaw:
    def __init__(self):
        self.calls = 0

    def update_config(self):
        pass

    def process_udp_packets(self):
        self.calls += 1

    def stop(self):
        pass


class FakeCorr:
    def __init__(self, recv, config_getter):
        self.config_getter, self.stopped, self.updates = config_getter, False, 0

    def update_config(self):
        if self.config_getter() is None:
            raise AttributeError("'NoneType' object has no attribute 'NCHAN'")  # what the real one does
        self.updates += 1

    def stop(self):
        self.stopped = True


@pytest.fixture
def recv(monkeypatch):
    monkeypatch.setattr(receiver_mod, 'CorrDataProcessor', FakeCorr)
    r = RawAcqReceiver()
    r.processors = {'raw': FakeRaw()}  # as after /start
    return r


@pytest.mark.parametrize('corr', [None, {}])
def test_no_corr_processor_without_corr_config(recv, corr):
    recv.data_config.update_from({'corr': corr}) if corr is not None else recv.update_config({'corr': None})
    recv._sync_corr_processor()
    assert not recv.has_corr_config() and 'corr' not in recv.processors


def test_update_config_without_corr_does_not_raise(recv):
    recv.update_config({'raw': {'source': 1}, 'corr': None})  # what fpga_master sends with a CT bitstream
    assert 'corr' not in recv.processors


def test_corr_processor_follows_the_config(recv):
    recv.update_config({'corr': {'NCHAN': 4}})
    corr = recv.processors['corr']
    assert isinstance(corr, FakeCorr) and corr.updates == 1
    recv.update_config({'corr': None})
    assert 'corr' not in recv.processors and corr.stopped


def test_process_packets_without_corr(recv):
    recv.update_config({'corr': None})
    recv.n_stored, recv.received_packets = 5, 0
    recv.packet_max_processing_time = recv.packet_current_processing_time = 0  # set by start_async
    recv.process_packets()
    assert recv.processors['raw'].calls == 1


def test_no_processors_before_start():
    r = RawAcqReceiver()
    r.update_config({'corr': {'NCHAN': 4}})  # before /start: only stored
    assert r.processors == {}


def test_dead_receive_thread_is_reported(recv, monkeypatch):
    def boom():
        raise AttributeError("'NoneType' object has no attribute 'NCHAN'")
    monkeypatch.setattr(recv, 'receive_packets', boom)
    recv.sockets = ['socket']  # is_running() only checks that the sockets are open
    recv.start_processing_thread()
    recv.data_processing_thread.join(5)

    assert recv.is_running() and not recv.is_receiving()
    assert 'NCHAN' in recv.receive_error

    srv = types.SimpleNamespace(receiver=recv, log=recv.log)
    status = asyncio.run(RawAcqAsyncRESTServer.status.__wrapped__(srv) if hasattr(RawAcqAsyncRESTServer.status, '__wrapped__')
                         else RawAcqAsyncRESTServer.status(srv))
    assert status['started'] is False and status['receiving'] is False and 'NCHAN' in status['error']


def test_corr_endpoints_raise_without_corr(recv):
    srv = types.SimpleNamespace(receiver=recv)
    with pytest.raises(RuntimeError, match='no firmware correlator'):
        RawAcqAsyncRESTServer._corr_processor(srv)
