"""FPGAMaster's final array sync: the fpga.sync_params section is optional.

The merge-branch example_corr16.yaml has no sync_params section, and FPGAMaster.start
raised KeyError('sync_params'). With the section and enable: true it passed the
``enable`` key on to sync_async(), which does not take it.
"""
import asyncio

from wtl.namespace import NameSpace

from pychfpga.fpga_master import FPGAMaster


class _FakeArray:
    def __init__(self):
        self.calls = []

    async def sync_async(self, **kwargs):
        self.calls.append(kwargs)


def _final_sync(fpga_conf):
    fm = FPGAMaster.__new__(FPGAMaster)
    ca = _FakeArray()
    asyncio.run(fm._final_sync_async(ca, NameSpace(fpga_conf)))
    return ca.calls


def test_missing_sync_params_uses_the_default_sync():
    assert _final_sync({}) == [{}]


def test_disabled_sync_params_use_the_default_sync():
    assert _final_sync({'sync_params': {'enable': False, 'delay': 1.99}}) == [{}]


def test_enabled_sync_params_are_passed_without_the_enable_key():
    calls = _final_sync({'sync_params': {'enable': True, 'delay': 1.99, 'check': True}})
    assert calls == [{'delay': 1.99, 'check': True}]
