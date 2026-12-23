"""Parallax Driving in modeld (parallax_drive.py, parallax_modeld.py): the head drives only with a fresh, finite command;
every failure ends with the StarPilot model's action, and persistent failures end the head for the drive."""
import math
from types import SimpleNamespace as NS

import numpy as np
import pytest

from openpilot.cereal import log
from openpilot.selfdrive.modeld.constants import ModelConstants, Plan
from openpilot.selfdrive.modeld.parallax.vision.taps import WIDTH
from openpilot.starpilot.car.rivian.fsd import parallax_drive as pd
from openpilot.starpilot.car.rivian.fsd import parallax_modeld as pm
from openpilot.starpilot.car.rivian.fsd.parallax_big import NON_FINITE, OK, BigError
from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason, State

WARMUP = 30   # frames of valid inputs without a forecast: the V4 head has its first on the 31st
STEP_NS = 50_000_000


def big_row(speed=8.5):
  row = np.zeros(WIDTH, np.float32)
  plan = row[917:917 + ModelConstants.IDX_N * ModelConstants.PLAN_WIDTH].reshape(ModelConstants.IDX_N, -1)
  plan[:, Plan.POSITION.start] = np.array(ModelConstants.T_IDXS) * speed
  plan[:, Plan.VELOCITY.start] = speed
  return row


class FakeBig:
  """parallax_big.BigClient without a process: answers what the test tells it to."""

  def __init__(self):
    self.ready = True
    self.ready_error = None
    self.row = big_row()
    self.status = OK
    self.late = set()        # frame ids whose answer is not there in time
    self.collect_error = None
    self.submit_error = None
    self.submitted = []
    self.closed = False

  def poll_ready(self):
    if self.ready_error is not None:
      raise self.ready_error
    return self.ready

  def submit(self, frame_id, narrow, wide, tfm, desire, traffic_convention, action_t):
    if self.submit_error is not None:
      raise self.submit_error
    self.submitted.append((frame_id, np.array(desire), np.array(action_t), np.array(tfm)))
    return True

  def collect(self, frame_id, timeout):
    if self.collect_error is not None:
      raise self.collect_error
    if frame_id in self.late:
      return None
    return self.row.copy(), 16., self.status

  def close(self):
    self.closed = True


class Clock:
  def __init__(self):
    self.t = 100.

  def __call__(self):
    return self.t


class Rig:
  def __init__(self):
    self.big, self.clock = FakeBig(), Clock()
    self.logs = []
    logger = NS(warning=lambda message: self.logs.append(message), exception=lambda message: self.logs.append(message))
    self.drive = pd.ParallaxDrive(self.big, pd.load_head(head_dir=__import__('pathlib').Path('/nonexistent')), clock=self.clock, log=logger)
    self.frame_id = 1000

  def step(self, *, valid=True, speed=8.5, curvature=0., left=False, right=False):
    """One camera frame. Returns the head's command for it, or None (the StarPilot model's action stays)."""
    self.frame_id += 1
    self.clock.t += .05
    frame = pd.Frame(self.frame_id, self.frame_id * STEP_NS, speed, curvature, left, right, False, False, False, valid)
    self.drive.start_frame(frame, self.clock.t, b'', b'', None, None, None, None)
    self.drive.in_wait()
    self.drive.finish()
    return self.drive.command()

  def warm(self):
    for _ in range(WARMUP):
      assert self.step() is None
    command = self.step()
    assert command is not None and self.drive.state == State.ACTIVE
    return command

  def status(self):
    return self.drive.status(NS(desiredCurvature=.001, desiredAcceleration=.2, shouldStop=False))


def test_the_head_drives_after_its_warm_up_and_only_then():
  rig = Rig()
  for _ in range(WARMUP):
    assert rig.step() is None
    status = rig.status()
    assert status.state == State.WARMUP and not status.drives and not status.head_valid
  command = rig.step()
  assert set(command) == {'desiredAcceleration', 'desiredCurvature', 'shouldStop'}
  assert math.isfinite(command['desiredAcceleration']) and math.isfinite(command['desiredCurvature'])
  status = rig.status()
  assert status.state == State.ACTIVE and status.reason == Reason.NONE and status.drives and status.head_valid
  assert status.head_acceleration == command['desiredAcceleration'] and status.head_name == 'V4.2.10'
  # the StarPilot model's own action of the frame goes out beside it
  assert (status.model_curvature, status.model_acceleration) == (.001, .2)
  assert len(status.left_blinker_probs) == len(status.right_blinker_probs) == len(status.request_t) == 6
  assert rig.drive.incidents == 0 and not rig.big.closed


def test_nothing_is_stepped_while_the_big_process_loads():
  rig = Rig()
  rig.big.ready = False
  for _ in range(50):
    assert rig.step() is None
  assert rig.drive.state == State.LOADING and rig.big.submitted == []
  assert rig.drive.session.runner.context.last_frame_id is None
  rig.big.ready = True
  rig.warm()


@pytest.mark.parametrize('error,reason', [(BigError('no file', reason=int(Reason.MODEL_FILE)), Reason.MODEL_FILE),
                                          (BigError('died while loading'), Reason.LOAD_FAILED),
                                          (RuntimeError('anything'), Reason.LOAD_FAILED)])
def test_a_load_failure_leaves_the_starpilot_model_for_the_whole_drive(error, reason):
  rig = Rig()
  rig.big.ready_error = error
  assert rig.step() is None
  assert rig.drive.state == State.DISABLED and rig.drive.reason == reason and rig.big.closed
  rig.big.ready_error = None   # even if it came back: off for the rest of the drive
  for _ in range(60):
    assert rig.step() is None
  status = rig.status()
  assert status.state == State.DISABLED and not status.drives and not status.head_valid
  assert any('off for the rest of the drive' in message for message in rig.logs)


def test_a_non_finite_big_row_gives_the_starpilot_model_that_frame():
  rig = Rig()
  rig.warm()
  rig.big.row[3000] = np.nan
  assert rig.step() is None                      # at once: no hold after a failure
  assert rig.drive.state == State.FALLBACK and rig.drive.reason == Reason.NON_FINITE and rig.drive.incidents == 1
  assert not rig.status().drives
  rig.big.row = big_row()
  for _ in range(WARMUP):                        # a fresh warm-up, then the head drives again
    assert rig.step() is None
    assert rig.drive.state == State.FALLBACK
  assert rig.step() is not None and rig.drive.state == State.ACTIVE


def test_a_row_the_big_process_flags_non_finite_is_not_used():
  rig = Rig()
  rig.warm()
  rig.big.status = NON_FINITE
  assert rig.step() is None
  assert rig.drive.reason == Reason.NON_FINITE and rig.drive.incidents == 1


def test_a_non_finite_head_output_gives_the_starpilot_model_that_frame(monkeypatch):
  rig = Rig()
  rig.warm()
  heads = rig.drive.session.runner.heads
  real = heads.predict
  monkeypatch.setattr(heads, 'predict', lambda *a, **k: np.full(6, np.nan, np.float32))
  assert rig.step() is None
  assert rig.drive.state == State.FALLBACK and rig.drive.reason == Reason.NON_FINITE and rig.drive.incidents == 1
  monkeypatch.setattr(heads, 'predict', real)
  for _ in range(WARMUP):
    assert rig.step() is None
  assert rig.step() is not None


def test_an_exception_mid_drive_gives_the_starpilot_model_that_frame_and_the_head_recovers(monkeypatch):
  rig = Rig()
  rig.warm()
  runner = rig.drive.session.runner
  real = runner.begin
  def broken(*args, **kwargs):
    raise RuntimeError('boom')
  monkeypatch.setattr(runner, 'begin', broken)
  assert rig.step() is None
  assert rig.drive.state == State.FALLBACK and rig.drive.reason == Reason.EXCEPTION and rig.drive.incidents == 1
  assert any('forecast failed' in message for message in rig.logs)
  monkeypatch.setattr(runner, 'begin', real)
  for _ in range(WARMUP):
    assert rig.step() is None
  assert rig.step() is not None and rig.drive.state == State.ACTIVE


def test_an_exception_while_adding_the_row_also_falls_back(monkeypatch):
  rig = Rig()
  rig.warm()
  runner = rig.drive.session.runner
  def broken(row):
    raise KeyError('layout')
  monkeypatch.setattr(runner, 'finish', broken)
  assert rig.step() is None
  assert rig.drive.reason == Reason.EXCEPTION and rig.drive.incidents == 1


def test_persistent_failures_switch_the_head_off_for_the_rest_of_the_drive(monkeypatch):
  rig = Rig()
  rig.warm()
  runner = rig.drive.session.runner
  def broken(*args, **kwargs):
    raise RuntimeError('boom')
  monkeypatch.setattr(runner, 'begin', broken)
  for count in range(1, pd.MAX_INCIDENTS):
    assert rig.step() is None
    assert rig.drive.state == State.FALLBACK and rig.drive.incidents == count
  assert rig.step() is None
  assert rig.drive.state == State.DISABLED and rig.drive.reason == Reason.PERSISTENT and rig.big.closed
  monkeypatch.undo()
  submitted = len(rig.big.submitted)
  for _ in range(2 * WARMUP):
    assert rig.step() is None
  assert len(rig.big.submitted) == submitted      # nothing is sent to Big or stepped any more
  assert rig.status().state == State.DISABLED


def test_incidents_far_apart_do_not_add_up():
  rig = Rig()
  rig.warm()
  for _ in range(pd.MAX_INCIDENTS + 2):
    rig.big.row[3000] = np.nan
    assert rig.step() is None
    rig.big.row = big_row()
    rig.clock.t += pd.INCIDENT_WINDOW   # a minute later
    for _ in range(WARMUP):
      rig.step()
    assert rig.step() is not None
  assert rig.drive.state == State.ACTIVE and rig.drive.incidents == pd.MAX_INCIDENTS + 2


def test_the_big_process_dying_mid_drive_switches_the_head_off():
  rig = Rig()
  rig.warm()
  rig.big.collect_error = BigError('Parallax Big process died (exit status 1)')
  assert rig.step() is None
  assert rig.drive.state == State.DISABLED and rig.drive.reason == Reason.WORKER_DIED and rig.big.closed
  rig.big.collect_error = None
  assert rig.step() is None


def test_a_send_failure_switches_the_head_off():
  rig = Rig()
  rig.warm()
  rig.big.submit_error = BigError('Parallax Big process died')
  assert rig.step() is None and rig.drive.reason == Reason.WORKER_DIED


def test_a_missed_frame_budget_is_bridged_for_two_frames_then_given_up():
  rig = Rig()
  command = rig.warm()
  first = rig.frame_id + 1
  rig.big.late = {first, first + 1, first + 2, first + 3}
  for _ in range(pd.HOLD_FRAMES):
    assert rig.step() == command               # the head's last command is held
    status = rig.status()
    assert status.state == State.ACTIVE and status.reason == Reason.TIMING and status.drives
  assert rig.step() is None                      # the third frame without Big's row: the StarPilot model's action
  assert rig.drive.state == State.FALLBACK and rig.drive.reason == Reason.TIMING and rig.drive.incidents == 1
  assert rig.step() is None
  # the rows are back: more frames were missing than the context bridges, so the head warms up again before it drives
  for _ in range(WARMUP):
    assert rig.step() is None
    assert rig.drive.state == State.FALLBACK and rig.drive.reason == Reason.TIMING
  assert rig.step() is not None and rig.drive.state == State.ACTIVE and rig.drive.incidents == 1


def test_one_late_frame_does_not_interrupt_the_head():
  rig = Rig()
  rig.warm()
  rig.big.late = {rig.frame_id + 1}
  assert rig.step() is not None
  assert rig.step() is not None
  assert rig.drive.state == State.ACTIVE and rig.drive.reason == Reason.NONE and rig.drive.incidents == 0


def test_frames_that_keep_missing_the_budget_end_the_head_for_the_drive():
  rig = Rig()
  rig.warm()
  frame = rig.frame_id
  rig.big.late = {frame + i for i in range(1, 4000) if i % 3 != 0}   # two of three frames late, each gap inside the bridge
  for _ in range(3000):
    rig.step()
    if rig.drive.state == State.DISABLED:
      break
  assert rig.drive.state == State.DISABLED and rig.drive.reason == Reason.PERSISTENT
  assert rig.step() is None


def test_missing_inputs_hold_then_fall_back_and_warm_up_again():
  rig = Rig()
  command = rig.warm()
  for _ in range(pd.HOLD_FRAMES):
    assert rig.step(valid=False) == command
  assert rig.step(valid=False) is None
  assert rig.drive.state == State.FALLBACK and rig.drive.reason == Reason.INPUTS
  for _ in range(20):
    assert rig.step(valid=False) is None
  for _ in range(WARMUP):
    assert rig.step() is None
  assert rig.step() is not None


@pytest.mark.parametrize('speed,curvature', [(math.nan, 0.), (8.5, math.inf)])
def test_non_finite_car_inputs_never_reach_the_head(speed, curvature):
  rig = Rig()
  rig.warm()
  for _ in range(pd.HOLD_FRAMES + 1):
    rig.step(speed=speed, curvature=curvature)
  assert rig.drive.command() is None and rig.drive.state == State.FALLBACK


def test_a_camera_gap_starts_the_head_over():
  rig = Rig()
  rig.warm()
  rig.frame_id += 10   # ten camera frames never arrived
  assert rig.step() is None
  assert rig.drive.state == State.FALLBACK and rig.drive.incidents == 1


def test_an_unpublished_status_means_the_head_did_not_drive():
  rig = Rig()
  rig.warm()
  rig.drive.unpublished()
  assert rig.drive.command() is None
  status = rig.status()
  assert status.state == State.FALLBACK and status.reason == Reason.UNPUBLISHED and not status.drives


def test_nothing_the_big_process_or_the_head_does_raises_into_modeld(monkeypatch):
  rig = Rig()
  rig.warm()
  runner = rig.drive.session.runner
  for name in ('begin', 'finish', 'finish_missing', 'prepare_side', 'set_blindspot'):
    monkeypatch.setattr(runner, name, lambda *a, **k: (_ for _ in ()).throw(MemoryError('x')) if False else 1 / 0)
  rig.big.late = {rig.frame_id + 2}
  for _ in range(6):
    rig.clock.t += .05
    rig.frame_id += 1
    frame = pd.Frame(rig.frame_id, rig.frame_id * STEP_NS, 8.5, 0., False, False, False, False, False, True)
    rig.drive.start_frame(frame, rig.clock.t, b'', b'', None, None, None, None)
    rig.drive.in_wait(lambda: 1 / 0)
    assert rig.drive.finish() is False
    assert rig.drive.command() is None
    rig.status()
  assert rig.drive.state == State.DISABLED


def test_side_strips_are_optional_and_a_failed_cut_costs_nothing():
  rig = Rig()
  strips = np.random.RandomState(1).randint(0, 256, size=(2, 80, 80)).astype(np.uint8)
  for i in range(WARMUP + 5):
    rig.frame_id += 1
    rig.clock.t += .05
    frame = pd.Frame(rig.frame_id, rig.frame_id * STEP_NS, 8.5, 0., False, False, False, False, False, True)
    rig.drive.start_frame(frame, rig.clock.t, b'', b'', None, None, None, None)
    rig.drive.in_wait((lambda: strips) if i % 7 else (lambda: 1 / 0))
    rig.drive.finish()
  assert rig.drive.state == State.ACTIVE and rig.drive.incidents == 0
  assert rig.drive.session.runner.context.side_tokens     # the strips were encoded


# ---- head weights -------------------------------------------------------------------------------------------------------------

def package(tmp_path, mutate=None, manifest_sha=None):
  import hashlib
  import io
  import json
  from openpilot.selfdrive.modeld.parallax.heads import v4
  with np.load(v4.PACKAGE_WEIGHTS, allow_pickle=False) as z:
    weights = {k: z[k] for k in z.files}
  if mutate is not None:
    mutate(weights)
  buffer = io.BytesIO()
  np.savez(buffer, **weights)
  (tmp_path / 'parallax_v4.npz').write_bytes(buffer.getvalue())
  digest = hashlib.sha256(buffer.getvalue()).hexdigest()
  (tmp_path / 'parallax_v4.json').write_text(json.dumps({'sha256': manifest_sha or digest}))
  return digest


@pytest.fixture
def packaged_again():
  yield
  from openpilot.selfdrive.modeld.parallax.heads import v4
  v4.use_package(v4.PACKAGE_WEIGHTS, v4.PACKAGE_MANIFEST)


def test_the_packaged_head_is_the_default(tmp_path, packaged_again):
  runner = pd.load_head(tmp_path)   # an empty override directory
  assert runner.heads.name == 'V4.2.10' and runner.context.max_bridge == pd.MAX_BRIDGE


def test_an_override_head_with_the_same_layout_loads(tmp_path, packaged_again):
  def scale(weights):
    weights['plan_head.1.bias'] = (weights['plan_head.1.bias'] * 1.5).astype(np.float32)
  digest = package(tmp_path, scale)
  runner = pd.load_head(tmp_path)
  assert runner.heads.name == f'custom {digest[:8]}'
  from openpilot.selfdrive.modeld.parallax.heads import v4
  assert v4.WEIGHTS == tmp_path / 'parallax_v4.npz'


@pytest.mark.parametrize('mutate,manifest_sha,message', [
  (None, '0' * 64, 'SHA-256'),
  (lambda w: w.pop('plan_head.1.bias'), None, 'other keys'),
  (lambda w: w.update(extra=np.zeros(3, np.float32)), None, 'other keys'),
  (lambda w: w.update({'plan_head.1.bias': np.zeros((1, 7), np.float32)}), None, 'other shapes'),
  (lambda w: w.update({'plan_head.1.bias': w['plan_head.1.bias'].astype(np.float64)}), None, 'other shapes'),
])
def test_an_override_head_that_does_not_validate_is_refused_not_replaced(tmp_path, packaged_again, mutate, manifest_sha, message):
  package(tmp_path, mutate, manifest_sha)
  with pytest.raises(ValueError, match=message):
    pd.load_head(tmp_path)
  from openpilot.selfdrive.modeld.parallax.heads import v4
  assert v4.WEIGHTS == v4.PACKAGE_WEIGHTS       # nothing is left pointing at the refused file


def test_non_finite_override_weights_are_refused(tmp_path, packaged_again):
  def poison(weights):
    bias = weights['plan_head.1.bias'].copy()
    bias.flat[0] = np.nan
    weights['plan_head.1.bias'] = bias
  package(tmp_path, poison)
  with pytest.raises(ValueError):
    pd.load_head(tmp_path)


def test_the_model_y_fits_are_not_in_this_fork():
  from pathlib import Path
  root = Path(pd.__file__).resolve().parents[5]
  assert not (root / 'openpilot/tools/longitudinal_maneuvers/revanced').exists()
  for name in ('parallax_drive.py', 'parallax_modeld.py'):
    source = (Path(pd.__file__).parent / name).read_text()
    assert 'load_fits' not in source and 'revanced' not in source
  modeld = (root / 'openpilot/selfdrive/modeld/modeld.py').read_text()
  assert 'load_fits' not in modeld and 'LongFit' not in modeld and 'LateralFit' not in modeld


# ---- modeld's hooks -----------------------------------------------------------------------------------------------------------

class SM(dict):
  """modeld's SubMaster as it behaves on the truck: carState and controlsState are 100 Hz messages modeld samples once per
  20 Hz frame, so the frequency part of all_checks() is false for them (StarPilot's modeld passes no frequency=)."""
  alive = valid = None

  def all_alive(self, services):
    return all((self.alive or {}).get(s, True) for s in services)

  def all_valid(self, services):
    return all(self.ok.get(s, True) and (self.valid or {}).get(s, True) for s in services)

  def all_freq_ok(self, services):
    return not any(s in ('carState', 'controlsState', 'carControl') for s in services)

  def all_checks(self, services):
    return self.all_alive(services) and self.all_freq_ok(services) and self.all_valid(services)


def modeld_frame(mp, frame_id, *, desire=0, ok=True, paired=True, calibrated=True, sof_gap=0, curvature=0., alive=None, valid=None):
  sm = SM(carState=NS(vEgo=8.5, leftBlinker=False, rightBlinker=False, leftBlindspot=False, rightBlindspot=False),
          controlsState=NS(curvature=curvature), driverMonitoringState=NS(isRHD=False), lateralDelay=NS(lateralDelay=.2))
  sm.ok = {'carState': ok}
  sm.alive, sm.valid = alive, valid
  main = NS(frame_id=frame_id, timestamp_eof=frame_id * STEP_NS, timestamp_sof=frame_id * STEP_NS - 30_000_000)
  extra = NS(frame_id=frame_id, timestamp_eof=main.timestamp_eof, timestamp_sof=main.timestamp_sof + sof_gap)
  buf = NS(data=b'')
  mp.start_frame(sm, main, extra, buf, buf, np.eye(3, dtype=np.float32), 2 * np.eye(3, dtype=np.float32), paired=paired,
                 calibrated=calibrated, received=mp.drive.clock(), lane_desire=desire, traffic_convention=np.array([1., 0.]))
  mp.wait_hook(None, buf)()
  return sm


def modeld_rig():
  rig = Rig()
  return rig, pm.ModeldParallax(rig.drive, NS(longitudinalActuatorDelay=.3))


def model_message(curvature=.002, accel=.4, stop=False):
  message = log.ModelDataV2.new_message()
  message.action.desiredCurvature, message.action.desiredAcceleration, message.action.shouldStop = curvature, accel, stop
  return message


def test_modeld_publishes_the_models_action_until_the_head_drives_then_the_heads():
  rig, mp = modeld_rig()
  frame = 5000
  for _ in range(WARMUP):
    frame += 1
    rig.clock.t += .05
    modeld_frame(mp, frame)
    message = model_message()
    status = mp.publish(message)
    assert not status.drives
    assert message.action.to_dict() == model_message().action.to_dict()   # untouched
  frame += 1
  rig.clock.t += .05
  modeld_frame(mp, frame)
  message = model_message()
  status = mp.publish(message)
  assert status.drives and status.state == State.ACTIVE
  command = rig.drive.command()
  assert message.action.desiredAcceleration == pytest.approx(command['desiredAcceleration'])
  assert message.action.desiredCurvature == pytest.approx(command['desiredCurvature'])
  assert message.action.shouldStop == command['shouldStop']
  # the status still carries the StarPilot model's own action for the logs
  assert status.model_curvature == pytest.approx(.002) and status.model_acceleration == pytest.approx(.4)
  # a status that cannot be encoded: the frame goes out with the model's action again
  mp.unpublished(message)
  assert message.action.to_dict() == model_message().action.to_dict()
  assert rig.drive.command() is None


def test_no_modeld_hook_raises_and_a_failing_hook_ends_the_head_for_the_drive(monkeypatch):
  """modeld restarts with the toggle still on, so a hook that raised would be a crash loop."""
  for broken in ('start_frame', 'in_wait', 'finish', 'status', 'command', 'unpublished'):
    rig, mp = modeld_rig()
    frame = 8000
    for _ in range(WARMUP + 1):
      frame += 1
      rig.clock.t += .05
      modeld_frame(mp, frame)
      mp.publish(model_message())
    assert rig.drive.state == State.ACTIVE
    monkeypatch.setattr(rig.drive, broken, lambda *a, **k: 1 / 0)
    rig.clock.t += .05
    modeld_frame(mp, frame + 1)
    message = model_message()
    status = mp.publish(message)
    if broken == 'unpublished':
      mp.unpublished(message)     # modeld calls it when this status could not be encoded, so the status never went out
    else:
      assert status is None or not status.drives, broken
    mp.skip()
    mp.calibration(None, object())
    assert message.action.to_dict() == model_message().action.to_dict(), broken   # the StarPilot model's action
    monkeypatch.undo()
    assert rig.drive.state == State.DISABLED and rig.big.closed, broken
  # a carState without the fields the head reads
  rig, mp = modeld_rig()
  mp.start_frame({}, None, None, None, None, None, None, paired=True, calibrated=True, received=0., lane_desire=0,
                 traffic_convention=None)
  assert rig.drive.state == State.DISABLED


def test_big_gets_lane_changes_only_and_comma_action_times():
  rig, mp = modeld_rig()
  desires = {0: None, 1: None, 2: None, 3: 3, 4: 4, 5: None, 6: None}   # log.Desire: turns and keeps never reach Big
  for i, (desire, index) in enumerate(desires.items()):
    rig.clock.t += .05
    modeld_frame(mp, 6000 + i, desire=desire)
    mp.skip()
    _, vec, action_t, tfm = rig.big.submitted[-1]
    assert vec.shape == (8,) and vec.sum() == (0 if index is None else 1)
    if index is not None:
      assert vec[index] == 1
  np.testing.assert_allclose(action_t, [.2 + .075, .3 + .3 + .075])   # parallax-v3: delay + smoothing + 1.5 frames
  np.testing.assert_array_equal(tfm, np.stack([np.eye(3), 2 * np.eye(3)]).astype(np.float32))
  enumerants = log.Desire.schema.enumerants
  assert (enumerants['laneChangeLeft'], enumerants['laneChangeRight']) == pm.LANE_CHANGE_DESIRES


@pytest.mark.parametrize('kwargs', [{'ok': False}, {'paired': False}, {'calibrated': False}, {'sof_gap': 11_000_000},
                                    {'curvature': math.nan}])
def test_a_frame_without_its_inputs_is_not_valid_for_the_head(kwargs):
  rig, mp = modeld_rig()
  modeld_frame(mp, 7000, **kwargs)
  assert rig.drive.frame.valid is False
  rig2, mp2 = modeld_rig()
  modeld_frame(mp2, 7000)
  assert rig2.drive.frame.valid is True


def test_the_head_starts_on_modelds_submaster_where_the_frequency_check_of_100_hz_messages_fails():
  """The first drive (route 00000098): every frame was 'inputs not valid' because all_checks() is never true in this modeld."""
  from openpilot.common.utils import MovingAverage  # noqa: F401  (the tracker below needs it)
  from pathlib import Path
  source = (Path(__file__).resolve().parents[5] / 'openpilot/cereal/messaging/__init__.py').read_text()
  scope = {}
  exec("from openpilot.common.utils import MovingAverage\n" +
       source[source.index('class FrequencyTracker'):source.index('class SubMaster')], scope)
  tracker = scope['FrequencyTracker'](100., 100., False)   # carState in a SubMaster built without frequency=
  for k in range(400):
    tracker.record_recv_time(1. + k * .05)                 # sampled once per 20 Hz model frame
  assert tracker.valid is False                            # so all_checks(['carState', ...]) is False on the truck
  modeld = (Path(__file__).resolve().parents[5] / 'openpilot/selfdrive/modeld/modeld.py').read_text()
  submaster = modeld[modeld.index('  sm = SubMaster(['):]
  assert 'frequency=' not in submaster[:submaster.index('\n\n')]   # if modeld ever passes one, all_checks() works again
  rig, mp = modeld_rig()
  modeld_frame(mp, 7100)
  assert rig.drive.frame.valid is True
  for field in ('alive', 'valid'):
    for service in ('carState', 'controlsState'):
      rig, mp = modeld_rig()
      sm = modeld_frame(mp, 7100, **{field: {service: False}})
      assert rig.drive.frame.valid is False, (field, service)


def test_the_answer_budget_fits_the_measured_big_and_the_log_says_when_frames_went_and_came_back():
  """R1T, truck on: Big answers 40.0 ms (41.2 at most) after it gets the frame; modeld hands it over ~1 ms after receipt."""
  assert .0412 + .002 < pd.ANSWER_BUDGET <= .048      # room above the slowest measured answer, and ~2 ms left to publish
  rig, mp = modeld_rig()
  frame = 9000
  for _ in range(WARMUP + 1):
    frame += 1
    rig.clock.t += .05
    modeld_frame(mp, frame)
    mp.publish(model_message())
  assert rig.drive.state == State.ACTIVE
  note = rig.drive.timing_note()
  assert 'frame to Big +' in note and 'modeld asked at +' in note and 'answers +' in note and f'by +{pd.ANSWER_BUDGET * 1e3:.1f} ms' in note
  assert len(rig.drive.handed) == len(rig.drive.answered) == min(WARMUP + 1, 40)
  assert all(0 <= t <= pd.ANSWER_BUDGET for t in rig.drive.answered)


def test_modeld_sends_a_frames_status_before_its_model_only_when_parallax_runs():
  from pathlib import Path
  modeld = (Path(__file__).resolve().parents[5] / 'openpilot/selfdrive/modeld/modeld.py').read_text()
  block = modeld[modeld.index("      if parallax is not None and lane_status_msg is not None:\n"):]
  first, model, second = (block.index(text) for text in ("pm.send('laneChangeAssistWire', lane_status_msg)", "pm.send('modelV2', modelv2_send)",
                                                         "if parallax is None and lane_status_msg is not None:"))
  assert first < model < second
  assert 'status_bytes = encode_lane_status(lane_status, parallax_status)' in modeld
  assert 'if status_bytes is None and parallax is not None:\n        parallax.unpublished(modelv2_send.modelV2)' in modeld
