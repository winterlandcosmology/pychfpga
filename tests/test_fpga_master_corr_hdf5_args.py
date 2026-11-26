"""start_corr_hdf5_capture keeps explicit 0 / [] / False arguments (ported from vb/hirax/ct 095fe4f1).

The docstring says None (or no argument) takes the value from the config; `or` replaced
capture_duration=0 (record until stopped), autocorr_only=False and the others with the config
values as well.
"""
import asyncio
import logging

from wtl.namespace import NameSpace

import pychfpga.fpga_master as fpga_master_mod


class _FakeCorrServer:
    def __init__(self):
        self.calls = []

    async def start_corr_hdf5(self, **kwargs):
        self.calls.append(kwargs)


def _master():
    server = _FakeCorrServer()
    fm = object.__new__(fpga_master_mod.FPGAMaster)  # the constructor reconfigures logging
    fm.log = logging.getLogger("test_fpga_master_corr_hdf5_args")
    fm.config = NameSpace({"fpga": {"firmware_correlator": {
        "enable": True,
        "hdf5_capture_folder": "/tmp/corr",
        "hdf5_capture_filename": "data",
        "hdf5_capture_duration": 60,
        "hdf5_capture_elements_per_file": 8,
        "hdf5_capture_n_inputs": 16,
        "autocorr_only": True,
        "software_integration_period": 250,
    }}})
    fm.raw_acq = {"raw_acq0": server}
    fm.corr_firmware_integration_period = 16384
    fm.frame0_irigb_time = None
    return fm, server


def test_corr_hdf5_capture_preserves_explicit_falsey_overrides():
    fm, server = _master()

    asyncio.run(fm.start_corr_hdf5_capture(
        capture_duration=0, capture_n_inputs=[], autocorr_only=False, capture_elements_per_file=0))

    call, = server.calls
    assert call["capture_duration"] == 0
    assert call["capture_n_inputs"] == []
    assert call["autocorr_only"] is False
    assert call["elements_per_file"] == 0


def test_corr_hdf5_capture_takes_missing_arguments_from_the_config():
    fm, server = _master()

    asyncio.run(fm.start_corr_hdf5_capture())

    call, = server.calls
    assert (call["capture_duration"], call["capture_n_inputs"], call["autocorr_only"],
            call["elements_per_file"]) == (60, 16, True, 8)
