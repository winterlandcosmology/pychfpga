# Dynamic digital gains

How the F-Engine switches between sets of digital gains, on the same frame on every board, while it is running.

**Status:** implemented, and tested on crate 013 (16 boards) with the notebook and with the system test (`fpga_master`
and raw_acq). The switch happens on the scheduled frame. **Not yet deployed on the main system.** See
[What is confirmed, and how](#what-is-confirmed-and-how) and [Before a control server uses it](#before-a-control-server-uses-it).

## Summary

- Sets of gains are computed and quantized in advance, and stored in the digital gains archive. Each has an `update_id`.
- A client sends `schedule-gains {update_id, frame}` to `fpga_master`. `frame` is the **first frame that uses the new gains**.
- `fpga_master` writes the gains to the bank that is not in use, then arms every Scaler.
- The Scalers switch by themselves, in hardware, at that frame. Software timing does not matter once they are armed.
- Anything unexpected raises. Nothing is changed unless every check passes.

```mermaid
%%{init: {"flowchart": {"padding": 20, "wrappingWidth": 1000}}}%%
flowchart LR
    CS[choco] -- "update_id, frame" --> FM[F-Engine service & fpga_master]
    AR[("Digital gains<br>archive")] -- "read" --> FM
    FM -- "write, arm, check" --> B1[Board 1]
    FM --> B2[Board 2]
    FM --> BN[Board N]
    B1 --> S1["8 Scalers"]
    B2 --> S2["8 Scalers"]
    BN --> SN["8 Scalers"]
```

## Terms

| Term | Meaning |
|---|---|
| Bank | One of the two gain tables (0 and 1) of a Scaler. Each has its own common shift. |
| Bank in use | `CURRENT_GAIN_BANK`: the bank applied to the data now. Read only. |
| Wanted bank | `READ_COEFF_BANK`: the bank that should be used. |
| Synchronize | `SYNCHRONIZE_GAIN_BANK`: 0 = apply the wanted bank at the end of the current frame, 1 = apply it only at the target frame. |
| Target frame | `GAIN_BANK_SWITCH_FRAME_NUMBER`: 32-bit register. |
| Armed | Synchronize is 1, and the wanted bank is not the bank in use. |
| Lead | Number of frames (or time) between now and the requested frame. |
| Frame | 16384 ADC samples, or 5.12 µs. There are 195312.5 frames per second on CHORD. |

## Inside one Scaler

A Scaler has two banks of gains. The *bank in use* is the one applied to the data. It can only change at the end of a frame,
and three registers (wanted bank, synchronize and target frame, see [Terms](#terms)) decide whether it does:

- **Synchronize = 0:** the bank in use becomes the wanted bank at the end of every frame. So changing the wanted bank switches at once.
- **Synchronize = 1:** the bank in use becomes the wanted bank only at the end of the frame whose number is the target. At the end of
  every other frame, nothing changes.

Decided at the end of every frame:

```mermaid
%%{init: {"flowchart": {"padding": 20, "wrappingWidth": 1000}}}%%
flowchart TB
    EF(["End of a frame"]) --> Q1{"Synchronize = 1?"}
    Q1 -- "no" --> APPLY["Bank in use =<br>wanted bank"]
    Q1 -- "yes" --> Q2{"Scaler frame counter<br>= target frame?"}
    Q2 -- "yes" --> APPLY
    Q2 -- "no" --> KEEP["Bank in use<br>unchanged"]
    APPLY --> NEXT(["Next frame,<br>counter + 1"])
    KEEP --> NEXT
    NEXT -- "at its end" --> EF
```

If the wanted bank is already the bank in use, "bank in use = wanted bank" changes nothing. That is why a Scaler with
synchronize = 0 and nothing new to apply keeps its bank.

How the bank in use is applied to the data:

```mermaid
%%{init: {"flowchart": {"padding": 20, "wrappingWidth": 1000}}}%%
flowchart LR
    FFT["FFT output"] --> MUL["Multiply, shift,<br>round to 4+4 bits"] --> OUT["Scaler output"]
    B0["Bank 0:<br>table and shift"] --> SEL{"Select"}
    B1["Bank 1:<br>table and shift"] --> SEL
    CUR["Bank in use"] --> SEL
    SEL --> MUL
```

The whole mechanism is these few lines of the firmware (`hdl/chan/scaler.vhd`):

```vhdl
if s_axis_in_tlast then        -- last word of a frame
    word_ctr <= (others=> '0');
    frame_ctr <= frame_ctr + 1;
    if synchronize_gain_bank_switch='0' or std_logic_vector(frame_ctr) = gain_bank_switch_frame_number then
        current_gain_bank <= next_gain_bank;
    end if;
end if;
```

Three consequences:

1. **The comparison is exact.** A target in the past does nothing until the 32-bit counter wraps, 6.11 hours later.
2. **The change takes effect on the next frame**, as it is made at the end of the matching frame.
3. **With synchronize = 0, changing the wanted bank switches at once** (within one frame).

The common shift is selected by the bank in use, with the same delay as the table. So a table and its shift change together.

## Synchronization

### Why all the boards agree on the frame number

A SYNC resets the channelizers of all the boards at the same time (IRIG-B). This resets both frame counters of each board, so
frame 0 is the same data on every board. From then on, each Scaler counts the frames it processes.

```mermaid
sequenceDiagram
    participant I as IRIG-B
    participant A as Board A
    participant B as Board B
    I->>A: SYNC
    I->>B: SYNC
    Note over A,B: frame counters = 0, bank in use = 0
    Note over A,B: frame 0, 1, 2 ... N-1
    A->>A: counter = target: switch
    B->>B: counter = target: switch
    Note over A,B: frame N uses the new gains on both boards
```

### Two frame counters, on either side of the FFT

```mermaid
%%{init: {"flowchart": {"padding": 20, "wrappingWidth": 1000}}}%%
flowchart LR
    ADC["ADC frames"] --> FFT["PFB/FFT:<br>10452 clocks<br>= 5.10 frames"] --> SC["Scaler"] --> CT["Corner turn"]
    ADC -. counts .-> C48["Board counter, 48 bits:<br>what frame is it now?"]
    SC -. counts .-> C32["Scaler counter, 32 bits:<br>is it time to switch?"]
```

| | Board counter | Scaler counter |
|---|---|---|
| Width | 48 bits (wraps after 45.7 years) | 32 bits (wraps after 6.11 hours) |
| Counts | frames entering the F-Engine | frames entering the Scaler |
| Used for | checking the lead, and when to check the result | deciding when to switch |
| Reset by SYNC | yes | yes |

The board counter does *not* account for the delay of the FFT. At any instant it is about 5.1 frames (26 µs) ahead of the Scaler counter.
But a given frame has the **same number** in both. The firmware delays the end-of-frame flag by the delay of the FFT, and discards what comes out
before the first real output. So the first frame seen by the Scaler is input frame 0.

```
 time ------------------------------------------------------------->
 board counter    N-1 |  N  | N+1 | N+2 | N+3 | N+4 | N+5 | N+6
 Scaler counter                                      N-1 |  N  | N+1
                                                          ^
                        frame N reaches the Scaler, still called N
```

So:

- No correction is applied to the requested frame.
- The lead check is conservative, by 26 µs.
- The result is checked 0.5 s after frame N on the board counter, when the Scaler is certainly past N.

The delay of the FFT is hard-coded in the firmware and in pychfpga (`FFT.PIPELINE_DELAY`). The firmware also measures it
(`FFT.MEASURED_PIPELINE_DELAY`), but does not use the measurement. The numbering is right only if they agree, which
`dynamic_gains_hw_tests.py frame` checks.

### The one-frame offset

Since the bank changes at the end of the matching frame, the register must contain N-1 for frame N to be the first with new gains.

```
 Scaler frame      N-3      N-2      N-1   |    N      N+1      N+2
 gains in use      old      old      old   |   new     new      new
                                       ^ counter = N-1 = target, at the end of the frame
```

This is hidden: every `frame` in the API is the first frame with the new gains. The offset is applied in a single place,
`SCALER.GAIN_SWITCH_FRAME_OFFSET`.

### From 48 to 32 bits

Clients always use the full 48-bit frame number. `fpga_master` compares it with the board counter, and requires

```
 min_lead  <=  frame - now  <=  max_lead          (default: 30 s to 1 h)
```

and only then writes the low 32 bits of N-1. As the lead is much shorter than 6.11 hours, the low 32 bits designate a single frame.

### Reading the frame counter

**One board is read.** "What frame is it now?" (the lead checks, the cancel margin, `frame` in `get-gain-switch-status`) is answered
by `chFPGA.get_frame_number48_async()` on board 0 only. That is exact after an IRIG-B (or trigger) sync: every board resets its counter on
the same edge, and `sync_async` fails if the frame-0 times differ by more than `max_sync_time_difference` (200 ns in
`pathfinder_config.yaml`, 640 samples, far less than a 16384-sample frame). So all the boards give the same number to the same frame,
and each Scaler switches on its own counter at the same frame. With `sync_method: 'local'` (no external time signal) the boards are
synced one after the other and their counters differ slightly: switching still works, but not on the same frame on every board.

**How it is read.** The function writes a bit that makes the board copy its frame counter at the next frame, waits for the copy (a frame
lasts 5.12 µs), and reads it: about 6 register accesses over TCPipe, a few ms.

**It runs on the event loop, not in a worker thread.** It used to run them in a worker thread (`await asyncio.to_thread(_mmi)`), like
the IRIG-B and frame-time functions of `chfpga.py`. That made the gain status fail now and then with
`BSB batch RPC failed (protocol/parse error on board)`:

- `to_thread` runs the blocking function in a thread while the event loop goes on with other tasks (REST requests, metrics, the watcher).
- The function holds the board's `mmi_lock()`, which is TCPipe's async lock. It keeps out async requests and other functions that take
  the lock, but not blocking calls made directly on the event loop, such as fpga_master's periodic metrics (motherboard temperatures and
  power supplies). TCPipe's blocking requests have no lock of their own.
- When both talk to the same board at the same time, their bytes mix on the socket, and the board cannot parse what it receives.

Running the accesses on the event loop, still under `mmi_lock()`, makes this impossible: nothing else on the event loop runs until they
are done. The considerations:

| | Worker thread (before) | Event loop (now) |
|---|---|---|
| Value returned, and time the read takes | the same | the same |
| Other blocking code on the same board | can interleave, and corrupt both requests | cannot |
| fpga_master during the read | keeps running | waits a few ms (normally) |
| No frames flowing / board not answering | only the thread waits (until `timeout` = 1 s, or the 10 s socket timeout) | fpga_master waits as long, then the call raises |
| Several boards at once | in parallel | one after the other (fine: only board 0 is read) |

Nothing gets priority: the call still waits for its turn and for the board's lock. It is only not interrupted once its accesses start.
The delay between the read and the use of the number (a few ms, about 200 frames per ms) is the same as before and is negligible against
the 30 s minimum lead and the 5 s arming margin.

**Not covered.** JF's array-wide IRIG-B and frame-time functions (`sync_async`, `get-frame-time`, `capture_frame_time_async`) still use
worker threads. Their parallelism across boards is worth keeping (arming all the boards fast for an IRIG-B sync), so they can still hit
this error now and then. The fix for them is a lock inside TCPipe that makes every request atomic, whatever the thread. That was not
done yet. The system test (`run_dynamic_gains_test.py`) retries a failed `get-gain-switch-status` once after a TCPipe error; it never
retries `schedule-gains`, which may already have taken effect.

### Arming order

The registers are written one after the other while frames keep flowing. A previous target, left in the register, could match meanwhile.

```
 Before this work                          Now
 ----------------                          ---
 1. synchronize = 1                        1. synchronize = 1   (wanted = in use: a match changes nothing)
 2. wanted bank = new                      2. target = N-1      (still nothing to change)
    <-- old target matches: switches       3. wanted bank = new (armed, only the new target can match)
        too early
 3. target = new                           4. read back the three registers, raise if different
```

### After the switch

Once all the channels have switched, synchronize is set back to 0. Otherwise the next SYNC, which resets the bank in use to 0, would go back
to the old gains with no warning. With synchronize = 0, the wanted bank is applied again at the end of frame 0.

> After a SYNC while bank 1 is wanted, frame 0 (only) is processed with bank 0.

## One gain change

```mermaid
sequenceDiagram
    participant C as Control server
    participant M as fpga_master
    participant B as Boards
    participant S as Scalers
    C->>M: schedule-gains {update_id, frame N}
    M->>B: read the 48-bit frame number
    M->>M: raise unless the lead is allowed
    M->>M: read and check the set of gains
    M->>B: read the bank status
    M->>M: raise unless idle and consistent
    M->>S: write the bank that is not in use
    opt read_back
        M->>S: read it back, raise if different
    end
    M->>B: read the 48-bit frame number again
    M->>M: raise unless 5 s remain
    M->>S: arm: synchronize, target, wanted bank
    M-->>C: accepted (bank, frame, write time)
    Note over S: end of frame N-1: all the Scalers switch
    M->>B: 0.5 s after N: read the bank status
    alt all the channels switched
        M->>S: synchronize = 0
        M->>M: active = update_id
    else
        M->>M: latch a fault
    end
```

The response means that the switch is **armed**, not that it happened. Use `get-gain-switch-status` for the result.

## States

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> busy: schedule-gains
    busy --> idle: a check fails, nothing changed
    busy --> armed: armed on all boards
    busy --> fault: failure while arming
    armed --> idle: switched on all channels
    armed --> idle: cancel-gain-switch
    armed --> fault: some channels did not switch
    armed --> fault: failure while cancelling
    fault --> idle: clear-gain-fault
```

While armed, `schedule-gains`, `load-gains`, `set-gains`, `compute-gains`, `update-channelizers` and `sync` are refused.
In fault, `schedule-gains`, `load-gains`, `set-gains` and `compute-gains` are refused.

## Failures

```mermaid
%%{init: {"flowchart": {"padding": 20, "wrappingWidth": 1000}}}%%
flowchart TB
    A["schedule-gains"] --> B{"Valid arguments,<br>known update_id?"}
    B -- no --> E1["400 / 404:<br>nothing written"]
    B -- yes --> C{"No other operation,<br>pending switch<br>or fault?"}
    C -- no --> E2["409:<br>nothing written"]
    C -- yes --> D{"Float gains<br>for exactly<br>all the channels?"}
    D -- no --> E3["400:<br>nothing written"]
    D -- yes --> F{"Lead allowed?<br>Boards idle,<br>same bank?"}
    F -- no --> E4["409:<br>nothing written"]
    F -- yes --> G["Write the bank<br>that is not in use"]
    G --> H{"Read back<br>identical?"}
    H -- no --> E5["409: not armed,<br>live gains unchanged"]
    H -- yes --> I{"5 s left?"}
    I -- no --> E6["409: not armed,<br>live gains unchanged"]
    I -- yes --> J{"Armed on<br>all boards<br>in time?"}
    J -- "no, cancelled<br>everywhere" --> E7["409:<br>live gains unchanged"]
    J -- "no, uncertain" --> X["500<br>and FAULT"]
    J -- yes --> K{"All channels<br>switched?"}
    K -- no --> X
    K -- yes --> L["Active"]
```

| Situation | What happens |
|---|---|
| Frame too close, or in the past | Refused, nothing written |
| Writing takes too long | Not armed. The live gains are unchanged |
| Boards do not use the same bank | Refused. Recover with `load-gains` and an explicit bank (below) |
| A channel does not switch | Fault. All channels are disarmed, so it cannot switch 6 h later |
| `sync` while armed | Refused by `fpga_master` and by `FPGAArray.sync_async()` |
| Sync done in some other way while armed | The target is not reached as expected: either it is reached later, or a fault |
| `stop` while armed | The switch is cancelled |
| `fpga_master` dies while armed | **The Scalers still switch.** Synchronize stays at 1 until the boards are initialized again |
| Cancel less than 5 s before the switch | Refused |

A fault cannot be reported to the client that asked for the switch, as the response was already sent. It is logged as CRITICAL, shown by
`get-gain-switch-status`, and blocks gain operations until cleared. It does not stop data taking. The current gains are reported as unknown.

**Recovering from a fault:** look at `boards` in `get-gain-switch-status`, then `clear-gain-fault`, then
`load-gains {"update_id": ..., "bank": 0}`, which writes bank 0 on all the channels and switches them to it immediately. The gains of channels
that were already using bank 0 change while they are being written.

## Endpoints

All these endpoints return errors as `{"error": ...}` with a HTTP error status: 400 bad request, 404 unknown `update_id`, 409 not possible
now, 500 failure, 503 F-Engine not on.

| Endpoint | Method | |
|---|---|---|
| `list-gains` | GET | Sets of gains in the archive |
| `schedule-gains` | POST | `update_id`, `frame`, optional `read_back` (default true) |
| `get-gain-switch-status` | GET | State, active, pending, fault, frame, banks of every channel |
| `cancel-gain-switch` | POST | `{"confirm": true}` |
| `clear-gain-fault` | POST | `{"confirm": true}` |
| `load-gains` | POST | As before. An integer `when` is the same as `schedule-gains` |
| `get-current-gain-filename` | GET | As before, for the gains *in use*, and `pending_...` |
| `get-stream-id-map` | GET | `crate`, `slot` (1-based), `channel`, `stream_id` and `input_sn` of every channel, sorted by stream ID. The stream IDs are the ones raw_acq uses |

```bash
curl http://localhost:54321/list-gains
curl http://localhost:54321/get-gain-switch-status
curl -H "Content-Type: application/json" -X POST http://localhost:54321/schedule-gains \
     -d '{"update_id": "20261125T180000Z_gnss_x0.5", "frame": 1234567890}'
curl -H "Content-Type: application/json" -X POST http://localhost:54321/cancel-gain-switch -d '{"confirm": true}'
```

To choose a frame, read `frame` from `get-gain-switch-status` and add a number of frames. Five minutes are 58,593,750 frames.
Do not use the `frame_number` of `get-frame-time` as "now": it can be up to 60 s old.

## Configuration

The config is the YAML file given to `fpga_master`, and is available in the code as `self.config`. For CHORD Pathfinder, it is
`pathfinder_config.yaml` in f-engine-tools. The config of each run is saved as `config.yaml` in the run folder, and
`curl http://localhost:54321/config` returns the config in use. Except where noted, the config is read when `fpga_master` starts.

Paths are relative to the selected config object. *Required* means that `fpga_master` fails if the key is missing. Where a key is used
is given as a method of `FPGAMaster` in `pychfpga/fpga_master.py`, unless stated otherwise.

### Gain keys that can be set now

| Key | If missing | Meaning | Used in |
|---|---|---|---|
| `fpga.initial_gain_update_id` | first set of the most recent archive file | Set loaded at startup. Without it, the first set of the newest file: the reference of a dynamic gains archive (written first), or the only set of an older archive. If the archive is empty, `start()` fails (`EmptyGainArchiveError`) rather than run with default gains. Ignored if `load_initial_gains` is false | `start()` |
| `fpga.gain_switch_min_lead` | 30 | Seconds. Smallest allowed time between a request and the switch. Must be longer than writing (and reading back) the gains of the whole array, plus the 5 s arming margin. Measure with `dynamic_gains_hw_tests.py timing`. Read at every request | `schedule_gains()` |
| `fpga.gain_switch_max_lead` | 3600 | Seconds. Largest allowed time. Cannot exceed 2^31 frames (3.05 h on CHORD). Read at every request | `schedule_gains()` |
| `fpga.load_initial_gains` | *required* | Load gains from the archive at startup, in bank 0 | `start()` |
| `fpga.initial_gains` | not set | Fixed gains set at startup, before those of the archive | `start()` |
| `fpga.gain_hdf5.output_dir` | `.` | Folder of the archive | `initialize_gain_hdf5()` |
| `fpga.gain_hdf5.output_suffix` | `digitalgain` | Part of the folder name, and of the default `update_id` | `DigitalGainArchive` |
| `fpga.gain_hdf5.search` | true | Find existing files at startup. Must be true to use pre-computed sets | `DigitalGainArchive` |
| `fpga.gain_hdf5.max_num` | 1 | Sets per file, for files written by `fpga_master`. Does not limit what can be read | `DigitalGainArchive` |
| `fpga.gain_hdf5.max_file_size` | 1e9 | Bytes, for files written by `fpga_master` | `DigitalGainArchive` |
| `fpga.compute_gains` | *required* | `enable`, and the arguments of `compute_gains()`: `method`, `targets`, `save_gains`, `capture_rate`, `number_of_fft_averages`, `scaler_cap_data_type`, `post_gain_bits`, `target_rms`, and for the iterative method `number_of_gain_update_iterations`, `weight`, `initial_gains` | `start()`, `compute_gains()` |
| `corr_name` | *required* | Part of the archive folder name. Must match that of the archive | `initialize_gain_hdf5()` |
| `corr_sn`, `input_sn`, `input_number_map` | *required* | Define the serial number of each input. Must match those of the archive | `_chan_id_to_serial_number()` |
| `input_reorder` | *required* (can be null) | Fixed list of the inputs of the archive. If null, it is made from the channels of the array | `initialize_gain_hdf5()` |

Example:

```yaml
fpga:
    load_initial_gains: True
    initial_gain_update_id: '20261125T180000Z_reference'
    gain_switch_min_lead: 30
    gain_switch_max_lead: 3600
```

### Gain constants that could become config keys

These are hard-coded. Changing them means editing the code.

| Constant | Value | Where | Meaning |
|---|---|---|---|
| `GAIN_SWITCH_MIN_LEAD_S`, `GAIN_SWITCH_MAX_LEAD_S` | 30, 3600 s | `FPGAMaster` | Defaults of the two keys above |
| `GAIN_SWITCH_CANCEL_MARGIN_S` | 5 s | `FPGAMaster` | A switch closer than this cannot be cancelled |
| `GAIN_SWITCH_CHECK_DELAY_S` | 0.5 s | `FPGAMaster` | The result is checked this long after the switch |
| Longest wait between checks | 10 s | `FPGAMaster._watch_gain_switch()` | How often the frame counter is read while a switch is pending |
| `ARM_MARGIN_S` | 5 s | `chFPGAArrayMethods` in `chfpga_array_methods.py` | Time that must remain to arm the boards once the gains are written |
| `read_back` | true | Default of `schedule_gains()` and `schedule-gains` | Read the gains back before arming |
| Startup bank | 0 | `FPGAMaster.start()` | Bank used for the initial gains |
| Age of cached frame time | 60 s | `get-frame-time` endpoint | How old the answer can be |

**Not candidates:** `GAIN_SWITCH_FRAME_OFFSET` (-1), `GAIN_SWITCH_FRAME_MASK` and the `FLOAT_GAIN_*` constants in `scaler.py`. They describe
the firmware, and must only change with it.

### Other keys read by `fpga_master`

| Key | If missing | Meaning | Used in |
|---|---|---|---|
| `data_folder`, `run_name`, `run_folder`, `current_folder` | *required* | Folders and run name. Fields such as `%(isotime)s` are expanded | `start()` |
| `logging`: `dict_config`, `log_levels`, `base_package_name`, `script_name` | *required* | Logging | `start()` |
| `debug.allow_empty_fpga_array` | false | Allow starting without boards. `debug` is needed only if there are no boards | `start()` |
| `comet_broker.enabled` (and `host`, `port` if enabled) | *required* | Not used by CHORD, but `enabled` must exist | `register_config()` |
| `fpga.fpga_array_params` | *required* | Arguments of `FPGAArray`: `hwm`, `mode`, `prog`, `sync_method`, `sync_source`, ... | `start()` |
| `fpga.adc_delay_params` | defaults of `set_adc_delays_async()` | ADC delays, and `delay_table_folder`. Required by the `set_adc_delays` endpoint | `start()` |
| `fpga.channelizer_params` | *required* | Arguments of `set_channelizers_async()` | `start()`, `update_channelizers()` |
| `fpga.noise_injection` | none | Noise gating, by source: `board`, `output`, `enable`, `offset`, `high_time`, `period` | `setup_noise_injection()` |
| `fpga.sync_params` | *required* | `enable`, and arguments of `sync_async()`. See the warning below | `start()` |
| `fpga.raw_data_capture`: `capture_source`, `scaler_data_type`, `baseline_capture_rate`, `tmux_factor` | needed if used; `scaler_data_type` optional (type 0 if not set) | Raw data sent by the boards | `start_fpga_raw_data_transmission()`, `set_fpga_data_capture()` |
| `fpga.reset_stats` | *required* for metrics | Reset the counters after reading metrics. Read at every collection | `_get_fpga_metrics()` of the REST server |
| `fpga.firmware_correlator`: `enable`, `firmware_integration_period`, `software_integration_period`, `autocorr_only` | correlator not used | Firmware correlator | `start()`, `start_corr_hdf5_capture()` |
| `fpga.firmware_correlator.hdf5_capture_*`: `folder`, `filename`, `duration`, `elements_per_file`, `n_inputs` | needed if enabled | Correlator data files | `start_corr_hdf5_capture()` |
| `raw_acq.enable` | *required* | Use the raw_acq servers | `start()` |
| `raw_acq.servers` | none | For each server: connection parameters and `receiver_ports` (`port`, `sources`) | `start_raw_acq_servers()` |
| `raw_acq.use_fixed_port_numbers`, `raw_acq.no_ping` | needed if used, false | Data ports | `start_raw_acq_servers()` |
| `raw_acq.common_config`: `comet_broker`, `jump_thresholds`, `metrics_refresh_time`, `adc_rms_refresh_count` | needed if used | Passed to the raw_acq servers | `start_raw_acq_servers()` |
| `raw_acq.common_config.hdf5_capture_*`: `folder`, `filename`, `refresh_time`, `duration`, `elements_per_file` | needed if used | Raw data files | `start_hdf5_capture()` |
| `raw_acq.common_config.hdf5_capture_aux_*`: `enable`, `folder`, `filename`, `refresh_time`, `stream_ids`, `elements_per_file` | false, `./`, `{file_number:06d}_aux.h5`, 0, [6], 131072 | Auxiliary raw data files | `start_hdf5_capture()` |

Other hard-coded values: the REST port (54321, default of the server), the metrics collection period (10 s), and the 2.56 µs frame
period used to estimate how long to wait during gain computation. The latter is that of ICE (CHORD frames last 5.12 µs), and only affects how often results are polled.

### Things to know about the config

- `sync_params.enable: True` does not work as the code is written: `enable` is itself passed to `sync_async()`, which does not accept it.
- In `pathfinder_config.yaml`, `enable_gain_switching`, `save_test_scaler_data` and `read_back_gains_for_verification` are not read by
  any Python code in pychfpga or f-engine-tools. They do **not** control the gain switching described here.

## Preparing the sets of gains

```mermaid
%%{init: {"flowchart": {"padding": 20, "wrappingWidth": 1000}}}%%
flowchart LR
    F["Measured FFT"] --> T["Theoretical gains"]
    T --> Q0["quantize"]
    T --> V["times factor<br>in GNSS bins"] --> Q1["quantize"]
    Q0 --> AR[("Archive: one file,<br>one update_id per set")]
    Q1 --> AR
    AR --> S["Scaler:<br>same values exactly"]
```

- `quantize_theoretical_gains()` (`f_engine/scaler.py`) gives the exact values that a Scaler stores, without a board. `set_gain_table()` uses the same function.
- Scale the *theoretical* gains, then quantize. Quantizing quantized gains does not change them.
- A gain is an 11-bit mantissa, a 5-bit exponent per bin, and a 5-bit shift per channel and bank. The mantissa is truncated.
- A set is recognized as floating point when its `gain_exp` is 0 for all the inputs (or -1 for all, before 26 September 2026). Only these can be scheduled.
- The inputs of the set must be exactly the channels of the array.
- `fpga_master` finds new files only when it starts. Files must be complete by then.
- Use `max_num` of at least the number of sets, so they go in the same file, and write the reference first.
- The GNSS bands are bins 5837-5939 (`idx_gnss_low1`, target `target_std/sqrt(2)`) and 5972-6626 (`idx_gnss_low2`, target `target_std/2`),
  with `target_std = 1.5*sqrt(2)` elsewhere.

The notebook `chord_sandbox/f_engine/digital_gains_tests/create_and_archive_dynamic_digital_gains.ipynb` does all this and compares the Scaler data
(median |x| and residuals against the targets, and histograms of the real and imaginary parts against the target Gaussian, outside and in
both GNSS bands).

## Testing

```bash
python -m pytest tests/test_dynamic_gains.py                                         # no hardware
python tests/dynamic_gains_hw_tests.py shift  --hwm 'crs 228:1'                      # each bank has its own shift
python tests/dynamic_gains_hw_tests.py timing --hwm 'crs 228:1 244:2 ...'            # sets min_lead
python tests/dynamic_gains_hw_tests.py frame  --hwm 'crs 228:1 244:2 ...'            # exact frame, FFT delay
python tests/dynamic_gains_hw_tests.py soak   --updates REF A B C D --hours 6.5      # running fpga_master
```

### System test with fpga_master and raw_acq

An operational test on a crate: fpga_master starts on a reference set, `schedule-gains` switches it
to four variants with smaller gains in both GNSS bands and back, and raw_acq integrates 10 frames of SCALER data per channel after each
switch. Everything is in f-engine-tools:

| File | |
|---|---|
| `tests/dynamic_gains_system_test/dynamic_gains_test_config.yaml` | Copy of `pathfinder_config.yaml`; the changes are marked `# DYNGAIN TEST` (raw_acq on, SCALER source and capture type, IRIG-B sync, crate 013, test archive) |
| `tests/dynamic_gains_system_test/make_test_gain_archive.py` | Writes the 5 sets: a reference times 1, 0.9, 0.8, 0.7, 0.6 in both GNSS bands. The reference is flat placeholder gains (2e11, times 1/sqrt(2) in low1 and 1/2 in low2), or with `--hardware` is computed from one FFT capture as in the notebook |
| `tests/dynamic_gains_system_test/run_dynamic_gains_test.py` | Turns the PSU on if needed, starts raw_acq and fpga_master, switches, captures, saves `.npz` files, stops |
| `notebooks/expert_notebooks/plot_dynamic_gains_test.ipynb` | Plots the saved data and the ratios to the reference |
| `docs/raw_acq.md` | How raw_acq works, how to turn it on, and how it differs from the notebook capture functions |

```bash
cd ~/f-engine-tools/tests/dynamic_gains_system_test
python make_test_gain_archive.py --hardware --verify-scaler-output   # once; or without --hardware for placeholder gains
python run_dynamic_gains_test.py        # nothing else may use the boards
```

The test config uses `sync_method: 'irig-b'` (`sync_source: 'bp_trig'`), so all the boards share the frame count and switch on the
same frame. The test checks that every channel switched and that the SCALER data changed; it does not measure on which frame each
board switched.

### Checking the switch frame (notebook)

The last section of the same notebook checks that the gains change on the scheduled frame. `measure_switch_frame()` does everything that is
time critical in one call:

1. Start a UCAP capture of SCALER data, sync once, and measure the burst timing (first frame and period) from two bursts.
2. Schedule the switch in the middle of a later burst (frame `fpb//2` of a burst of `fpb` frames).
3. Read a few bursts around it, then `finish_gain_switch_async()` (needed before the next switch).

| UCAP mode | Burst | Switch on | Expected |
|---|---|---|---|
| 3 | 16 frames, 1 channel per board | frame 8 | 8 frames with the old gains, 8 with the new |
| 0 | 2 frames, all 8 channels | frame 1 | first frame old, second new |

The plots are a waterfall per input (and a larger one for a single input), and |x| in one bin and averaged over each GNSS band, against
the captured frame.

Each board numbers the frames with its own counters, so this checks the one-frame offset and the numbering on both sides of the FFT. That
the boards switch at the same time also needs an IRIG-B sync (the notebook uses `sync_method: 'local'`).

## What is confirmed, and how

| Statement | Basis |
|---|---|
| Software logic, order of register writes, checks, faults | Tests with a model of the firmware |
| The switch happens on the scheduled frame (N-1 offset, same numbering on both sides of the FFT) | Crate 013, notebook switch-frame check, UCAP modes 3 and 0 |
| The Scaler output follows the targets of each set | Crate 013, notebook: median \|x\| within about 1.5 % of the targets, except GNSS low2 at x0.6 (about -6 %, from the 4-bit rounding of small values) |
| Switching through `fpga_master` endpoints, with an IRIG-B sync | Crate 013, system test: every switch completed on every channel, and the SCALER data from raw_acq changed as expected |
| 30 s is enough to write the gains and arm | Crate 013 (16 boards): the system test ran with the default 30 s. Writing takes about 2 s without read back |
| The bank in use survives a SYNC after a completed switch | Crate 013, notebook: `capture_scaler` syncs after every switch, the bank read back is unchanged, and the Scaler output matches the new set. (Frame 0 after the SYNC, which uses bank 0, was not looked at) |
| Each bank has its own common shift | Read in `chfpga` at db2237ea. Not checked on hardware: the test sets only differ in the GNSS bands, so their shifts are probably the same. `dynamic_gains_hw_tests.py shift` checks it |
| Same behaviour on the main system (several crates) | **Not yet tested** |

## Before a control server uses it

- **Archive:** write the production sets (reference first, one file) to the archive of the production config
  (`fpga.gain_hdf5.output_dir`), and restart `fpga_master`: it finds new files only when it starts.
- **Startup set:** without `fpga.initial_gain_update_id`, `fpga_master` loads the first set of the most recent archive file, which is the
  reference if it was written first. Setting the id explicitly to the reference is safer: a newer file written later would otherwise be
  picked up at the next restart. It is not set in `pathfinder_config.yaml` yet (a comment there describes this).
  If there is no id and the archive is empty (or none of its files match this system's frequency and input axes), `start()`
  fails with `EmptyGainArchiveError` instead of leaving the boards on default gains.
- **Sync:** the production config must use an IRIG-B sync (`sync_method: 'irig-b'`), or the boards do not switch on the same frame.
- **Lead:** check `fpga.gain_switch_min_lead` against the time to write the gains of the whole array (`dynamic_gains_hw_tests.py timing`),
  especially with more boards, or with `read_back` (the default) on.
- **Frames, not times:** `schedule-gains` takes a 48-bit frame number. The client reads "now" from `frame` in `get-gain-switch-status`.
  There is no conversion from UTC yet.
- **Errors:** the client must handle 409 (busy, armed, fault, lead) and check `get-gain-switch-status` after the switch. It may retry
  `get-gain-switch-status` after a TCPipe error, but never `schedule-gains`.

## Changes of behavior

- Writing gains to a bank no longer makes it active. `chFPGA.set_gains()` without `when` used to. `set_gain_table()` still does by default. `set_channelizer(gains=...)` now switches explicitly.
- An integer `when` is the first frame with the new gains. It was the frame before.
- `bank=-1` and `get_next_gain_bank()` use the bank that is really not in use.
- An unknown `update_id` raises. It used to load the last set.
- Gains returned by `set_gain_table()` and saved by `save_gains()` are the quantized ones.
- NaN, infinite or negative gains, missing channels, and boards in different banks raise.
- `gains_filename` and `gains_uid` describe the gains in use, and are `None` if unknown.
- `load-gains` returns a HTTP error status on failure. `set-gains` works again (it called a method that did not exist).
- `FPGAArray.sync_async()` raises while a switch is armed.
- Register accesses made by worker threads (frame time, IRIG-B) hold the lock of the command link, so they cannot collide with gain writes.
- raw_acq: `start-fft-rms`, `get-fft-rms` and `get-fft-rms-status` are now `start-fft`, `get-fft {"quantity": "rms" | "mean_mag" | "both"}`
  and `get-fft-status`. `get-fft` returns `{"stream_ids": [...], "rms": [...], "mean_mag": [...]}`. The compute-gains code uses `quantity="rms"`.
- fpga_master sends raw_acq its data config again after starting the raw data capture, so raw_acq decodes the format the boards really send.
- `get_frame_number48_async()` reads on the event loop instead of in a worker thread, so it cannot collide with other blocking accesses to
  the board (see "Reading the frame counter").
- Raw data decoder (`RawDataPacketProcessor`, used by raw_acq and `read_raw_frames`):
  - Formats that need a shift (e.g. 4-bit SCALER data) are shifted into a separate buffer per source, never in place. raw_acq decodes the
    same packets once per source, so shifting in place shifted SCALER data twice.
  - The frame counts of a source only count the packets of that source.
  - The buffers of complex data are resized when the capture geometry changes (e.g. a UCAP mode change with the same data type). It used
    to fail with a broadcast error.
