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

How it runs. StarPilot's modeld uses a legacy tinygrad that cannot load comma's graph, so the graph runs in a process of
its own (`parallax_big.py`) with the main `tinygrad_repo`; that process owns the Chestnut. modeld keeps running its normal
small model on the comma's GPU every frame, and the head's command replaces `modelV2.action` only on frames where the
head has a fresh, finite command (`parallax_drive.py`). Each frame's state goes out on `laneChangeAssistWire`
(`parallax_wire.py`), so controlsd, plannerd and selfdrived know which frames the head drives.

While the head drives (`parallax_controls.py`): Lane Guard, the signalled-turn follow, lane centering, Turn Unlock,
highway smoothing, the lane-change rate limit and the crawl-speed filter do not act on its curvature; the curvature
limits, the carcontroller's limits and the panda's do. The planner keeps the radar lead MPC, the set speed and every other
candidate and takes the lowest, so the head can only ask for less acceleration than they allow.

Whenever something is missing or fails (load, a late or non-finite answer, an exception, missing inputs) the normal
model's action is published for that frame; three failures within a minute, or a dead Big process, switch the head off
for the rest of the drive. The constants are at the top of `parallax_drive.py`; `REAR_AXLE_COMPENSATION` is in
`parallax_controls.py`.

Tests (run on a Mac; no GPU, no device):

```sh
python -m pytest openpilot/starpilot/car/rivian/tests/test_parallax_*.py
```

`test_parallax_replay.py` needs the recorded feature rows (`RIVIAN_FSD_DATA`, default
`/Users/anthonyorta/rivian-fsd-data`) and skips without them. Loading the graph on the comma, the frame timing and real
camera input are only tested on the device: `rivian-fsd-train/device/loadtest_parallax.py` runs the same loader and the
same process.
