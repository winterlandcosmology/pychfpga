"""raw_acq REST server must accept the large start/config requests fpga_master sends.

fpga_master posts the full correlator data config, maps included, to raw_acq. For ICE corr16
that body is about 2.15 MiB (conj_map, bin_map, prod_map), over aiohttp's default 1 MiB
request limit, so start failed with "413 Request Entity Too Large".
"""
import asyncio
import json
import socket

import aiohttp

from pychfpga.raw_acq.server import RawAcqAsyncRESTServer


def _free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


async def _post_large_body(port):
    server = RawAcqAsyncRESTServer(address='127.0.0.1', port=port)
    try:
        await asyncio.sleep(0.3)  # let the site start
        body = json.dumps({'padding': 'x' * (3 * 2**20)})
        async with aiohttp.ClientSession() as session:
            # 'start' is the POST endpoint fpga_master sends the data config to
            async with session.post(f'http://127.0.0.1:{port}/start', data=body,
                                    headers={'Content-Type': 'application/json'}) as resp:
                return resp.status, await resp.text()
    finally:
        for task in asyncio.all_tasks():
            if task is not asyncio.current_task():
                task.cancel()


def test_a_3_mib_request_is_not_refused_as_too_large():
    status, text = asyncio.run(_post_large_body(_free_port()))
    assert status != 413, text
    assert 'Maximum request body size' not in text
