#!/usr/bin/env python
"""
Classes used to run the REST-based server and underlying objects used to
initialize and operate an array of IceBoard used as F (and optionally X)
engines of a radiotelescope.
"""

# Python Standard Library packages
import collections
import collections.abc
import numpy
import os
import re
import traceback
import sys
import time
import json
import functools
import pickle
import datetime
import asyncio

# PyPI packages
import psutil
import aiohttp.web
import numpy as np


# External private packages
from wtl import log
from wtl.rest import AsyncRESTServer, AsyncRESTClient, ClientError # generic REST servers and clients
from wtl.rest import endpoint, run_client
from wtl.namespace import NameSpace, merge_dict
from wtl.config import load_yaml_config
from wtl.metrics import Metrics
try:
    import comet
except ImportError:
    comet = None


# Local imports
from pychfpga import fpga_array
from pychfpga import calculate_gains # Gain computation engine
from pychfpga import digital_gain  # Load/save gains from disk
from pychfpga import __version__
# from ps import PowerSupplyAsyncRESTClient
from pychfpga.raw_acq import RawAcqAsyncRESTClient


def convert_types(val):
    """
    Do the annoying conversion of numpy types to native Python types. Sigh.
    """

    def flatten(x):
        """ Flatten arbitrarily deep nested lists. (inspired from stack overflow)"""
        result = []
        for el in x:
            if hasattr(el, "__iter__") and not isinstance(el, str):
                result.extend(flatten(el))
            else:
                result.append(el)
        return result

    found_complex = False
    if isinstance(val, (list, tuple)):
        if len(val) == 0:
            val = [0]
        #if isinstance(val[0], (list, tuple)):
        val = flatten(val)
        if not isinstance(val[0], str):
            try:
                if val[0].dtype.kind in ('i', 'u', 'f'):
                    val = list(x.item() for x in val)
            except:
                if type(val[0]) == bool:
                    val = list(int(x) for x in val)
                else:
                    val = list(x for x in val)
            for i, val_element in enumerate(val):
                #print val_element
                if isinstance(val_element, complex):
                        val[i] = [val_element.real, val_element.imag]
                        found_complex = True
                if isinstance(val_element, (int,numpy.uint8)):
                        val[i] = float(val_element)
            if found_complex:
                val = flatten(val)
            else:
                val = list(int(x) for x in val)
    else:
        if isinstance(val, bool):
            val = int(val)
        elif isinstance(val, str):
            val = str(val)
        elif isinstance(val, int):
            pass
        elif isinstance(val, float):
            pass
        elif not isinstance(val, str):
            try:
                if val.dtype.kind in ('i', 'u', 'f', 'b'):
                    val = val.item()
            except:
                    # Hopefully already a int/float
                    pass
    return val

def sanitize_for_json(obj):
    """
    Modify an object to make it JSON-compatible. Contents of dicts and
    lists contained in the object are recursively converted.

        - dict-like object with string keys are converted to Python dict
        - dict-like objects with non-string keys are converted into a Python list of (key,value) tuples.
        - list objects are converted into Python list
        - other objects stay the same.

    """
    if isinstance(obj, collections.abc.Mapping) or hasattr(obj, 'items'):
        if not all(isinstance(k, str) for k in obj.keys()):
            return [(k, sanitize_for_json(v)) for k, v in obj.items()]
        else:
            return {str(k): sanitize_for_json(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple)):
        return [sanitize_for_json(v) for v in obj]
    elif isinstance(obj, np.ndarray):
        return sanitize_for_json(obj.tolist())
    elif isinstance(obj, (np.integer, np.floating, np.bool_)):
        return obj.item()
    else:
        return obj


def firmware_config_for_rest(fw_config):
    """JSON-safe firmware config for raw_acq REST start (omit derived corr maps)."""
    config = sanitize_for_json(fw_config)
    corr = config.get("corr")
    if isinstance(corr, dict):
        corr.pop("bin_map", None)
        corr.pop("prod_map", None)
    return config


def reap_cached_sockets():
    import __main__
    logger = log.get_logger(__name__, 'reap_cached_sockets()')
    if hasattr(__main__, '__opened_sockets__'):
        for port, socket in __main__.__opened_sockets__.items():
            logger.debug(f"Closing cached socket on port {port}")
            socket.close()
        del __main__.__opened_sockets__


class FPGAMaster(object):
    """ Object that provide methods to initialize, control, monitor and shutdown a CHIME telescope
    array (or subarray)
    """

    # Define the minimum logging setup to be used until we have properly set-up logging from the config file
    DEFAULT_LOGGING = {
        'handlers': {
            'stderr': {'class': 'logging.StreamHandler', 'level': 'INFO'}
            },
        'loggers': {
            '': {'handlers': ['stderr']}  # root logger

            }
        }

    def __init__(self):

        # Setup logging for all the ch_acq package. This will apply to logs generated by raw_acq, kotekan, fpga_master etc.
        # log.setup_logging(self.DEFAULT_LOGGING)
        log.setup_basic_logging('INFO')
        self.log = log.get_logger(self) # i.e. fpga_master.FPGAMaster
        self.log.debug(f'{self!r}: Creating FPGAMaster instance')
        self.state = 'off'
        self.config = None
        self.start_time = None

        # Configuration manager
        self.comet_manager = None
        self.comet_dataset_hw = None
        self.comet_dataset_fmap = None


        # Remote service provider objects
        self.raw_acq = {} # Raw FPGA data acquisitoin REST clients
        # self.kotekan = None # Kotekan REST clients
        self.fpgas = None # fpga_array object
        self.power_supply_servers = None # power supply REST server

        self.PROGRAM = os.path.realpath(__file__) # absolute path name to this module
        self.startup_time = datetime.datetime.utcnow()

        self.log.info(f"{self!r}: Program {self.PROGRAM}")
        self.log.info(f"{self!r}: Version {__version__}")

        self.gain_calc_metrics = Metrics()
        self.gain_calc_failed = 0  # 1 after a failed runtime gain calculation, until one succeeds
        self.gain_hdf5 = None
        self._gain_operation_lock = asyncio.Lock()


    def __repr__(self):
        return f'{self.__class__.__name__}()'

    def set_config(self, config):
        self.config = NameSpace(config)


    #####################################
    # RAW_ACQ management methods
    #####################################


    def _set_correlator_soft_integ_period(self, software_integration_period):
        """Store software integration period on each board UCORR config for get_receiver_config()."""
        soft = int(software_integration_period or 1)
        for ib in self.fpgas.ib:
            corr = getattr(getattr(ib, 'fpga', None), 'CORR', None)
            if corr is not None and corr.config is not None:
                corr.config.soft_integ_period = soft

    async def start_raw_acq_servers(
            self, initial_capture_config=None, gain_capture=False):
        """ Start raw data acquisition servers and set the FPGAs raw data transmit addresses.

        Requires the FPGAs to be initialized.

        Creates

             self.raw_acq_ports (dict):  List of port entries {port, iceboards)  associated with each RawAcq server.
             self.raw_acq_ibs (dict): lists the iceboards objects associated with each RawAcq server.

        """
        self.log.info(f'{self!r}: Sending configuration to raw_acq servers')

        # Create RawAcq REST clients.
        self.raw_acq = {}
        nodes = self.config.raw_acq.servers or {}

        if not nodes:
            return

        for node_name, node_params in nodes.items():
            self.raw_acq[node_name] = RawAcqAsyncRESTClient(name=node_name, create_server=False, **node_params)

        # Check if server is running
        for raw_acq_server_name, raw_acq_client in self.raw_acq.items():
            present = await raw_acq_client.ping()
            if not present:
                raise RuntimeError(f'{self!r}: raw_acq server {raw_acq_server_name} ({raw_acq_client!r}) is not running')

        conf = self.config.raw_acq
        #print(conf)

        # Create a list of IceBoard objects that correspond to each port entry of
        # each server. Check that an iceboard is not allocated twice while
        # doing that.
        self.raw_acq_ports = {}  # list of ports associated with each receiver
        self.raw_acq_ibs = {}  # iceboard objects associated with each receiver
        self.raw_acq_stream_ids = {} # stream ID that each receiver should expect. This is used by raw_acq to pre-allocate the buffers and create the mapping tables.
        all_ibs = set()  # keeps track of Iceboard objects used so far so we can detect multiple assignments
        for server_name, server_conf in (conf.servers or {}).items():
            self.raw_acq_ports[server_name] = []  # [{'port':port_name, 'iceboards':[ib1, ib2, ]}, ...]
            self.raw_acq_ibs[server_name] = []  # [{'port':port_name, 'iceboards':[ib1, ib2, ]}, ...]
            self.raw_acq_stream_ids[server_name] = []  # [int0, int1, ...]
            for port_config in server_conf.receiver_ports:
                # Get a set of iceboard objects specified in sources for this port
                ibs = self.fpgas.get_iceboards(port_config['sources'])
                # Make sure no iceboard was already assigned
                if not set(ibs).isdisjoint(all_ibs):
                    raise RuntimeError('Some FPGA board(s) are assigned to multiple RawAcq ports. Check your config.')
                all_ibs.update(ibs)
                self.raw_acq_ibs[server_name].extend(ibs)
                # Store the entry
                self.raw_acq_ports[server_name].append(NameSpace(port=port_config['port'], iceboards=ibs))
                for ib in ibs:
                    self.raw_acq_stream_ids[server_name].extend(ib.get_stream_ids())

        if initial_capture_config is not None:
            # Until raw_acq returns the real data targets (set below), send the capture data of
            # the UDP boards to the host's discard port. A freshly programmed FPGA has data port 0,
            # which means 'the source port of the last control packet + 1': often another
            # board's control socket, whose MMI then reads capture packets and aborts the start.
            await asyncio.gather(*[
                ib.set_local_data_port_number_async(9)
                for ibs in self.raw_acq_ibs.values() for ib in ibs
                if getattr(ib, 'BSB_TRANSPORT', None) == getattr(ib, 'BSB_TRANSPORT_UDP', 'udp')])
            await self.start_fpga_raw_data_transmission(
                capture_config=initial_capture_config,
                push_decoder=False,
                sync=False,
                gain_capture=gain_capture)

        # Start each RawAcq server with a port for each assigned iceboard. For each port, we provide
        # the address of the (only) source FPGA board. The server will ping this address back to
        # set-up the switches routing tables and figure out on which interface the data will be
        # arriving. It will then return the addresses (ip_addr, port, mac_addr) to which the data
        # should be sent.

        # Process the server/port list to generate the receiver port parameters
        #
        # If conf.use_fixed_port_numbers=True and the port name is 0 or None, then each board is assigned a fixed receiver port number
        # That info is stored in::
        #
        #   recv_ports[server_name] = [ {'port': port_number, sources: list_of_sources}]
        #
        # and will be passed later to the server to
        # initialize the receiver.
        #
        # [{port_number: [source1, source2 ...]} dictionary
        recv_ports = {}  # list of ports and associated sources to open on each server
        recv_names = {}  # name of the receiver assigned to each server
        for server_name, port_configs in self.raw_acq_ports.items():  # for each raw_acq server
            # Name of the receiver object, which can hande multiple ports.
            recv_names[server_name] = f'{server_name}Recv'
            recv_ports[server_name] = []
            for port_entry in port_configs: # for each port definition entry
                # If port=0 amd we want fixed port number, create an entry for each board with the appropriate numeric port derived from the crate and slot number
                if not port_entry.port and conf.use_fixed_port_numbers:
                    for ib in port_entry.iceboards:
                        (crate, slot) = ib.get_id(default_crate=0, default_slot=0)
                        port_id = 42400 + 100 * crate + slot
                        if getattr(ib, 'BSB_TRANSPORT', None) == getattr(ib, 'BSB_TRANSPORT_UDP', 'udp'):
                            sources = [(ib.hostname, ib.port, ib.port)]
                        else:
                            sources = [(ib.hostname, ib.port)]
                        recv_ports[server_name].append(dict(port=port_id, sources=sources))
                else:
                    # Port number is non-zero, so we ask the receiver to use this exact port
                    port_id = port_entry.port or 0
                    src_addresses = []
                    for ib in port_entry.iceboards:
                        if getattr(ib, 'BSB_TRANSPORT', None) == getattr(ib, 'BSB_TRANSPORT_UDP', 'udp'):
                            src_addresses.append((ib.hostname, ib.port, ib.port))
                        else:
                            src_addresses.append((ib.hostname, ib.port))
                    recv_ports[server_name].append(dict(port=port_id, sources=src_addresses))



        # Receiver configs (validated for every board before any server is started)
        recv_configs = {server_name: self._raw_acq_receiver_config(server_name) for server_name in self.raw_acq}

        # Start the receivers concurrently
        start_results = await asyncio.gather(*[raw_acq_server.start(
                name=recv_names[server_name],
                ports=recv_ports[server_name],
                stream_ids=self.raw_acq_stream_ids[server_name],
                config=recv_configs[server_name],
                comet_broker=conf.common_config.comet_broker.as_dict(),
                jump_thresholds=conf.common_config.jump_thresholds,
                metrics_refresh_time=conf.common_config.metrics_refresh_time,
                adc_rms_refresh_count=conf.common_config.adc_rms_refresh_count,
                data_folder=self.data_folder,
                run_folder=self.run_folder,
                run_name=self.run_name,
                corr_name=self.corr_name,
                no_ping=conf.get('no_ping', False),
                )
            for server_name, raw_acq_server in self.raw_acq.items()])

        # Configure the FPGA transmit addresses based on what the receiver returned
        for server_name, start_result in zip(self.raw_acq.keys(), start_results):  # for each RawAcq server
            # The start command returned the target address to use for each data source as a list in the format
            #    [ ((src_ip, src_port), (if_ip, port, mac)) ...].
            # We convert this to a dict {(src_ip, src_port):(if_ip, port, mac),...} for easy lookup
            targets = {tuple(src_addr): target_addr for src_addr, target_addr in start_result['target_addr']}
            for ib in self.raw_acq_ibs[server_name]:
                    ip_addr, port, eth_addr = targets[(ib.hostname, ib.port)]
                    if (getattr(ib, 'BSB_TRANSPORT', None) == getattr(ib, 'BSB_TRANSPORT_UDP', 'udp')
                            and (not ip_addr or ip_addr == '0.0.0.0' or not eth_addr)):
                        raise RuntimeError(
                            f'{self!r}: raw_acq returned invalid UDP target address for board {ib.get_id()}: '
                            f'{ip_addr}:{port}({eth_addr}). ICE/UDP raw_acq requires raw_acq.no_ping: False '
                            f'so the receiver can discover the interface IP and MAC address.')
                    self.log.info(f'{self!r} Setting data transmission address of board {ib.get_id()} to {ip_addr}:{port}({eth_addr})')
                    await ib.set_udp_data_target_address_async(ip_addr, port, eth_addr)
        # The receiver was created above with metadata from the complete
        # profile configured before startup. PROBER keeps that decoder and
        # geometry for the run; later changes select only source/sub-period.
        self.log.info(f'{self!r}: RawAcq server setup successfully')


    async def start_fpga_raw_data_transmission(
            self,
            capture_rate=None,
            capture_source=None,
            tmux_factor=None,
            sync=False,
            *,
            capture_config=None,
            gain_capture=False,
            push_decoder=True):
        """Configure and start the static FPGA raw-data capture profile.

        PROBER geometry is programmed once. Once active, source and sub-period
        changes must use :meth:`set_fpga_data_capture`; live decoder/profile
        replacement is intentionally unsupported.

        Parameters:

            capture_rate (float): Legacy override for the baseline number of
                capture bursts per second. The profile's ``capture_rate``
                field remains the five-bit sub-period rate code.

            capture_source (str): selects the data source. 'adc':  the data is taken after the function generator (sorry, non
                intuitive). `scaler`: the data is taken after the scaler. Default is 'scaler'.

            tmux_factor (int): Number between 0 and 64.  Raw data transmission is staggered across FPGAs in the array
                with a step size equal to tmux_factor * 524.288 microsec.

            capture_config: Complete YAML capture profile. The legacy arguments
                above override the corresponding profile values when provided.

            gain_capture: Validate and program the platform's gain-capture mode.

            push_decoder: Push the resulting firmware decoder to raw_acq.

        If no arguments are provided, the FPGA will be set to transmit data at the idle rate and from source defined in the config file.

        """
        # Input validation and profile resolution
        profile = capture_config or self.config.fpga.raw_data_capture
        profile = NameSpace(
            profile.as_dict() if hasattr(profile, 'as_dict') else dict(profile))
        if capture_rate is not None:
            profile.baseline_capture_rate = capture_rate
        if capture_source is not None:
            profile.capture_source = capture_source
        if tmux_factor is not None:
            profile.tmux_factor = tmux_factor

        try:
            baseline_capture_rate = float(profile.baseline_capture_rate)
            capture_sub_period = int(profile.capture_rate)
            frames_per_burst = int(profile.get('frames_per_burst', 1))
            capture_tmux_factor = int(profile.tmux_factor)
            ucap_mode = int(profile.get('ucap_mode', 0))
            capture_source_name = str(profile.capture_source)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f'Invalid raw data capture profile: {exc}') from exc
        if baseline_capture_rate < 0:
            raise ValueError('baseline_capture_rate must be non-negative')
        if frames_per_burst < 1:
            raise ValueError('frames_per_burst must be at least one')
        if capture_tmux_factor < 0:
            raise ValueError('tmux_factor must be non-negative')
        if not 0 <= ucap_mode <= 3:
            raise ValueError('ucap_mode must be between zero and three')
        if not 0 <= capture_sub_period <= 31:
            raise ValueError('capture_rate must be between zero and 31')
        if capture_source_name not in ('adc', 'funcgen', 'scaler'):
            raise ValueError(
                f'Unknown raw capture source {capture_source_name!r}')

        iceboards = []
        for ibs in getattr(self, 'raw_acq_ibs', {}).values():
            for ib in ibs:
                if ib not in iceboards:
                    iceboards.append(ib)
        if not iceboards:
            iceboards = list(self.fpgas.ib)

        if gain_capture:
            for ib in iceboards:
                fpga = getattr(ib, 'fpga', ib)
                expected = {
                    'PROBER': 'fft_full',
                    'UCAP': 'fft_2x',
                }.get(fpga.CAPTURE_TYPE)
                if profile.scaler_cap_data_type != expected:
                    raise RuntimeError(
                        f'Gain capture on {fpga.CAPTURE_TYPE} requires '
                        f'scaler_cap_data_type={expected!r}, got '
                        f'{profile.scaler_cap_data_type!r}')
                if (
                        fpga.CAPTURE_TYPE == 'PROBER'
                        and frames_per_burst != 4):
                    raise RuntimeError(
                        'PROBER fft_full gain capture requires '
                        'frames_per_burst=4')
            self._active_gain_capture_rate = capture_sub_period

        for ib in iceboards:
            fpga = getattr(ib, 'fpga', ib)
            if fpga.CAPTURE_TYPE == 'UCAP':
                ucap_output = profile.get('ucap_output', 'corr')
                expected_output = 'cap' if gain_capture else 'corr'
                if ucap_output != expected_output:
                    raise RuntimeError(
                        f'{"Gain" if gain_capture else "Normal"} UCAP capture '
                        f'requires ucap_output={expected_output!r}, got '
                        f'{ucap_output!r}')

        period = (
            1.0 / baseline_capture_rate
            if baseline_capture_rate else 0)
        # Sends are staggered by the board's position within its raw_acq server: the boards
        # of one server share its receive link, whichever crate and slot they are in.
        positions = {
            ib: i for ibs in getattr(self, 'raw_acq_ibs', {}).values()
            for i, ib in enumerate(ibs)} or {ib: i for i, ib in enumerate(iceboards)}
        send_spread = 0  # time for the last-delayed PROBER board to finish sending its burst
        board_send_time = prober_frame_period = 0
        resolved_captures = []
        for ib in iceboards:
            fpga = getattr(ib, 'fpga', ib)
            channels = list(ib.get_channels())
            if not channels:
                raise ValueError(
                    f'No raw capture channels are available on {ib!r}')
            source = capture_source_name
            if fpga.CAPTURE_TYPE == 'UCAP' and source == 'adc':
                source = 'funcgen'
            if fpga.CAPTURE_TYPE == 'PROBER':
                if frames_per_burst > 4:
                    raise ValueError(
                        'PROBER frames_per_burst must be between one and four')
            elif fpga.CAPTURE_TYPE == 'UCAP':
                expected_channels = {0: 8, 1: 4, 2: 2, 3: 1}[ucap_mode]
                if len(channels) != expected_channels:
                    raise ValueError(
                        f'UCAP mode {ucap_mode} requires '
                        f'{expected_channels} channels')
            else:
                raise RuntimeError(
                    f'Unsupported capture engine {fpga.CAPTURE_TYPE!r}')
            ucap_output = profile.get('ucap_output', 'corr')
            send_delay = capture_tmux_factor * positions[ib]
            if send_delay > 0xffff:
                raise ValueError(
                    f'Raw capture send delay {send_delay} exceeds 65535')
            if fpga.CAPTURE_TYPE == 'PROBER':
                board_send_time = len(channels) * frames_per_burst * fpga.chan[channels[0]].PROBER.PACKET_SEND_TIME
                send_spread = max(send_spread, send_delay * 65536 / 125e6 + board_send_time)
                prober_frame_period = fpga.FRAME_PERIOD
            frame_period = getattr(fpga, 'FRAME_PERIOD', None)
            if period and frame_period:
                burst_frames = max(int(period / frame_period), 1)
                burst_frames = max((burst_frames // 4) * 4, 4)
                if burst_frames >= 2**24:
                    raise ValueError(
                        f'Raw capture period on {ib!r} exceeds the 24-bit '
                        'primary-period register')
            resolved_captures.append((
                ib, fpga, channels, source, ucap_output, send_delay))
        # The staggered sends must end before the next capture. The PROBER keeps this geometry
        # when only the source and capture_rate change, so the gain profile must also fit the
        # normal profile's capture_rate. set_fpga_data_capture() checks later rate changes.
        rates = [capture_sub_period] + ([int(self.config.fpga.raw_data_capture.capture_rate)] if gain_capture else [])
        interval = min([2 ** (rate + 1) * prober_frame_period for rate in rates] + [period or float('inf')])
        if send_spread and send_spread >= interval:
            max_tmux = int((interval - board_send_time) / (65536 / 125e6) / max(max(positions.values()), 1))
            raise ValueError(
                f'Staggered raw capture sends (tmux_factor={capture_tmux_factor}) take '
                f'{send_spread * 1000:.1f} ms, longer than the {interval * 1000:.1f} ms between '
                f'captures (capture_rate {rates}, period {period} s): the late boards would skip '
                + (f'captures. The largest tmux_factor that fits is {max_tmux}.' if interval > board_send_time else
                   f'captures. One board alone needs {board_send_time * 1000:.1f} ms: raise capture_rate.'))
        self._raw_capture_send_spread = send_spread

        # Hardware configuration
        for ib, fpga, channels, source, ucap_output, send_delay in (
                resolved_captures):
            self.log.info(
                f'{self!r}: Starting data capture on {ib!r} '
                f'with period={period}, sub_period={capture_sub_period}, '
                f'source={source}, send_delay={send_delay}')

            if gain_capture and fpga.CAPTURE_TYPE == 'PROBER':
                # PROBER_USER_FLAGS is 1 at power-up. It replaces the low nibble of every
                # byte the prober captures from the scaler with the TUSER flags, which
                # corrupts the 24-bit fft_full values the gain calculation measures (RMS
                # ~25x too high, so gains ~25x too low and an all-zero 4-bit output). It
                # only affects the prober's capture FIFO, not the scaler's main 4-bit +
                # flags output to the corner-turn/correlator. Each channel's 4/8-bit mode
                # is passed back unchanged.
                for ch in channels:
                    fpga.set_scaler_eight_bit(
                        scaler_eight_bit=not fpga.chan[ch].SCALER.FOUR_BITS,
                        prober_user_flags=False,
                        channels=[ch])

            if period:
                ib.start_data_capture(
                    period=period,
                    frames_per_burst=frames_per_burst,
                    channels=channels,
                    source=source,
                    data_type=(
                        profile.scaler_cap_data_type
                        if source == 'scaler' else None),
                    sync=False,
                    send_delay=send_delay,
                    mode=ucap_mode)
            else:
                ib.stop_data_capture()
            ib.set_data_capture(
                channels=channels,
                sub_period=capture_sub_period,
                source=source)
            if fpga.CAPTURE_TYPE == 'UCAP':
                fpga.UCAP.select_output(ucap_output)
            await asyncio.sleep(0)

        if push_decoder:
            await self._sync_raw_acq_firmware_config()
        if period and sync:
            sync_params = self.config.fpga.get('sync_params', {})
            if sync_params.get('enable', False):
                self.fpgas.sync(**{k: v for k, v in sync_params.items() if k != 'enable'})
            else:
                self.fpgas.sync()


    async def set_fpga_data_capture(self, targets=None, capture_rate=23, source=None):
        """
        Sets the data source and capture rate for the specified channels. This
        can be called at any time after array initializationand does not
        require sync.


        Parameters:

            targets: channels to be configured. Is processed through ca.get_iceboards()

            capture_rate (int): sets the sub-period capture rate, which is faster than the base capture rate. It corresponds to 2**capture_rate frame.

            source (str): 'adc' or 'scaler'. If None, the config default (`fpga.raw_data_capture.capture_source`) will be used.

        """

        # Input validation and target resolution
        try:
            capture_rate = int(capture_rate)
        except (TypeError, ValueError) as exc:
            raise ValueError('capture_rate must be an integer') from exc
        if not 0 <= capture_rate <= 31:
            raise ValueError('capture_rate must be between zero and 31')

        capture_source = (
            source or self.config.fpga.raw_data_capture.capture_source)
        if capture_source not in ('adc', 'funcgen', 'scaler'):
            raise ValueError(
                f'Unknown raw capture source {capture_source!r}')

        if targets is None:
            ib_chans = [
                (ib, ib.get_channels()) for ib in self.fpgas.ib]
        else:
            ib_chans = list(
                self.fpgas.get_iceboards(
                    targets, lane_type='chan').items())
        if not ib_chans:
            raise ValueError('No FPGA channels matched the capture targets')
        for ib, channels in ib_chans:
            if not channels:
                raise ValueError(f'No capture channels selected on {ib!r}')
            fpga = getattr(ib, 'fpga', ib)
            if fpga.CAPTURE_TYPE not in ('PROBER', 'UCAP'):
                raise RuntimeError(
                    f'Unsupported capture engine {fpga.CAPTURE_TYPE!r}')
        # The staggered sends programmed by start_fpga_raw_data_transmission() must fit
        send_spread = getattr(self, '_raw_capture_send_spread', 0)
        if send_spread and send_spread >= 2 ** (capture_rate + 1) * fpga.FRAME_PERIOD:
            raise ValueError(
                f'capture_rate={capture_rate} captures every '
                f'{2 ** (capture_rate + 1) * fpga.FRAME_PERIOD * 1000:.1f} ms, but the staggered '
                f'raw capture sends take {send_spread * 1000:.1f} ms: the late boards would '
                f'skip captures. Use a larger capture_rate or a smaller tmux_factor.')

        # Hardware configuration
        for ib, channels in ib_chans:
            ib.set_data_capture(
                channels=channels,
                sub_period=capture_rate,
                source=capture_source)
            await asyncio.sleep(0)



    async def set_gains_async(self, gains=None):
        """
        Sets the scaler gains for the target channels and gains values specified in `gains`.


        Parameters:

            gains (dict or list): list describing which channels are involved
            and what gains are applied to them. In the format::

                [ (target, (glin, glog)), ...]

        or::

                { target: (glin, glog), ...}


        """
        if not gains:
            return

        # Convert to a list of tuples if a dict
        if isinstance(gains, dict):
            gains = gains.items() # Py3: This is a dictview

        for target, gain in gains: # format: [ (target, (glin, glog)), ...]
            ib_chans = self.fpgas.get_iceboards([target], lane_type='chan').items()  # Returns [(ib, [chan, ...]), ...]
            self.log.info(f'{self!r}: set_gains(): setting gains for {ib_chans}')
            await self.fpgas.set_gains_async({ib.get_id(chan):gain for ib, chans in ib_chans for chan in chans}, bank=0, when='now')


    def _collect_gain_calc_server_maps(self, ib_chans):
        """Map raw_acq servers to channel/stream IDs for gain computation."""
        server_channel_ids = {}
        server_stream_ids = {}
        all_channel_ids = []
        all_stream_ids = []
        for server_name, ibs in self.raw_acq_ibs.items():
            server_channel_ids[server_name] = []
            server_stream_ids[server_name] = []
            for (ib, channels) in ib_chans:
                if ib in ibs:
                    cids = ib.get_channel_ids(channels)
                    sids = ib.get_stream_ids(channels)
                    server_channel_ids[server_name].extend(cids)
                    server_stream_ids[server_name].extend(sids)
                    all_channel_ids.extend(cids)
                    all_stream_ids.extend(sids)
        sid_index_map = {sid: i for i, sid in enumerate(all_stream_ids)}
        return server_channel_ids, server_stream_ids, all_channel_ids, all_stream_ids, sid_index_map

    async def _sync_raw_acq_firmware_config(self):
        """Push updated firmware decoder config to all raw_acq servers.

        *** TODO: check if we need this method.
        """
        if not self.raw_acq:
            return
        tasks = []
        for server_name, server in self.raw_acq.items():
            if not self.raw_acq_ibs.get(server_name):
                continue
            tasks.append(server.update_config(self._raw_acq_receiver_config(server_name)))
        if tasks:
            await asyncio.gather(*tasks)

    def _raw_acq_receiver_config(self, server_name):
        """Return the receiver config for one raw_acq server, covering all of its boards.

        raw_acq decodes every board of a server with one decoder. The decoder geometry is taken
        from the first board, and its ``raw.stream_ids`` is replaced by the concatenated stream IDs
        of all of the server's boards (raw_acq builds its stream table from that list, so with only the
        first board's IDs it drops the other boards' packets). Every board must have the same
        ``raw`` section apart from its stream IDs.
        """
        ibs = self.raw_acq_ibs[server_name]
        configs = [firmware_config_for_rest(ib.fpga.get_receiver_config().as_dict()) for ib in ibs]

        # Validation
        def geometry(config):
            return {k: v for k, v in config.get('raw', {}).items() if k != 'stream_ids'}

        for ib, config in zip(ibs[1:], configs[1:]):
            if geometry(config) != geometry(configs[0]):
                differing = sorted(
                    k for k in set(geometry(config)) | set(geometry(configs[0]))
                    if geometry(config).get(k) != geometry(configs[0]).get(k))
                raise RuntimeError(
                    f'{self!r}: raw_acq server {server_name} cannot decode all of its boards with one '
                    f'decoder: board {ib.get_id()} differs from board {ibs[0].get_id()} in raw capture '
                    f'field(s) {differing}. Check that the boards run the same bitstream and capture '
                    f'profile, or assign them to different raw_acq servers.')

        config = configs[0]
        if 'stream_ids' in config.get('raw', {}):
            config['raw']['stream_ids'] = [sid for c in configs for sid in c['raw']['stream_ids']]
        return config

    def _scramble_gains_for_firmware_order(self, gains):
        firmware_order_gains = {}
        for chan_id, (gain_vec, glog) in gains.items():
            ib = self.fpgas.get_iceboard_from_id((chan_id[0], chan_id[1]))
            inv_bin_map = ib.fpga.chan[int(chan_id[2])].FFT.get_bin_map(
                flatten=True, reverse=False)
            firmware_order_gains[chan_id] = (np.asarray(gain_vec)[inv_bin_map], glog)
        return firmware_order_gains

    async def compute_gains(self,
                            targets=None,
                            save_gains=False,
                            noise_injection=None,
                            number_of_fft_averages=100,
                            target=calculate_gains.DEFAULT_GAIN_TARGET,
                            attempt_timeout=120,
                            max_attempts=2):
        """Compute and apply float digital gains from the active FFT capture.

        Each capture attempt waits up to `attempt_timeout` seconds for raw_acq to complete
        every channel. Channels still incomplete are captured again, up to `max_attempts`
        attempts in total; then a RuntimeError names the boards concerned and no gains are
        applied.
        """
        ib_chans = list(self.fpgas.get_iceboards(targets, lane_type='chan').items())
        if not ib_chans:
            self.log.error(
                f'{self!r}: No target board was found for the specified '
                f'targets {targets}. Available boards are '
                f'{[ib.get_id() for ib in self.fpgas.ib]}')
            raise RuntimeError('No target board was found for the specified patterns')

        channels = ', '.join(str(ib.get_id()) + str(ch) for ib, ch in ib_chans)
        self.log.info(
            f'{self!r}: *** Gain calculator : Starting compute_gains() '
            f'on the following channels: {channels}')

        if noise_injection is not None:
            raise AttributeError('Noise injection settings are not yet '
                                 'supported for gain computations')

        self.log.info(
            f'{self!r}: *** Gain calculator : direct settings '
            f'number_of_fft_averages={number_of_fft_averages} '
            f'target={target}')

        capture_rate = int(getattr(
            self,
            '_active_gain_capture_rate',
            self.config.fpga.compute_gains.data_capture.capture_rate))
        wait_time = min(
            self.SECONDS_PER_FRAME * 2**(capture_rate + 1)
            * number_of_fft_averages / 2,
            1.0)

        async def direct_gains(server, channel_ids, stream_ids, target_shifts):
            if not channel_ids:
                return {}
            local_sid_index_map = {sid: i for i, sid in enumerate(stream_ids)}
            self.log.info(
                f'{self!r}: *** Gain calculator : Starting direct gain '
                f'calculator process')
            gc = calculate_gains.DirectGainCalc(
                channel_ids=channel_ids,
                stream_ids=stream_ids,
                target=target,
                target_shift=[target_shifts[tuple(cid)] for cid in channel_ids])
            pending_stream_ids = list(stream_ids)
            for capture_attempt in range(1, max_attempts + 1):
                started = await server.start_fft_rms(
                    stream_ids=pending_stream_ids,
                    target_gain_bank=0,
                    number_of_frames=number_of_fft_averages)
                if started.get('ignored_stream_ids'):
                    raise RuntimeError(
                        f'raw_acq {server!r} does not know stream IDs '
                        f'{started["ignored_stream_ids"]}: its receiver config does not cover '
                        f'every target channel, so their gains can never be computed')
                deadline = time.monotonic() + attempt_timeout
                while not gc.is_done():
                    timed_out = time.monotonic() > deadline  # poll once more after the deadline
                    self.log.info(
                        f'{self!r}: *** Gain calculator : waiting for averaged FFT '
                        f'RMS data from raw acq')
                    await asyncio.sleep(wait_time)
                    sids, rms = await server.get_fft_rms()
                    if len(sids):
                        self.log.info(
                            f'{self!r}: *** Gain calculator : Got FFT RMS '
                            f'for {len(sids)} channels')
                        gc.update_gains(np.array(sids), np.array(rms))
                        self.gain_calc_metrics.add('fpga_gains_done', value=np.sum(gc.done))
                    for j, sid in enumerate(sids):
                        if sid not in local_sid_index_map:
                            continue
                        bix = local_sid_index_map[sid]
                        cid = channel_ids[bix]
                        self.gain_calc_metrics.add(
                            'fpga_gain_calc_rms',
                            stream_id=sid, channel_id=cid,
                            value=np.mean(np.array(rms)[j]))
                        self.gain_calc_metrics.add(
                            'fpga_gain_calc_percent_complete',
                            stream_id=sid, channel_id=cid,
                            value=gc.percent_done())
                    if timed_out:
                        break
                if gc.is_done():
                    break
                pending_stream_ids = [sid for sid, done in zip(stream_ids, gc.done) if not done]
                n_frames = {row['stream_id']: row['n_frames']
                            for row in ((await server.get_fft_rms_status()) or {}).get('channels', [])}
                boards = collections.defaultdict(list)  # averages done per incomplete channel
                for cid, sid, done in zip(channel_ids, stream_ids, gc.done):
                    if not done:
                        boards[tuple(cid[:2])].append(n_frames.get(sid, 0))
                incomplete = '; '.join(
                    f'board {board}: {len(averages)} channel(s), {min(averages)}-{max(averages)} of '
                    f'{number_of_fft_averages} averages' for board, averages in boards.items())
                msg = (f'{self!r}: gain capture attempt {capture_attempt}/{max_attempts} timed out '
                       f'after {attempt_timeout:.0f} s with {len(pending_stream_ids)} of '
                       f'{len(stream_ids)} channels incomplete: {incomplete}')
                if capture_attempt == max_attempts:
                    raise RuntimeError(
                        f'{msg}. No gains were applied. Likely causes: lost raw capture packets '
                        f'(check tmux_factor, capture_rate and the receive link), a board not '
                        f'sending, or raw_acq not receiving.')
                self.log.warning(f'{msg}; capturing those channels again')

            filtered_gains, mask = gc.get_filtered_gains()
            self.log.info(
                f'{self!r}: *** Gain calculator : Finished computing direct '
                f'gains for {len(filtered_gains)} channels.')
            return filtered_gains

        server_channel_ids, server_stream_ids, all_channel_ids, _, _ = (
            self._collect_gain_calc_server_maps(ib_chans))
        target_shifts = {}
        for cid in all_channel_ids:
            ib = self.fpgas.get_iceboard_from_id((cid[0], cid[1]))
            fpga = getattr(ib, 'fpga', ib)
            four_bits = int(getattr(
                fpga.chan[int(cid[2])].SCALER, 'FOUR_BITS', 1))
            if four_bits != 1:
                raise RuntimeError(
                    f'Direct gain calculation targets 4-bit corr output, but '
                    f'board {(cid[0], cid[1])} channel {cid[2]} has '
                    f'SCALER.FOUR_BITS={four_bits}')
            target_shifts[tuple(cid)] = calculate_gains.derive_target_shift(fpga)

        last_reports = []
        for attempt in range(1, 11):
            for ib, _ in ib_chans:
                gpio = getattr(ib, 'fpga', ib).GPIO
                gpio.ADC_OR_CLEAR = 0xff
                gpio.ADC_OR_CLEAR = 0
                gpio.ADC_OV_CLEAR = 0xff
                gpio.ADC_OV_CLEAR = 0
            tasks = [
                asyncio.ensure_future(direct_gains(
                    raw_acq_server,
                    server_channel_ids[raw_acq_server_name],
                    server_stream_ids[raw_acq_server_name],
                    target_shifts))
                for raw_acq_server_name, raw_acq_server in self.raw_acq.items()
                if server_channel_ids[raw_acq_server_name]
            ]
            try:
                gain_sets = await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:  # stop the other servers' captures too
                    task.cancel()
                raise
            last_reports = []
            for ib, channels in ib_chans:
                gpio = getattr(ib, 'fpga', ib).GPIO
                adc_or = int(gpio.ADC_OR)
                adc_ov = int(gpio.ADC_OV)
                mask = sum(1 << int(channel) for channel in channels)
                if (adc_or | adc_ov) & mask:
                    last_reports.append((
                        ib.get_id(), list(channels), mask, adc_or, adc_ov))
            if not last_reports:
                filtered_gains = {}
                for gains in gain_sets:
                    filtered_gains.update(gains)
                filtered_gains = self._scramble_gains_for_firmware_order(
                    filtered_gains)
                await self.fpgas.set_gains_async(
                    gains=filtered_gains, bank=0, when='now')
                break
            details = '; '.join(
                f'board={board} channels={channels} mask=0x{mask:02x} '
                f'ADC_OR=0x{adc_or:02x} ADC_OV=0x{adc_ov:02x}'
                for board, channels, mask, adc_or, adc_ov in last_reports)
            self.log.warning(
                f'{self!r}: ADC flags were raised during direct gain capture '
                f'attempt {attempt}/10; retrying. {details}')
        else:
            raise RuntimeError(
                f'ADC flags remained set after 10 direct gain capture attempts: '
                f'{details}')

        if save_gains:
            self.log.info(f'{self!r}: *** Gain calculator : saving gains')
            await self.save_gains(bank=0)

    async def runtime_compute_gains(
            self, data_capture=None, _serial_targets=False, **overrides):
        """Compute gains by switching an active PROBER between FFT and ADC."""
        if not self.config.raw_acq.get('enable', False) or not self.raw_acq:
            raise RuntimeError(
                'Runtime gain calculation requires enabled and running '
                'raw_acq servers for FFT capture')
        if self._gain_operation_lock.locked():
            raise RuntimeError('A gain calculation is already in progress')
        if any(
                getattr(ib, 'fpga', ib).CAPTURE_TYPE != 'PROBER'
                for ib in self.fpgas.ib):
            raise RuntimeError(
                'Runtime gain source switching is supported only for PROBER; '
                'active UCAP profile transitions are not supported')

        # Input validation
        gain_config = self.config.fpga.compute_gains.as_dict()
        capture_config = dict(gain_config.pop('data_capture'))
        gain_config.pop('enable', None)
        gain_config.update(overrides)
        if data_capture:
            capture_overrides = (
                data_capture.as_dict()
                if hasattr(data_capture, 'as_dict') else dict(data_capture))
            static_overrides = set(capture_overrides) - {
                'capture_source', 'capture_rate'}
            if static_overrides:
                raise ValueError(
                    'Runtime gain capture can change only capture_source and '
                    'capture_rate; static field(s) are not allowed: '
                    f'{", ".join(sorted(static_overrides))}')
            capture_config.update(capture_overrides)

        gain_source = capture_config.get('capture_source', 'scaler')
        gain_rate = int(capture_config['capture_rate'])
        if not 0 <= gain_rate <= 31:
            raise ValueError('capture_rate must be between zero and 31')
        if gain_source not in ('adc', 'funcgen', 'scaler'):
            raise ValueError(
                f'Unknown raw capture source {gain_source!r}')
        normal_capture = self.config.fpga.raw_data_capture
        self._active_gain_capture_rate = gain_rate

        # Gain calculation
        async with self._gain_operation_lock:
            gain_error = None
            try:
                await self.set_fpga_data_capture(
                    capture_rate=gain_rate,
                    source=gain_source)
                if _serial_targets:
                    targets = gain_config.pop('targets', None)
                    if targets is None:
                        targets = [
                            [crate.crate_number, '*', '*']
                            for crate in self.fpgas.ic]
                    for group in targets:
                        self.log.info(
                            '%r: Computing gains serially for target %r',
                            self, group)
                        await self.compute_gains(
                            targets=[group], **gain_config)
                else:
                    await self.compute_gains(**gain_config)
                self.gain_calc_failed = 0
            except Exception as exc:
                gain_error = exc
                self.gain_calc_failed = 1
                self.log.error(f'{self!r}: runtime gain calculation failed: {exc}')
                raise
            finally:
                try:
                    await self.set_fpga_data_capture(
                        capture_rate=int(normal_capture.capture_rate),
                        source=normal_capture.capture_source)
                except Exception as restore_error:
                    self.log.exception(
                        'Failed to restore normal capture source after gain '
                        'calculation failed: %s', restore_error)
                    if gain_error is not None:
                        gain_error.add_note(
                            'Normal capture source recovery also failed: '
                            f'{restore_error!r}')
                    else:
                        raise

    async def save_gains(self, bank=0):
        """
        Read gains from FPGAs and save them to the HDF5 archive.

        Parameters:

            bank : 0 or 1
                Read the gains from this bank.

        """
        if self.gain_hdf5 is None:
            msg = 'Digital gain archive not yet initialized. Cannot save digital gains.'
            self.log.error(f'{self!r}: {msg}')
            raise RuntimeError(msg)

        # SCALER caches the decoded, quantized values derived from the exact
        # words written to RAM. Avoid a large and fragile BSB gain-RAM readback.
        gains = await self.fpgas.get_gains_async(bank=bank, use_cache=True)
        gains = {self._chan_id_to_serial_number(key): val for key, val in gains.items()}

        self.log.debug(f'{self!r}: save_gains: remapped gains are {gains}')
        gain_timestamps = await self.fpgas.get_gain_timestamps_async(bank=bank)
        gain_timestamps = {self._chan_id_to_serial_number(key): val for key, val in gain_timestamps.items()}

        self.log.info(f'{self!r}: save_gains: setting gains')
        self.gain_hdf5.set_gain(gains, compute_time=gain_timestamps)
        self.log.info(f'{self!r}: save_gains: writing gains')
        self.gain_hdf5.write(smp=time.time(), run_name=self.run_name)
        self.log.info(
            f'{self!r}: saved current gains to '
            f'file {self.gain_hdf5.archive_files[-1]}.')


    async def serial_compute_gains(self, **params):
        """Run the normal runtime phase while calculating target groups serially."""
        return await self.runtime_compute_gains(
            _serial_targets=True, **params)


    async def start_hdf5_capture(self,
                            capture_folder=None,
                            capture_filename=None,
                            capture_refresh_time=None,
                            capture_duration=None,
                            capture_elements_per_file=None,
                            capture_aux_enable=None,
                            capture_aux_folder=None,
                            capture_aux_filename=None,
                            capture_aux_refresh_time=None,
                            capture_aux_stream_ids=None,
                            capture_aux_elements_per_file=None):
        """
        Instructs the raw_acq server to start storing raw data in HDF5 files
        at a specified rate, duration and in the specified folder. It has an option to save up to two
        streams of raw adc data with different cadence, to a different folder and with a different filename,
        and for the auxiliary channel one can specify which particular adc inputs to save.


        Parameters:

            capture_folder (str): path to the folder where the raw data folder will be created. If it is
                a relative path, it will be relative to the run folder. If not specified or `None`, it
                will be taken from the config file.

            capture_filename (str): name of the folder in which the HDF5 files ``nnnnnn.h5`` will be
                created. Is prepended with the time. If not specified or `None`, it will be taken
                from the config file.

            capture_refresh_time (float): cadence in seconds at which raw data is written to the hdf5 file.

            capture_duration (float): period of time (in seconds) during which the captured data
                will be stored to HDF5 files. After which the capture will revert to the idle rate.
                if ``0``, the capture will continue indefinitely.  If not specified or `None`, it will be taken
                from the config file.

            capture_elements_per_file (int): Number of frames to store in each HDF5 files. If not
            specified or `None`, the parameter is taken from the config file.

            capture_aux_enable (bool): True for writting auxiliary raw_adc channel with separate folder,
            cadence and for a particular input

            capture_aux_folder (str), capture_aux_filename (str), capture_aux_refresh_time (float),
            capture_aux_elements_per_file (int): same as for pars above but for the auxiliary raw_adc channel

            capture_aux_stream_ids (int): raw adc input numbers for which to save the auxiliary stream.

        """
        conf = self.config.raw_acq.common_config
        capture_folder = capture_folder or conf.hdf5_capture_folder
        capture_filename = capture_filename or conf.hdf5_capture_filename
        capture_refresh_time = capture_refresh_time or conf.hdf5_capture_refresh_time
        capture_duration = capture_duration or conf.hdf5_capture_duration
        capture_elements_per_file = capture_elements_per_file or conf.hdf5_capture_elements_per_file

        capture_aux_enable = capture_aux_enable or conf.get("hdf5_capture_aux_enable", False)
        capture_aux_folder = capture_aux_folder or conf.get("hdf5_capture_aux_folder", './')
        capture_aux_filename = capture_aux_filename or conf.get("hdf5_capture_aux_filename", '{file_number:06d}_aux.h5')
        capture_aux_refresh_time = capture_aux_refresh_time or conf.get("hdf5_capture_aux_refresh_time", 0)
        capture_aux_stream_ids = capture_aux_stream_ids or conf.get("hdf5_capture_aux_stream_ids", [6])
        capture_aux_elements_per_file = capture_aux_elements_per_file or conf.get("hdf5_capture_aux_elements_per_file", 131072)

        if capture_duration is not None:
            self.log.info(
                f'{self!r}: Starting HDF5 data capture for {capture_duration} '
                f'seconds (0 = infinite)')

            await asyncio.gather(*[server.start_raw_hdf5(
                    base_dir=capture_folder,
                    base_filename=capture_filename,
                    capture_duration=capture_duration,
                    capture_refresh_time=capture_refresh_time,
                    elements_per_file=capture_elements_per_file,
                    capture_aux_enable=capture_aux_enable,
                    aux_base_dir=capture_aux_folder,
                    aux_base_filename=capture_aux_filename,
                    capture_aux_refresh_time=capture_aux_refresh_time,
                    capture_aux_stream_ids=capture_aux_stream_ids,
                    aux_elements_per_file=capture_aux_elements_per_file
                    )
                for server_name, server in self.raw_acq.items()])


    async def start_corr_hdf5_capture(
            self,
            capture_folder=None,
            capture_filename=None,
            capture_duration=None,
            capture_n_inputs=None,
            autocorr_only=None,
            capture_elements_per_file=None):
        """
        Instructs the raw_acq server to start storing raw data in HDF5 files
        at a specified rate, duration and in the specified folder.


        Parameters:

            capture_folder (str): path to the folder where the raw data folder will be created. If it is
                a relative path, it will be relative to the run folder. If not specified or `None`, it
                will be taken from the config file.

            capture_filename (str): name of the folder in which the HDF5 files ``nnnnnn.h5`` will be
                created. Is prepended with the time. If not specified or `None`, it will be taken
                from the config file.

            capture_refresh_time (float): cadence in seconds at which raw data is written to the hdf5 file.

            capture_duration (float): period of time (in seconds) during which the captured data
                will be stored to HDF5 files. After which the capture will revert to the idle rate.
                if ``0``, the capture will continue indefinitely.  If not specified or `None`, it will be taken
                from the config file.

            capture_elements_per_file (int): Number of frames to store in each HDF5 files. If not
            specified or `None`, the parameter is taken from the config file.

        """
        conf = self.config.fpga.firmware_correlator
        capture_folder = capture_folder or conf.hdf5_capture_folder or '.'
        capture_filename = capture_filename or conf.hdf5_capture_filename
        if capture_duration is None:
            capture_duration = conf.hdf5_capture_duration
        if capture_elements_per_file is None:
            capture_elements_per_file = conf.hdf5_capture_elements_per_file
        if capture_n_inputs is None:
            capture_n_inputs = conf.hdf5_capture_n_inputs
        if autocorr_only is None:
            autocorr_only = conf.autocorr_only
        software_integration_period = conf.software_integration_period

        if not (conf.enable and capture_duration is not None):
            return

        self.log.info(
            f'{self!r}: Starting corr HDF5 data capture for {capture_duration} '
            f'seconds (0 = infinite)')

        self.log.debug(
            f'{self!r}: firmware integ={self.corr_firmware_integration_period}')
        self.log.debug(f'{self!r}: Number of servers to iterate over: {len(self.raw_acq)}')
        await asyncio.gather(*[server.start_corr_hdf5(
            base_dir=capture_folder,
            base_filename=capture_filename,
            capture_duration=capture_duration,
            capture_n_inputs=capture_n_inputs,
            autocorr_only=autocorr_only,
            elements_per_file=capture_elements_per_file,
            software_integration_period=software_integration_period,
            firmware_integration_period=self.corr_firmware_integration_period, # also for time computation only
            frame0_irigb_time=self.frame0_irigb_time.nano if self.frame0_irigb_time else 0,  # update frame 0 time from last sync
            )         for server_name, server in self.raw_acq.items()])


    def set_state(self, new_state):
        """ Sets the state to a specified value. Used for debugging. """
        self.state = new_state

    def expand_path(self, pattern, extra_fields={}):
        """ Expand fields in a string.
        """
        fields = {
            'start_time': self.start_time,
            'isotime': self.run_isotime,
            'localtime': self.run_localtime,
            'corr_name': self.corr_name,
            'data_folder': self.data_folder,
            'run_name': self.run_name,
            'run_folder': self.run_folder,
            **extra_fields
            }
        return os.path.expanduser(pattern.format(**fields) % fields)

        # Register configuration with the Comet server
    def register_config(self):

        config = self.config.as_dict()

        # Register config with comet broker
        try:
            enable_comet = config['comet_broker']['enabled']
        except KeyError:
            msg = "Missing config value 'comet_broker/enabled'."
            self.log.error(f'{self!r}: {msg}')
            raise RuntimeError(msg)
        if enable_comet:
            if comet is None:
                msg = "Failure importing comet for configuration tracking.  Please install the " \
                      "comet package or set 'comet_broker/enabled' to False in config."
                self.log.error(f'{self!r}: {msg}')
                raise RuntimeError(msg)
            try:
                comet_host = config['comet_broker']['host']
                comet_port = config['comet_broker']['port']
            except KeyError as exc:
                msg = f"Failure registering initial config with comet broker: 'comet_broker/{exc}' " \
                      "not defined in config."
                self.log.error(f'{self!r}: {msg}')
                raise RuntimeError(msg)
            self.comet_manager = comet.Manager(comet_host, comet_port)
            try:
                # register start and config
                self.comet_dataset_start = self.comet_manager.register_start(
                    self.startup_time, __version__, config, register_datasets=True)
                # comet_manager.register_config(config)
            except comet.CometError as exc:
                msg = f'Comet failed registering fpga_master start and initial config: {exc}'
                self.log.error(f'{self!r}: {msg}')
                raise RuntimeError(msg)
        else:
            self.log.warning(f"{self!r}: Config registration DISABLED. This is only OK for testing.")


    def register_hardware(self):
        """ Registers the hardware map and frequency map with the configuration manager (Comet)
        """

        if not self.comet_manager:
            return

        # register hardware setup
        state_type_hw = "f_engine_hardware"
        hardware_map = {'hwm':self.fpgas.get_hwm()}
        state_hw = self.comet_manager.register_state(hardware_map, state_type_hw)
        self.comet_dataset_hw = self.comet_manager.register_dataset(
            state_hw, base_ds=self.comet_dataset_start, state_type=state_type_hw)

        # register frequency map
        state_type_fmap = "f_engine_frequency_map"
        frequency_map = self.get_frequency_map()
        state_fmap = self.comet_manager.register_state(frequency_map, state_type_fmap)
        self.comet_dataset_fmap = self.comet_manager.register_dataset(
            state_fmap, base_ds=self.comet_dataset_hw, state_type=state_type_fmap)


    async def start(self, **config):
        """
        Make the telescope operational by starting and initializing the FPGA
        F-Engine and the GPU X Engine (Kotekan), CHRX, and raw_acq remote
        processes.
        """

        self.log.debug(f'{self!r}: Starting FPGAMaster instance')
        self.log.info(f'{self!r}: Starting fpga_master.start()')

        if self.state != 'off':
            return dict(error='already started')

        # Set/Get configuration
        if config:
            self.set_config(config)
        conf = config = self.config  # Shortcut. We use `conf` a lot below.
        self.state = 'starting'


        self.start_time = time.time()
        self.run_isotime = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.start_time))
        self.run_localtime = time.strftime("%Y/%m/%d %H:%M:%S", time.localtime(self.start_time))

        # Give a more meaningful error if the user did not provide a valid config file
        if not hasattr(conf, 'corr_name'):
            raise RuntimeError('Master configuration data does not define the correlator name. Was the correct object selected in the configuration file (i.e. config.yaml:object)')

        self.corr_name = conf.corr_name

        # Initialize run variables so they all exist for  expand_path
        self.data_folder = None
        self.run_name = None
        self.run_folder = None
        self.current_folder = None


        # Create run variables
        self.data_folder = self.expand_path(conf.data_folder)
        self.run_name = self.expand_path(conf.run_name)
        self.run_folder = self.expand_path(conf.run_folder)
        self.current_folder = self.expand_path(conf.current_folder)

        self.log.info(f'{self!r}: Run parameters:')
        self.log.info(f'{self!r}:    Correlator name: {self.corr_name}')
        self.log.info(f'{self!r}:    data folder: {self.data_folder}')
        self.log.info(f'{self!r}:    run folder: {self.run_folder}')
        self.log.info(f'{self!r}:    current folder symlink: {self.current_folder}')

        # Register configuration with the Comet server
        self.register_config()


        # Create the run folder
        try:
            os.makedirs(self.run_folder)
        except OSError:
            errmsg = f"Could not create directory '{self.run_folder}'!"
            self.log.critical(errmsg)
            raise RuntimeError(errmsg)

        # Make a symlink to the run folder
        if hasattr(os, 'symlink'):
            try:
                os.remove(self.current_folder)
            except OSError as e:
                self.log.warning(
                    f"{self!r}: Could not remove current "
                    f"symlink '{self.current_folder}'. The error is:\n{e!s}")
            try:
                os.symlink(os.path.relpath(self.run_folder, os.path.dirname(self.current_folder)), self.current_folder)
            except OSError as e:
                self.log.warning(
                    f"{self!r}: Could not create a symlink '{self.current_folder}' "
                    f"to the run folder '{self.run_folder}'. The error is:\n{e!s}")

        self.logging_handlers = log.setup_logging(
            conf.logging.dict_config,
            conf.logging.log_levels,
            base_package_name=conf.logging.base_package_name,
            actual_package_name=__name__.rpartition('.')[0], # full package path up to ch_acq (note: __package__ exists but is not consistently defined)
            script_name=conf.logging.script_name,
            run_folder=self.run_folder) # path will be inserted in filename strings containing "%(path)"

        self.log.info(f'{self!r}: Logging configured')
        # Now that the housekeeping is done, let's start the real work
        # Store the basic run info in the run folder
        filename = os.path.join(self.run_folder, 'config.yaml')
        #print('YAML config is %r' % self.config.logging.as_dict())
        with open(filename, 'w') as h:
            h.write(self.config.as_yaml())

        filename = os.path.join(self.run_folder, 'info.txt')
        with open(filename, 'w') as h:
            h.write(f'Run name: {self.run_name}\n')
            h.write(f'Run start time (local): {self.run_localtime}\n')
            h.write(f'Run start time (UTC): {self.run_isotime}\n')
            h.write(f'Correlator/config name: {self.corr_name}\n')
            h.write(f'Run folder: {self.run_folder}\n')

        ########################
        # Initializing the FPGAs
        ########################

        # Create FPGA Array object and and initialize FPGAs
        self.log.info("Initializing FPGAs...")

        # shortcuts
        conf = self.config  # shortcut to shorten the code below
        fpga_array_params = conf.fpga.fpga_array_params

        # Create the FPGAArray object. This object will create a database of all FPGA boards, crates and
        # mezzanines as described by the ``fpga_array_params`` parameters.fpga_array_params If specified
        # in the parameters, the FPGAs will be loaded with their bitstream, communication with the FPGAs
        # will be established and all the Python objects needed to operate the FPGA firmware will be
        # created and initialized.
        self.fpgas = ca = fpga_array.FPGAArray(ioloop=True, **fpga_array_params)  # Starts an independent ioloop while initializing. Web clients/server stop while
        await ca.run()

        self.register_hardware()

        if ca.ib:
            fpga = ca.ib[0].fpga
            self.SAMPLING_FREQUENCY = float(fpga._sampling_frequency)
            self.SAMPLES_PER_FRAME = int(fpga.ADC_SAMPLES_PER_FRAME)
            self.SECONDS_PER_FRAME = self.SAMPLES_PER_FRAME / self.SAMPLING_FREQUENCY
            self.log.info(f"Sampling frequency is {self.SAMPLING_FREQUENCY / 1e6:.3f} MHz.")

        if not ca.ib: # if there are no boards in the array
            if conf.debug.get('allow_empty_fpga_array', False):
                self.log.warning(f'{self!r}: There are no FPGAs in the array.')
                return
            else:
                raise RuntimeError(
                    'No IceBoard could be found. Are the boards powered up? '
                    'Is the network connection functional?')

        if fpga_array_params.get('open', None) == 0:
            self.log.warning(
                "fpga_array is initialized with open=0. "
                "Aborting the rest of the FPGA array initialization.")
            return


        # Set ADC delays from delay files. Recompute and save new delays if the files do not exist or if
        # the delays loaded from them do not work.
        # If the adc_delay_params section is not present, the defaults in set_adc_delays() will be used.
        # if specified, the adc_delay_folder name fields (~, {}) will be expanded and the folder will be created if required

        adc_delay_params = conf.fpga.get('adc_delay_params', {}).copy()
        self.log.info(f'{self!r}: adc_delay_params={adc_delay_params}')
        if 'delay_table_folder' in adc_delay_params:
            delay_table_folder = self.expand_path(adc_delay_params['delay_table_folder'])
            adc_delay_params['delay_table_folder'] = delay_table_folder
            self.log.info(f'{self!r}: expanded delay_table_folder is {delay_table_folder}')
            try:
                os.makedirs(delay_table_folder, exist_ok=True)
            except OSError:
                errmsg = f"Could not create adc delay folder '{delay_table_folder}'!"
                self.log.critical(errmsg)
                raise RuntimeError(errmsg)
        else:
            self.log.warning(f'ADC delay table folder (adc_delay_params.delay_table_folder) is not set. Delays will be saved in the default folder specified in set_adc_delays()')
        await ca.set_adc_delays_async(**adc_delay_params)

        # Reset the correlator. Not sure if this is necesssary?
        # ca.ib.set_corr_reset(1)
        # time.sleep(0.1)
        # ca.ib.set_corr_reset(0)

        # Set-up channelizers to process data normally
        self.log.info("Setting-up channelizers")
        await ca.set_channelizers_async(**conf.fpga.channelizer_params)

        # Setup noise injection for normal operation
        # Allow the noise injection field to be omitted or null
        self.log.info("Setting up noise injection")
        self.setup_noise_injection(conf.fpga.get('noise_injection',{}))

        # Start correlator before raw_acq so get_receiver_config() snapshots the
        # programmed integration period and soft_integ_period for UCORR assembly.
        corr_config = self.config.fpga.get('firmware_correlator', {})

        if corr_config and corr_config.enable:
            self.log.info("Setting up firmware correlator")
            self.corr_firmware_integration_period = corr_config.firmware_integration_period
            self.corr_autocorr_only = corr_config.autocorr_only
            self._set_correlator_soft_integ_period(
                corr_config.get('software_integration_period', 1))
            await self.fpgas.start_correlators_async(
                self.corr_firmware_integration_period,
                autocorr_only=self.corr_autocorr_only)
            self.log.info(
                f'{self!r}: Enabling corr with firmware_integ='
                f'{self.corr_firmware_integration_period}, '
                f'software_integ={corr_config.get("software_integration_period", 1)}, '
                f'autocorr_only={self.corr_autocorr_only}')
        else:
            self.corr_firmware_integration_period = None
            self.corr_autocorr_only = None
            self.log.info(
                f"{self!r}: Firmware corr is not enabled. "
                f"Corr_config={corr_config!r}, "
                f"enable={corr_config.enable if corr_config else 'none'}")

        # Set default initial gains. Will be overriden below
        if 'initial_gains' in conf.fpga:
            # Get a {iceboard:[list_of_channels]} dict of selected channels
            self.log.info(f"{self!r}: Overriding the following gains: {conf.fpga.initial_gains!r}")
            await self.set_gains_async(gains=conf.fpga.initial_gains)


        # Initialize the digital gain hdf5 writer
        if self.config.raw_acq.enable:
            self.log.info(f"{self!r}: Initializing HDF5 gain archive reader/writer")

        # Initialize gain HDF5 file
        if not self.gain_hdf5:
            self.initialize_gain_hdf5()

        # Load most recent gains from archive into gain bank #0
        if conf.fpga.load_initial_gains and self.gain_hdf5:
            await self.load_gains(update_id=None, bank=0, when='now') # update_id = None loads the most recent gains

        gain_config = conf.fpga.compute_gains
        gain_enabled = bool(gain_config.enable)
        if gain_enabled and not conf.raw_acq.enable:
            raise RuntimeError(
                'fpga.compute_gains.enable is true, but raw_acq is disabled; '
                'direct gain calculation requires raw_acq FFT capture')
        if gain_enabled and not (conf.raw_acq.servers or {}):
            raise RuntimeError(
                'fpga.compute_gains.enable is true, but no raw_acq servers '
                'are configured for FFT capture')

        capture_synchronized = False

        if conf.raw_acq.enable and ca.ib and all(
                getattr(ib, 'fpga', ib).CAPTURE_TYPE == 'PROBER'
                for ib in ca.ib):
            # Static profile compatibility
            gain_capture = gain_config.data_capture
            normal_capture = conf.fpga.raw_data_capture
            if (
                    float(gain_capture.baseline_capture_rate)
                    != float(normal_capture.baseline_capture_rate)):
                raise ValueError(
                    'PROBER gain and normal capture profiles must use the '
                    'same baseline_capture_rate for source-only switching')
            if int(gain_capture.tmux_factor) != int(normal_capture.tmux_factor):
                raise ValueError(
                    'PROBER gain and normal capture profiles must use the '
                    'same tmux_factor for source-only switching')

            self.log.info(
                'Starting raw_acq with the one-time full-resolution PROBER '
                'capture profile')
            await self.start_raw_acq_servers(
                initial_capture_config=gain_capture,
                gain_capture=True)

            self.log.info('Synchronizing the static PROBER capture profile')
            sync_params = conf.fpga.get('sync_params', {})
            if sync_params.get('enable', False):
                ca.sync(**{k: v for k, v in sync_params.items() if k != 'enable'})
            else:
                ca.sync()
            capture_synchronized = True

            try:
                if gain_enabled:
                    gain_params = gain_config.as_dict()
                    gain_params.pop('enable', None)
                    gain_params.pop('data_capture', None)
                    await self.compute_gains(**gain_params)
            except Exception as gain_error:
                self.log.error(
                    'Startup gain phase failed; restoring the normal capture '
                    'source and aborting without starting HDF5 acquisition')
                try:
                    await self.set_fpga_data_capture(
                        capture_rate=int(normal_capture.capture_rate),
                        source=normal_capture.capture_source)
                except Exception as restore_error:
                    self.log.exception(
                        'Failed to restore normal capture after startup gain '
                        'phase failed: %s', restore_error)
                    gain_error.add_note(
                        'Normal capture recovery also failed: '
                        f'{restore_error!r}')
                raise

            await self.set_fpga_data_capture(
                capture_rate=int(normal_capture.capture_rate),
                source=normal_capture.capture_source)
        elif gain_enabled:
            self.log.info(
                'Starting raw_acq servers with gain capture configuration')
            try:
                await self.start_raw_acq_servers(
                    initial_capture_config=gain_config.data_capture,
                    gain_capture=True)

                self.log.info('Synchronizing gain-capture phase')
                sync_params = conf.fpga.get('sync_params', {})
                if sync_params.get('enable', False):
                    ca.sync(**{k: v for k, v in sync_params.items() if k != 'enable'})
                else:
                    ca.sync()
                capture_synchronized = True

                gain_params = gain_config.as_dict()
                gain_params.pop('enable', None)
                gain_params.pop('data_capture', None)
                await self.compute_gains(**gain_params)
            except Exception as gain_error:
                self.log.exception(
                    'Startup UCAP gain phase failed; restoring normal profile')
                try:
                    await self.start_fpga_raw_data_transmission(
                        capture_config=conf.fpga.raw_data_capture,
                        push_decoder=bool(getattr(self, 'raw_acq', {})),
                        sync=True,
                        gain_capture=False)
                    capture_synchronized = True
                except Exception as restore_error:
                    self.log.exception(
                        'Failed to restore normal UCAP capture: %s',
                        restore_error)
                    gain_error.add_note(
                        'Normal UCAP capture recovery also failed: '
                        f'{restore_error!r}')
                raise

            await self.start_fpga_raw_data_transmission(
                capture_config=conf.fpga.raw_data_capture,
                push_decoder=True,
                sync=True,
                gain_capture=False)
            capture_synchronized = True
        elif conf.raw_acq.enable:
            self.log.info(
                'Starting raw_acq servers with normal capture configuration')
            await self.start_raw_acq_servers(
                initial_capture_config=conf.fpga.raw_data_capture,
                gain_capture=False)
        else:
            self.log.info(
                'raw_acq disabled. Programming normal capture without '
                'starting raw_acq servers.')
            await self.start_fpga_raw_data_transmission(
                capture_config=conf.fpga.raw_data_capture,
                push_decoder=False,
                sync=False,
                gain_capture=False)

        if not capture_synchronized:
            self.log.info('Synchronizing normal capture phase')
            sync_params = conf.fpga.get('sync_params', {})
            if sync_params.get('enable', False):
                ca.sync(**{k: v for k, v in sync_params.items() if k != 'enable'})
            else:
                ca.sync()

        self.frame0_irigb_time = self.fpgas.sync_timestamp
        self.log.info('Final normal-capture synchronization is complete')

        # Clear errors accumulated during start and gain acquisition.
        self.log.info("Resetting FPGA statistics counters")
        self.reset_fpga_stats()
        if ca.mode in ['shuffle16', 'shuffle128', 'shuffle256', 'shuffle512']: # FIXME. Temporary hack to bypass crossbar and bp_shuffle stats for CRS platform.
            self.reset_crossbar_stats()
            self.reset_bp_shuffle_stats()

        # self.log.info("Waiting for 2 seconds")
        # await asyncio.sleep(2)
        self.log.info("Finished initializing FPGAs")

        # Read the FPGA setting back from the FPGA
        self.log.info("Getting configuration data from all FPGAs")
        self.fpga_conf = await self.fpgas.get_fpga_config_async(basic=True)

        # Take test Scaler data (debugging)
        if conf.fpga.get('save_test_scaler_data', False):
            self.log.info("Gathering a sample of Scaler data for debugging")
            
            r = ca.get_data_receiver()
            n_cap_scaler = 100
            bin_map = ca.ib[0].chan[0].FFT.get_bin_map(flatten = True, reverse = True) # get the bin map
            inv_bin_map = ca.ib[0].chan[0].FFT.get_bin_map(flatten = True, reverse = False) # get the inverse bin map

            def select_stream(slot_sel = [], chan_sel = []):
                '''
                empty arrays --> select all
                Want channel 2 on all boards --> slot_sel=[], chan_sel = [2]
                Want channel 2 on boards 3,4 --> slot_sel=[3,4], chan_sel = [2]
                '''
                #Initialize array of all data streams
                slots = np.arange(16)     
                channels = np.arange(8)
                streams = 16 * slots[:, None] + channels 
                
            
                slot_sel = slot_sel if len(slot_sel) > 0 else slice(None)
                chan_sel = chan_sel if len(chan_sel) > 0 else slice(None)
                
                # select and flatten
                select_streams = np.ravel(streams[slot_sel, chan_sel])
                
                return select_streams
                
            streams = select_stream(slot_sel = [0, 1, 2, 3])

            # Setup channelizers and data capture for raw FFT data
            self.log.info('Setting up channelizers for Scaler capture')
            ca.set_channelizers(data_source = 'adc', fft_bypass = False, scaler_bypass = False, offset_binary_encoding = False)
            ca.start_data_capture(
                period=0.03, source='scaler', mode=0,
                channels=list(range(8)), data_type='fft_4bit', select=True)
            
            # Synchronize the crate again to ensure all frames are synchronized
            # ca.sync()
            
            # Capture data
            self.log.info('Gathering Scaler data')
            t, d_sclr, c = r.read_raw_frames(ncap = n_cap_scaler, format='16+16', stream_ids = streams, split=True, verbose=0)
            self.log.info('Done gathering Scaler data')

            # Shift to 4+4 bits
            d_sclr /= 2**12
            
            # Flatten frequency axis
            d_sclr = d_sclr.reshape(d_sclr.shape[0], d_sclr.shape[1], 8192)
            
            # Apply bin map
            d_sclr = d_sclr[..., bin_map]

            # Read back gains for comparison with archive
            if conf.fpga.read_back_gains_for_verification:
                gains_in_fpga = []
                for n in range(len(ca.ib)):
                    gain_list = ca.ib[n].get_gains(bank = 0, use_cache = False)
                    gains_in_fpga.append([gain_list[n][1][0] for n in range(8)])
                gains_in_fpga = np.array(gains_in_fpga)

            import h5py
            scaler_file_name = f'{self.run_folder}/sample_scaler_data.hdf5'
            self.log.info(f'Creating Scaler file {scaler_file_name}')
            scaler_file = h5py.File(scaler_file_name, 'w')
            self.log.info(f'Writing to Scaler file {scaler_file_name}')

            scaler_file.create_dataset('scaler_data', d_sclr.shape, d_sclr.dtype)
            scaler_file.create_dataset('bin_map', bin_map.shape, bin_map.dtype)
            scaler_file.create_dataset('inv_bin_map', inv_bin_map.shape, inv_bin_map.dtype)
            scaler_file.create_dataset('gains_in_fpga', gains_in_fpga.shape, gains_in_fpga.dtype)

            scaler_file['scaler_data'][:] = d_sclr
            scaler_file['bin_map'][:] = bin_map
            scaler_file['inv_bin_map'][:] = inv_bin_map
            scaler_file['gains_in_fpga'][:] = gains_in_fpga

            scaler_file.close()
            self.log.info(f'Closing Scaler file {scaler_file_name}')

            self.log.info("Reconfiguring channelizers to config file settings")
            await ca.set_channelizers_async(**conf.fpga.channelizer_params)

        # Start storage of raw_data received by the raw_acq server in HDF5 files
        if self.config.raw_acq.enable:
            self.log.info("Starting Raw data HDF5 data capture")
            await self.start_hdf5_capture()

        # Start correlator data capture
        if corr_config and corr_config.enable:
            self.log.info("Starting Correlator HDF5 data capture")
            await self.start_corr_hdf5_capture()


        # Finished with initialization.
        self.log.info("======================================================")
        self.log.info("======================================================")
        self.log.info("======================================================")
        self.log.info("======================================================")
        self.log.info("Finished fpga_master.start()")
        self.log.info("======================================================")
        self.log.info("======================================================")
        self.log.info("======================================================")
        self.log.info("======================================================")
        self.log.info("======================================================")
        self.state = 'on'
        return {}

    #def call_later(self, delay, callback):
    #    return IOLoop.current().call_later(delay, callback)


    async def update_channelizers(self, **params):

        # Log the new parameters
        output_str = [f"  {key + ':':32}  {params[key]}" for key in sorted(params.keys())]
        output_str.insert(0, 'Updating channelizer parameters:')
        self.log.info('\n'.join(output_str))

        # Sync if we are changing data source
        requested_dsrc = params['data_source']
        if requested_dsrc == 'funcgen':
            self.log.warning("Data source 'funcgen' is deprecated, use 'buffer' in future.")
            requested_dsrc = 'buffer'

        dsrc = self.fpgas.ib[0].get_data_source()[0]
        sync = (dsrc != requested_dsrc)

        self.log.debug(
            f'Requested data source: {requested_dsrc} | '
            f'Current data source: {dsrc} | SYNC: {sync}')

        # Set channelizers
        await self.fpgas.set_channelizers_async(sync=sync, **params)

        # Update configuration with new channelizer params
        self.config.fpga.channelizer_params = NameSpace(params)


    def setup_noise_injection(self, ni_params):
        """
        Setup the noise gating PWM signals for all the boards specified in `ni_params`.

        `ni_params` is a dictionary containing the parameters passed to the fpga_array's setup_noise_injection() method.

        If no board is specified for an entry (.board evaluates to False), the parameters are ignored.
        """
        if not ni_params:
            self.log.info(f"{self!r}: No noise injection settings; setup skipped.")
        else:
            for source_name, source_params in ni_params.items():
                self.log.info(f"{self!r}: Setting noise injection for source '{source_name}' with parameters {source_params}")
                if source_params.board:
                    self.fpgas.set_noise_injection(local_sync=True, **source_params)

    async def get_noise_injection_status(self, name):
        """ Return the actual configuration of the specified noise injection source.

        Parameters:

            name (str): name of the noise injection configuration, as defined
                in the configuration file under the fpga.noise_injection
                configuration group. Is case sensitive.

        Returns:

            A dict containing the configuration and state of the specified
            noise injection source. See
            `FPGAArray.get_user_output_state_async()` for the format.

        """

        ni_params = self.config.fpga.get('noise_injection', {})
        if name not in ni_params:
            raise RuntimeError(f"Unknown noise injection source name. Valid sources are: {','.join(ni_params.keys())}")
        p = ni_params[name]
        status = await self.fpgas.get_user_output_state_async(p.board, p.output)
        enabled = status['output_source'] == 'pwm' and status['pwm_enabled']
        status.update(name=name, pwm_selected_and_enabled=enabled)
        return status

    ###################################
    # Gains management
    ###################################

    def status(self):
        """ Get the operational status of the telescope as a dictionary"""
        status = dict(state=self.state)
        if self.state == 'on':
            status['config'] = self.config.as_dict()
        return status

    async def stop(self):
        """ Stop the F-engine and the correlator data acquisition processes"""
        if self.state == 'on':
            self.state = 'stopping'
            self.log.info("stopping acquisition")
            if hasattr(self, 'iceboard_cb'):
                self.iceboard_cb.stop()
            log.stop_logging(self.logging_handlers) # remove the handlers that were created by setup_logging()
            reap_cached_sockets()

            # Close interface to gain archive
            if self.gain_hdf5 is not None:
                self.log.info(f'{self!r}: closing {self.gain_hdf5.current_file}.')
                self.gain_hdf5.close_all()
                self.gain_hdf5 = None

            # Stop writing raw_acq to hdf5
            stop_raw_hdf5 = True
            if self.config is not None:
                stop_raw_hdf5 = self.config.raw_acq.common_config.get('hdf5_capture_duration', None) is not None
            while self.raw_acq:
                server_name, server = self.raw_acq.popitem()
                if stop_raw_hdf5:
                    try:
                        msg = await server.stop_raw_hdf5()
                    except RuntimeError as e:
                        if 'HDF5 dataWriter is not running. Cannot stop it.' not in str(e):
                            raise
                        msg = str(e)
                else:
                    msg = 'raw hdf5 capture was not started'
                self.log.info(f'{self!r}: stopping hdf5 writing for {server_name}: {msg}')

            self.start_time = None
            self.state = 'off'
        return {}


    def get_frequency_map(self, format='s:b'):
        if format == 's:b': # stream_id:bins
            fmap = dict(fmap={self.fpgas.corner_turn_stream_ids[lane_id]:bins
                for lane_id, bins in self.fpgas.corner_turn_frequency_bins.items()})
        elif format == 'l:b': #lane_tuple: bins
            fmap = sanitize_for_json(dict(fmap=self.fpgas.corner_turn_frequency_bins))
        elif format == 'l:s': #lane_tuple: stream_id
            fmap = sanitize_for_json(dict(fmap=self.fpgas.corner_turn_stream_ids))
        elif format in ('l:cscb', 'l:cc', 'l:cb','l:bb'):
            fmap = sanitize_for_json(dict(fmap=self.fpgas.get_frequency_map(format=format)))

        return fmap


    async def get_channelizer_output(self):
        """ Return the output of the channelizer, assuming  the function generator is configuring to send its buffer.
        """
        # Query each FPGA for its current buffer
        fpga_buffer = await self.fpgas.get_funcgen_buffer_async()

        # Convert the input identifier and buffer
        # to a format that can be easily interpreted
        out_buffer = collections.OrderedDict()

        # Loop over correlator inputs
        for corr_loc, buff in fpga_buffer.items():

            # Create the input serial number using the format
            # specified in the config file
            input_sn = self._chan_id_to_serial_number(corr_loc)

            # Undo scaling and offset encoding.  Converts the buffer
            # from uint8 to float ranging from -8 to 7.
            out_buffer[input_sn] = [float((bf >> 4) - 8) for bf in buff]

            await asyncio.sleep(0)

        return out_buffer

    def reset_fpga_stats(self):
        self.fpgas.reset_fpga_stats()

    def reset_crossbar_stats(self):
        self.fpgas.reset_crossbar_stats()

    def reset_bp_shuffle_stats(self):
        self.fpgas.reset_bp_shuffle_stats()

    async def load_gains(self, update_id=None, bank=0, when='now'):
        """Read gains from the archive and load on FPGAs.

        Parameters:
            update_id : str or float
                Either a unique update_id string or a unix timestamp.  If unix timestamp
                then the most recent update occuring before that timestamp will be loaded.
                Defaults to the last update_id.
            bank : 0 or 1
                Bank where there gains will be loaded.
            when : 'now' or int
                If `when` is 'now' or a negative integer, the target gains are made active immediately.
                If `when` is None, the gains are written in the specified bank but the bank switching is not activated.
                If `when` is a positive integer, the gains will be activated starting on the unix timestamp specified by `when`.
        """
        if not self.fpgas:
            msg = 'FPGA array not yet initialized. Cannot load digital gains.'
            self.log.error(f'{self!r}: {msg}')
            raise RuntimeError(msg)

        if not self.gain_hdf5:
            msg = 'Digital gain archive not yet initialized.  Cannot load digital gains.'
            self.log.error(f'{self!r}: {msg}')
            raise RuntimeError(msg)

        # If update_id not provided, then load the most recent gains.
        if update_id is None:
            update_id = self.gain_hdf5.last_update

        # Get the unique identifier for the requested gains
        uid = self.gain_hdf5.read(update_id, 'update_id')

        # create a key-to-channel_id map to associate stored gains with existing boards in the array
        key_to_chan_id_map = {self._chan_id_to_serial_number(cid): cid for cid in self.fpgas.get_channel_ids()}

        # Read the gains
        self.log.info(f"{self!r}: Reading digital gains from archive (update_id = {uid})")
        gains, gain_timestamps = self.gain_hdf5.read_gain(update_id=uid)

        # Gain archives use natural frequency order. Translate each channel to
        # its firmware FFT order before writing on every platform.
        gains = {
            key_to_chan_id_map[key]: val
            for key, val in gains.items()
            if key in key_to_chan_id_map
        }
        gains = self._scramble_gains_for_firmware_order(gains)
            
        gain_timestamps = {key_to_chan_id_map[key]: val
                           for key, val in gain_timestamps.items() if key in key_to_chan_id_map}

        # Load to requested bank
        self.log.info(f"{self!r}: Loading digital gains in bank #{bank}")
        await self.fpgas.set_gains_async(
            gains,
            bank=bank,
            when=when,
            gain_timestamps=gain_timestamps)

        # Instantiate gains_filename and gains_uid for REST server endpoint
        self.gains_filename = self.gain_hdf5.reader.last_value.filename
        self.gains_uid = uid

        # Return the unique identifier of the gains that were loaded
        return uid

    def initialize_gain_hdf5(self):

        # Get axis types
        # original format is: {axis_name, {'dtype': axis_dtype}}
        # axis_dtypes = {axis_name:axis_dtype}
        axis_dtypes = {axis_name:axis_dtype['dtype'] for axis_name, axis_dtype in digital_gain.DigitalGainArchive._axes.items()}

        # Create frequency axis
        PLATFORM_ID = self.fpgas.ib[0].GPIO.PLATFORM_ID
        if PLATFORM_ID not in [4, 5]: 
            # ICE
            freq = self.SAMPLING_FREQUENCY - np.fft.fftfreq(self.SAMPLES_PER_FRAME, 1.0 / self.SAMPLING_FREQUENCY)
            freq = 1e-6 * freq[0: self.SAMPLES_PER_FRAME // 2]
        elif PLATFORM_ID == 4:
            # ZCU111
            raise NotImplementedError("Gain HDF5 initialization for ZCU111 not supported.")
        elif PLATFORM_ID == 5: # FIXME: temporary hack to access the PLATFORM_ID to deteremine frequency bins. Should be more human readable and not go into GPIO.
            # CRS
            self.log.info(f"{self!r}: Made it under CRS")
            f_res = self.SAMPLING_FREQUENCY / self.SAMPLES_PER_FRAME
            freq = 1e-6 * np.arange(0, self.SAMPLING_FREQUENCY/2, f_res)

        freq = np.array(list(zip(freq, [np.median(np.abs(np.diff(freq)))] * freq.size)),
                        dtype=axis_dtypes['freq'])

        # Create input axis
        if self.config.input_reorder:
            # If we already have a channel_id to channel SN map,
            # use it. We assume that the map contains all the channels IDs
            # starting from zero (the HDF5 write uses the size of the array to set
            # the axis indices)
            inputs = np.array([(chan_id, input_sn) for reorder, chan_id, input_sn in self.config.input_reorder],
                              dtype=axis_dtypes['input'])
        else:
            sid_to_cid_map = {sid:cid for cid,sid in self.fpgas.get_stream_id_map().items()}  # {stream_id, chan_id}
            max_sid = max([sid for sid, cid in sid_to_cid_map.items()])
            sid_to_sn_map = [(sid, self._chan_id_to_serial_number(sid_to_cid_map.get(sid,(0,0,0)))) for sid in range(max_sid+1)]
            inputs = np.array(sid_to_sn_map, dtype=axis_dtypes['input'])

        self.log.info(f"{self!r}: inputs {inputs}")

        # Expand some strings
        hdf5_conf = self.config.fpga.gain_hdf5.copy()
        hdf5_conf['output_dir'] = self.expand_path(hdf5_conf.get('output_dir', '.'))
        # Initialize writer
        self.gain_hdf5 = digital_gain.DigitalGainArchive(
            freq=freq,
            input=inputs,
            instrument_name=self.config.corr_name,
            attrs={'git_version_tag': __version__},
            **hdf5_conf)

    def _chan_id_to_serial_number(self, chan_id):
        """
        Converts a channel ID (crate, slot, chan) into a input serial number
        string that can be used in the gains database.

        The serial number format is determined by the format string found in
        the configuration under the top-level config field``input_sn``.

        The format string can use both the ``%(name)fmt`` (i.e. ``%``
        operator) syntax or the ``{name:fmt}`` (i.e. ``.format()``) syntax.

        The following fields are recognized:

            - corr_sn (str): serial numer of the correlator, as found in the
              config under "corr_sn"
            - crate (int): crate number. Will be zero if there is no valid
              crate or crate number.
            - slot (int): slot number, indexed from 1. Is 1 of there is no
              valid slot number.
            - slot_zero_based (int): slot number, indexed from 0. Is 0 of
              there is no valid slot number.
            - slot_zero_based_str (str): If slot is defined, 2-digit slot number as a string, indexed from 0. Otherwise the string representation of slot (e.g. the model/serial) is returned.
            - chan (int):hardware  channel number, as used by fpga_array
            - input (int): application specific channel number, which
              represent how the channels are labeled in the field. The
              channels are remapped using the map in the config under
              ``input_number_map``.

        If there is no integer slot number (None or a string), the slot number
        is considered to be the first slot.

        If there is no crate number (None or string), the crate number is
        considered to be zero.

        Format string examples:

           input_sn: "%(corr_sn)s%(crate)02d%(slot_zero_based)02d%(input)02d" # % syntax

           input_sn: "{corr_sn}{crate:02d}{slot_zero_based:02d}{input:02d}" {} syntax

        Parameters:

            chan_id (tuple). A (crate, slot, chan) tuple. If ``crate`` is a
                string, the crate number is assumed to be 0. ``slot`` is the
                zero-based slot number; if ``slot`` is a string, the first
                slot is assumed. ``chan`` shall be a integer channel number.

        Returns:

            A channel serial number byte array.

        """

        crate, slot, chan = chan_id
        args_sn = {'corr_sn': self.config.corr_sn,
                   'crate': crate if isinstance(crate, int) else 0,
                   'slot': slot + 1 if isinstance(slot, int) else 1,
                   'slot_zero_based': slot if isinstance(slot, int) else 0,
                   'slot_zero_based_str': f'{slot:02d}' if isinstance(slot, int) else str(slot),
                   'chan': chan,
                   'input': self.config.input_number_map[chan]}
        return self.config.input_sn.format(**args_sn) % args_sn


class DummyFPGAMaster(FPGAMaster):
    """
    A variant of FPGAMaster that doesn't do anything hardware related.
    """

    def start(self, **config):
        self.config = NameSpace(config)
        return config

    def status(self):
        return self.config.as_dict()

    def stop(self):
        return {}


class FPGAMasterAsyncRESTServer(AsyncRESTServer):
    """
    Wraps the FPGAMaster object within a REST server to expose its key methods over HTTP GET or POST requests.
    """
    DEFAULT_PORT = 54321

    def __init__(self, address='', port=DEFAULT_PORT, dummy=False):

        super().__init__(
            address=address,
            port=port,
            heartbeat_string=None)

        # self.port = port # port on which the web server will be run
        self.dummy = dummy

        # Use a dummy Master object if dummy is True
        FPGAMasterClass = DummyFPGAMaster if self.dummy else FPGAMaster

        self.fpga_master = FPGAMasterClass()
        self.future = None
        # latest_only=True: keep only the most recent value per metric+labels.
        self.metrics = Metrics(latest_only=True)
        self.metrics_request_last_number_of_metrics = 0
        self.metrics_requests = 0

        self.process= psutil.Process(os.getpid())
        self.log.debug(f'{self!r}: Python kernel PROCESS ID is {self.process}')
        # Start metric gathering loops
        asyncio.create_task(self._tick_line())
        asyncio.create_task(self._get_system_metrics())  #
        asyncio.create_task(self._get_arm_metrics())  #
        asyncio.create_task(self._get_fpga_metrics())  #
        asyncio.create_task(self._auto_restart_raw_acq())

        # Create a cached gps time
        self._gps_time = {}
        self._gps_lock = asyncio.Lock()

    async def shutdown(self):
        self.log.info('Shutting down fpga_master')
        await self.fpga_master.stop()
        await asyncio.sleep(3)
        self.log.info('fpga_master is shut down')

    def print_iceboard_info_callback(self):
        if self.fpga_master.fpgas:
            self.fpga_master.fpgas.print_iceboard_info()
        else:
            self.log.info('FPGA array not yet initialized. No houskeeping info to show.')

    ##########################
    # Target endpoint methods
    ##########################

    @endpoint('echo')
    async def echo(self, **args):
        """

            curl -d '{"arg1": "Hello again"}' -H "Content-Type: application/json" -X POST http://localhost:54321/echo
            curl  http://localhost:54321/echo -d '{"arg1": "Hello again"}' # also works

        """

        return args

    @endpoint('set-state')
    async def set_state(self, state=None):
        self.fpga_master.set_state(state)
        return args

    @endpoint('start')
    async def start(self, **config):
        # print('%r: Received start command' % self)
        self.log.info(f'{self!r}: Received start command')

        # def done(future):
        #     # print('Done')
        #     try:
        #         logger = log.get_logger(self)
        #         #print('Got ne wlogger %r' % logger)
        #         #print(' Logger name=%s, level=%s, handlers=%s, disabled=%s' % (logger.name, logger.level, logger.handlers, logger.disabled))
        #     except Exception as e:
        #         print('Oops. FPGAMaster Server start().done() Exception: %s\n' % e)
        #         pass
        #     if future.exception():
        #         #self.start_time = None
        #         logger.error('START Done with exception: \n%s' % future.exception())
        #     else:
        #         logger.info(f'{self!r}: START Done. result is {future.result()!r}')
        #     return True
        loop = asyncio.get_event_loop()
        self.future = loop.create_task(self.fpga_master.start(**config))
        self.log = log.get_logger(self)  # update the self.log pointer to the new logger
        self.log.info(f'{self!r}: FPGAMaster initialization process has been started')
        return 'FPGAMaster Initialization in progress. Check status for completion.'

    @endpoint('status')
    async def status(self):
        """ Return a dict describing the state of the server.

        If the FPGAMaster raised an exception during the background start() process, the exception is risen now.

        Returns:
            dict: containing the fields:
                :state: (str): current state string.
                :is_ready (bool): true when FPGAMaster has finished initializing successfully
                :start_result (str): Messsage returned by FPGAMaster.start() command.
                :config (dict): Current configuration

        Example:

            curl http://localhost:54321/status
        """
        t0 = time.time()
        self.log.debug(f'{self!r}: requesting fpga_master status')
        r = self.fpga_master.status() # {state:x and config: y}. chome_master always exists.
        result = dict(state=r['state'])
        self.log.debug(
            f"{self!r}: fpga_master status is currently '{r['state']}'. "
            f"It took {time.time()-t0} seconds to get it")
        result['is_ready'] = r['state'] == 'on' # so we don't have to know the string to check
        if self.future and self.future.done():
            try:
                result['start_result'] = self.future.result() # raise an error if start failed
            except Exception as e:
                print(f'Oops. FPGAMaster status() exception while reading '
                      f'Chime master object future result. Exception:\n {e!s}')
                raise
        else:
            result['start_result'] = None
        gain_future = getattr(self, 'compute_gains_future', None)
        if gain_future is None:
            result['gain_calculation'] = None
        elif not gain_future.done():
            result['gain_calculation'] = dict(state='running', error=None)
        else:
            gain_error = gain_future.exception()
            result['gain_calculation'] = dict(
                state='failed' if gain_error else 'complete',
                error=str(gain_error) if gain_error else None)
        return result

    @endpoint('config')
    async def config(self):
        """ Return the full configuration currently loaded in the FPGAMaster.

        The configuration is set by the /start endpoint. If /start has not
        yet been called, the returned value will be None.

        Returns:

            dict: The configuration that was passed to /start (served up as json).
            None if no configuration is currently loaded.

        Example:

            curl http://localhost:54321/config
        """
        if self.fpga_master.config is None:
            return None
        return self.fpga_master.config.as_dict()

    @endpoint('stop')
    async def stop(self):
        #self.start_time = None
        results = await self.fpga_master.stop()
        return results

    @endpoint('reset-gpu-links')
    async def reset_gpu_links(self, board_ids=None):
        """ REST endpoint to reset the GPU links on specified boards

        Parameters:

            board_ids (list of tuple/dict): List of boards whose GPU links should be resetted.

        Returns:

            List of board IDs that were actually reset.

        Example::

            curl -d '{"board_ids": [["*"]]}' -H "Content-Type: application/json" -X POST http://localhost:54321/reset-gpu-links   # Resets allGPU links
        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            self.log.warning(f"{self!r}: FPGA array is not ready to accept command")
            return dict(message="FPGA not ready", board_ids=[])
            # raise RuntimeError('FPGA array is not ready to accept command')
        actual_board_ids = await self.fpga_master.fpgas.reset_gpu_links_async(board_ids)
        self.log.info(
            f"{self!r}: The GPU links for the following boards "
            f"were reset: {actual_board_ids}")

        return dict(
            message=f'Resetted {len(actual_board_ids)} boards',
            board_ids=actual_board_ids)

    @endpoint('get-noise-injection-status')
    async def get_noise_injection_status(self, name):
        """ REST endpoint to return the state of the specified noise injection source

        Parameters:

            source_name (str): name of the noise injection source as found in
                the fpga.noise_injection configuration block.

        Returns:

            Dictionary describing the configuration and state of the noise injection output.

                name: Name of the noise injection configuration, as found in the config file

                board: board the generates the noise injection signal

                output: output used to output the noise injection signal

                output_source: current source of the signal routed to the output.

                pwm_selected_and_enabled: Convenience field that is True if
                    the PWM generator is enabled AND is routed to the output.
                    Be aware that a False value does not necessarily guarantee that the
                    noise injection output is low or is not toggling if another source than 'pwm'
                    is selected.

                pwm_offset (int): the PWM waveform offset from frame 0, in frames

                pwm_high_time (int): the high time of the PWM waveform, in frames

                pwm_period (int): the period of the PWM waveform, in frames

                pwm_enabled (bool): True when the PWM is not in reset

                user_bit0 (int): State of the user bit 0. Useful when output_source is 'user_bit0'.

                user_bit1 (int): State of the user bit 1. Useful when output_source is 'user_bit1'.


        Example::

            curl http://localhost:54321/get-noise-injection-status -d '{"name": "26m"}'
        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            self.log.warning(f"{self}: FPGA array is not ready to accept command")
            return dict(message="FPGA not ready")
        return await self.fpga_master.get_noise_injection_status(name)

    @endpoint('get-current-gain-filename')
    async def get_current_gain_filename(self):
        """ REST endpoint to return the absolute path of the current digital gains file.

        Returns: 

            current_gain_file_info (dict):

                current_gain_file: (str) the full file path to the current gains, including the name of the .h5 file
                current_update_id: (str) the update id of the current gains

        Example:

            curl http://localhost:54321/get-current-gain-filename
        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            self.log.warning(f"{self!r}: FPGA array is not ready to accept command")
            return dict(message="FPGA not ready")

        try:
            # Recover information on the current digital gains
            # current_gain_file = self.gain_hdf5.reader.last_value.filename
            # current_update_id = gain_hdf5.last_update_id

            # self.gains_filename = self.gain_hdf5.reader.last_value.filename
            # self.gains_uid = uid

            return dict(current_gain_file = self.fpga_master.gains_filename, current_update_id = self.fpga_master.gains_uid)
            
        except Exception as e:
            self.log.error(f'{self!r}: Error recovering current digital gains file path: {e}')
            return {}

    @endpoint('get-current-gain-file')
    async def get_current_gain_file(self):
        """ REST endpoint that returns the current digital gains .h5 file over HTTP.

        Returns the file contents themselves (not just the path). The original
        filename is reported in the Content-Disposition header so clients using
        `curl -OJ` (or equivalent) will save it under the same name.

        Responses:

            200 - application/octet-stream, body is the raw .h5 file bytes.
                  Content-Disposition: attachment; filename="<basename>"

            503 - FPGA array is not ready (state != 'on'). Body is a short
                  plain-text message.

            404 - No current gain file is set, or the referenced path does
                  not exist on disk. Body is a short plain-text message.

        Example:

            curl -OJ http://localhost:54321/get-current-gain-file

        Note:

            The gain file is written to by the server as new gains are
            loaded. A download taken concurrently with a write may observe
            partially-flushed HDF5 state.
        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            self.log.warning(f"{self!r}: FPGA array is not ready to accept command")
            return aiohttp.web.Response(status=503, text='FPGA array is not ready')

        path = self.fpga_master.gains_filename
        if not path:
            return aiohttp.web.Response(
                status=404, text='No current gain file is set')
        if not os.path.isfile(path):
            self.log.error(f"{self!r}: Current gain file does not exist on disk: {path}")
            return aiohttp.web.Response(
                status=404, text=f'Current gain file does not exist on disk: {path}')

        self.log.info(f"{self!r}: Serving gain file {path}")
        with open(path, 'rb') as h:
            body = h.read()
        return aiohttp.web.Response(
            body=body,
            content_type='application/octet-stream',
            headers={
                'Content-Disposition': f'attachment; filename="{os.path.basename(path)}"',
            },
        )

    @endpoint('compute-gains')
    async def compute_gains(self, **params):
        """ REST endpoint to compute gains for desired channels.

        Parameters:

            targets (list of tuple/dict): List of tuples describing the
                (crate, slot, channels) for which gains shall be recomputed.
                Missing tuple elements, ``"*"`` and `None` are considered to be a
                wildcard.

            data_capture (dict): Optional fields merged over
                ``fpga.compute_gains.data_capture`` for this operation only.

            **accepts the gain-math parameters for `FPGAMaster.compute_gains` **

        Example::

            curl -H "Content-Type: application/json" -X POST http://localhost:54321/compute-gains -d '{"targets": [[0, 0, "*"]], "data_capture": {"capture_rate": 14}}'
        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            self.log.warning(f"{self!r}: FPGA array is not ready to accept command")
            return dict(message="FPGA not ready")

        current = getattr(self, 'compute_gains_future', None)
        if current is not None and not current.done():
            return aiohttp.web.json_response(
                dict(error='A gain calculation is already in progress'),
                status=409)
        self.compute_gains_future = asyncio.create_task(
            self.fpga_master.runtime_compute_gains(**params))
        return dict(message='Gains update in progress')

    @endpoint('set-data-capture')
    async def set_data_capture(self, **params):
        """ REST endpoint to set the data capture for desired channels.

        Parameters:

            targets (list of tuple/dict): List of tuples describing the
                (crate, slot, channels) for which gains shall be recomputed.
                Missing tuple elements, ``"*"`` and None are considered to be a
                wildcard.

            **accepts all other parameters for `FPGAMaster.compute_gains` **

        Example::

            curl -H "Content-Type: application/json" -X POST http://localhost:54321/set-data-capture -d '{"targets": [[0, 0, "*"]], "source": "scaler", "capture_rate": 16}'
        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            self.log.warning(f"{self!r}: FPGA array is not ready to accept command")
            return dict(message="FPGA not ready")
        if self.fpga_master._gain_operation_lock.locked():
            return aiohttp.web.json_response(
                dict(error=(
                    'Data capture configuration is busy: a gain calculation '
                    'currently controls the capture source')),
                status=409)

        await self.fpga_master.set_fpga_data_capture(**params)
        return dict(message='Data capture updated')


    @endpoint('set-gains')
    async def set_gains(self, gains):
        """ REST endpoint to set the gains for desired channels.

        Parameters:

            gains (list): List of of (target, gain_spec) describing the
                gains to be applied to the specified targets.

                ``target_list`` is a list of tuples specifying the (crate,
                slot, channels) to apply the gain to. "*" can be used as a
                wildcard, and any missing element is also considered to be a
                wildcard.


                ``gain_spec`` specify the target gain as a (glin, glog) tuple,
                where ``glin`` is a gain scalar or 1024-element vector, and
                ``glog`` is a integer post-scaler value.



        Example::

            curl -H "Content-Type: application/json" -X POST http://localhost:54321/set-gains -d '{"gains": [ [["*"], [1.0, 22]] ] }'
        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            self.log.warning(f"{self!r}: FPGA array is not ready to accept command")
            return dict(message="FPGA not ready")

        try:
            await self.fpga_master.set_gains(gains)
            return dict(message='Gains updated')
        except Exception as e:
            self.log.error(f'{self!r}: set_gains error: {e}')
            raise


    @endpoint('serial-compute-gains')
    async def serial_compute_gains(self, **params):
        """ REST endpoint to compute gains for desired channels in serial.

        Parameters:

            targets: list of tuples (or dict) describing the (crate, board,
                channel) (or {crate:c, board:b, channel:ch}) whose gains needs
                to be recomputed. Missing elements, `None` or ``"*"`` are treated
                as a wildcard.  List will be iterated over and the channels matching
                each element of the list will have their gains computed in parallel.
                If not provided, then will default to  a list of the crates.

            data_capture: Optional nested gain-capture override. Flat capture
                arguments are not accepted.

        Example::

            # Compute gains for crate 0 and then crate 1
            curl  -H "Content-Type: application/json" -X POST http://localhost:54321/serial-compute-gains -d '{"targets": [[0, "*", "*"], [1, "*", "*]]}'
        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            self.log.warning(f"{self!r}: FPGA array is not ready to accept command")
            return dict(message="FPGA not ready")

        current = getattr(self, 'compute_gains_future', None)
        if current is not None and not current.done():
            return aiohttp.web.json_response(
                dict(error='A gain calculation is already in progress'),
                status=409)
        self.compute_gains_future = asyncio.create_task(
            self.fpga_master.serial_compute_gains(**params))
        return dict(message='Serial gains update in progress')


    @endpoint('get-frame-time')
    async def get_frame_time(self):
        """
        Return the dict describing the timing information gathered from the first board of the array.
        The information is refreshed only once per minute.

        Returns:

            dict containing various time information:

                {
                frame_number,  # 48-bit frame number
                gps_time,            # time structure [year, month, day, hour, minute, second, microsecond (float, 10 ns resolution)]
                gps_ctime,           # GPS time, expressed in ctime format (float expressing seconds since UTC epoch)
                gps_nano,
                gps_time2            # time structure [year, month, day, hour, minute, second, microsecond (float, 10 ns resolution)]
                gps_ctime2           # GPS time, expressed in ctime format (float expressing seconds since UTC epoch)
                gps_nano2,
                server_ctime         # system time, expressed in ctime format (float expressing seconds since UTC epoch)
                server_ctime_before  # system time, expressed in ctime format (float expressing seconds since UTC epoch)
                start_ctime,
                frame0_time,
                frame0_ctime,
                frame0_nano)
                }

        Example:

            curl http://localhost:54321/get-frame-time

        """
        if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas and self.fpga_master.fpgas.ib:

            try:

                async with self._gps_lock:

                    start_time = time.time()

                    if self._gps_time:
                        time_age = start_time - self._gps_time['server_ctime']
                        self.log.info(f"GPS time is {time_age:0.1f} seconds old.")

                    if not self._gps_time or ((start_time - self._gps_time['server_ctime']) > 60.0):

                        self.log.info("Capturing GPS time from FPGA motherboard.")

                        frame_number, gps_ts = await self.fpga_master.fpgas.ib[0].capture_frame_time_async(format='raw')

                        frame0_ts = self.fpga_master.fpgas.sync_timestamp

                        self._gps_time = dict(
                            frame_number=frame_number,  # 48-bit frame number
                            gps_time=gps_ts.time_struct, # time structure [year, month, day, hour, minute, second, microsecond (float, 10 ns resolution)]
                            gps_ctime=gps_ts.time, # GPS time, expressed in ctime format (float expressing seconds since UTC epoch)
                            gps_nano=gps_ts.nano,
                            gps_time2=gps_ts.time_struct2, # time structure [year, month, day, hour, minute, second, microsecond (float, 10 ns resolution)]
                            gps_ctime2=gps_ts.time2, # GPS time, expressed in ctime format (float expressing seconds since UTC epoch)
                            gps_nano2=gps_ts.nano2,
                            server_ctime=gps_ts.system_time, # system time, expressed in ctime format (float expressing seconds since UTC epoch)
                            server_ctime_before =gps_ts.system_time_before, # system time, expressed in ctime format (float expressing seconds since UTC epoch)
                            start_ctime=self.fpga_master.start_time,
                            frame0_time=frame0_ts.time_struct,
                            frame0_ctime=frame0_ts.time,
                            frame0_nano=frame0_ts.nano)

                        dt = time.time() - start_time
                        self.log.info(f"Frame time capture successful. It took {dt:0.1f} seconds.")

            except Exception as ex:
                self.log.error(f"Failed to capture GPS time: {ex!s}")
                return {}

            else:
                return self._gps_time

        else:
            return {}


    @endpoint('get-frame0-time')
    async def get_frame0_time(self):
        """
        Get the time of the first frame (frame 0) of the current acquisition.


        Returns:

            A dict containng the time information:

                {
                start_ctime # system time of when the acquisition was started
                frame0_time # time_struct,
                frame0_ctime # ctime,
                frame0_nano  #
                }

        Example:

            curl http://localhost:54321/get-frame0-time

        """
        if (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas and
            self.fpga_master.fpgas.sync_timestamp):

            frame0_ts = self.fpga_master.fpgas.sync_timestamp

            gps_time = dict(start_ctime=self.fpga_master.start_time,
                            frame0_time=frame0_ts.time_struct,
                            frame0_ctime=frame0_ts.time,
                            frame0_nano=frame0_ts.nano)

            return gps_time

        else:
            return {}

    @endpoint('get-frequency-map')
    async def get_frequency_map(self, format='s:b'):
        """

        Parameters:

            format (str): format of the frequency map.

                's:b': # stream_id:bins
                'l:b': # lane_tuple: bins
                'l:s': # lane_tuple: stream_id
                'l:cscb',
                'l:cc',
                'l:cb',
                'l:bb':

        Example:

            curl -H "Content-Type: application/json" -X POST http://localhost:54321/get-frequency-map -d '{}'

            curl -H "Content-Type: application/json" -X POST http://localhost:54321/get-frequency-map -d '{"format":"l:s"}'

        """
        try:
            return self.fpga_master.get_frequency_map(format=format)
        except Exception as e:
            self.log.error(f'{self!r}: get_frequency_map error: {e}')
            raise


    @endpoint('get-channelizer-output')
    async def get_channelizer_output(self):
        """
        Return the output of the channelizer when the function generator is enabled


        Example:

            curl http://localhost:54321/get-channelizer-output

        """
        output = await self.fpga_master.get_channelizer_output()
        return sanitize_for_json(output)


    @endpoint('reset-fpga-stats')
    async def reset_fpga_stats(self):
        """

        Example:

            curl http://localhost:54321/reset-fpga-stats

        """
        if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas:
            self.fpga_master.reset_fpga_stats()
            return dict(results='FPGA STATS RESET')

        else:
            return 'FPGA array not yet initialized.'


    @endpoint('reset-crossbar-stats')
    async def reset_crossbar_stats(self):
        """

        Example:

            curl http://localhost:54321/reset-crossbar-stats
        """

        if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas:
            self.fpga_master.reset_crossbar_stats()
            return dict(results='CROSSBAR STATS RESET')

        else:
            return 'FPGA array not yet initialized.'


    @endpoint('reset-bp-shuffle-stats')
    async def reset_bp_shuffle_stats(self):
        """

        Example:

            curl http://localhost:54321/reset-bp-shuffle-stats
        """
        if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas:
            self.fpga_master.reset_bp_shuffle_stats()
            return dict(results='BP SHUFFLE STATS RESET')

        else:
            return 'FPGA array not yet initialized.'

    @endpoint('abort')
    async def abort(self):
        """ Savagely stop the server for debugging purposes.

        Example:

            curl http://localhost:54321/abort
        """
        asyncio.get_running_loop().stop()
        return dict(results='ABORTING NOW!')
        # sys.exit(-1)


    @endpoint('call-fpga-array-method')
    async def call_fpga_array_method(self, method_name, kwargs=None):
        """
        For debugging: call a public FPGAArray or array-wide method and return its result.

        The request is a JSON POST with the method name and its keyword arguments. Async methods
        are awaited.

        Example:

            curl -X POST -H "Content-Type: application/json" \\
                 -d '{"method_name": "get_gains_async", "kwargs": {}}' \\
                 http://localhost:54321/call-fpga-array-method
        """
        # Validation
        if not (self.fpga_master and self.fpga_master.fpgas):
            return dict(error='FPGA array is not created yet')
        if method_name.startswith('_'):
            return dict(error=f'Cannot call private attribute {method_name!r}')

        r = getattr(self.fpga_master.fpgas, method_name)(**(kwargs or {}))
        if asyncio.iscoroutine(r):
            r = await r
        return sanitize_for_json(r)


    async def _tick_line(self):
        """ Regularly prints a line. Used to debug coroutine call timing.
        """
        tick_number = 0
        while True:

            if self.fpga_master:
                status = self.fpga_master.state
            else:
                status = '(no init)'
            msg = f'--({tick_number})--Status: {status} ---Metrics requests: {self.metrics_requests}------------------'
            self.log.info(msg)
            tick_number += 1
            await asyncio.sleep(1)



    async def _auto_restart_raw_acq(self):
        """ Regularly check if raw_acq server is running. If not, restart it.
        """
        # Don't monitor raw_acq servers at all if not is defined
        try:
            while True:
                self.log.debug(f'{self!r}: ============ Checking status of Raw_acq servers')
                if (self.fpga_master and self.fpga_master.raw_acq and
                    self.fpga_master.state == 'on' and self.fpga_master.fpgas):
                    for server_name, server in self.fpga_master.raw_acq.items():
                        try:
                            self.log.debug(f'{self!r}: Checking status of Raw_acq server {server_name}')
                            result = await server.status()
                            if not result['started']:
                                self.log.warn(f'{self!r}: Raw_acq server {server_name} seems to be stopped. Restarting.')
                                await self.fpga_master.start_raw_acq_servers()
                                await self.fpga_master.start_hdf5_capture()

                        except (ClientError, RuntimeError, Exception) as e:
                            self.log.error(
                                f'{self!r}: Failed to get status info from '
                                f'raw_acq server {server_name} ({server!r}) '
                                f'due to the following exception: {e!r}')
                await asyncio.sleep(3)
        except Exception as e:
            self.log.error(f'{self!r}: auto_restart_raw_acq raised the following exception: {e!r}')

    async def _get_system_metrics(self):
        """ Continuously gather system metrics.
        """
        while True:
            self.log.debug(f'{self!r}: Starting to gather a new set of system metrics')

            # Get memory-related metrics
            mem = psutil.virtual_memory()
            self.metrics.add('ch_master_node_mem_total', value=mem.total)
            self.metrics.add('ch_master_node_mem_available', value=mem.available)
            self.metrics.add('ch_master_node_mem_percent', value=mem.percent)
            self.metrics.add('ch_master_node_mem_used', value=mem.used)
            self.metrics.add('ch_master_node_mem_free', value=mem.free)
            proc_mem = self.process.memory_info().rss
            self.log.debug(f'{self!r}: Python kernel mem usage is {proc_mem/1024/1024:.0f} Mbytes')
            self.metrics.add('ch_master_node_process_mem_used', value=proc_mem)  # in bytes

            # Get CPU-related metrics
            cpu = psutil.cpu_times()
            self.metrics.add('ch_master_node_cpu_percent', value=psutil.cpu_percent())
            self.metrics.add('ch_master_node_cpu_user', value=cpu.user)
            self.metrics.add('ch_master_node_cpu_system', value=cpu.system)
            self.metrics.add('ch_master_node_cpu_idle', value=cpu.idle)

            # Get fpga_master related metrics
            if self.fpga_master.start_time is None:
                run_time = 0
            else:
                run_time = time.time() - self.fpga_master.start_time
            self.metrics.add('ch_master_run_time', value=run_time)

            await asyncio.sleep(10)


    async def _get_arm_metrics(self):
        """ Continuously gather metrics from the ARM processor on the ICEBoards.
        """
        self.log.debug(f'{self!r}: Starting ARM metrics gathering loop')
        while True:
            t0 = time.time()
            self.log.debug(f'{self!r}: Starting to gather a new set of ARM metrics')
            # print('************ Getting ARM Metrics!')
            try:
                if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas:
                    self.metrics.add(self.fpga_master.gain_calc_metrics.pop()) # add whatever gain calc metrics we have
                    self.metrics.add('fpga_gain_calc_failed', value=self.fpga_master.gain_calc_failed)
                    await self.fpga_master.fpgas.get_arm_metrics_async(self.metrics)
                    self.log.debug(f'{self!r}: Successfully got ARM metrics')
                else:
                    self.log.debug(
                        f'{self!r}: We are not yet ready to scrape ARM metrics. Ignoring.')
            except Exception as e:
                self.log.warning(
                    f'{self!r}: Error getting ARM metrics. '
                    f'error is: {e!r}\n{traceback.format_exc()}')

            self.log.debug(
                f'{self!r}: Finished gathering ARM metrics.  '
                f'It took {time.time()-t0:.1f} seconds to gather those. '
                f'We now have {len(self.metrics)} metrics.')
            await asyncio.sleep(10)


    async def _get_fpga_metrics(self):
        """ Continuously gather metrics from the FPGAs in the ICEBoards.
        """
        while True:
            t0 = time.time()
            self.log.debug(f'{self!r}: Starting to gather a new set of FPGA metrics')

            if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas:
                try:
                    self.log.debug(f'{self!r}: Scraping metrics from FPGAs')
                    await self.fpga_master.fpgas.get_fpga_metrics_async(
                        self.metrics,
                        reset=self.fpga_master.config.fpga.reset_stats)
                    await self._get_noise_injection_metrics(self.metrics)
                except Exception as e:
                    self.log.warning(
                        f'{self!r}: Error getting FPGA metrics. '
                        f'error is: {e!r}\n{traceback.format_exc()}')
            else:
                self.log.debug(
                    f'{self!r}: We are not yet ready to scrape metrics '
                    f'from the FPGAs. Ignoring.')

            self.log.debug(
                f'{self!r}: Finished gathering FPGA metrics.  '
                f'It took {time.time()-t0:.1f} seconds to gather those. '
                f'We now have {len(self.metrics)} pending metrics.')
            await asyncio.sleep(10)

    async def _get_noise_injection_metrics(self, metrics):
        """ Adds metrics on the noise injection sources
        """
        # Get the global noise injection parameters. Make sure we handle a missing ot None noise injection field.
        ni_params = self.fpga_master.config.fpga.get('noise_injection',{}) or {}
        for ni_name, p in ni_params.items():
            # skip noise injection sources that don't specify a board
            if not p.board:
                continue
            status = await self.fpga_master.get_noise_injection_status(ni_name)
            self.metrics.add(
                'fpga_noise_injection_pwm_selected_and_enabled',
                value=status['pwm_selected_and_enabled'],
                ni_name=ni_name,
                board=status['board'],
                output=status['output'],
                source=status['output_source'])
            self.metrics.add('fpga_noise_injection_pwm_period', value=status['pwm_period'], ni_name=ni_name)

    @endpoint('get-monitoring-data')
    async def get_monitoring_data(self):
        """ REST endpoint that returns the current metric values in Prometheus text format.

        Example:

            curl --compressed http://localhost:54321/get-monitoring-data
        """
        self.metrics_requests += 1
        t0 = time.time()
        n_metrics = len(self.metrics)
        self.metrics_request_last_number_of_metrics = n_metrics
        self.log.debug(
            f'{self!r}: Returning {n_metrics} metrics '
            f'built in {time.time() - t0:.3f}s')
        return aiohttp.web.Response(
            body=self.metrics.get_gzip(),
            headers={'Content-Encoding': 'gzip'})


    @endpoint('get-hw-map')
    async def get_hw_map(self):
        """

        Example:

            curl http://localhost:54321/get-hw-map

        """
        if self.fpga_master.fpgas:
            hwm = {}
            # Get icecrates
            for ic in self.fpga_master.fpgas.ic:
                cn = ic.crate_number or 0
                hwm[f'FCC{int(cn):02}'] = f'K7BP16-0{ic.serial}'
            # Get iceboards and mezzanines
            for ib in self.fpga_master.fpgas.ib:
                slot = ib.slot or 1
                crate = ib.get_crate_number(default=0)
                hwm[f'FCC{int(crate):02}{int(slot - 1):02}'] = (
                    [f'{ib.part_number}-{ib.serial}'] +
                    [f'{m.part_number}-{m.serial}' for m in ib.mezzanine.values()]
                    )
            return hwm
        else:
            self.log.info('FPGA array not yet initialized. No info to show.')


    @endpoint('dataset-id')
    async def dataset_id(self):
        """
        Return the comet dataset ID

        Example:

            curl http://localhost:54321/dataset-id

        """
        if self.fpga_master and self.fpga_master.comet_dataset_fmap:
            return dict(id=self.fpga_master.comet_dataset_fmap.id)
        else:
            self.log.info('FPGA array not yet initialized. No info to show.')



    @endpoint('load-gains')
    async def load_gains(self, update_id=None, bank=0, when='now'):
        """

        Example:

            curl -H "Content-Type: application/json" -X POST http://localhost:54321/load-gains -d '{}'
        """
        if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas:
            try:
                uid = await self.fpga_master.load_gains(update_id=update_id, bank=bank, when=when)

            except Exception as exception:
                msg = (f'Failed to load digital gains from '
                       f'update_id = {update_id} to bank {bank}. '
                       f'Exception: {exception!s}')
                self.log.error(msg)
                return msg

            else:
                msg = f'Loaded digital gains with update_id = {uid} to bank {bank}.'
                self.log.info(msg)
                return msg

    @endpoint('sync')
    async def sync(self):
        """
        Syncs the array

        Example:

            curl http://localhost:54321/sync
        """
        if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas:
            self.log.info(f'{self!r}: received sync() request')
            self.fpga_master.fpgas.sync()
            self.log.info(f'{self!r}: sync() done')


    @endpoint('set_adc_delays')
    async def set_adc_delays(self):
        """
        """
        if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas:
            self.log.info(f'{self!r}: received set_adc_delays() request')
            await self.fpga_master.fpgas.set_adc_delays_async(**self.fpga_master.config.fpga.adc_delay_params)
            self.log.info(f'{self!r}: set_adc_delays() done')


    @endpoint('update-channelizers')
    async def update_channelizers(self, config='config.yaml:jfc.freq_test'):
        """
        Update channelizers using the parameters in the provided config.fpga.channelizer_params.
        """
        if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas:

            # Load configuration file
            try:
                conf = NameSpace(load_yaml_config(config))
                new_params = conf.fpga.channelizer_params

            except Exception as e:
                msg = f'Could not load fpga.channelizer_params from {config!s}:  {e!s}'
                self.log.error(msg)
                return msg

            # Update channelizers
            await self.fpga_master.update_channelizers(**new_params)

            return f'Channelizers updated with configuration: {config}'

        else:
            return 'FPGA array not yet initialized.'


    @endpoint('set-funcgen-function')
    async def set_funcgen_function(self, max_trial=5, function='ab', **kwargs):
        """
        Set the function generated by the function generators.

        Example:

            curl -H "Content-Type: application/json" -X POST http://localhost:54321/set-funcgen-function -d '{"function":"ab", "a":0, "b":1}'

        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            return 'FPGA array not yet initialized.'

        self.log.info(
            f'{self!r}: received request to set funcgen function '
            f'to {function} with keyword arguments: {kwargs!s}')

        # max_trial must be greater than or equal to 1
        max_trial = max(max_trial, 1)

        # Loop over FPGA boards
        for ib in self.fpga_master.fpgas.ib:

            trial = 0
            while trial < max_trial:

                try:
                    ib.set_funcgen_function(function, **kwargs)

                except Exception as e:
                    trial += 1
                    msg = (f'{self!r}: error setting funcgen for '
                           f'(crate, slot) = {ib.get_id()!s} '
                           f'[trial {trial}/{max_trial}]\n'
                           f'{e!r}\n{traceback.format_exc()}')
                    self.log.warning(msg)
                    if trial == max_trial:
                        # We were unable to set the function generator for this board.
                        # Print warning and continue on to the next board.
                        # We might consider raising an error here once capo
                        # is updated to properly recognize errors from fpga_master.
                        self.log.warning(
                            f'{self!r}: failed to set funcgen '
                            f'for (crate, slot) = {ib.get_id()}')

                else:
                    # We successfully set the function generator for this board.
                    # Break out of the while loop.
                    break

                finally:
                    await asyncio.sleep(0)

        return f'Function generator function set to {function}({kwargs!r})'


    @endpoint('set-gtx-power')
    async def set_gtx_power(self, ib_serial=None, power=13, link_type=None):
        """
        Set gtx power of backplane links for a specific fpga motherboard.

        Parameters:
        -----------
        ib_serial (str):  serial number of iceboard
        power (int):  gtx power level. Integer in the range 0-15. The fpga_master default level is 13.
        """
        if self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas:
            if ib_serial:
                ib = self.fpga_master.fpgas.ib.get(serial=ib_serial)
                ib.BP_SHUFFLE.set_tx_power(int(power), link_type)
                self.log.info(
                    f'{self!r}: Set gtx power level of '
                    f'FCC{ib.get_crate_number(default=0):02d}{ib.slot-1:02d} (SN{ib.serial}) to {power}.')

            else:
                self.fpga_master.fpgas.ib.BP_SHUFFLE.set_tx_power(int(power), link_type)
                self.log.info(f'{self!r}: Set gtx power level to {power} of on all Iceboards.')


class FPGAMasterAsyncRESTClient(AsyncRESTClient):

    DEFAULT_PORT = FPGAMasterAsyncRESTServer.DEFAULT_PORT

    def __init__(self, hostname='localhost', port=DEFAULT_PORT):
        super().__init__(
            hostname=hostname,
            port=port,
            server_class=FPGAMasterAsyncRESTServer,
            heartbeat_string=None)

    def print_result(self, d):
        if d == {}:
            print('ok')
        elif 'error' in d:
            print('Error:', d['error'].rstrip())
        else:
            print(json.dumps(d, sort_keys=True, indent=2))


    async def nop(self):
        print('Doing nothing')

    async def raise_exception(self):
        raise RuntimeError('You asked for it') # for debugging

    async def get_methods(self):
        return self.get('methods')

    async def ping(self):
        """
        Test connection to fpga_master.
        """
        import random
        nonce = random.getrandbits(32)
        r = await self.post('echo', nonce=nonce)
        if 'nonce' in r and nonce == int(r['nonce']):
            print("ok")
            return
        self.print(f"Internal error!. Server reply was: {r!r}")

    async def set_state(self, state):
        r = await self.post('set-state', state=state)
        self.print_result(r)


    async def start(self, **config):
        """
        Start fpga_master with specified config file.
        """
        if not config:
            raise ValueError('A YAML configuration filename:object must be specified')
        # if isinstance(config, str):
        #     config = load_yaml_config(config.encode('ascii'))
        self.log.info('Client start')
        self.log.info(f'{self!r}: Sending start command to server')
        reply = await self.post('start', **config)
        self.log.info(f'{self!r}: Reply to start command is: {reply!r}')
        self.log.info('Client started')
        while True:
            try:
                status = await self.status() # raise exception if start failed

                self.log.info(f"{self!r}:  Current state is: {status['state']}, is_ready={status['is_ready']}")
                if status['is_ready']:
                    self.log.info(f'{self!r}: start process is completed')
                    return status['start_result']
            except RuntimeError as e:
                status = dict(state='RuntimeError while polling fpga_master status')
                print(f'*** {self!r} Client get_status got an exception:{e!r}\n.')
                if 'timeout' in str(e).lower():
                    print("This is apparently a timeout. We'll ignore it...\n")
                else:
                    raise e
            self.log.info(
                f"{self!r}: Waiting for the START process to complete. "
                f"Current state is: {status['state']}")
            await asyncio.sleep(1)

    async def status(self):
        """
        Get fpga_master server status.

        Raises an exception if the start process failed.
        """
        result = await self.get('status')
        return result

    async def config(self):
        """
        Get the full configuration currently loaded in fpga_master.

        Returns None if no configuration has been loaded (i.e. the server
        is running but /start has not yet been called).
        """
        result = await self.get('config')
        return result

    async def stop(self):
        """
        Stop fpga_master.
        """
        r = await self.get('stop')
        self.print_result(r)

    async def get_current_gain_filename(self):
        """
        Get information about the current digital gains file.
        """
        current_gain_info = await self.get('get-current-gain-filename')
        return current_gain_info

    async def get_frequency_map(self):
        """
        Print fpga_master status.
        """
        m = await self.get('get-frequency-map')
        self.print_result(m)

    async def get_frame_time(self):
        """
        Get the current frame number and gps time.
        """
        gps_time = await self.get('get-frame-time')
        return gps_time

    async def get_frame0_time(self):
        """
        Get the gps time corresponding to frame 0.
        """
        gps_time = await self.get('get-frame0-time')
        return gps_time

    async def get_channelizer_output(self):
        """
        Get the channelizer output buffer.
        """
        channelizer_output_buffer = await self.get('get-channelizer-output')
        return channelizer_output_buffer


    async def get_hw_map(self):
        """
        Get hardware map
        """
        hwm = await self.get('get-hw-map')
        # Save hardware map
        time_str = datetime.datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')
        pickle.dump(hwm, open( f'/home/chime/ch_acq/{time_str}_hardware_map.pkl', 'wb'))
        # Print hardware map
        for key in np.sort(hwm.keys()):
            print(f'{key}: {hwm[key]}')
        return hwm

    async def load_gains(self, update_id=None, bank=0, when='now'):
        """
        Load digital gains.
        """
        res = await self.post('load-gains', update_id=update_id, bank=bank, when=when)
        return res

    async def call_fpga_array_method(self, method_name, **kwargs):
        """
        For debugging: call a public FPGAArray or array-wide method on the server.
        """
        return await self.post('call-fpga-array-method', method_name=method_name, kwargs=kwargs)

def main():
    """ Command-line interface to operate the FPGAMaster server.

    ./fpga_master.py [config] [command {args}] [--host hostname] [--port port_number] [--no-run | --run] [--no-start]

    where:
        *config* : configuration in the format [[*filename*]:][*path_to_config_object*]
        *command* : the name of a FPGAMaster client method.
        --host: hostname of the server. Overrides the hostname found in the config. Default is 'localhost'.
        --port: port number of the server. Overrides the port number found in the config.  Default is 54321.
        --run: run the client/server until Ctrl-C is pressed. Default when no command is provided.
        --no-run: Do not run the client/server even if no comman dis provided.
        --no_start: do not attempt to initialize the server even if a configuration is provided.

    The `fpga_master` command is invoked from the command line with::

        ./fpga_master.py arguments...  # linux only
        python fpga_master.py arguments

    Or from an ipython interactive session::

        run -i fpga_master arguments

    Operations done:

        1. Create client:

            - Always starts a client that connects to server at address specified in config or as
              overriden by --host and --port.

        2. Create server if none already esists:

            - If there is no server, a server is created at localhost on the port specified in the
              config or as overriden by --port, unless -no-server is specified

        3. Initialize server with config file if requested:

            - If no config is present, or if --no-start option is specified, the server is not started
            - If there is a config file, the 'start' command is sent along with the specified
              config. If the server is already started with a different config, an error will be
              raised.

        4. Execute command or run server:

            - If a command and arguments are specified, the corresponding client methods commands
              are invoked. Those generally pass on the command to the corresponding server endpoint.
            - If no command is specified and a local server was started, the client (and locally
              started server if any) are run continually until stopped by Ctrl-C. Bypassed if --no-
              run is specified

    Examples:

    Create and initialize and run a new local server  or initialize an existing server::

        ./fpga_master.py jfc.erh

    Create an non-initialized server

        ./fpga_master.py  # starts server on localhost:54321
        ./fpga_master.py config --no-start # starts server at address specified in config

    Send a command to server:

        ./fpga_master stop # send stop command to server on localhost:54321
        ./fpga_master jfc.erh power_off # power off supplies used by server running at theaddress specified in the jfc.erh config
    """
    # Setup logging
    log.setup_basic_logging('INFO')

    client, server = run_client(sys.argv[1:], FPGAMasterAsyncRESTServer, FPGAMasterAsyncRESTClient, object_name ='FPGAMaster')
    fm = None
    if server and server.fpga_master:
        fm = server.fpga_master
        print("   fm: FPGAMaster object")
    return client, server, fm

if __name__ == '__main__':
    client, server, fm = main()
