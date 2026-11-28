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
    """JSON-safe firmware config for raw_acq REST start (includes corr maps)."""
    return sanitize_for_json(fw_config)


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
        self.gain_hdf5 = None
        # Held by a gain calculation, which owns the raw-data capture until it restores it
        self._gain_operation_lock = asyncio.Lock()


    def __repr__(self):
        return f'{self.__class__.__name__}()'

    def set_config(self, config):
        self.config = NameSpace(config)

    def get_data_config(self, source=None):
        """Compose ``{raw, corr}`` dict for REST from array getters.

        ``source`` is ignored; raw/corr configs are always assembled from
        ``self.fpgas``.
        """
        raw = self.fpgas.get_raw_data_config()
        corr = self.fpgas.get_corr_data_config()
        return {
            "raw": None if raw is None else raw.as_dict(),
            "corr": None if corr is None else corr.as_dict(),
        }


    #####################################
    # RAW_ACQ management methods
    #####################################


    async def start_raw_acq_servers(self):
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
                        recv_ports[server_name].append(dict(port=port_id, sources=[(ib.hostname, ib.port)]))
                else:
                    # Port number is non-zero, so we ask the receiver to use this exact port
                    port_id = port_entry.port or 0
                    src_addresses = [(ib.hostname, ib.port) for ib in port_entry.iceboards]
                    recv_ports[server_name].append(dict(port=port_id, sources=src_addresses))



        # Start the receivers concurrently
        start_results = await asyncio.gather(*[raw_acq_server.start(
                name=recv_names[server_name],
                ports=recv_ports[server_name],
                stream_ids=self.raw_acq_stream_ids[server_name],
                config=firmware_config_for_rest(self.get_data_config()),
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
                    self.log.info(f'{self!r} Setting data transmission address of board {ib.get_id()} to {ip_addr}:{port}({eth_addr})')
                    await ib.set_udp_data_target_address_async(ip_addr, port, eth_addr)
        await self._sync_raw_acq_data_config()
        self.log.info(f'{self!r}: RawAcq server setup successfully')


    async def start_fpga_raw_data_transmission(self, capture_rate=None, capture_source=None, tmux_factor=None, sync=False):
        """ Configure the FPGAs to transmit raw data.

        This is the static baseline data capture configuration that cannot be
        dynamically changed without sync(). See set_fpga_data_capture() for
        on-the-fly rource and rate changes.

        Parameters:

            capture_rate (float): Number of frames to send per second.

            capture_source (str): selects the data source. 'adc':  the data is taken after the function generator (sorry, non
                intuitive). `scaler`: the data is taken after the scaler. Default is 'scaler'.

            tmux_factor (int): Number between 0 and 64.  Raw data transmission is staggered across FPGAs in the array
                with a step size equal to tmux_factor * 524.288 microsec.

        If no arguments are provided, the FPGA will be set to transmit data at the idle rate and from source defined in the config file.
        """
        conf = self.config.fpga.raw_data_capture
        capture_source = capture_source or conf.capture_source
        capture_rate = capture_rate or conf.baseline_capture_rate
        tmux_factor = tmux_factor or conf.tmux_factor
        # Frames per capture burst (default 1). Gain calibration in a multi-frame scaler
        # capture mode (fft_2x needs 2, fft_full 4 on ICE) needs it here: this static profile
        # is set before the final sync, and the gain step cannot change it.
        frames_per_burst = conf.get('frames_per_burst', 1)
        capture_period = (1 / capture_rate) if capture_rate else 0 #Py3: guaranteed to be a float

        for server_name, ibs in self.raw_acq_ibs.items():
            # Compute a transmission delay for each board to prevent them from sending their data all at the same time
            for ib in ibs:
                (crate, slot) = ib.get_id(default_crate=0, default_slot=0)
                # send_delay = int(tmux_factor * (16 * crate + slot))
                send_delay = int(tmux_factor * (slot))

                self.log.info(
                    f'{self!r}: Starting data capture on {ib!r} '
                    f'with period={capture_period}, source={capture_source}, '
                    f'send_delay={send_delay}')

                if capture_period:
                    ib.start_data_capture(period=capture_period, source=capture_source, send_delay=send_delay,
                                          frames_per_burst=frames_per_burst)
                else:
                    ib.stop_data_capture()

        # If not done explicitely later, we must issue sync command after starting raw data capture,
        # otherwise raw frames will not be synced across boards.
        if capture_period and sync:
            await self.fpgas.sync_async()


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

        conf = self.config.fpga.raw_data_capture
        capture_source = source or conf.capture_source

        ib_chans = self.fpgas.get_iceboards(targets, lane_type='chan').items() # Py3: This is now a dictview

        for (ib, channels) in ib_chans:
            ib.set_data_capture(channels=channels, sub_period=capture_rate, source=capture_source)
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

    async def _sync_raw_acq_data_config(self):
        """Push updated data decoder config to all raw_acq servers.

        *** TODO: check if we need this method.
        """
        if not self.raw_acq:
            return
        tasks = []
        for server_name, server in self.raw_acq.items():
            ibs = self.raw_acq_ibs.get(server_name)
            if not ibs:
                continue
            fw = firmware_config_for_rest(self.get_data_config())
            tasks.append(server.update_config(fw))
        if tasks:
            await asyncio.gather(*tasks)

    async def _final_sync_async(self, ca, fpga_conf):
        """Run the final array-wide sync, with ``fpga.sync_params`` if it is enabled.

        The section is optional (the corr16 example config has none). ``enable`` selects
        the config parameters and is not itself a ``sync_async`` argument.
        """
        sync_params = fpga_conf.get('sync_params', None)
        params = dict(sync_params.as_dict()) if sync_params is not None else {}
        if params.pop('enable', False):
            # Use config params
            await ca.sync_async(**params)
        else:
            # Use default params
            await ca.sync_async()

    @staticmethod
    def _gain_capture_data_type(fpga, scaler_cap_data_type=None):
        """Return the scaler capture mode for a direct gain calibration on ``fpga``.

        An explicit ``scaler_cap_data_type`` is returned unchanged. By default ICE (PROBER)
        captures the full-resolution FFT (``fft_full``, all 24 bits): the exact gains divide by
        the per-bin RMS, and ``fft_2x`` (top 16 bits) puts quiet bins below one count. CRS (UCAP)
        uses ``fft_2x``, which already carries 32 bits.
        """
        if scaler_cap_data_type is not None:
            return scaler_cap_data_type
        if fpga.CAPTURE_TYPE == 'PROBER':
            return 'fft_full'
        elif fpga.CAPTURE_TYPE == 'UCAP':
            return 'fft_2x'
        else:
            raise RuntimeError(f'Direct gain calibration is not supported on capture engine {fpga.CAPTURE_TYPE!r}')

    def _check_gain_capture_burst(self, scaler_cap_data_type, frames_per_burst):
        """Raise if the static capture profile has fewer frames per burst than the gain capture needs.

        A multi-frame scaler capture mode needs that many consecutive frames per burst (as
        ``SCALER.update_config`` derives the interleave factor: fft_2x 2, fft_full
        2 * FFT_BINS_PER_WORD), or raw_acq assembles spectra from unrelated frames. Only the
        PROBER capture is sent in frame bursts.
        """
        for ib in self.fpgas.ib:
            fpga = ib.fpga
            if fpga.CAPTURE_TYPE != 'PROBER':
                continue
            cap_type = self._gain_capture_data_type(fpga, scaler_cap_data_type)
            needed = {'fft_2x': 2, 'fft_full': 2 * int(fpga.FFT_BINS_PER_WORD)}.get(cap_type, 1)
            if frames_per_burst < needed:
                raise ValueError(
                    f'{self!r}: gain capture mode {cap_type!r} needs {needed} frames per burst but the '
                    f'capture profile sends {frames_per_burst}. Set '
                    f'fpga.raw_data_capture.frames_per_burst to {needed} (or more) in the config.')

    async def _configure_gain_scaler_capture(self, targets, scaler_cap_data_type, capture_rate):
        """Configure scaler bypass FFT capture and refresh raw_acq decoder state."""
        ib_chans = self.fpgas.get_iceboards(targets, lane_type='chan').items()
        for ib, channels in ib_chans:
            ib.set_scaler_output_modes(
                bypass=True,
                cap_data_type=scaler_cap_data_type,
                channels=channels)
            fpga = ib.fpga
            if fpga.CAPTURE_TYPE == 'PROBER':
                # PROBER_USER_FLAGS is 1 at power-up. It replaces the low nibble of every
                # byte the prober captures from the scaler with the TUSER flags, which
                # corrupts the FFT values the gain calculation measures (gains ~25x too
                # low, all-zero 4-bit output). It only affects the prober's capture FIFO,
                # not the scaler's main 4-bit + flags output to the corner turn/correlator.
                # Each channel's 4/8-bit mode is passed back unchanged.
                for ch in channels:
                    fpga.set_scaler_eight_bit(
                        scaler_eight_bit=not fpga.chan[ch].SCALER.FOUR_BITS,
                        prober_user_flags=False,
                        channels=[ch])
            ib.set_data_capture(
                channels=channels,
                sub_period=capture_rate,
                source='scaler')
            await asyncio.sleep(0)
        # set_scaler_output_modes / set_data_capture already refreshed the cached
        # firmware config; avoid another BSB read here (can timeout under load).
        await self._sync_raw_acq_data_config()

    async def compute_gains(self,
                            targets=None,
                            method='direct',
                            capture_rate=23,
                            save_gains=False,
                            enable=True,
                            noise_injection=None,
                            number_of_fft_averages=100,
                            number_of_gain_update_iterations=20,
                            weight=0.2,
                            initial_gains=[('*', [1.0, 22])],
                            scaler_cap_data_type=None,
                            post_gain_bits=None,
                            target_rms=None,
                            serial=False):
        """Compute digital gains using the direct or legacy iterative method.

        Only one gain calculation runs at a time: it owns the raw-data capture until it
        restores it, so a second request raises instead of interleaving with the first.

        ``serial=True`` (used by `serial_compute_gains`) treats ``targets`` as a list of
        groups calibrated one after the other. The direct method does so within one gain
        capture phase.
        """
        if not enable:
            return
        if self._gain_operation_lock.locked():
            raise RuntimeError('A gain calculation is already in progress')
        async with self._gain_operation_lock:
            if method == 'iterative':
                for group in (targets if serial else [targets]):
                    if serial:
                        self.log.info(f"{self!r}: serial_compute_gains: Computing gains for target: {group}")
                    await self.compute_iterative_gains(
                        targets=[group] if serial else group,
                        capture_rate=capture_rate,
                        save_gains=save_gains,
                        noise_injection=noise_injection,
                        number_of_fft_averages=number_of_fft_averages,
                        number_of_gain_update_iterations=number_of_gain_update_iterations,
                        weight=weight,
                        initial_gains=initial_gains)
                return
            return await self.compute_direct_gains(
                targets=targets,
                capture_rate=capture_rate,
                save_gains=save_gains,
                noise_injection=noise_injection,
                number_of_fft_averages=number_of_fft_averages,
                scaler_cap_data_type=scaler_cap_data_type,
                post_gain_bits=post_gain_bits,
                target_rms=target_rms,
                serial=serial)

    GAIN_ADC_FLAG_ATTEMPTS = 10  # gain captures tried before giving up on raised ADC flags

    async def compute_direct_gains(self,
                                   targets=None,
                                   capture_rate=23,
                                   save_gains=False,
                                   noise_injection=None,
                                   number_of_fft_averages=100,
                                   scaler_cap_data_type=None,
                                   post_gain_bits=None,
                                   target_rms=None,
                                   serial=False):
        """Compute exact float digital gains in one shot from full-resolution FFT RMS.

        ``scaler_cap_data_type=None`` selects the platform's gain capture mode (ICE fft_full,
        CRS fft_2x; see ``_gain_capture_data_type``).

        With ``serial=True``, ``targets`` is a list of groups: the gain capture is set up
        once for all of them, each group is calibrated and written in turn, and the normal
        capture is restored once at the end.
        """
        ib_chans = self.fpgas.get_iceboards(targets, lane_type='chan').items()
        if not ib_chans:
            self.log.error(
                f'{self!r}: No target board was found for the specified '
                f'targets {targets}. Available boards are '
                f'{[ib.get_id() for ib in self.fpgas.ib]}')
            raise RuntimeError('No target board was found for the specified patterns')
        scaler_cap_data_type = self._gain_capture_data_type(
            next(iter(ib_chans))[0].fpga, scaler_cap_data_type)

        channels = ', '.join(str(ib.get_id()) + str(ch) for ib, ch in ib_chans)
        self.log.info(
            f'{self!r}: *** Gain calculator : Starting compute_direct_gains() '
            f'on the following channels: {channels}')

        if noise_injection is not None:
            raise AttributeError('Noise injection settings are not yet '
                                 'supported for gain computations')

        if target_rms is None:
            target_rms = 1.5 * np.sqrt(2)

        async def calibrate(group_targets):
            """Capture, compute and write the gains of ``group_targets`` (gain capture set up)."""
            ib_chans = self.fpgas.get_iceboards(group_targets, lane_type='chan').items()
            group_post_gain_bits = post_gain_bits
            server_channel_ids, server_stream_ids, _, _, _ = (
                self._collect_gain_calc_server_maps(ib_chans))

            first_ib, _ = next(iter(ib_chans))
            n_bins = int(first_ib.fpga.NUMBER_OF_FREQUENCY_BINS)

            first_ch = sorted(next(iter(ib_chans))[1])[0]
            scaler_cfg = first_ib.fpga.chan[first_ch].SCALER.update_config()
            # Validate before capturing: a multi-frame capture mode needs that many consecutive
            # frames per burst, or raw_acq assembles spectra from unrelated frames.
            interleave = int(scaler_cfg.capture_format.fmt_interleave_factor or 1)
            burst = getattr(first_ib.fpga, '_capture_pkt_frames_per_burst', None)
            if first_ib.fpga.CAPTURE_TYPE == 'PROBER' and burst is not None and int(burst) < interleave:
                raise ValueError(
                    f'{self!r}: gain capture mode {scaler_cap_data_type!r} needs {interleave} frames per '
                    f'burst but the capture profile sends {burst}. Set '
                    f'fpga.raw_data_capture.frames_per_burst to {interleave} (or more) in the config.')
            if group_post_gain_bits is None:
                # Derive the scale from the capture just configured: the RMS is measured on the top
                # fmt_data_width bits of the FFT (ICE fft_2x: 16 of 24 -> 28; CRS: 32 -> 44).
                group_post_gain_bits = calculate_gains.post_gain_bits_for_capture(
                    scaler_cfg.capture_format.fmt_data_width,
                    output_bits=8 if scaler_cfg.eight_bit else 4)
                self.log.info(f'{self!r}: *** Gain calculator : post_gain_bits={group_post_gain_bits} '
                              f'(capture data width {scaler_cfg.capture_format.fmt_data_width})')

            wait_time = min(
                2.56e-6 * 2**(capture_rate + 1) * number_of_fft_averages / 2, 1.0)

            async def direct_gains(server, channel_ids, stream_ids):
                """Compute (without writing) the gains of one raw_acq server's channels."""
                if not channel_ids:
                    return {}
                # Index into this server's channel_ids (the array-wide map indexes all servers)
                local_sid_index_map = {sid: i for i, sid in enumerate(stream_ids)}
                self.log.info(
                    f'{self!r}: *** Gain calculator : Starting direct gain '
                    f'calculator process')
                gc = calculate_gains.DirectGainCalc(
                    channel_ids=channel_ids,
                    stream_ids=stream_ids,
                    target_rms=target_rms,
                    post_gain_bits=group_post_gain_bits,
                    n_bins=n_bins)
                await server.start_fft_rms(
                    stream_ids=stream_ids,
                    target_gain_bank=0,
                    number_of_frames=number_of_fft_averages)
                while not gc.is_done():
                    self.log.info(
                        f'{self!r}: *** Gain calculator : waiting for averaged '
                        f'FFT RMS data from raw acq')
                    await asyncio.sleep(wait_time)
                    sids, rms = await server.get_fft_rms()
                    if not sids:
                        continue
                    self.log.info(
                        f'{self!r}: *** Gain calculator : Got FFT RMS values '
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
                            value=np.mean(np.array(rms)[j, 1:]))
                        self.gain_calc_metrics.add(
                            'fpga_gain_calc_percent_complete',
                            stream_id=sid, channel_id=cid,
                            value=gc.percent_done())

                filtered_gains, mask = gc.get_filtered_gains()
                self.log.info(
                    f'{self!r}: *** Gain calculator : Finished computing direct '
                    f'gains for {len(filtered_gains)} channels.')
                return filtered_gains

            # A capture during which an ADC clipped measures a wrong RMS. Clear the ADC
            # overrange/overvoltage flags, capture, and use the gains only if no target channel
            # raised a flag meanwhile; otherwise capture again. All servers' gains are written
            # together, once, so a failure writes nothing.
            for attempt in range(1, self.GAIN_ADC_FLAG_ATTEMPTS + 1):
                for ib, _ in ib_chans:
                    gpio = ib.fpga.GPIO
                    gpio.ADC_OR_CLEAR = 0xff
                    gpio.ADC_OR_CLEAR = 0
                    gpio.ADC_OV_CLEAR = 0xff
                    gpio.ADC_OV_CLEAR = 0
                gain_sets = await asyncio.gather(*[
                    direct_gains(
                        raw_acq_server,
                        server_channel_ids[raw_acq_server_name],
                        server_stream_ids[raw_acq_server_name])
                    for raw_acq_server_name, raw_acq_server in self.raw_acq.items()
                    if server_channel_ids[raw_acq_server_name]])
                flagged = []
                for ib, chans in ib_chans:
                    gpio = ib.fpga.GPIO
                    adc_or, adc_ov = int(gpio.ADC_OR), int(gpio.ADC_OV)
                    mask = sum(1 << int(ch) for ch in chans)
                    if (adc_or | adc_ov) & mask:
                        flagged.append(
                            f'board={ib.get_id()} channels={list(chans)} mask=0x{mask:02x} '
                            f'ADC_OR=0x{adc_or:02x} ADC_OV=0x{adc_ov:02x}')
                if not flagged:
                    gains = {}
                    for gain_set in gain_sets:
                        gains.update(gain_set)
                    await self.fpgas.set_gains_async(gains=gains, bank=0, when='now')
                    break
                self.log.warning(
                    f'{self!r}: ADC flags were raised during direct gain capture attempt '
                    f'{attempt}/{self.GAIN_ADC_FLAG_ATTEMPTS}; retrying. {"; ".join(flagged)}')
            else:
                raise RuntimeError(
                    f'ADC flags remained set after {self.GAIN_ADC_FLAG_ATTEMPTS} direct gain capture '
                    f'attempts; no gains were written. Reduce the input level. {"; ".join(flagged)}')

        # Restore the normal raw-data capture however the calibration ends: a failure (e.g.
        # raised ADC flags) used to leave the boards in the fast gain capture.
        try:
            await self._configure_gain_scaler_capture(
                targets=targets,
                scaler_cap_data_type=scaler_cap_data_type,
                capture_rate=capture_rate)
            for group in (targets if serial else [targets]):
                if serial:
                    self.log.info(f"{self!r}: serial_compute_gains: Computing gains for target: {group}")
                await calibrate([group] if serial else group)
        finally:
            await self.set_fpga_data_capture(
                targets=targets,
                capture_rate=self.config.fpga.raw_data_capture.get('capture_rate', 23),
                source=None)

        if save_gains:
            self.log.info(f'{self!r}: *** Gain calculator : saving gains')
            await self.save_gains(bank=0)

    async def compute_iterative_gains(self,
                     targets=None,
                     capture_rate=23,
                     save_gains=False,
                     enable=True,
                     noise_injection=None,
                     number_of_fft_averages=100,
                     number_of_gain_update_iterations=20,
                     weight=0.2,
                     initial_gains=[ ('*', [1.0, 22])]):
        """
        Perform the iterative process of computing the optimal digital gains on the FPGA to acheive the target RMS on specified target channels.

        Parameters:

            targets: list of tuples (or dict) describing the (crate, board,
                channel) (or {crate:c, board:b, channel:ch}) whose gains needs
                to be recomputed. Missing elements, `None` or  ``"*"`` is treated
                as a wildcard.

            capture_rate (int): Sets how fast the data is to be temporarily
                transmitted and captured for the selected channel. This sets
                the number of frames between captures, which is a power of 2
                set by ``Nframes=2**(capture_rate+1)``. Independently of this,
                the rate cannot be slower than the promary capture rate set at
                FPGA initialization.

            enable (bool): if False, nothing is done.

            noise_injection: noise injection parameters to be set for these
                gains computations. If it evaluates to False, noise injection
                parameters are not set. Note that multiple channels might be
                affected by this, not just the sleected channels.

            number_of_fft_averages (int): Number of FFT frames that will be
                captured and averaged before returning the averages spectrum
                that will be used to perform a gain update iteration. Defaults
                to 100. This parameter and the capture rate affects the speed
                at which the gain computations will occur

            number_of_gain_update_iterations: Number of incremental gain
                updates that will be performed before the final gain solution.

            weight (float). NUmber between 0 and 1. Indicates the weigh of the
                new data in theevolving gain solution.

            initial_gains (list):  list of [(target, (glin, glog)),...] describing the initial
                gains to be used to start computing new gains.


        Examples:

            chan_id = [(0,1), (1,3,4)] or [{crate:0, slot:1}, {crate:1, slot:3, channel:4}] # Select all channels of board in crate 0 slot 1, and channel 4 of crate 1 slot 3.
            chan_id = None # Selects all boards and channels in the array
            chan_id = [(4,'*', 5)] or [(4, None, 5)] or [{crate:4, channel:5}, {crate:4, slot:'*', channel:5}  # select channel 5 of all boards in crate 4

        """

        # Make sure gain calculation is enabled
        if not enable:
            return

        # Get a {iceboard:[list_of_channels]} dict of selected channels
        ib_chans = self.fpgas.get_iceboards(targets, lane_type='chan').items()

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

        # Set the source and data capture rate for target channels
        await self.set_fpga_data_capture(targets=targets,
                                         capture_rate=capture_rate,
                                         source='scaler')

        if noise_injection is not None:
            raise AttributeError('Noise injection settings are not yet '
                                 'supported for gain computations')

        server_channel_ids, server_stream_ids, all_channel_ids, all_stream_ids, sid_index_map = (
            self._collect_gain_calc_server_maps(ib_chans))

        # load the current gains as initial gains if an initial gain table is not provided.
        if not initial_gains:
            initial_gains = [(cid, gains) for cid, gains in (await self.fpgas.get_gains_async(bank=0)).items() if cid in all_channel_ids]

        # compute an approxitame amount of time to wait for the data, which is 1/2 of the time it should date to accumulate
        wait_time = min(2.56e-6 * 2**(capture_rate + 1) * number_of_fft_averages / 2, 1.0)


        async def iterate_gains(server, channel_ids, stream_ids):

            self.log.info(
                f'{self!r}: *** Gain calculator : Starting gain calculator '
                f'iterator process')
            # Greate a gain calculator engine
            gc = calculate_gains.GainCalc(
                channel_ids=channel_ids,
                stream_ids=stream_ids,
                n_iterations=number_of_gain_update_iterations,
                weight=weight,
                initial_gains=initial_gains)
            # Set all the initial gains on bank 0
            bank = 0


            # print(f'compute_gains: setting the initial gain of {gc.get_gains()}')
            await self.fpgas.set_gains_async(gains=gc.get_gains(),
                                             bank=bank,
                                             when='now')
            # start the integration of FFT data for specified channels
            # We will iterate until all channels have a solution, or until we have reached an iteration limit
            iteration = 0
            fft_rms_requested = {sid:False for sid in stream_ids}

            while True:
                self.log.info(
                    f'{self!r}: *** Gain calculator: '
                    f'Acquiring data block {iteration}')
                required_sids = [sid for (sid, requested)
                                 in fft_rms_requested.items() if not requested]
                await server.start_fft_rms(
                    stream_ids=required_sids,
                    target_gain_bank=bank,
                    number_of_frames=number_of_fft_averages)
                # Flag the stream IDs that that we required. They may or may not come in immediatly on the next poll.
                for sid in required_sids:
                    fft_rms_requested[sid] = True

                while True:
                    self.log.info(
                        f'{self!r}: *** Gain calculator : waiting for '
                        f'averaged FFT data from raw acq')
                    await asyncio.sleep(wait_time)
                    sids, rms = await server.get_fft_rms()
                    if sids:
                        break
                # self.log.info('%r: *** Gain calculator : Got FFT RMS values for Channel ID: Stream ID%s' % (self,
                #     ', '.join('%s:%i' % (channel_ids[sid_index_map[sid]], sid) for sid in sids if sid in sid_index_map)))
                self.log.info(
                    f'{self!r}: *** Gain calculator : Got FFT RMS values '
                    f'for {len(sids)} channels')
                new_gains = gc.update_gains(np.array(sids), np.array(rms))
                # bank ^= 1 # switch bank  # Can't do that right now: the formware does not switch glog
                await self.fpgas.set_gains_async(gains=new_gains, bank=bank, when='now')
                # Indicate we need to request new rms values for the channels that were just processed
                for sid in sids:
                    fft_rms_requested[sid] = False

                self.gain_calc_metrics.add('fpga_gains_done', value=np.sum(gc.done))
                # generate some metrics

                for cid, (glin, glog) in new_gains.items():
                    self.gain_calc_metrics.add(
                        'fpga_gain_value',
                        channel_id=cid,
                        value=np.mean(glin[1:]) * 2**glog)

                for j, sid in enumerate(sids):
                    if sid not in sid_index_map:
                        continue
                    bix = sid_index_map[sid]
                    cid = channel_ids[bix]
                    self.gain_calc_metrics.add(
                        'fpga_gain_calc_rms',
                        stream_id=sid, channel_id=cid,
                        value=np.mean(np.array(rms)[j, 1:]))
                    self.gain_calc_metrics.add(
                        'fpga_gain_calc_iteration',
                        value=iteration)
                    self.gain_calc_metrics.add(
                        'fpga_gain_calc_channel_iteration',
                        stream_id=sid, channel_id=cid,
                        value=gc.iteration_number[bix])
                    self.gain_calc_metrics.add(
                        'fpga_gain_calc_percent_complete',
                        stream_id=sid, channel_id=cid,
                        value=gc.iteration_number[bix] / number_of_gain_update_iterations * 100.0)
                # if gc.is_done() or (iteration > 2 * number_of_gain_update_iterations):
                if gc.is_done():
                    break
                iteration += 1
                await asyncio.sleep(1)

            filtered_gains, mask = gc.get_filtered_gains()
            await self.fpgas.set_gains_async(gains=filtered_gains, bank=0, when='now')

            self.log.info(
                f'{self!r}: *** Gain calculator : Finished computing gains. '
                f'Gain calculations completed successfully for '
                f'{len(filtered_gains)} channels.')

        # Perform the gain iterations in parallel on all raw acq servers
        await asyncio.gather(*[iterate_gains(
            raw_acq_server, server_channel_ids[raw_acq_server_name],
            server_stream_ids[raw_acq_server_name])
            for raw_acq_server_name, raw_acq_server in self.raw_acq.items()])

        # Return the data capture of the selected channels to the source set in the config and to the baseline capture rate
        await self.set_fpga_data_capture(targets=targets, source=None)

        # If requested save the gains
        if save_gains:
            self.log.info(f'{self!r}: *** Gain calculator : saving gains')
            await self.save_gains(bank=0)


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
        """
        Wrapper for `compute_gains` that computes the gains for the target channels in serial.

        Parameters:

            targets: list of tuples (or dict) describing the ``(crate, board,
                channel)`` or ``{crate:c, board:b, channel:ch}`` whose gains needs
                to be recomputed. Missing elements, ``None`` or ``"*"`` are treated
                as a wildcard.  List will be iterated over and the channels matching
                each element of the list will have their gains computed in parallel.
                If not provided, then will default to  a list of the crates.

            ** accepts all other parameters for `compute_gains` **

        """

        targets = params.pop('targets', None)
        # If no targets were provided then we default to computing gains for one crate at a time
        if targets is None:
            targets = [[icecrate.crate_number, "*", "*"] for icecrate in self.fpgas.ic]

        # One gain operation for all groups: the direct method sets up the gain capture once,
        # calibrates the groups in turn and restores the normal capture once.
        await self.compute_gains(targets=targets, serial=True, **params)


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
        # None means "use the config" (as documented); an explicit 0, [] or False is kept.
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
        self.fpgas = ca = await fpga_array.FPGAArray(**fpga_array_params)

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

        init_level = fpga_array_params.get('init', None)
        if init_level is not None and init_level < 2:
            self.log.warning(
                f"fpga_array is initialized with init={init_level}. "
                "Aborting the rest of the FPGA array initialization.")
            return

        # Validation: a direct gain calibration in a multi-frame capture mode needs that many
        # frames per burst in the static capture profile, which is set before the final sync.
        # Check it now rather than after the whole bring-up.
        gain_conf = conf.fpga.compute_gains
        if gain_conf.get('enable', False) and gain_conf.get('method', 'direct') == 'direct':
            self._check_gain_capture_burst(
                gain_conf.get('scaler_cap_data_type', None),
                int(conf.fpga.raw_data_capture.get('frames_per_burst', 1)))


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

        # Start correlator before raw_acq so get_data_config() composes the
        # programmed firmware integration period for UCORR assembly.
        corr_config = self.config.fpga.get('firmware_correlator', {})

        if corr_config and corr_config.enable:
            self.log.info("Setting up firmware correlator")
            self.corr_firmware_integration_period = corr_config.firmware_integration_period
            self.corr_autocorr_only = corr_config.autocorr_only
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

        # Set-up raw_acq servers to receive data from the boards specified in
        # the config. This will set-up the FPGA data transmission ports.
        if conf.raw_acq.enable:
            self.log.info("Starting raw_acq servers")
            await self.start_raw_acq_servers()
        else:
            self.log.info('raw_acq disabled. Not starting any raw_acq servers.')

        if conf.raw_acq.enable:
            # Start raw_data capture
            self.log.info("Starting baseline raw data data capture")
            await self.start_fpga_raw_data_transmission(sync=False)
        else:
            self.log.info("raw_acq disabled. Not starting baseline raw data data capture")

        self.log.info("Synchronizing the array...")
        self.log.info("%%%%%%%%%%%%%%%%%%%%%%%%%%%%% This is the last SYNC %%%%%%%%%%%%%%%%%%%%%%%%%%%%%%%%%")
        await self._final_sync_async(ca, conf.fpga)
        self.log.info("%%%%%%%%%%%%%%%%%%%%%%%%%%%%% Last SYNC is done %%%%%%%%%%%%%%%%%%%%%%%%%%%%%%%%%")

        # save the time of frame0 after sync
        self.frame0_irigb_time = self.fpgas.get_sync_timestamp()

        if corr_config and corr_config.enable:
            # The final sync ends the integration in progress early; if its readout is still
            # running, UCORR latches the overrun flag (about one startup in two on SN0516).
            # Clear it once that readout is over (3 integrations), so rows from here on report
            # only real overruns.
            await asyncio.sleep(3 * self.corr_firmware_integration_period * self.SECONDS_PER_FRAME)
            flagged = await self.fpgas.reset_correlator_overrun_async()
            if flagged:
                self.log.info(f'{self!r}: overrun flag latched by the final sync on {flagged}; cleared')


        #######
        # Fom now on, we do not have to sync the array anymore
        #######


        # Clear errors accumulated during start and initialization
        self.log.info("Resetting FPGA statistics counters")
        self.reset_fpga_stats()
        if ca.get_operational_mode() in ['shuffle16', 'shuffle128', 'shuffle256', 'shuffle512']: # FIXME. Temporary hack to bypass crossbar and bp_shuffle stats for CRS platform.
            self.reset_crossbar_stats()
            self.reset_bp_shuffle_stats()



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

        # Compute new gains if requested
        if self.config.fpga.compute_gains.enable:
            await self.compute_gains(**conf.fpga.compute_gains)

        # self.log.info("Waiting for 2 seconds")
        # await asyncio.sleep(2)
        self.log.info("Finished initializing FPGAs")

        # Read the FPGA setting back from the FPGA
        self.log.info("Getting configuration data from all FPGAs")
        self.fpga_conf = await self.fpgas.get_system_config_async(basic=True)

        # Start storage of raw_data received by the raw_acq server in HDF5 files
        if self.config.raw_acq.enable:
            self.log.info("Starting Raw data HDF5 data capture")
            await self.start_hdf5_capture()

        # Start correlator data capture
        if corr_config and corr_config.enable:
            # The raw-capture start and the final sync follow start_correlators within about
            # a second; when one lands during a correlator readout it latches the overrun
            # flag, which then marks every packet for the whole run (SN0516, 2026-11-25).
            # Clear it once startup is done so it reports only overruns during data taking.
            flagged = await self.fpgas.reset_correlator_overrun_async()
            if flagged:
                self.log.info(f'{self!r}: overrun flag set before recording on {flagged}; cleared')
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

        # Convert the keys from serial numbers to (crate, slot, chan) tuples
        gains = {key_to_chan_id_map[key]: val
                    for key, val in gains.items() if key in key_to_chan_id_map}
            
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
            # Build one axis entry per populated channel, ordered by stream ID (so the axis order
            # matches the raw-capture stream order). The stored ``chan_id`` field is the positional
            # index into this axis, which is what DigitalGainArchive.set_gain()/read_gain() use to
            # address gain columns. It is deliberately NOT the stream ID: on CRS the stream ID is
            # sparse (stream_id = crate*256 + slot*16 + channel, with only 8 of every 16 populated),
            # so a dense stream-ID range would pad the axis with placeholder (0, 0, 0) entries whose
            # serial numbers collide with real input 0. Indexing by populated channel instead yields
            # a dense axis (128 inputs for a full 16-board CRS crate) with unique serial numbers.
            cid_by_sid = sorted(self.fpgas.get_stream_id_map().items(), key=lambda kv: kv[1])
            inputs = np.array(
                [(index, self._chan_id_to_serial_number(chan_id))
                 for index, (chan_id, stream_id) in enumerate(cid_by_sid)],
                dtype=axis_dtypes['input'])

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

            **accepts all other parameters for `FPGAMaster.compute_gains` **

        Example::

            curl  -H "Content-Type: application/json" -X POST http://localhost:54321/compute-gains -d '{"targets": [[0, 0, "*"]]}'
        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            self.log.warning(f"{self!r}: FPGA array is not ready to accept command")
            return dict(message="FPGA not ready")
        if self._gain_task_running():
            return aiohttp.web.json_response(
                dict(error='A gain calculation is already in progress'), status=409)

        # Use the config file's `compute_gains` values for any argument not given in the call,
        # as serial-compute-gains does (the method defaults are not the configured rate and mode).
        for key, val in self.fpga_master.config.fpga.compute_gains.items():
            params.setdefault(key, val)

        # Run compute_gains() in the background so we can return immediately.
        self._start_gain_task(self.fpga_master.compute_gains(**params))
        return dict(message='Gains update in progress')

    def _gain_task_running(self):
        """True while a gain calculation started from this server is running."""
        task = getattr(self, 'compute_gains_future', None)
        return task is not None and not task.done()

    def _start_gain_task(self, coro):
        """Run a gain calculation in the background and log it if it fails.

        Nothing awaits the task, so without the callback a failure (e.g. persistent ADC flags)
        would only appear as "Task exception was never retrieved", if at all.
        """
        def log_failure(task):
            if not task.cancelled() and task.exception() is not None:
                self.log.error(f'{self!r}: background gain calculation failed: {task.exception()!r}')
        self.compute_gains_future = asyncio.create_task(coro)
        self.compute_gains_future.add_done_callback(log_failure)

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
                dict(error='Data capture configuration is busy: a gain calculation currently '
                           'controls the capture source'), status=409)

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

            ** accepts all other parameters for `FPGAMaster.compute_gains` **

        Example::

            # Compute gains for crate 0 and then crate 1
            curl  -H "Content-Type: application/json" -X POST http://localhost:54321/serial-compute-gains -d '{"targets": [[0, "*", "*"], [1, "*", "*]]}'
        """
        if not (self.fpga_master and self.fpga_master.state == 'on' and self.fpga_master.fpgas):
            self.log.warning(f"{self!r}: FPGA array is not ready to accept command")
            return dict(message="FPGA not ready")

        if self._gain_task_running():
            return aiohttp.web.json_response(
                dict(error='A gain calculation is already in progress'), status=409)

        # Set any `compute_gain` keyword arguments not provided in the endpoint call
        # to the value in the config file
        for key, val in self.fpga_master.config.fpga.compute_gains.items():
            if (key not in params) and (key != 'targets'):
                params[key] = val

        # Compute gains. Run serial_compute_gains() in the background, as compute-gains does: the
        # coroutine was stored without being scheduled, so it never ran.
        self._start_gain_task(self.fpga_master.serial_compute_gains(**params))

        return dict(message='Serial gain update in progress')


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

                        frame0_ts = self.fpga_master.fpgas.get_sync_timestamp()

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
            self.fpga_master.fpgas.get_sync_timestamp()):

            frame0_ts = self.fpga_master.fpgas.get_sync_timestamp()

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
            await self.fpga_master.fpgas.sync_async()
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
                ib.CT.BP_SHUFFLE.set_tx_power(int(power), link_type)
                self.log.info(
                    f'{self!r}: Set gtx power level of '
                    f'FCC{ib.get_crate_number(default=0):02d}{ib.slot-1:02d} (SN{ib.serial}) to {power}.')

            else:
                self.fpga_master.fpgas.ib.CT.BP_SHUFFLE.set_tx_power(int(power), link_type)
                self.log.info(f'{self!r}: Set gtx power level to {power} of on all Iceboards.')


class FPGAMasterAsyncRESTClient(AsyncRESTClient):
    """REST client for a running FPGAMaster server."""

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
        with open(f'/home/chime/ch_acq/{time_str}_hardware_map.pkl', 'wb') as f:
            pickle.dump(hwm, f)
        # Print hardware map
        for key in sorted(hwm):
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
