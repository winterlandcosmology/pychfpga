"""fpga_master's raw_acq update-config must deliver the "raw" data-config section.

RawAcqAsyncRESTClient.update_config posted the config sections as keywords
(post('update-config', **config)); wtl's post() reserves the keyword ``raw`` for "return
the raw response", so the raw section was swallowed and never sent. raw_acq then kept
decoding a new capture mode with the old format (gain calibration on SN0516).
"""
import asyncio
import socket

from pychfpga.raw_acq.client import RawAcqAsyncRESTClient
from pychfpga.raw_acq.server import RawAcqAsyncRESTServer


def _free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


async def _send(port, patch):
    server = RawAcqAsyncRESTServer(address='127.0.0.1', port=port)
    received = []
    server.receiver.update_config = lambda config=None, **kwargs: received.append(
        dict(config or {}, **kwargs))
    try:
        await asyncio.sleep(0.3)  # let the site start
        client = RawAcqAsyncRESTClient(name='raw_acq0', create_server=False,
                                       hostname='127.0.0.1', port=port)
        await client.update_config(patch)
        return received
    finally:
        for task in asyncio.all_tasks():
            if task is not asyncio.current_task():
                task.cancel()


def test_update_config_delivers_the_raw_and_corr_sections():
    patch = {'raw': {'source': 1, 'frames_per_burst': 2}, 'corr': {'CORR_ID': 8}}
    received = asyncio.run(_send(_free_port(), patch))
    assert received == [patch]
