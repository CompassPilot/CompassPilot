"""Replay: the integrated modeld path computes the reference head's outputs.

Stored Big rows of a recorded R1T drive (the feature step's files, rivian-fsd-data/features) go through the code modeld
runs while Big drives (ParallaxDrive with a Big source that hands back the stored row of each frame: start_frame, the
head's work in the wait, run_big, finish), with the drive's own car state, and the commands are compared with
  1. comma's reference runner driven directly, frame by frame, the way the dataset step drives it (dataset/inputs.py), and
  2. the dataset replay's stored outputs (rivian-fsd-data/dataset/ref), made with the V4.2.9 head: the same weights are
     loaded here through the override directory, so this also proves that path.
The data lives outside the repo; without it every test here skips.
"""
import json
import os
import shutil
from pathlib import Path

import numpy as np
import pytest

from openpilot.selfdrive.modeld.parallax.vision.taps import WIDTH
from openpilot.starpilot.car.rivian.fsd import parallax_drive as pd
from openpilot.starpilot.car.rivian.fsd.parallax_wire import State
from openpilot.starpilot.car.rivian.tests.parallax_fake_big import LAYOUT

DATA = Path(os.environ.get('RIVIAN_FSD_DATA', '/Users/anthonyorta/rivian-fsd-data'))
REFERENCE_TREE = Path(os.environ.get('PARALLAX_REFERENCE', '/Users/anthonyorta/projects/openpilot-parallax'))
ROUTE = '00000083--3ff8817897'   # the shortest recorded route: 669 frames, one segment, logged with the R1T's parameters
FEATURES = DATA / 'features' / ROUTE / f'{ROUTE}--0.npz'
STORE = DATA / 'dataset'
# the feature files' row layout (rivian-fsd-train features/extract.py PARTS)
PARTS = {'stock': (0, 2066), 'hidden': (2066, 18450), 'stock_tail': (18450, 18456), 'early': (18456, 21528), 'summary': (21528, WIDTH)}

needs_features = pytest.mark.skipif(not FEATURES.is_file(), reason=f'no recorded feature rows at {FEATURES}')


@pytest.fixture(scope='module')
def drive_data():
  with np.load(FEATURES, allow_pickle=False) as z:
    data = {k: z[k] for k in z.files if k != 'meta' and not k.startswith('out_')}
    rows = np.empty((len(z['frame_id']), WIDTH), np.float32)
    for name, (a, b) in PARTS.items():
      rows[:, a:b] = z[f'out_{name}']
  data['rows'] = rows
  n = len(rows)
  data['curvature'] = data['ctl_curvature'].astype(np.float64)
  data['strips'] = None
  if (STORE / 'index.npz').is_file():
    index = np.load(STORE / 'index.npz', allow_pickle=False)
    route = list(index['routes']).index(ROUTE)
    base = int(index['start'][route])
    assert np.array_equal(index['frame_id'][base:base + n], data['frame_id'])
    data['base'] = base
    data['strips'] = np.load(STORE / 'frames/strips.npy', mmap_mode='r')[base:base + n]
    data['strips_ok'] = np.load(STORE / 'frames/strips_ok.npy', mmap_mode='r')[base:base + n]
    data['curvature'] = np.load(STORE / 'inputs/curvature.npy', mmap_mode='r')[base:base + n].astype(np.float64)
  return data


class StoredBig:
  """The Big process for a replay: every frame's answer is the row the real graph gave for it."""
  layout = LAYOUT
  warm = non_finite = 0
  busy = ()

  def __init__(self, rows_by_frame):
    self.rows = rows_by_frame

  def poll_ready(self):
    return True

  def drain(self):
    pass

  def free(self):
    return True

  def drive(self):
    return True, 'replay'

  def submit(self, frame_id, *inputs):
    return True

  def collect(self, frame_id, timeout):
    return self.rows[frame_id].copy(), 16., 0, 39.

  def close(self):
    pass


def frame_of(data, j):
  return pd.Frame(int(data['frame_id'][j]), int(data['timestamp_eof'][j]), float(data['cs_v_ego'][j]), float(data['curvature'][j]),
                  bool(data['cs_left_blinker'][j]), bool(data['cs_right_blinker'][j]), bool(data['cs_left_blindspot'][j]),
                  bool(data['cs_right_blindspot'][j]), bool(data['is_rhd'][j]), bool(data['cs_seen'][j] and data['ctl_seen'][j]))


def side_of(data, j):
  if data['strips'] is None or not data['strips_ok'][j]:
    return None
  return lambda: np.array(data['strips'][j])


def integrated(data, head_dir):
  """The modeld path while Big drives: per frame start_frame / model.run() (the head's work in the wait, then Big's row) /
  finish / command, as modeld.py calls them. Big drives from the first frame here (no frames before it takes over)."""
  rows = {int(f): data['rows'][j] for j, f in enumerate(data['frame_id'])}
  # a clock that stands still: offline there is no 15 ms budget for the side strips to miss (dataset/inputs.py encodes always)
  drive = pd.ParallaxDrive(StoredBig(rows), pd.load_head(head_dir), clock=lambda: 0., prewarm=0, reset_small=lambda: None)
  out = np.full((len(rows), 3), np.nan)
  stock = np.full((len(rows), 2), np.nan)
  for j in range(len(rows)):
    frame = frame_of(data, j)
    drive.start_frame(frame, drive.clock(), b'', b'', None, None, None, None)
    assert drive.phase == pd.DRIVE
    # The dataset step resets the runner on every frame before the first car state, which drops the side strips cut so
    # far; modeld keeps them (as parallax-v3's modeld does). Leaving those strips out here makes the two comparable: with
    # them the first second of commands differs in the fifth digit.
    side = side_of(data, j) if frame.valid else None
    outputs = drive.run_big(lambda side=side: drive.in_wait(side))
    stock[j] = outputs['action'][0, :2]
    drive.finish()
    command = drive.command()
    if command is not None:
      assert drive.state == State.ACTIVE
      out[j] = command['desiredAcceleration'], command['desiredCurvature'], command['shouldStop']
  # modelV2 was built from Big's own outputs of the same rows on every frame, the head driving or not
  np.testing.assert_array_equal(stock, data['rows'][:, 2062:2064])
  return out, drive


def reference(data, head_dir):
  """comma's runner driven directly, as rivian-fsd-train dataset/inputs.py drives it (begin, then finish with the frame's row)."""
  from openpilot.selfdrive.modeld.parallax.context.v4 import V4Context
  from openpilot.selfdrive.modeld.parallax.heads import v4
  from openpilot.selfdrive.modeld.parallax.heads.v4 import V4Head
  from openpilot.selfdrive.modeld.parallax.runner import ParallaxRunner
  package = (head_dir / 'parallax_v4.npz', head_dir / 'parallax_v4.json')
  v4.use_package(*(package if package[0].is_file() else (v4.PACKAGE_WEIGHTS, v4.PACKAGE_MANIFEST)))
  runner = ParallaxRunner(context=V4Context(max_bridge=0), heads=V4Head())
  out = np.full((len(data['rows']), 3), np.nan)
  for j in range(len(data['rows'])):
    frame = frame_of(data, j)
    try:
      runner.context.rhd = frame.rhd
      if data['reset'][j] or runner.context.discontinuous(frame.frame_id, frame.timestamp_eof):
        runner.reset()
      side = side_of(data, j)
      if side is not None:
        runner.prepare_side(frame.frame_id, side())
      if not (frame.valid and np.isfinite(frame.v_ego) and np.isfinite(frame.curvature)):
        raise ValueError('no car state yet')
      runner.set_blindspot(frame.left_blindspot, frame.right_blindspot)
      forecast = runner.begin(frame.frame_id, frame.timestamp_eof, max(0., frame.v_ego), frame.curvature,
                              int(frame.left_blinker), int(frame.right_blinker), audio=None)
      if forecast is not None:
        out[j] = forecast.acceleration, forecast.curvature, forecast.should_stop
      runner.finish(data['rows'][j])
    except ValueError:
      runner.reset()
  return out


@pytest.fixture
def packaged_again():
  yield
  from openpilot.selfdrive.modeld.parallax.heads import v4
  v4.use_package(v4.PACKAGE_WEIGHTS, v4.PACKAGE_MANIFEST)


@needs_features
def test_the_modeld_path_gives_the_reference_runners_commands(drive_data, tmp_path, packaged_again):
  got, drive = integrated(drive_data, tmp_path)   # an empty override directory: the packaged V4.2.10 head
  want = reference(drive_data, tmp_path)
  driven = np.isfinite(want[:, 0])
  assert driven.sum() > 500 and drive.incidents == 0 and drive.state == State.ACTIVE
  # The head forecasts frame f from frame f-1's Big row, so the frame it first has a command is one later in modeld (a
  # forecast is the command only once its own frame's row arrived, as in parallax-v3's modeld). Every other frame: identical.
  both = driven & np.isfinite(got[:, 0])
  assert driven.sum() - both.sum() <= 1 and np.isfinite(got[:, 0]).sum() == both.sum()
  np.testing.assert_array_equal(got[both], want[both])
  assert np.abs(want[driven, 1]).max() > 1e-3    # the stretch has real steering in it, not a row of zeros


@needs_features
@pytest.mark.skipif(not (STORE / 'ref/acceleration.npy').is_file(), reason=f'no dataset replay at {STORE}')
def test_the_modeld_path_gives_the_dataset_replays_outputs(drive_data, tmp_path, packaged_again):
  meta = json.loads((STORE / 'meta.json').read_text())
  heads = REFERENCE_TREE / 'openpilot/selfdrive/modeld/parallax/heads'
  if not (heads / 'parallax_v4.npz').is_file():
    pytest.skip(f'no reference weights at {heads}')
  for name in ('parallax_v4.npz', 'parallax_v4.json'):
    shutil.copy(heads / name, tmp_path / name)
  if json.loads((tmp_path / 'parallax_v4.json').read_text())['sha256'] != meta['head_sha256']:
    pytest.skip('the reference tree no longer holds the head the dataset replay was made with')
  got, drive = integrated(drive_data, tmp_path)            # the dataset's head, through the override directory
  assert drive.session.name == f'custom {meta["head_sha256"][:8]}' and drive.incidents == 0
  base, n = drive_data['base'], len(got)
  ready = np.load(STORE / 'inputs/ready.npy', mmap_mode='r')[base:base + n]
  want = np.column_stack([np.load(STORE / f'ref/{name}.npy', mmap_mode='r')[base:base + n] for name in ('acceleration', 'curvature')])
  both = ready & np.isfinite(got[:, 0])
  assert ready.sum() > 500 and ready.sum() - both.sum() <= 1
  # the store holds float32
  np.testing.assert_array_equal(got[both, :2].astype(np.float32), want[both])
  stops = np.load(STORE / 'ref/should_stop.npy', mmap_mode='r')[base:base + n]
  np.testing.assert_array_equal(got[both, 2].astype(bool), stops[both])
