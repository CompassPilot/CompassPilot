# Rivian-FSD (R1T Extreme/XNR angle harness only)

Experimental features for the R1T. Each has its own default-off toggle and does nothing on any other car, on the R1S, or
with its toggle off.

| toggle | file | what |
| --- | --- | --- |
| `RivianNavTurnPrompts` | `nav_prompt.py` | asks the driver to signal before a route's turns |
| `RivianParallaxDrive` | `parallax_*.py` | comma's Parallax head steers and sets the acceleration |

## Parallax Driving

comma's Parallax V4 head (`openpilot/selfdrive/modeld/parallax`, copied from `commaai/openpilot` `parallax-v3`) reads
internal features of a specially built Big driving model and gives the desired acceleration and curvature.

It runs only when all of these hold; otherwise modeld runs its normal model exactly as without it:

1. the car is an R1T with the angle harness (`parallax_gate.applies`);
2. `RivianParallaxDrive` is on (Galaxy: Parallax Driving (experimental); read at the start of a drive);
3. a Chestnut is on the USB port;
4. the tapped Big graph is on the device at `/data/media/0/rivian-fsd/big_driving_parallax_tinygrad.pkl`
   (766,865,004 bytes, SHA-256 `878e30ae…82cb`; never in git). The hash is checked once and remembered in
   `…pkl.verified`;
5. the head weights load: the packaged ones, or `/data/media/0/rivian-fsd/head/parallax_v4.npz` +
   `parallax_v4.json` when both exist (the json holds the npz's SHA-256; same keys and shapes as the packaged head).
   An override that does not validate switches Parallax off; it is never replaced by the packaged head.

Put the files on the device (offroad):

```sh
ssh comma 'mkdir -p /data/media/0/rivian-fsd/head'
scp big_driving_parallax_tinygrad.pkl comma:/data/media/0/rivian-fsd/
scp parallax_v4.npz parallax_v4.json comma:/data/media/0/rivian-fsd/head/     # optional: an R1T-trained head
```

How it runs. The tapped Big is modeld's driving model while Parallax runs, with the small model standing by, the way
StarPilot runs its own Chestnut model. StarPilot's modeld uses a legacy tinygrad that cannot load comma's graph, so the
graph runs in a process of its own (`parallax_big.py`) with the main `tinygrad_repo`; that process owns the Chestnut and
modeld waits for its row each frame as it would for a model's output.

| phase | who drives | what happens |
| --- | --- | --- |
| load (26-42 s) | the small model | the Big process loads: an ordinary process on core 6 |
| first frames (6.6 s) | the small model | every frame also goes to Big, unwaited, until it has answered 128 (its history) |
| Big drives | the tapped Big | modeld stops running the small model (it stands by with an empty history). The Big process is moved to core 7, realtime priority 55, one above modeld. `modelV2` (lane lines, leads, pose, plan, `big`) is built from Big's own outputs (`parallax_stock.py`); `modelV2.action` is the head's command once the head has one (1.5 s), else Big's own action, which StarPilot treats like any model's |
| off | the small model | for the rest of the drive, after modeld's own "big model failed, fall back to small" (selfdrived: "Big Model Failed") |

Each frame's state goes out on `laneChangeAssistWire` (`parallax_wire.py`), so controlsd, plannerd and selfdrived know
which frames the head drives. While it does (`parallax_controls.py`): Lane Guard, the signalled-turn follow, lane
centering, Turn Unlock, highway smoothing and the lane-change rate limit do not act on its curvature; the curvature
limits, the carcontroller's limits and the panda's do, and so does the R1T's crawl-speed filter (0.4 s at 2 m/s and below,
none from 8 m/s: `parallax_modeld.crawl_smoothed`, the filter every model's action gets on this truck; without it the
head's command made the wheel oscillate below 11 mph). The planner keeps the radar lead MPC, the
set speed and every other candidate and takes the lowest, so the head can only ask for less acceleration than they allow.
On every other frame all of them act as always, on Big's action as on any model's. Big gets lane changes only as its
desire, so StarPilot's navigation turn desire and the Rivian turn pulse do not reach the model while Big drives.

What ends Parallax for the drive (`parallax_drive.py`, the constants are at its top): the Big process dead or hung (no
row 150 ms after a frame), stock outputs that are not finite, more than 10 of the last 100 rows later than 45 ms, a second
camera frame dropped within 6.5 s, the head failing 3 times within a minute, or Big not able to take over at all (the
realtime placement refused, an output layout modeld cannot parse, no in-place reset for the small model). A head that
only has no command (warm-up, missing inputs, one failure) costs nothing but its command: Big's own action is published.

Where the Big process runs can be changed for a trial without a rebuild, in
`/data/media/0/rivian-fsd/placement.json`: `core`, `realtime`, `nice` for the time Big drives (default
`{"core": 7, "realtime": 55}`), `load_core`, `load_nice` for the load (default core 6). Realtime is only ever accepted
on core 7, priority 1-55, and never for the load; another core needs `"realtime": 0`. A file that asks for anything else
is refused as a whole. The process is made realtime only when the kernel holds a limit of 100 ms on unbroken realtime
CPU time for it (`RLIMIT_RTTIME`, set by the process itself): a Big thread that stopped blocking is ended by the kernel
instead of keeping modeld off its core.

Not mirrored from the Chestnut model path: `ChestnutLoading` (it blocks engaging, and the small model drives during
the load), `ChestnutActive` (only modeld's fallback writes it), `chestnutGpuState` (the GPU's temperatures: modeld does
not hold the GPU here), and the load receipt (retired while Big drives, as at a Jetlink hand-over: Big is no catalog
model). Until Big drives, the UI's Chestnut icon shows what it shows for a small model beside a plugged Chestnut.

Tests (run on a Mac; no GPU, no device):

```sh
python -m pytest openpilot/starpilot/car/rivian/tests/test_parallax_*.py
```

`test_parallax_lifecycle.py` runs whole drives through modeld's hooks with the real client and a real Big process (a
stand-in for the graph). `test_parallax_stock.py` and `test_parallax_replay.py` need the recorded feature rows
(`RIVIAN_FSD_DATA`, default `/Users/anthonyorta/rivian-fsd-data`) and skip without them. Loading the graph on the comma,
the scheduling, the frame timing and real camera input are only tested on the device:
`rivian-fsd-train/device/loadtest_parallax.py` runs the same loader and the same process.
