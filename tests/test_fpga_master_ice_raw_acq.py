import asyncio
import inspect
from pathlib import Path
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from wtl.config import load_yaml_config
from wtl.namespace import NameSpace

import pychfpga.fpga_master as fpga_master_mod
from pychfpga.common.raw_data_packet_processor import RawDataPacketProcessor
from pychfpga.fpga_firmware.chfpga.chfpga import chFPGA
from pychfpga.raw_acq import receiver as raw_acq_receiver_mod
from pychfpga.raw_acq.raw_data_processor import RawDataProcessor


ROOT = Path(__file__).resolve().parents[1]


def load_config(path, name):
    return NameSpace(load_yaml_config(f"{ROOT / path}:{name}"))


@pytest.mark.parametrize(
    "path,name",
    [
        ("config/config_icebox.yaml", "ICEBOX"),
        ("config/example_corr16.yaml", "EXAMPLE"),
        ("config/config_test.yaml", "TEST"),
        ("config/config_crate012_corr16.yaml", "CRATE012_CORR16"),
    ],
)
def test_ice_corr16_configs_enable_raw_acq_with_ping(path, name):
    conf = load_config(path, name)

    assert conf.raw_acq.enable is True
    assert conf.raw_acq.no_ping is False
    assert conf.fpga.channelizer_params.offset_binary_encoding is False
    assert conf.fpga.compute_gains.data_capture.scaler_cap_data_type == "fft_full"
    assert conf.fpga.compute_gains.data_capture.frames_per_burst == 4
    assert conf.fpga.raw_data_capture.frames_per_burst == 1


def test_shuffle256_crate_example_config_is_consistent():
    """The crate example keeps the two profiles compatible (as fpga_master requires) and gives
    compute_gains only arguments it accepts."""
    conf = load_config("config/example_shuffle256_crate.yaml", "SHUFFLE256_CRATE")
    gain, normal = conf.fpga.compute_gains.data_capture, conf.fpga.raw_data_capture

    assert conf.fpga.fpga_array_params.mode == "shuffle256"
    assert conf.raw_acq.enable is True and conf.raw_acq.no_ping is False
    assert gain.baseline_capture_rate == normal.baseline_capture_rate
    assert gain.tmux_factor == normal.tmux_factor == 3
    assert (gain.capture_rate, gain.frames_per_burst, gain.scaler_cap_data_type) == (13, 4, "fft_full")
    assert conf.fpga.firmware_correlator.enable is False
    gain_args = set(conf.fpga.compute_gains) - {"enable", "data_capture"}
    assert gain_args <= set(inspect.signature(fpga_master_mod.FPGAMaster.compute_gains).parameters)


def test_crs_raw_acq_config_keeps_current_settings():
    conf = load_config("tests/configs/corr8.yaml", "corr8")

    assert conf.raw_acq.enable is True
    assert conf.raw_acq.no_ping is True
    assert conf.fpga.channelizer_params.offset_binary_encoding is False
    assert conf.fpga.compute_gains.data_capture.scaler_cap_data_type == "fft_2x"
    assert conf.fpga.compute_gains.data_capture.ucap_output == "cap"
    assert conf.fpga.raw_data_capture.ucap_output == "corr"


def test_dlite_crs_capture_profiles_select_ucap_outputs():
    conf = load_config("config/config_dlite.yaml", "UAPISHKA")

    assert conf.fpga.compute_gains.data_capture.scaler_cap_data_type == "fft_2x"
    assert conf.fpga.compute_gains.data_capture.ucap_output == "cap"
    assert conf.fpga.raw_data_capture.ucap_output == "corr"


def test_correlator_soft_integ_period_updates_corr_config():
    corr = NameSpace(config=NameSpace())
    fm = fpga_master_mod.FPGAMaster()
    fm.fpgas = NameSpace(ib=[NameSpace(fpga=NameSpace(CORR=corr))])

    fm._set_correlator_soft_integ_period(7)

    assert corr.config.soft_integ_period == 7


class _CaptureTestLogger:
    def debug(self, message):
        pass

    def info(self, message):
        pass

    def warning(self, message):
        pass


class _CaptureTestProber:
    PACKET_SEND_TIME = 2316 / 125e6
    DATA_SOURCE_TABLE = {
        "adc": 0,
        "funcgen": 0,
        "scaler": 1,
    }

    def __init__(self):
        self.RESET = 0
        self.SUB_PERIOD = 0
        self.source = None
        self.capture_config = None

    def set_data_source(self, source):
        self.source = source

    def config_capture(self, **config):
        self.capture_config = config


class _CaptureTestChannel:
    def __init__(self, number):
        self.chan_number = number
        self.PROBER = _CaptureTestProber()
        self.SCALER = SimpleNamespace(set_capture_data_type=lambda value: None)


class _CaptureTestUCAP:
    DATA_SOURCE_TABLE = {
        "funcgen": 0,
        "scaler": 255,
    }

    def __init__(self):
        self.USER_RESET = 0
        self.SUB_PERIOD = 0
        self.capture_config = None

    def set_data_capture(self, **config):
        self.capture_config = config


class _CaptureTestBoard:
    FRAME_PERIOD = 0.001
    FRAME_LENGTH = 2048

    def __init__(self, capture_type):
        self.CAPTURE_TYPE = capture_type or "PROBER"
        self.default_channels = [0, 1]
        self.logger = _CaptureTestLogger()
        self.chan_reset = 0
        self.trig = None
        self.receiver_config_updates = 0
        self._capture_pkt_frames_per_burst = None
        self.chan = {
            ch: _CaptureTestChannel(ch) for ch in self.default_channels}
        self.GPIO = SimpleNamespace(HOST_FRAME_READ_RATE=0)
        self.UCAP = _CaptureTestUCAP()
        self.config = SimpleNamespace(
            chan={
                ch: SimpleNamespace(
                    data_source=None,
                    prober_sub_period=None,
                    scaler_cap_data_type=None)
                for ch in self.default_channels
            },
            raw_capture=SimpleNamespace(
                source=None,
                channels=(),
                frames_per_burst=1,
                target_mode=0),
            mode=0,
            source=None,
        )

    def get_receiver_config(self, channels=None):
        self.receiver_config_updates += 1

    def get_chan_reset(self):
        return self.chan_reset

    def set_chan_reset(self, state):
        self.chan_reset = state

    def _normalize_channels(self, channels):
        return list(channels)

    def get_channelizers(self, channels=None):
        channels = self.default_channels if channels is None else channels
        return [self.chan[ch] for ch in channels]

    def set_trig(self, state):
        self.trig = state

    def stop_data_capture(self):
        self.trig = False
        if self.CAPTURE_TYPE == "PROBER":
            for channel in self.chan.values():
                channel.PROBER.RESET = 1
        else:
            self.UCAP.USER_RESET = 1

    start_data_capture = chFPGA.start_data_capture


@pytest.mark.parametrize(
    ("capture_type", "mode"),
    [("PROBER", 0), ("UCAP", 2)],
)
def test_start_data_capture_configures_and_activates(capture_type, mode):
    board = _CaptureTestBoard(capture_type)

    board.start_data_capture(
        period=0.1,
        channels=[0, 1],
        source="funcgen",
        verbose=0,
        mode=mode)

    assert board.chan_reset == 0
    assert board.trig == 1
    assert board.receiver_config_updates == 1
    if capture_type == "PROBER":
        assert all(ch.PROBER.RESET == 0 for ch in board.chan.values())
        assert all(
            ch.PROBER.SUB_PERIOD == 23
            for ch in board.chan.values())
    else:
        assert board.UCAP.USER_RESET == 0


def test_start_rejects_invalid_capture_geometry_before_writes():
    board = _CaptureTestBoard("PROBER")

    with pytest.raises(ValueError, match="between one and four"):
        board.start_data_capture(
            period=0.1, frames_per_burst=5, source="funcgen")

    assert board.trig is None
    assert board.receiver_config_updates == 0


def test_prober_send_delay_with_four_frame_bursts_is_accepted():
    """Staggered sends (tmux_factor > 0) with the 4-frame gain bursts: the old 3-frame
    buffer model refused any nonzero delay; the burst only has to be sent within the period."""
    board = _CaptureTestBoard("PROBER")

    board.start_data_capture(
        period=0.1, frames_per_burst=4, send_delay=45, source="funcgen", verbose=0)

    assert all(ch.PROBER.capture_config["send_delay"] == 45 for ch in board.chan.values())
    assert board.trig == 1


def test_prober_send_delay_beyond_the_period_is_rejected_before_writes():
    board = _CaptureTestBoard("PROBER")

    # 45 x 0.524 ms = 23.6 ms of delay does not fit a 20 ms period
    with pytest.raises(ValueError, match="exceeds the capture period"):
        board.start_data_capture(
            period=0.02, frames_per_burst=4, send_delay=45, source="funcgen", verbose=0)

    assert board.trig is None
    assert board.receiver_config_updates == 0


def test_prober_send_time_of_all_channels_counts_against_the_period():
    board = _CaptureTestBoard("PROBER")

    # 38 x 0.524 ms = 19.92 ms fits a 20 ms period alone, not with 2 channels x 4 packets to send
    with pytest.raises(ValueError, match="to send the burst of 2 channels"):
        board.start_data_capture(
            period=0.02, frames_per_burst=4, send_delay=38, source="funcgen", verbose=0)

    assert board.trig is None


def test_prober_without_send_delay_accepts_short_periods():
    board = _CaptureTestBoard("PROBER")

    board.start_data_capture(
        period=0.004, frames_per_burst=4, send_delay=0, source="funcgen", verbose=0)

    assert board.trig == 1


def test_prober_config_capture_rejects_a_send_delay_beyond_the_period():
    from pychfpga.fpga_firmware.chfpga.f_engine.prober import PROBER
    prober = object.__new__(PROBER)
    prober.fpga = SimpleNamespace(FRAME_PERIOD=2.56e-6)

    # 1000 frames = 2.56 ms period against a 23.6 ms delay; raises before any register write
    with pytest.raises(RuntimeError, match="does not fit in the capture period"):
        prober.config_capture(frames_per_burst=4, burst_period=1000, send_delay=45)


def test_configuration_failure_restores_channelizer_reset():
    board = _CaptureTestBoard("UCAP")
    board.chan_reset = 7

    def fail_configuration(**kwargs):
        raise RuntimeError("register write failed")

    board.UCAP.set_data_capture = fail_configuration

    with pytest.raises(RuntimeError, match="register write failed"):
        board.start_data_capture(
            period=0.1,
            channels=[0, 1],
            source="funcgen",
            mode=2,
            verbose=0)

    assert board.chan_reset == 7
    assert board.UCAP.USER_RESET == 1


def test_dynamic_set_data_capture_still_updates_sub_period():
    board = _CaptureTestBoard("PROBER")

    chFPGA.set_data_capture(
        board,
        channels=[0, 1],
        source="funcgen",
        sub_period=10)

    assert all(ch.PROBER.SUB_PERIOD == 10 for ch in board.chan.values())
    assert board.config.raw_capture.source == "funcgen"
    assert board.config.raw_capture.channels == (0, 1)


def test_set_data_capture_endpoint_reports_gain_operation_conflict():
    async def exercise():
        lock = asyncio.Lock()
        await lock.acquire()
        server = object.__new__(fpga_master_mod.FPGAMasterAsyncRESTServer)
        server.log = _CaptureTestLogger()
        server.fpga_master = SimpleNamespace(
            state='on',
            fpgas=object(),
            _gain_operation_lock=lock,
        )
        return await fpga_master_mod.FPGAMasterAsyncRESTServer.set_data_capture(
            server)

    response = asyncio.run(exercise())

    assert response.status == 409
    assert 'gain calculation' in response.text


class _FakeReceiverConfig:
    def as_dict(self):
        return {"raw": {}, "corr": {}}


class _FakeBoard:
    FRAME_PERIOD = 2.56e-6
    BSB_TRANSPORT_UDP = "udp"
    BSB_TRANSPORT_TCPIPE = "tcpipe"
    _PLATFORM_ID_MGK7MB_REV0 = 2
    _PLATFORM_ID_MGK7MB_REV2 = 3
    _PLATFORM_ID_CRS = 5

    def __init__(self, transport, capture_type=None):
        self.hostname = "fpga.example"
        self.port = 80
        self.BSB_TRANSPORT = transport
        self.CAPTURE_TYPE = capture_type
        self.PLATFORM_ID = (
            self._PLATFORM_ID_CRS if capture_type == "UCAP"
            else self._PLATFORM_ID_MGK7MB_REV2)
        self.fpga = self
        self.UCAP = SimpleNamespace(select_output=lambda output: None)
        self.target_addr = None
        self.capture_source = "mixed"
        self.start_data_capture_calls = []
        self.set_data_capture_calls = []
        self.set_scaler_eight_bit_calls = []
        self.calls = []
        # channel 0 in 4-bit mode, channel 1 in 8-bit mode
        prober = SimpleNamespace(PACKET_SEND_TIME=2316 / 125e6)
        self.chan = {
            0: SimpleNamespace(SCALER=SimpleNamespace(FOUR_BITS=1), PROBER=prober),
            1: SimpleNamespace(SCALER=SimpleNamespace(FOUR_BITS=0), PROBER=prober),
        }

    def set_scaler_eight_bit(self, scaler_eight_bit, prober_user_flags=None, channels=None):
        self.set_scaler_eight_bit_calls.append(
            dict(scaler_eight_bit=scaler_eight_bit,
                 prober_user_flags=prober_user_flags,
                 channels=channels))
        self.calls.append("set_scaler_eight_bit")

    def get_channels(self):
        return [0, 1]

    def get_stream_ids(self, channels=None):
        channels = channels or self.get_channels()
        return [10 + ch for ch in channels]

    def start_data_capture(self, **kwargs):
        self.start_data_capture_calls.append(kwargs)
        self.calls.append("start_data_capture")
        self.capture_source = kwargs["source"]

    def stop_data_capture(self):
        pass

    def set_data_capture(self, channels=None, source="adc", sub_period=23):
        self.set_data_capture_calls.append((channels, source, sub_period))
        self.capture_source = source

    def get_receiver_config(self):
        if self.CAPTURE_TYPE == "PROBER" and self.capture_source == "mixed":
            raise ValueError("Selected channels have different sources. Use separate receivers.")
        return _FakeReceiverConfig()

    def get_id(self, default_crate=0, default_slot=0):
        return (0, 0)

    async def set_udp_data_target_address_async(self, ip_addr, port, eth_addr):
        self.target_addr = (ip_addr, port, eth_addr)
        self.calls.append("set_udp_data_target_address")

    async def set_local_data_port_number_async(self, port):
        self.calls.append(("set_local_data_port_number", port))


class _FakeFPGAs:
    def __init__(self, board):
        self.board = board

    def get_iceboards(self, sources):
        return [self.board]


def _master_with_board(board):
    fm = fpga_master_mod.FPGAMaster()
    fm.config = NameSpace(
        {
            "raw_acq": {
                "use_fixed_port_numbers": True,
                "servers": {
                    "raw_acq0": {
                        "hostname": "localhost",
                        "port": 54322,
                        "receiver_ports": [
                            {"port": "myport", "sources": [{"crate": "*", "slot": "*"}]}
                        ],
                    }
                },
                "common_config": {
                    "comet_broker": {},
                    "jump_thresholds": [],
                    "metrics_refresh_time": 1,
                    "adc_rms_refresh_count": 1,
                },
            },
            "fpga": {
                "raw_data_capture": {
                    "capture_source": "adc",
                    "baseline_capture_rate": 10,
                    "capture_rate": 23,
                    "tmux_factor": 3,
                    "scaler_cap_data_type": 0,
                    "frames_per_burst": 1,
                },
                "sync_params": {"enable": False},
            },
        }
    )
    fm.fpgas = _FakeFPGAs(board)
    fm.data_folder = "/tmp"
    fm.run_folder = "/tmp"
    fm.run_name = "test"
    fm.corr_name = "test"
    return fm


class _FakeRawAcqClient:
    target_addr = []
    start_calls = []

    def __init__(self, *args, **kwargs):
        self.update_config_calls = []

    async def ping(self):
        return True

    async def start(self, **kwargs):
        self.start_calls.append(kwargs)
        return {"target_addr": self.target_addr}

    async def update_config(self, config):
        self.update_config_calls.append(config)


def test_ice_udp_raw_acq_requires_ping_for_target_mac(monkeypatch):
    board = _FakeBoard("udp")
    _FakeRawAcqClient.start_calls = []
    _FakeRawAcqClient.target_addr = [
        ((board.hostname, board.port), ("0.0.0.0", 54322, None))
    ]
    monkeypatch.setattr(fpga_master_mod, "RawAcqAsyncRESTClient", _FakeRawAcqClient)

    fm = _master_with_board(board)

    with pytest.raises(RuntimeError, match="raw_acq.no_ping: False"):
        asyncio.run(fm.start_raw_acq_servers())


def test_tcpipe_raw_acq_allows_no_ping_target(monkeypatch):
    board = _FakeBoard("tcpipe")
    _FakeRawAcqClient.start_calls = []
    _FakeRawAcqClient.target_addr = [
        ((board.hostname, board.port), ("0.0.0.0", 54322, None))
    ]
    monkeypatch.setattr(fpga_master_mod, "RawAcqAsyncRESTClient", _FakeRawAcqClient)

    fm = _master_with_board(board)

    asyncio.run(fm.start_raw_acq_servers())

    assert board.target_addr == ("0.0.0.0", 54322, None)


def test_udp_raw_acq_sources_include_explicit_ping_port(monkeypatch):
    board = _FakeBoard("udp")
    _FakeRawAcqClient.start_calls = []
    _FakeRawAcqClient.target_addr = [
        ((board.hostname, board.port), ("10.0.0.1", 54322, "aa:bb:cc:dd:ee:ff"))
    ]
    monkeypatch.setattr(fpga_master_mod, "RawAcqAsyncRESTClient", _FakeRawAcqClient)

    fm = _master_with_board(board)

    asyncio.run(fm.start_raw_acq_servers())

    assert _FakeRawAcqClient.start_calls[0]["ports"][0]["sources"] == [
        (board.hostname, board.port, board.port)
    ]


def test_raw_acq_initial_decoder_follows_programmed_gain_profile(monkeypatch):
    board = _FakeBoard("tcpipe", capture_type="PROBER")
    _FakeRawAcqClient.start_calls = []
    _FakeRawAcqClient.target_addr = [
        ((board.hostname, board.port), ("0.0.0.0", 54322, None))
    ]
    monkeypatch.setattr(fpga_master_mod, "RawAcqAsyncRESTClient", _FakeRawAcqClient)

    fm = _master_with_board(board)

    gain_capture = NameSpace({
        "capture_source": "scaler",
        "baseline_capture_rate": 10,
        "capture_rate": 12,
        "tmux_factor": 3,
        "scaler_cap_data_type": "fft_full",
        "frames_per_burst": 4,
    })
    asyncio.run(fm.start_raw_acq_servers(
        initial_capture_config=gain_capture,
        gain_capture=True))

    assert board.start_data_capture_calls[0]["frames_per_burst"] == 4
    assert board.start_data_capture_calls[0]["source"] == "scaler"
    assert board.start_data_capture_calls[0]["data_type"] == "fft_full"
    assert board.set_data_capture_calls == [([0, 1], "scaler", 12)]


def _start_with_profile(monkeypatch, board, profile, gain_capture):
    _FakeRawAcqClient.start_calls = []
    _FakeRawAcqClient.target_addr = [
        ((board.hostname, board.port), ("0.0.0.0", 54322, None))
    ]
    monkeypatch.setattr(fpga_master_mod, "RawAcqAsyncRESTClient", _FakeRawAcqClient)
    fm = _master_with_board(board)
    asyncio.run(fm.start_raw_acq_servers(
        initial_capture_config=NameSpace(profile),
        gain_capture=gain_capture))


_PROBER_GAIN_PROFILE = {
    "capture_source": "scaler",
    "baseline_capture_rate": 10,
    "capture_rate": 12,
    "tmux_factor": 3,
    "scaler_cap_data_type": "fft_full",
    "frames_per_burst": 4,
}


def test_prober_gain_capture_clears_prober_user_flags(monkeypatch):
    # PROBER_USER_FLAGS (on at power-up) overwrites the low nibble of every captured byte,
    # which corrupts the 24-bit fft_full values the gain calculation measures. The gain
    # capture must clear it on every capture channel, before the capture starts, without
    # changing each channel's 4/8-bit scaler output mode.
    board = _FakeBoard("tcpipe", capture_type="PROBER")

    _start_with_profile(monkeypatch, board, _PROBER_GAIN_PROFILE, gain_capture=True)

    assert board.set_scaler_eight_bit_calls == [
        dict(scaler_eight_bit=False, prober_user_flags=False, channels=[0]),
        dict(scaler_eight_bit=True, prober_user_flags=False, channels=[1]),
    ]
    assert board.calls.index("start_data_capture") > max(
        i for i, c in enumerate(board.calls) if c == "set_scaler_eight_bit")


def test_prober_normal_capture_leaves_prober_user_flags(monkeypatch):
    board = _FakeBoard("tcpipe", capture_type="PROBER")
    normal = dict(_PROBER_GAIN_PROFILE, capture_source="adc", scaler_cap_data_type=0,
                  frames_per_burst=1)

    _start_with_profile(monkeypatch, board, normal, gain_capture=False)

    assert board.start_data_capture_calls
    assert board.set_scaler_eight_bit_calls == []


def test_ucap_gain_capture_leaves_prober_user_flags(monkeypatch):
    board = _FakeBoard("tcpipe", capture_type="UCAP")
    ucap_gain = dict(_PROBER_GAIN_PROFILE, scaler_cap_data_type="fft_2x", frames_per_burst=1,
                     ucap_output="cap", ucap_mode=2)

    _start_with_profile(monkeypatch, board, ucap_gain, gain_capture=True)

    assert board.start_data_capture_calls
    assert board.set_scaler_eight_bit_calls == []


def test_non_prober_raw_acq_does_not_normalize_capture_source(monkeypatch):
    board = _FakeBoard("tcpipe", capture_type="UCAP")
    _FakeRawAcqClient.start_calls = []
    _FakeRawAcqClient.target_addr = [
        ((board.hostname, board.port), ("0.0.0.0", 54322, None))
    ]
    monkeypatch.setattr(fpga_master_mod, "RawAcqAsyncRESTClient", _FakeRawAcqClient)

    fm = _master_with_board(board)

    asyncio.run(fm.start_raw_acq_servers())

    assert board.set_data_capture_calls == []


class _FakeRawProcessor:
    def __init__(self, *args, **kwargs):
        pass


class _FakeCorrProcessor:
    def __init__(self, *args, **kwargs):
        pass


class _FakeSocket:
    def __init__(self, addr):
        ip_addr, port = addr
        self.addr = (ip_addr, 42424 if port == 0 else port)

    def getsockname(self):
        return self.addr


class _ProcessorThatMustNotBeFlushed:
    def flush(self):
        raise AssertionError("RawAcqReceiver.flush() must not flush processors")


def test_raw_acq_receiver_flush_without_active_buffer_clears_bookkeeping():
    receiver = raw_acq_receiver_mod.RawAcqReceiver()
    receiver.n_stored = 2
    receiver.pkt_len = np.array([64, 64, 0], dtype=np.uint32)
    receiver.processors = {"raw": _ProcessorThatMustNotBeFlushed()}

    assert receiver.flush() == 0
    assert receiver.n_stored == 0
    np.testing.assert_array_equal(receiver.pkt_len, np.zeros(3, dtype=np.uint32))


def test_raw_data_processor_formats_only_sources_present_in_batch(monkeypatch):
    """A one-frame ADC batch must not be passed to the retained fft_full formatter."""
    processor = object.__new__(RawDataProcessor)
    processor.n_out = 1
    processor.raw_source = np.zeros((1, 1, 1), dtype=np.uint8)
    adc_results = []
    fft_results = []
    processor.adc = SimpleNamespace(consume=adc_results.append)
    processor.fft = SimpleNamespace(consume=fft_results.append)
    formatted_sources = []

    def get_formatted_data(rows, source):
        formatted_sources.append(source)
        if source == 1:
            raise AssertionError("absent FFT source must not be formatted")
        return "ts", "data", "counts"

    processor.get_formatted_data = get_formatted_data
    monkeypatch.setattr(
        RawDataPacketProcessor,
        "process_udp_packets",
        lambda self, config=None, verbose=None: None)

    processor.process_udp_packets()

    assert formatted_sources == [0]
    assert adc_results == [("ts", "data", "counts", np.array([0]))]
    assert fft_results == []


class _BlockingRawProcessor:
    def __init__(self):
        self.processing = threading.Event()
        self.release = threading.Event()
        self.flush_calls = 0
        self.update_calls = []

    def process_udp_packets(self):
        self.processing.set()
        assert self.release.wait(1)

    def flush(self, flush_timeout=None):
        self.flush_calls += 1

    def update_config(self, **kwargs):
        self.update_calls.append(kwargs)


def test_raw_acq_config_update_does_not_lock_packet_processing():
    receiver = raw_acq_receiver_mod.RawAcqReceiver()
    receiver.n_stored = 1
    receiver.received_packets = 0
    receiver.packet_max_readout_time = 0
    receiver.packet_max_processing_time = 0
    receiver.packet_current_processing_time = 0
    raw = _BlockingRawProcessor()
    receiver.processors = {"raw": raw}
    processing_thread = threading.Thread(target=receiver.process_packets)
    processing_thread.start()
    assert raw.processing.wait(1)

    update_finished = threading.Event()

    def update():
        receiver.update_config({"raw": {"frames_per_burst": 1}})
        update_finished.set()

    update_thread = threading.Thread(target=update)
    update_thread.start()
    assert update_finished.wait(0.05)
    raw.release.set()
    processing_thread.join(1)
    update_thread.join(1)

    assert not processing_thread.is_alive()
    assert not update_thread.is_alive()
    assert raw.flush_calls == 0
    assert len(raw.update_calls) == 1


class _NestedFlushRawProcessor:
    def __init__(self, receiver):
        self.receiver = receiver
        self.updated = False

    def flush(self, flush_timeout=None):
        self.receiver.flush(timeout=0)

    def update_config(self, **kwargs):
        self.updated = True


def test_raw_acq_config_update_does_not_flush_processor():
    receiver = raw_acq_receiver_mod.RawAcqReceiver()
    receiver.BUF_SIZE = receiver.n_packets = 1
    receiver.buf = np.zeros((1, 64), dtype=np.uint8)
    receiver.pkt_len = np.zeros(1, dtype=np.uint32)
    receiver.source_socket = np.zeros(1, dtype=np.uint16)
    receiver.n_stored = 0
    receiver.sockets = []
    raw = _NestedFlushRawProcessor(receiver)
    receiver.processors = {"raw": raw}

    update_thread = threading.Thread(
        target=receiver.update_config,
        args=({"raw": {"frames_per_burst": 1}},))
    update_thread.start()
    update_thread.join(1)

    assert not update_thread.is_alive()
    assert raw.updated


class _BoundaryRawProcessor:
    def __init__(self, events=None):
        self.partial_rows = 3
        self.update_calls = []
        self.events = events

    def flush(self, flush_timeout=None):
        self.partial_rows = 0
        if self.events is not None:
            self.events.append("raw flush")

    def update_config(self, **kwargs):
        self.update_calls.append(kwargs)
        if self.events is not None:
            self.events.append("raw update")


class _BoundaryCorrProcessor:
    def __init__(self, events=None):
        self.partial_integrations = 2
        self.update_calls = []
        self.events = events

    def flush(self, flush_timeout=None):
        self.partial_integrations = 0
        if self.events is not None:
            self.events.append("corr flush")

    def update_config(self, config):
        self.update_calls.append(config)
        if self.events is not None:
            self.events.append("corr update")


def test_raw_acq_config_update_does_not_create_decoder_boundary():
    receiver = raw_acq_receiver_mod.RawAcqReceiver()
    events = []
    raw = _BoundaryRawProcessor(events)
    corr = _BoundaryCorrProcessor(events)
    receiver.processors = {"raw": raw, "corr": corr}

    receiver.update_config({
        "raw": {"frames_per_burst": 1},
        "corr": {"soft_integ_period": 8},
    })

    assert raw.partial_rows == 3
    assert len(raw.update_calls) == 1
    assert corr.partial_integrations == 2
    assert corr.update_calls == [{"soft_integ_period": 8}]
    assert events == ["raw update", "corr update"]


def test_raw_acq_corr_only_update_does_not_flush_raw():
    receiver = raw_acq_receiver_mod.RawAcqReceiver()
    raw = _BoundaryRawProcessor()
    corr = _BoundaryCorrProcessor()
    receiver.processors = {"raw": raw, "corr": corr}

    receiver.update_config({"corr": {"soft_integ_period": 4}})

    assert raw.partial_rows == 3
    assert raw.update_calls == [{
        "config": {"corr": {"soft_integ_period": 4}}}]
    assert corr.update_calls == [{"soft_integ_period": 4}]


class _ReadableSocket:
    def __init__(self):
        self.recv_called = False

    def recv_into(self, target):
        self.recv_called = True
        return 64


def test_raw_acq_receiver_uses_initial_select_result(monkeypatch):
    receiver = raw_acq_receiver_mod.RawAcqReceiver()
    receiver.BUF_SIZE = receiver.n_packets = 1
    receiver.buf = np.zeros((1, 64), dtype=np.uint8)
    receiver.pkt_len = np.zeros(1, dtype=np.uint32)
    receiver.source_socket = np.zeros(1, dtype=np.uint16)
    receiver.n_stored = 0
    receiver.received_packets = 0
    receiver.packet_max_readout_time = 0
    receiver.packet_max_processing_time = 0
    receiver.packet_current_processing_time = 0
    receiver.processors = {}
    receiver.started = True
    sock = _ReadableSocket()
    receiver.sockets = [sock]
    select_calls = 0

    def fake_select(read, write, error, timeout):
        nonlocal select_calls
        select_calls += 1
        return ([sock] if select_calls == 1 else [], [], [])

    monkeypatch.setattr(raw_acq_receiver_mod.select, "select", fake_select)
    receiver.receive_packets(
        timeout=0,
        stop_condition=lambda: select_calls >= 2)

    assert sock.recv_called
    assert receiver.n_stored == 0


class _ContinuousRawSocket:
    def recv_into(self, target):
        target[0] = 0xA0
        return 64


def test_raw_acq_flush_only_clears_bookkeeping_with_live_socket(monkeypatch):
    receiver = raw_acq_receiver_mod.RawAcqReceiver()
    receiver.BUF_SIZE = receiver.n_packets = 2
    receiver.buf = np.zeros((2, 64), dtype=np.uint8)
    receiver.pkt_len = np.zeros(2, dtype=np.uint32)
    receiver.source_socket = np.zeros(2, dtype=np.uint16)
    receiver.n_stored = 0
    receiver.received_packets = 0
    receiver.packet_max_processing_time = 0
    receiver.packet_current_processing_time = 0
    receiver.processors = {}
    sock = _ContinuousRawSocket()
    receiver.sockets = [sock]
    monotonic_time = 0.0

    def monotonic():
        nonlocal monotonic_time
        monotonic_time += 0.002
        return monotonic_time

    monkeypatch.setattr(raw_acq_receiver_mod.time, "monotonic", monotonic)
    monkeypatch.setattr(
        raw_acq_receiver_mod.select,
        "select",
        lambda read, write, error, timeout: (list(read), [], []))

    assert receiver.flush(timeout=0.001, max_flush_time=0.02) == 0


def test_raw_acq_receiver_three_field_sources_return_source_key(monkeypatch):
    receiver = raw_acq_receiver_mod.RawAcqReceiver()
    ping_addrs = []

    async def ping(addr, timeout=0.3):
        ping_addrs.append(addr)
        return ("10.10.10.33", 53000)

    monkeypatch.setattr(raw_acq_receiver_mod, "RawDataProcessor", _FakeRawProcessor)
    monkeypatch.setattr(raw_acq_receiver_mod, "CorrDataProcessor", _FakeCorrProcessor)
    monkeypatch.setattr(receiver, "_ping_async", ping)
    monkeypatch.setattr(receiver, "get_udp_socket", lambda addr: _FakeSocket(addr))
    monkeypatch.setattr(receiver, "_get_mac_address", lambda if_addr: "aa:bb:cc:dd:ee:ff")

    result = asyncio.run(receiver.start_async(
        name="raw_acq0Recv",
        ports=[{"port": "myport", "sources": [("10.10.10.103", 80, 80)]}],
        stream_ids=[0],
        config={"raw": {}, "corr": {}},
        start_thread=False,
    ))

    assert ping_addrs == [("10.10.10.103", 80)]
    assert result["target_addr"] == [
        (("10.10.10.103", 80), ("10.10.10.33", 42424, "aa:bb:cc:dd:ee:ff"))
    ]


class _FakeCorrServer:
    def __init__(self):
        self.calls = []

    async def start_corr_hdf5(self, **kwargs):
        self.calls.append(kwargs)


class _FakeStoppedRawHDF5Server:
    async def stop_raw_hdf5(self):
        raise RuntimeError("HDF5 dataWriter is not running. Cannot stop it.")


class _FakeRawHDF5Server:
    def __init__(self):
        self.stop_calls = 0

    async def stop_raw_hdf5(self):
        self.stop_calls += 1


def test_corr_hdf5_capture_preserves_explicit_falsey_overrides():
    server = _FakeCorrServer()
    fm = fpga_master_mod.FPGAMaster()
    fm.config = NameSpace(
        {
            "fpga": {
                "firmware_correlator": {
                    "enable": True,
                    "hdf5_capture_folder": "/tmp/corr",
                    "hdf5_capture_filename": "data",
                    "hdf5_capture_duration": 60,
                    "hdf5_capture_elements_per_file": 8,
                    "hdf5_capture_n_inputs": 16,
                    "autocorr_only": True,
                    "software_integration_period": 250,
                }
            }
        }
    )
    fm.raw_acq = {"raw_acq0": server}
    fm.corr_firmware_integration_period = 16384
    fm.frame0_irigb_time = None

    asyncio.run(
        fm.start_corr_hdf5_capture(
            capture_duration=0,
            capture_n_inputs=[],
            autocorr_only=False,
            capture_elements_per_file=0,
        )
    )

    assert len(server.calls) == 1
    call = server.calls[0]
    assert call["capture_duration"] == 0
    assert call["capture_n_inputs"] == []
    assert call["autocorr_only"] is False
    assert call["elements_per_file"] == 0


def test_stop_allows_missing_iceboard_callback(monkeypatch):
    monkeypatch.setattr(fpga_master_mod, "reap_cached_sockets", lambda: None)
    fm = fpga_master_mod.FPGAMaster()
    fm.state = "on"
    fm.logging_handlers = {}
    fm.raw_acq = {}
    fm.gain_hdf5 = None

    asyncio.run(fm.stop())

    assert fm.state == "off"


def test_stop_allows_raw_hdf5_not_running(monkeypatch):
    monkeypatch.setattr(fpga_master_mod, "reap_cached_sockets", lambda: None)
    fm = fpga_master_mod.FPGAMaster()
    fm.state = "on"
    fm.logging_handlers = {}
    fm.raw_acq = {"raw_acq0": _FakeStoppedRawHDF5Server()}
    fm.gain_hdf5 = None

    asyncio.run(fm.stop())

    assert fm.state == "off"
    assert fm.raw_acq == {}


def test_stop_skips_raw_hdf5_stop_when_config_duration_is_none(monkeypatch):
    monkeypatch.setattr(fpga_master_mod, "reap_cached_sockets", lambda: None)
    server = _FakeRawHDF5Server()
    fm = fpga_master_mod.FPGAMaster()
    fm.state = "on"
    fm.logging_handlers = {}
    fm.raw_acq = {"raw_acq0": server}
    fm.gain_hdf5 = None
    fm.config = NameSpace(
        {"raw_acq": {"common_config": {"hdf5_capture_duration": None}}}
    )

    asyncio.run(fm.stop())

    assert fm.state == "off"
    assert server.stop_calls == 0


def _start_receiver_with_corr_section(monkeypatch, corr_section):
    receiver = raw_acq_receiver_mod.RawAcqReceiver()

    async def ping(addr, timeout=0.3):
        return ("10.10.10.33", 53000)

    monkeypatch.setattr(raw_acq_receiver_mod, "RawDataProcessor", _FakeRawProcessor)
    monkeypatch.setattr(raw_acq_receiver_mod, "CorrDataProcessor", _FakeCorrProcessor)
    monkeypatch.setattr(receiver, "_ping_async", ping)
    monkeypatch.setattr(receiver, "get_udp_socket", lambda addr: _FakeSocket(addr))
    monkeypatch.setattr(receiver, "_get_mac_address", lambda if_addr: "aa:bb:cc:dd:ee:ff")
    asyncio.run(receiver.start_async(
        name="raw_acq0Recv",
        ports=[{"port": "myport", "sources": [("10.10.10.103", 80, 80)]}],
        stream_ids=[0],
        config={"raw": {}, "corr": corr_section},
        start_thread=False,
    ))
    return receiver


def test_raw_acq_receiver_without_firmware_correlator_has_no_corr_processor(monkeypatch):
    """shuffle256 has no correlator: its empty corr section must not build a CorrDataProcessor."""
    receiver = _start_receiver_with_corr_section(monkeypatch, {})

    assert receiver.processors["corr"] is None
    assert isinstance(receiver.processors["raw"], _FakeRawProcessor)


def test_raw_acq_receiver_with_firmware_correlator_builds_corr_processor(monkeypatch):
    receiver = _start_receiver_with_corr_section(monkeypatch, {"NCHAN": 16})

    assert isinstance(receiver.processors["corr"], _FakeCorrProcessor)


class _FakeMultiReceiverConfig:
    def __init__(self, raw):
        self.raw = raw

    def as_dict(self):
        return {"raw": dict(self.raw), "corr": {}}


class _FakeCrateBoard(_FakeBoard):
    def __init__(self, slot, **raw_overrides):
        super().__init__("udp", capture_type="PROBER")
        self.slot = slot
        self.hostname = f"fpga{slot}.example"
        self.raw = dict(capture_engine="PROBER", channels=[0, 1], frames_per_burst=4,
                        stream_ids=self.get_stream_ids())
        self.raw.update(raw_overrides)

    def get_stream_ids(self, channels=None):
        return [16 * self.slot + ch for ch in (channels or self.get_channels())]

    def get_receiver_config(self):
        return _FakeMultiReceiverConfig(self.raw)

    def get_id(self, default_crate=0, default_slot=0):
        return (0, self.slot)


class _FakeCrateFPGAs:
    def __init__(self, boards):
        self.boards = boards

    def get_iceboards(self, sources):
        return list(self.boards)


def _start_crate(monkeypatch, boards):
    _FakeRawAcqClient.start_calls = []
    _FakeRawAcqClient.target_addr = [
        ((b.hostname, b.port), ("10.0.0.1", 54322, "aa:bb:cc:dd:ee:ff")) for b in boards]
    monkeypatch.setattr(fpga_master_mod, "RawAcqAsyncRESTClient", _FakeRawAcqClient)
    fm = _master_with_board(boards[0])
    fm.fpgas = _FakeCrateFPGAs(boards)
    asyncio.run(fm.start_raw_acq_servers())
    return fm


def test_raw_acq_decoder_covers_the_stream_ids_of_every_board(monkeypatch):
    """One decoder per server, but its stream table must list every board's streams."""
    boards = [_FakeCrateBoard(slot) for slot in range(3)]

    fm = _start_crate(monkeypatch, boards)

    config = _FakeRawAcqClient.start_calls[0]["config"]
    assert config["raw"]["stream_ids"] == [0, 1, 16, 17, 32, 33]
    assert config["raw"]["stream_ids"] == _FakeRawAcqClient.start_calls[0]["stream_ids"]

    server = fm.raw_acq["raw_acq0"]
    asyncio.run(fm._sync_raw_acq_firmware_config())
    assert server.update_config_calls[-1]["raw"]["stream_ids"] == [0, 1, 16, 17, 32, 33]


def test_raw_acq_rejects_boards_with_different_decoder_geometry_before_start(monkeypatch):
    boards = [_FakeCrateBoard(0), _FakeCrateBoard(1, frames_per_burst=1)]

    with pytest.raises(RuntimeError, match=r"board \(0, 1\).*frames_per_burst"):
        _start_crate(monkeypatch, boards)

    assert _FakeRawAcqClient.start_calls == []


_STAGGERED_GAIN_PROFILE = dict(_PROBER_GAIN_PROFILE, capture_rate=13, tmux_factor=3)


class _FakeSlotFilteredFPGAs(_FakeCrateFPGAs):
    @property
    def ib(self):
        return self.boards

    def get_iceboards(self, sources):
        slots = {src["slot"] for src in sources}
        return [b for b in self.boards if "*" in slots or b.slot in slots]


def _start_staggered(monkeypatch, boards, servers=None, profile=_STAGGERED_GAIN_PROFILE, normal_rate=23):
    for b in boards:
        b.FRAME_PERIOD = 2.56e-6
    _FakeRawAcqClient.start_calls = []
    _FakeRawAcqClient.target_addr = [
        ((b.hostname, b.port), ("10.0.0.1", 54322, "aa:bb:cc:dd:ee:ff")) for b in boards]
    monkeypatch.setattr(fpga_master_mod, "RawAcqAsyncRESTClient", _FakeRawAcqClient)
    fm = _master_with_board(boards[0])
    fm.config.fpga.raw_data_capture.capture_rate = normal_rate
    if servers:
        fm.config.raw_acq.servers = NameSpace({
            name: {"hostname": "localhost", "port": 54322 + i,
                   "receiver_ports": [{"port": "myport", "sources": [{"crate": 0, "slot": s} for s in slots]}]}
            for i, (name, slots) in enumerate(servers.items())})
    fm.fpgas = _FakeSlotFilteredFPGAs(boards)
    asyncio.run(fm.start_raw_acq_servers(initial_capture_config=NameSpace(profile), gain_capture=True))
    return fm


def test_send_delay_follows_board_position_within_its_raw_acq_server(monkeypatch):
    """Boards of one receiver are staggered by position, not slot (slots 2, 5, 9 -> 0, 3, 6)."""
    boards = [_FakeCrateBoard(slot) for slot in (2, 5, 9)]

    _start_staggered(monkeypatch, boards)

    assert [b.start_data_capture_calls[0]["send_delay"] for b in boards] == [0, 3, 6]


def test_each_raw_acq_server_staggers_its_own_boards(monkeypatch):
    """Two receivers (e.g. one per crate): each one's boards start again at delay 0."""
    boards = [_FakeCrateBoard(slot) for slot in range(4)]

    _start_staggered(monkeypatch, boards, servers={"raw_acq0": [0, 1], "raw_acq1": [2, 3]})

    assert [b.start_data_capture_calls[0]["send_delay"] for b in boards] == [0, 3, 0, 3]


def test_staggered_sends_longer_than_the_capture_interval_are_rejected_before_writes(monkeypatch):
    # 16 boards x tmux 3: 23.6 ms of delay + the last burst, against 21 ms between captures at rate 12
    boards = [_FakeCrateBoard(slot) for slot in range(16)]

    with pytest.raises(ValueError, match="late boards would skip captures"):
        _start_staggered(monkeypatch, boards, profile=dict(_STAGGERED_GAIN_PROFILE, capture_rate=12))

    assert all(not b.start_data_capture_calls for b in boards)


def test_runtime_capture_rate_must_fit_the_staggered_sends(monkeypatch):
    boards = [_FakeCrateBoard(slot) for slot in range(16)]
    fm = _start_staggered(monkeypatch, boards)  # rate 13 fits (41.9 ms)
    for b in boards:
        b.set_data_capture_calls.clear()

    with pytest.raises(ValueError, match="late boards would skip captures"):
        asyncio.run(fm.set_fpga_data_capture(capture_rate=12, source="scaler"))
    assert all(not b.set_data_capture_calls for b in boards)

    asyncio.run(fm.set_fpga_data_capture(capture_rate=23, source="adc"))
    assert all(b.set_data_capture_calls == [([0, 1], "adc", 23)] for b in boards)


def test_gain_profile_spread_must_also_fit_the_normal_capture_rate(monkeypatch):
    """PROBER keeps the gain geometry for normal capture: rate 12 there is checked at startup."""
    boards = [_FakeCrateBoard(slot) for slot in range(16)]

    with pytest.raises(ValueError, match="largest tmux_factor that fits is 2"):
        _start_staggered(monkeypatch, boards, normal_rate=12)

    assert all(not b.start_data_capture_calls for b in boards)


def test_staggered_sends_must_fit_the_primary_period(monkeypatch):
    # 50 Hz baseline = 20 ms between captures, shorter than the 41.9 ms sub-period at rate 13
    boards = [_FakeCrateBoard(slot) for slot in range(16)]

    with pytest.raises(ValueError, match="late boards would skip captures"):
        _start_staggered(monkeypatch, boards,
                         profile=dict(_STAGGERED_GAIN_PROFILE, baseline_capture_rate=50))


def test_send_delay_without_raw_acq_follows_array_position():
    boards = [_FakeCrateBoard(slot) for slot in (2, 5, 9)]
    for b in boards:
        b.FRAME_PERIOD = 2.56e-6
    fm = _master_with_board(boards[0])
    fm.fpgas = _FakeSlotFilteredFPGAs(boards)

    asyncio.run(fm.start_fpga_raw_data_transmission(
        capture_config=NameSpace(_STAGGERED_GAIN_PROFILE), gain_capture=True, push_decoder=False))

    assert [b.start_data_capture_calls[0]["send_delay"] for b in boards] == [0, 3, 6]


def test_single_board_burst_longer_than_the_capture_interval_is_explained():
    """With one board there is no stagger to reduce: say so instead of suggesting a tmux_factor."""
    boards = [_FakeCrateBoard(0)]
    for b in boards:
        b.FRAME_PERIOD = 2.56e-6
    fm = _master_with_board(boards[0])
    fm.fpgas = _FakeSlotFilteredFPGAs(boards)

    # rate 0 = 5.12 us between captures, shorter than one 2-channel 4-frame burst
    with pytest.raises(ValueError, match="One board alone needs"):
        asyncio.run(fm.start_fpga_raw_data_transmission(
            capture_config=NameSpace(dict(_STAGGERED_GAIN_PROFILE, capture_rate=0)),
            gain_capture=True, push_decoder=False))


@pytest.mark.parametrize("transport", ["udp", "tcpipe"])
def test_udp_capture_data_goes_to_the_discard_port_until_raw_acq_gives_targets(monkeypatch, transport):
    """A freshly programmed FPGA sends capture data to (last control source port + 1), often
    another board's control socket: point UDP boards at port 9 before the capture starts."""
    board = _FakeBoard(transport, capture_type="PROBER")
    _FakeRawAcqClient.start_calls = []
    _FakeRawAcqClient.target_addr = [((board.hostname, board.port), ("10.0.0.1", 54322, "aa:bb:cc:dd:ee:ff"))]
    monkeypatch.setattr(fpga_master_mod, "RawAcqAsyncRESTClient", _FakeRawAcqClient)
    fm = _master_with_board(board)

    asyncio.run(fm.start_raw_acq_servers(
        initial_capture_config=NameSpace(_PROBER_GAIN_PROFILE), gain_capture=True))

    sink = ("set_local_data_port_number", 9)
    if transport == "udp":
        assert board.calls.index(sink) < board.calls.index("start_data_capture") \
            < board.calls.index("set_udp_data_target_address")
    else:
        assert sink not in board.calls


def _full_listener():
    """A local TCP listener whose accept queue is full: Linux drops new SYNs (a lost SYN)."""
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)  # the accept queue is full with two queued connections (not 0: that needs SYN cookies)
    fill = [socket.create_connection(srv.getsockname(), timeout=2) for _ in range(2)]
    return srv, fill


def test_raw_acq_ping_waits_out_a_dropped_syn():
    srv, fill = _full_listener()
    receiver = raw_acq_receiver_mod.RawAcqReceiver()

    async def ping():
        # free the queue after 0.2 s: only the kernel's SYN retransmit (at 1 s) can then connect
        asyncio.get_running_loop().call_later(0.2, lambda: srv.accept()[0].close())
        return await receiver._ping_async(srv.getsockname())

    try:
        assert asyncio.run(ping())[0] == "127.0.0.1"
    finally:
        for f in fill:
            f.close()
        srv.close()


def test_raw_acq_pings_run_concurrently_and_give_up_after_the_timeout():
    import socket
    import time
    blocked, fill = _full_listener()
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    free.listen(8)
    receiver = raw_acq_receiver_mod.RawAcqReceiver()

    async def pings():
        return await asyncio.gather(
            receiver._ping_async(blocked.getsockname(), timeout=0.5),
            receiver._ping_async(blocked.getsockname(), timeout=0.5),
            receiver._ping_async(free.getsockname(), timeout=0.5))

    try:
        t0 = time.monotonic()
        results = asyncio.run(pings())
        elapsed = time.monotonic() - t0
    finally:
        for f in fill:
            f.close()
        blocked.close()
        free.close()
    assert results[:2] == [None, None]
    assert results[2][0] == "127.0.0.1"
    assert elapsed < 0.95  # two 0.5 s timeouts in parallel, not one after the other
