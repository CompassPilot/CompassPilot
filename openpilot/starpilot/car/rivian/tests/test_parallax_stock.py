"""Big's own outputs as modeld publishes them while the tapped Big drives (parallax_stock.py).

Three independent readings of the same recorded rows (the feature step's files, rivian-fsd-data/features: Big's real output
row for every frame of recorded R1T drives) must agree with what modeld builds:
  1. comma's parser in the reference tree (openpilot-parallax, parse_model_outputs.py with its own constants),
  2. the training repo's scene parser (rivian-fsd-train dataset/scene.py big_scene), written from the layout by hand,
  3. the values at their places in the row, by index.
The data lives outside the repo; without it those tests skip. The layout itself is checked against the tapped graph's own
metadata in test_parallax_big.py.
"""
import ast
import os
from pathlib import Path

import numpy as np
import pytest

from openpilot.cereal import log, messaging
from openpilot.selfdrive.controls.lib.drive_helpers import smooth_value
from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.modeld.fill_model_msg import PublishState, fill_model_msg, fill_pose_msg
from openpilot.selfdrive.modeld.parallax.vision.taps import STOCK, WIDTH
from openpilot.selfdrive.modeld.parse_model_outputs import Parser
from openpilot.starpilot.car.rivian.fsd import parallax_stock as ps
from openpilot.starpilot.car.rivian.tests.parallax_fake_big import LAYOUT, model_row

DATA = Path(os.environ.get('RIVIAN_FSD_DATA', '/Users/anthonyorta/rivian-fsd-data'))
REFERENCE = Path(os.environ.get('PARALLAX_REFERENCE', '/Users/anthonyorta/projects/openpilot-parallax')) / 'openpilot/selfdrive/modeld'
TRAIN = Path(os.environ.get('RIVIAN_FSD_TRAIN', '/Users/anthonyorta/projects/rivian-fsd-train'))
SEGMENTS = sorted((DATA / 'features').glob('0*/*.npz'))
SLICES = {name: slice(*bounds) for name, bounds in LAYOUT.items()}

needs_rows = pytest.mark.skipif(not SEGMENTS, reason=f'no recorded feature rows under {DATA / "features"}')


@pytest.fixture(scope='module')
def recorded():
  """(rows [n, WIDTH] with zero taps, speed [n]): every 40th frame of every 12th recorded segment, and all of the first."""
  rows, speeds = [], []
  for i, path in enumerate(SEGMENTS[::12]):
    with np.load(path, allow_pickle=False) as z:
      step = 1 if i == 0 else 40
      stock = np.concatenate([z['out_stock'][::step], z['out_hidden'][::step].astype(np.float32), z['out_stock_tail'][::step]], axis=1)
      speeds.append(np.asarray(z['cs_v_ego'][::step], np.float64))
    full = np.zeros((len(stock), WIDTH), np.float32)
    full[:, :STOCK] = stock
    rows.append(full)
  rows, speeds = np.concatenate(rows), np.concatenate(speeds)
  assert rows[:, :STOCK].shape[1] == STOCK and np.isfinite(rows).all() and len(rows) > 1000
  return rows, speeds


def sigmoid(x):
  """As comma's parser gives a probability: exp() is bounded at 11 there, so no probability is below 1.67e-5."""
  return 1. / (1. + np.exp(np.minimum(-np.asarray(x, np.float64), 11.)))


# ---- the layout ----------------------------------------------------------------------------------------------------------------

def test_the_tapped_graphs_layout_is_one_modeld_can_publish_from():
  slices = ps.check_layout(LAYOUT)
  assert slices == SLICES
  outputs = ps.parse(model_row(), slices)
  assert {name: outputs[name].shape for name in ps.PARSED} == ps.PARSED
  assert outputs['action'].shape == (1, 4) and outputs['hidden_state'].shape == (1, 16384)
  # everything modeld's message filling reads is there
  fill = (Path(ps.__file__).resolve().parents[5] / 'openpilot/selfdrive/modeld/fill_model_msg.py').read_text()
  read = set(__import__('re').findall(r"net_output_data\['(\w+)'\]", fill)) - {'raw_pred'}
  assert read <= set(ps.PARSED) and read <= set(outputs)


@pytest.mark.parametrize('layout,why', [
  (None, 'no output layout'), ({}, 'no output layout'), ('lane_lines', 'no output layout'),
  ({**LAYOUT, 'plan': (917, 1900)}, 'does not parse'),                            # a plan of another size
  ({**LAYOUT, 'meta': (800, 850)}, 'meta parses to'),
  ({**LAYOUT, 'lead': (1907, 2003)}, 'does not parse'),
  ({**LAYOUT, 'lead_prob': (2051, 2053)}, 'lead_prob parses to'),
  ({k: v for k, v in LAYOUT.items() if k != 'action'}, 'no action output'),
  ({k: v for k, v in LAYOUT.items() if k != 'desire_state'}, 'does not parse'),
  ({**LAYOUT, 'action': (2062, 2063)}, 'no action output'),
  ({**LAYOUT, 'pad': (18454, STOCK + 1)}, 'outside'),                             # into the taps
  ({**LAYOUT, 'pose': (899, 887)}, 'outside'), ({**LAYOUT, 'pose': (-12, 899)}, 'outside'),
  ({**LAYOUT, 'pose': 887}, 'no (start, stop)'), ({**LAYOUT, 'pose': ('a', 'b')}, 'no (start, stop)'),
])
def test_any_other_layout_is_refused(layout, why):
  with pytest.raises(ValueError, match=why.replace('(', r'\(').replace(')', r'\)')):
    ps.check_layout(layout)


# ---- the parse is modeld's ------------------------------------------------------------------------------------------------------

def test_the_parse_is_the_two_steps_modeld_runs_for_a_comma_model():
  modeld = pytest.importorskip('openpilot.selfdrive.modeld.modeld')
  source = (Path(ps.__file__).resolve().parents[5] / 'openpilot/selfdrive/modeld/modeld.py').read_text()
  assert 'outputs_dict = self.parser.parse_outputs(self.slice_outputs(model_output, self.output_slices))' in source
  rng = np.random.default_rng(3)
  for _ in range(20):
    row = rng.normal(0., 2., WIDTH).astype(np.float32)
    keep = row.copy()
    ours = ps.parse(row, SLICES)
    np.testing.assert_array_equal(row, keep)                  # the head still reads the raw row
    state = modeld.ModelState.__new__(modeld.ModelState)
    theirs = Parser().parse_outputs(state.slice_outputs(row[:STOCK].copy(), SLICES))
    assert set(ours) == set(theirs)
    for name in theirs:
      np.testing.assert_array_equal(ours[name], theirs[name], err_msg=name)


def test_non_stock_values_never_reach_modelv2():
  row = model_row()
  row[STOCK:] = 7.
  outputs = ps.parse(row, SLICES)
  assert sum(part.size for part in outputs.values()) > 0 and not any((part == 7.).any() for part in outputs.values())


# ---- recorded rows ----------------------------------------------------------------------------------------------------------------

def reference_parser():
  """comma's parser as the reference tree has it, with that tree's own constants."""
  if not (REFERENCE / 'parse_model_outputs.py').is_file():
    pytest.skip(f'no reference tree at {REFERENCE}')
  constants = {}
  exec(compile((REFERENCE / 'constants.py').read_text(), 'reference constants.py', 'exec'), constants)
  source = (REFERENCE / 'parse_model_outputs.py').read_text()
  line = 'from openpilot.selfdrive.modeld.constants import ModelConstants'
  assert line in source
  scope = {'ModelConstants': constants['ModelConstants']}
  exec(compile(source.replace(line, ''), 'reference parse_model_outputs.py', 'exec'), scope)
  return scope['Parser']


@needs_rows
def test_recorded_rows_parse_exactly_as_the_reference_tree_parses_them(recorded):
  rows, _ = recorded
  reference = reference_parser()()
  worst = 0.
  for row in rows:
    ours = ps.parse(row, SLICES)
    theirs = reference.parse_outputs({name: row[:STOCK].copy()[np.newaxis, part] for name, part in SLICES.items()})
    assert set(ours) == set(theirs)
    for name in theirs:
      assert ours[name].shape == theirs[name].shape, name
      worst = max(worst, float(np.abs(ours[name].astype(np.float64) - theirs[name]).max()))
  assert worst == 0.        # bit for bit, on every output of every row


def big_scene():
  """dataset/scene.py's big_scene, taken out of the training repo without importing its package."""
  path = TRAIN / 'dataset/scene.py'
  if not path.is_file():
    pytest.skip(f'no training repo at {TRAIN}')
  tree = ast.parse(path.read_text())
  keep = [node for node in tree.body
          if (isinstance(node, ast.FunctionDef) and node.name == 'big_scene') or
          (isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == 'POINTS')]
  assert len(keep) == 2
  scope = {'np': np}
  exec(compile(ast.Module(body=keep, type_ignores=[]), 'dataset/scene.py', 'exec'), scope)
  return scope['big_scene'], scope['POINTS']


@needs_rows
def test_recorded_rows_give_the_scene_the_training_repo_reads_from_them(recorded):
  rows, speeds = recorded
  scene_of, points = big_scene()
  scene = scene_of(rows[:, :2066], speeds)
  for i, row in enumerate(rows):
    out = ps.parse(row, SLICES)
    np.testing.assert_array_equal(out['lane_lines'][0][:, points, 0], scene['lane_y'][i])
    np.testing.assert_array_equal(out['road_edges'][0][:, points, 0], scene['edge_y'][i])
    np.testing.assert_allclose(np.log(out['lane_lines_stds'][0][:, points, 0].astype(np.float64)), np.minimum(scene['lane_logstd'][i], 11.), atol=1e-5)
    np.testing.assert_allclose(np.log(out['road_edges_stds'][0][:, points, 0].astype(np.float64)), np.minimum(scene['edge_logstd'][i], 11.), atol=1e-5)
    np.testing.assert_allclose(out['lane_lines_prob'][0, 1::2], sigmoid(scene['lane_logit'][i]), atol=1e-6)
    np.testing.assert_array_equal(out['lead'][0], scene['lead'][i])
    np.testing.assert_allclose(out['lead_prob'][0], sigmoid(scene['lead_logit'][i]), atol=1e-6)


@needs_rows
def test_modelv2_built_from_recorded_rows_holds_the_rows_values_at_their_places(recorded):
  """The whole path a frame takes while Big drives: parse, modeld's action, modeld's message filling."""
  modeld = pytest.importorskip('openpilot.selfdrive.modeld.modeld')
  rows, speeds = recorded
  state, prev = PublishState(), log.ModelDataV2.Action()
  checked = 0
  for i in range(0, len(rows), 7):
    row, v_ego = rows[i], max(float(speeds[i]), 0.)
    s = row.astype(np.float64)
    out = ps.parse(row, SLICES)
    prev_accel = prev.desiredAcceleration
    action = modeld.get_action_from_model(out, prev, .275, .675, v_ego)
    msg, pose = messaging.new_message('modelV2'), messaging.new_message('cameraOdometry')
    fill_model_msg(msg, out, action, state, 1000 + i, 1000 + i, 1000 + i, 0., (1000 + i) * 50_000_000, .04, True)
    fill_pose_msg(pose, out, 1000 + i, 0, (1000 + i) * 50_000_000, True)
    m = msg.modelV2
    # Big's own action: curvature * max(2.5, v)^2 and acceleration at 2062:2064, smoothed as any model's
    if v_ego > modeld.MIN_LAT_CONTROL_SPEED:
      assert m.action.desiredCurvature == pytest.approx(s[2062] / max(2.5, v_ego) ** 2, rel=1e-5, abs=1e-9)
    assert m.action.desiredAcceleration == pytest.approx(smooth_value(s[2063], prev_accel, modeld.LONG_SMOOTH_SECONDS), rel=1e-5, abs=1e-7)
    prev = action
    # the plan: 33 points x 15 values at 917 (position, velocity, acceleration, orientation, orientation rate)
    plan = s[917:917 + 33 * 15].reshape(33, 15)
    np.testing.assert_allclose(list(m.position.x), plan[:, 0], rtol=1e-6)
    np.testing.assert_allclose(list(m.position.y), plan[:, 1], rtol=1e-6, atol=1e-7)
    np.testing.assert_allclose(list(m.velocity.x), plan[:, 3], rtol=1e-6)
    np.testing.assert_allclose(list(m.acceleration.x), plan[:, 6], rtol=1e-6, atol=1e-7)
    np.testing.assert_allclose(list(m.orientationRate.z), plan[:, 14], rtol=1e-6, atol=1e-7)
    np.testing.assert_allclose(list(m.position.xStd), np.exp(s[917 + 495:917 + 990].reshape(33, 15)[:, 0]), rtol=1e-5)
    # lane lines and road edges: line x 33 points x (y, z) means, then log-stds; the probability is the second of each pair
    lines, edges = s[0:264].reshape(4, 33, 2), s[536:668].reshape(2, 33, 2)
    for k in range(4):
      np.testing.assert_allclose(list(m.laneLines[k].y), lines[k, :, 0], rtol=1e-6, atol=1e-7)
      np.testing.assert_allclose(list(m.laneLines[k].z), lines[k, :, 1], rtol=1e-6, atol=1e-7)
    np.testing.assert_allclose(list(m.laneLineProbs), sigmoid(s[528:536][1::2]), rtol=1e-5, atol=1e-7)
    for k in range(2):
      np.testing.assert_allclose(list(m.roadEdges[k].y), edges[k, :, 0], rtol=1e-6, atol=1e-7)
    assert list(m.laneLines[0].x) == pytest.approx(ModelConstants.X_IDXS)
    # leads: 3 x 6 times x (x, y, speed, accel) at 1907, probabilities at 2051
    leads = s[1907:1907 + 72].reshape(3, 6, 4)
    for k in range(3):
      np.testing.assert_allclose(list(m.leadsV3[k].x), leads[k, :, 0], rtol=1e-6, atol=1e-7)
      np.testing.assert_allclose(list(m.leadsV3[k].v), leads[k, :, 2], rtol=1e-6, atol=1e-7)
      assert m.leadsV3[k].prob == pytest.approx(sigmoid(s[2051 + k]), rel=1e-5, abs=1e-7)
    # the lane change state (softmax at 2054) and the pose for the localizer (887)
    e = np.exp(s[2054:2062] - s[2054:2062].max())
    np.testing.assert_allclose(list(m.meta.desireState), e / e.sum(), rtol=1e-5, atol=1e-7)
    np.testing.assert_allclose(list(pose.cameraOdometry.trans), s[887:890], rtol=1e-6, atol=1e-7)
    np.testing.assert_allclose(list(pose.cameraOdometry.rot), s[890:893], rtol=1e-6, atol=1e-7)
    np.testing.assert_allclose(list(pose.cameraOdometry.transStd), np.exp(s[893:896]), rtol=1e-5)
    assert msg.valid and pose.valid and m.frameId == 1000 + i
    checked += 1
  assert checked > 150
