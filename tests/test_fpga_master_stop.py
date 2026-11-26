"""FPGAMaster.stop() completes from 'on' (ported from vb/hirax/ct a116191a)."""
import asyncio
import logging

from wtl.namespace import NameSpace

import pychfpga.fpga_master as fpga_master_mod


class _FakeStoppedRawHDF5Server:
    async def stop_raw_hdf5(self):
        raise RuntimeError("HDF5 dataWriter is not running. Cannot stop it.")


class _FakeRawHDF5Server:
    def __init__(self):
        self.stop_calls = 0

    async def stop_raw_hdf5(self):
        self.stop_calls += 1


def _running_master(monkeypatch, raw_acq):
    monkeypatch.setattr(fpga_master_mod, "reap_cached_sockets", lambda: None)
    # object.__new__, not FPGAMaster(): the constructor configures logging (dictConfig), which
    # disables the loggers other tests have already created.
    fm = object.__new__(fpga_master_mod.FPGAMaster)
    fm.log = logging.getLogger("test_fpga_master_stop")
    fm.config = None
    fm.start_time = None
    fm.state = "on"
    fm.logging_handlers = {}
    fm.raw_acq = raw_acq
    fm.gain_hdf5 = None
    return fm


def test_stop_allows_missing_iceboard_callback(monkeypatch):
    """iceboard_cb is never assigned on this branch; stop() raised AttributeError."""
    fm = _running_master(monkeypatch, {})

    asyncio.run(fm.stop())

    assert fm.state == "off"


def test_stop_allows_raw_hdf5_not_running(monkeypatch):
    fm = _running_master(monkeypatch, {"raw_acq0": _FakeStoppedRawHDF5Server()})

    asyncio.run(fm.stop())

    assert fm.state == "off"
    assert fm.raw_acq == {}


def test_stop_skips_raw_hdf5_stop_when_config_duration_is_none(monkeypatch):
    server = _FakeRawHDF5Server()
    fm = _running_master(monkeypatch, {"raw_acq0": server})
    fm.config = NameSpace({"raw_acq": {"common_config": {"hdf5_capture_duration": None}}})

    asyncio.run(fm.stop())

    assert fm.state == "off"
    assert server.stop_calls == 0


def test_stop_still_raises_other_raw_hdf5_errors(monkeypatch):
    class _Broken:
        async def stop_raw_hdf5(self):
            raise RuntimeError("disk full")

    fm = _running_master(monkeypatch, {"raw_acq0": _Broken()})
    try:
        asyncio.run(fm.stop())
    except RuntimeError as e:
        assert "disk full" in str(e)
    else:
        raise AssertionError("an unexpected stop_raw_hdf5 error was swallowed")
