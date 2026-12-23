"""Parallax Driving in modeld (parallax_drive.py): the phases of a drive and the rules of each, with a Big that answers
at once (no process). The same phases with the real client and a real process are in test_parallax_lifecycle.py."""
import math
from types import SimpleNamespace as NS

import numpy as np
import pytest

from openpilot.selfdrive.modeld.parallax.vision.taps import STOCK
from openpilot.starpilot.car.rivian.fsd import parallax_drive as pd
from openpilot.starpilot.car.rivian.fsd.parallax_big import NON_FINITE, OK, BigError
from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason, State
from openpilot.starpilot.car.rivian.tests.parallax_fake_big import ACTION, LAYOUT, model_row

WARMUP = 30   # frames of valid inputs without a forecast: the V4 head has its first on the 31st
PREWARM = 4   # frames Big answers before it drives here (parallax_drive.PREWARM_FRAMES on the truck)
STEP_NS = 50_000_000


class FakeBig:
  """parallax_big.BigClient without a process: answers what the test tells it to, at once."""

  def __init__(self):
    self.ready = True
    self.ready_error = None
    self.layout = dict(LAYOUT)
    self.warm = self.non_finite = 0
    self.busy = []
    self.row = model_row()
    self.status = OK
    self.ready_ms = 39.
    self.no_answer = set()   # frame ids it never answers
    self.collect_error = None
    self.submit_error = None
    self.hung = False
    self.placement = (True, 'core 7, realtime priority 55, 1 thread [default]')
    self.submitted = []
    self.events = []
    self.closed = False

  def poll_ready(self):
    if self.ready_error is not None:
      raise self.ready_error
    return self.ready

  def drain(self):
    if not self.hung:
      self.warm, self.busy = self.warm + len(self.busy), []

  def free(self):
    if self.hung and self.busy:
      raise BigError(f'Parallax Big process hung on frame {self.busy[0]}')
    return len(self.busy) < 2

  def submit(self, frame_id, narrow, wide, tfm, desire, traffic_convention, action_t):
    if self.submit_error is not None:
      raise self.submit_error
    if len(self.busy) >= 2:
      return False
    self.submitted.append((frame_id, np.array(desire), np.array(action_t), np.array(tfm)))
    self.busy.append(frame_id)
    return True

  def collect(self, frame_id, timeout):
    if self.collect_error is not None:
      raise self.collect_error
    if frame_id in self.no_answer:
      return None
    self.busy = []
    return self.row.copy(), 16., self.status, self.ready_ms

  def drive(self):
    self.events.append('placed to drive')
    return self.placement

  def timing(self):
    return {'n': 3, 'run': 38.5, 'run_max': 40., 'ready': 39., 'ready_max': 41.2}

  def close(self):
    self.closed = True


class Clock:
  def __init__(self):
    self.t = 100.

  def __call__(self):
    return self.t


class Rig:
  def __init__(self, *, prewarm=PREWARM, reset_small=True):
    self.big, self.clock = FakeBig(), Clock()
    self.logs = []
    logger = NS(warning=lambda message: self.logs.append(message), exception=lambda message: self.logs.append(message))
    self.drive = pd.ParallaxDrive(self.big, pd.load_head(head_dir=__import__('pathlib').Path('/nonexistent')), clock=self.clock, log=logger,
                                  prewarm=prewarm, reset_small=(lambda: self.big.events.append('small model emptied')) if reset_small else None)
    self.frame_id = 1000
    self.model_is_big = False   # modeld's `model`: Big from the frame it takes over until its run() raises
    self.outputs = None      # what modeld's model.run() returned on the last frame Big drove
    self.failed = None       # what it raised: modeld then falls back to its small model

  def step(self, *, valid=True, speed=8.5, curvature=0., left=False, right=False, dropped=0, side=None):
    """One camera frame, in modeld's order. Returns the head's command for it, or None (the model's own action stays)."""
    self.frame_id += 1 + dropped
    self.clock.t += .05 * (1 + dropped)
    frame = pd.Frame(self.frame_id, self.frame_id * STEP_NS, speed, curvature, left, right, False, False, False, valid)
    self.drive.start_frame(frame, self.clock.t, b'', b'', None, None, None, None, dropped)
    self.outputs = self.failed = None
    self.model_is_big |= self.drive.phase == pd.DRIVE     # parallax_modeld.driving()
    if self.model_is_big:
      try:
        self.outputs = self.drive.run_big(lambda: self.drive.in_wait(side))
      except Exception as e:
        self.failed, self.model_is_big = e, False           # modeld: "big model failed, fall back to small"
    self.drive.finish()
    return self.drive.command()

  def take_over(self):
    """Through the load and Big's first frames, to the frame Big drives from."""
    for _ in range(200):
      self.step()
      if self.drive.phase != pd.LOAD and self.drive.phase != pd.WARM:
        break
    assert self.drive.phase == pd.DRIVE and self.outputs is not None

  def warm(self):
    """To the first frame the head drives."""
    self.take_over()
    for _ in range(WARMUP - 1):
      assert self.step() is None
    command = self.step()
    assert command is not None and self.drive.state == State.ACTIVE
    return command

  def status(self):
    return self.drive.status(NS(desiredCurvature=.001, desiredAcceleration=.2, shouldStop=False))


# ---- the phases ---------------------------------------------------------------------------------------------------------------

def test_the_small_model_drives_while_the_big_process_loads():
  rig = Rig()
  rig.big.ready = False
  for _ in range(50):
    assert rig.step() is None
    assert rig.status().state == State.LOADING and not rig.status().drives
  assert rig.drive.phase == pd.LOAD and rig.big.submitted == [] and rig.big.events == [] and rig.outputs is None
  assert rig.drive.session.runner.context.last_frame_id is None       # the head is not stepped either


def test_big_gets_its_first_frames_without_driving_then_takes_over_idle():
  rig = Rig()
  rig.big.ready = False
  rig.step()
  rig.big.ready = True
  frames = []
  for _ in range(20):
    rig.step()
    frames.append((rig.drive.phase, len(rig.big.submitted), list(rig.big.busy), rig.status().state))
    if rig.drive.phase == pd.DRIVE:
      break
  # PREWARM frames are handed over while the small model drives; nothing is waited for
  assert [f[0] for f in frames[:PREWARM]] == [pd.WARM] * PREWARM and all(f[3] == State.LOADING for f in frames[:PREWARM])
  assert [f[1] for f in frames[:PREWARM]] == list(range(1, PREWARM + 1))
  # then Big takes over on a frame it starts idle: its placement, its first driving frame, then the small model emptied
  assert frames[-1][0] == pd.DRIVE and frames[-1][3] == State.WARMUP and len(frames) == PREWARM + 1
  assert rig.big.events == ['placed to drive', 'small model emptied']
  assert rig.big.warm == PREWARM and rig.outputs is not None
  assert any('Big drives from frame' in line and 'core 7, realtime priority 55' in line for line in rig.logs)
  rig.step()
  assert rig.big.events == ['placed to drive', 'small model emptied']      # once


def test_big_drives_only_when_it_is_idle():
  rig = Rig()
  for _ in range(PREWARM):
    rig.step()
  assert rig.drive.phase == pd.WARM
  rig.big.hung = True          # its last frame is still running: nothing more is sent, and it does not drive yet
  sent = len(rig.big.submitted)
  rig.big.warm, rig.big.busy = PREWARM, [rig.frame_id]
  rig.big.free = lambda: True
  for _ in range(3):
    rig.step()
    assert rig.drive.phase == pd.WARM and len(rig.big.submitted) == sent
  rig.big.hung = False
  rig.step()
  assert rig.drive.phase == pd.DRIVE


def test_without_a_prewarm_big_takes_over_on_the_frame_it_is_ready():
  rig = Rig(prewarm=0)
  rig.step()
  assert rig.drive.phase == pd.DRIVE and rig.outputs is not None


def test_while_big_drives_modelv2_is_built_from_bigs_own_outputs():
  rig = Rig()
  rig.take_over()
  outputs = rig.outputs
  assert outputs['action'][0, :2].tolist() == pytest.approx(list(ACTION))
  assert outputs['plan'].shape == (1, 33, 15) and outputs['plan'][0, :, 3].tolist() == pytest.approx([8.5] * 33)
  assert rig.drive.command() is None and rig.status().state == State.WARMUP      # the head has no command yet: Big's own action
  # every frame is handed over once and waited for
  sent = len(rig.big.submitted)
  rig.step()
  assert len(rig.big.submitted) == sent + 1 and rig.big.busy == []


def test_the_head_drives_after_its_warm_up_and_only_then():
  rig = Rig()
  rig.take_over()
  for _ in range(WARMUP - 1):
    assert rig.step() is None
    status = rig.status()
    assert status.state == State.WARMUP and not status.drives and not status.head_valid
    assert rig.outputs is not None
  command = rig.step()
  assert set(command) == {'desiredAcceleration', 'desiredCurvature', 'shouldStop'}
  assert math.isfinite(command['desiredAcceleration']) and math.isfinite(command['desiredCurvature'])
  status = rig.status()
  assert status.state == State.ACTIVE and status.reason == Reason.NONE and status.drives and status.head_valid
  assert status.head_acceleration == command['desiredAcceleration'] and status.head_name == 'V4.2.10'
  # the driving model's own action of the frame goes out beside it
  assert (status.model_curvature, status.model_acceleration) == (.001, .2)
  assert len(status.left_blinker_probs) == len(status.right_blinker_probs) == len(status.request_t) == 6
  assert rig.drive.incidents == 0 and not rig.big.closed and rig.outputs is not None


# ---- Big never gets to drive: the small model goes on as it was -----------------------------------------------------------

@pytest.mark.parametrize('error,reason', [(BigError('no file', reason=int(Reason.MODEL_FILE)), Reason.MODEL_FILE),
                                          (BigError('died while loading'), Reason.LOAD_FAILED),
                                          (RuntimeError('anything'), Reason.LOAD_FAILED)])
def test_a_load_failure_leaves_the_small_model_for_the_whole_drive(error, reason):
  rig = Rig()
  rig.big.ready_error = error
  assert rig.step() is None
  assert rig.drive.phase == pd.OFF and rig.drive.state == State.DISABLED and rig.drive.reason == reason and rig.big.closed
  rig.big.ready_error = None   # even if it came back: off for the rest of the drive
  for _ in range(60):
    assert rig.step() is None
    assert rig.outputs is None and rig.failed is None      # modeld's model was never Big: nothing raises
  status = rig.status()
  assert status.state == State.DISABLED and not status.drives and not status.head_valid
  assert any('off for the rest of the drive' in message for message in rig.logs)
  assert rig.big.submitted == [] and rig.big.events == []


@pytest.mark.parametrize('layout', [None, {}, {**LAYOUT, 'plan': (917, 1900)}, {k: v for k, v in LAYOUT.items() if k != 'action'},
                                    {**LAYOUT, 'lead': (1907, STOCK + 4)}])
def test_a_big_whose_outputs_modeld_cannot_parse_never_drives(layout):
  rig = Rig()
  rig.big.layout = layout
  for _ in range(PREWARM + 3):
    rig.step()
  assert rig.drive.phase == pd.OFF and rig.drive.reason == Reason.LOAD_FAILED and rig.big.closed
  assert rig.big.submitted == [] and rig.big.events == []


def test_a_placement_that_is_refused_leaves_the_small_model_untouched():
  rig = Rig()
  rig.big.placement = (False, 'core 7, priority not set (PermissionError), 1 thread [default]')
  for _ in range(PREWARM + 3):
    rig.step()
  assert rig.drive.phase == pd.OFF and rig.drive.reason == Reason.LOAD_FAILED and rig.big.closed
  assert rig.big.events == ['placed to drive']          # the small model was not emptied: it drives on with its history
  assert rig.outputs is None and rig.failed is None
  assert any('priority not set' in line for line in rig.logs)


def test_without_a_small_model_that_can_stand_by_cold_big_never_drives():
  rig = Rig(reset_small=False)
  for _ in range(PREWARM + 3):
    rig.step()
  assert rig.drive.phase == pd.OFF and rig.drive.reason == Reason.LOAD_FAILED and rig.big.events == []
  rig = Rig()
  rig.drive.reset_small = lambda: 1 / 0
  for _ in range(PREWARM + 3):
    rig.step()
  assert rig.drive.phase == pd.OFF and rig.drive.reason == Reason.LOAD_FAILED and rig.big.closed
  assert rig.outputs is None and rig.failed is None       # modeld's model never became Big


def test_a_non_finite_row_or_a_hang_before_big_drives_ends_it_there():
  rig = Rig()
  rig.step()
  rig.big.non_finite = 1
  rig.step()
  assert rig.drive.phase == pd.OFF and rig.drive.reason == Reason.NON_FINITE and rig.big.events == []
  rig = Rig()
  rig.step()
  rig.big.hung = True
  rig.step()
  assert rig.drive.phase == pd.OFF and rig.drive.reason == Reason.WORKER_DIED and rig.big.events == []


# ---- Big gives up: modeld's own fallback to the small model -----------------------------------------------------------------

def gave_up(rig, reason):
  """Big was the driving model and model.run() raised: modeld takes the small model from the next frame."""
  assert rig.failed is not None and rig.outputs is None
  assert rig.drive.phase == pd.OFF and rig.drive.state == State.DISABLED and rig.drive.reason == reason and rig.big.closed
  assert rig.drive.command() is None and not rig.status().drives
  sent = len(rig.big.submitted)
  for _ in range(5):          # the small model drives: nothing goes to Big, nothing raises
    assert rig.step() is None and rig.failed is None and rig.outputs is None
  assert len(rig.big.submitted) == sent and rig.status().state == State.DISABLED
  return True


def test_non_finite_stock_outputs_end_big_at_once():
  for during_head in (False, True):
    rig = Rig()
    rig.warm() if during_head else rig.take_over()
    rig.big.row[3000] = np.nan          # hidden_state: inside Big's stock outputs
    rig.step()
    assert gave_up(rig, Reason.NON_FINITE)
    assert any('not finite' in line for line in rig.logs)


def test_a_row_the_big_process_flags_non_finite_ends_big():
  rig = Rig()
  rig.warm()
  rig.big.status = NON_FINITE
  rig.step()
  assert gave_up(rig, Reason.NON_FINITE)


def test_the_big_process_dying_ends_big():
  rig = Rig()
  rig.warm()
  rig.big.collect_error = BigError('Parallax Big process died (exit status 1)')
  rig.step()
  assert gave_up(rig, Reason.WORKER_DIED)


def test_a_send_failure_ends_big():
  rig = Rig()
  rig.warm()
  rig.big.submit_error = BigError('Parallax Big process died')
  rig.step()
  assert gave_up(rig, Reason.WORKER_DIED)


def test_a_big_that_does_not_answer_is_hung():
  rig = Rig()
  rig.warm()
  rig.big.no_answer = {rig.frame_id + 1}
  rig.step()
  assert gave_up(rig, Reason.WORKER_DIED)
  assert any(f'within {pd.WAIT_MAX * 1e3:.0f} ms' in line for line in rig.logs)


def test_one_slow_answer_is_forgiven_and_persistent_slowness_is_not():
  rig = Rig()
  rig.warm()
  # a slow frame now and then: Big keeps driving
  for i in range(3 * pd.SLOW_WINDOW):
    rig.big.ready_ms = 49. if i % 20 == 0 else 39.
    assert rig.step() is not None
  assert rig.drive.phase == pd.DRIVE and sum(rig.drive.slow) == pd.SLOW_WINDOW // 20
  # every frame at the frame period, as measured beside a running small model: off within MAX_SLOW + 1 frames
  rig = Rig()
  rig.warm()
  rig.big.ready_ms = 50.
  for _ in range(pd.MAX_SLOW):
    assert rig.step() is not None and rig.failed is None
  rig.step()
  assert gave_up(rig, Reason.TIMING)
  line = next(line for line in rig.logs if 'off for the rest of the drive' in line)
  assert 'TIMING' in line and f'{pd.MAX_SLOW + 1} of the last' in line and 'this one 50.0 ms' in line
  assert 'Big ran 38.5 ms (most 40.0)' in line and 'ready 39.0 ms after it got the frame (most 41.2)' in line   # the client's own numbers


def test_one_dropped_camera_frame_is_forgiven_and_a_second_soon_after_is_not():
  rig = Rig()
  rig.warm()
  assert rig.step(dropped=1) is not None and rig.drive.phase == pd.DRIVE     # a 100 ms gap: inside the head's bridge too
  for _ in range(pd.DROP_WINDOW):
    rig.step()
  assert rig.step(dropped=1) is not None and rig.drive.phase == pd.DRIVE     # 6.5 s later: forgiven again
  for _ in range(20):
    rig.step()
  rig.step(dropped=1)
  assert gave_up(rig, Reason.TIMING)
  assert any('dropped 2 camera frames' in line for line in rig.logs)
  # frames the small model's modeld dropped before Big drove are not Big's
  rig = Rig()
  for _ in range(PREWARM):
    rig.step(dropped=3)
  rig.step(dropped=3)
  assert rig.drive.phase == pd.DRIVE and sum(rig.drive.dropped) == 0


def test_the_slow_rules_follow_from_the_frame_period_and_the_measured_big():
  """R1T: Big alone 39 ms from hand-over to a ready answer; beside a running small model 50-57 ms, a 50 ms frame."""
  assert 39. + 4. < pd.SLOW_MS <= 50. - 1. - 4.        # above the measured Big; the hand-over and the publish still fit in the frame
  assert pd.MAX_SLOW / pd.SLOW_WINDOW == .1
  assert 2 * .05 < pd.WAIT_MAX <= 4 * .05 and pd.WAIT_MAX > 3 * .039
  # selfdrived's modeldLagging: modeld's filtered share of dropped frames above 1 %. One drop, and a second DROP_WINDOW
  # frames later, stay under 0.75 %; a second one frame earlier does not (FirstOrderFilter(0., 10., 1 / 20) in modeld)
  alpha = .05 / (10. + .05)
  def share(gap):
    x = alpha * (1 - alpha) ** gap + alpha
    return x / (1 + x)
  assert share(pd.DROP_WINDOW + 2) < .0075 < share(pd.DROP_WINDOW - 2) < .01
  assert pd.MAX_DROPS == 1
  assert pd.PREWARM_FRAMES == 128


def test_modeld_running_another_model_on_a_frame_big_drives_ends_parallax():
  rig = Rig()
  rig.warm()
  rig.frame_id += 1
  rig.clock.t += .05
  frame = pd.Frame(rig.frame_id, rig.frame_id * STEP_NS, 8.5, 0., False, False, False, False, False, True)
  rig.drive.start_frame(frame, rig.clock.t, b'', b'', None, None, None, None)
  assert rig.drive.finish() is False        # run_big was never called
  assert rig.drive.phase == pd.OFF and rig.drive.reason == Reason.EXCEPTION and rig.big.closed


# ---- the head gives up its command: Big's own action drives ------------------------------------------------------------------

def test_non_finite_taps_cost_the_head_its_command_and_big_goes_on_driving():
  rig = Rig()
  rig.warm()
  rig.big.row[STOCK + 7] = np.nan
  assert rig.step() is None                      # at once: no hold after a failure
  assert rig.outputs is not None and rig.failed is None and rig.drive.phase == pd.DRIVE
  assert rig.drive.state == State.FALLBACK and rig.drive.reason == Reason.NON_FINITE and rig.drive.incidents == 1
  assert not rig.status().drives
  rig.big.row = model_row()
  for _ in range(WARMUP):                        # a fresh warm-up, then the head drives again
    assert rig.step() is None
    assert rig.drive.state == State.FALLBACK and rig.outputs is not None
  assert rig.step() is not None and rig.drive.state == State.ACTIVE


def test_a_non_finite_head_output_gives_bigs_own_action_that_frame(monkeypatch):
  rig = Rig()
  rig.warm()
  heads = rig.drive.session.runner.heads
  real = heads.predict
  monkeypatch.setattr(heads, 'predict', lambda *a, **k: np.full(6, np.nan, np.float32))
  assert rig.step() is None
  assert rig.drive.state == State.FALLBACK and rig.drive.reason == Reason.NON_FINITE and rig.drive.incidents == 1
  assert rig.outputs is not None
  monkeypatch.setattr(heads, 'predict', real)
  for _ in range(WARMUP):
    assert rig.step() is None
  assert rig.step() is not None


def test_an_exception_mid_drive_gives_bigs_own_action_that_frame_and_the_head_recovers(monkeypatch):
  rig = Rig()
  rig.warm()
  runner = rig.drive.session.runner
  real = runner.begin
  def broken(*args, **kwargs):
    raise RuntimeError('boom')
  monkeypatch.setattr(runner, 'begin', broken)
  assert rig.step() is None
  assert rig.drive.state == State.FALLBACK and rig.drive.reason == Reason.EXCEPTION and rig.drive.incidents == 1
  assert rig.outputs is not None and rig.failed is None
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
  assert rig.drive.reason == Reason.EXCEPTION and rig.drive.incidents == 1 and rig.drive.phase == pd.DRIVE


def test_a_head_that_keeps_failing_ends_parallax_and_the_small_model_drives(monkeypatch):
  rig = Rig()
  rig.warm()
  runner = rig.drive.session.runner
  def broken(*args, **kwargs):
    raise RuntimeError('boom')
  monkeypatch.setattr(runner, 'begin', broken)
  for count in range(1, pd.MAX_INCIDENTS):
    assert rig.step() is None
    assert rig.drive.state == State.FALLBACK and rig.drive.incidents == count and rig.outputs is not None
  assert rig.step() is None
  # the frame of the last incident still went out with Big's own action; Parallax is over
  assert rig.outputs is not None and rig.failed is None
  assert rig.drive.phase == pd.OFF and rig.drive.reason == Reason.PERSISTENT and rig.big.closed
  monkeypatch.undo()
  rig.step()                     # modeld's next model.run() raises: its own fallback to the small model
  assert rig.failed is not None and 'PERSISTENT' in str(rig.failed)
  assert gave_up(rig, Reason.PERSISTENT)


def test_incidents_far_apart_do_not_add_up():
  rig = Rig()
  rig.warm()
  for _ in range(pd.MAX_INCIDENTS + 2):
    rig.big.row[STOCK + 7] = np.nan
    assert rig.step() is None
    rig.big.row = model_row()
    rig.clock.t += pd.INCIDENT_WINDOW   # a minute later
    for _ in range(WARMUP):
      rig.step()
    assert rig.step() is not None
  assert rig.drive.state == State.ACTIVE and rig.drive.incidents == pd.MAX_INCIDENTS + 2


def test_missing_inputs_hold_then_fall_back_and_warm_up_again():
  rig = Rig()
  command = rig.warm()
  for _ in range(pd.HOLD_FRAMES):
    assert rig.step(valid=False) == command
    assert rig.status().state == State.ACTIVE and rig.status().reason == Reason.INPUTS
  assert rig.step(valid=False) is None
  assert rig.drive.state == State.FALLBACK and rig.drive.reason == Reason.INPUTS
  for _ in range(20):
    assert rig.step(valid=False) is None
    assert rig.outputs is not None           # Big drives on with its own action
  for _ in range(WARMUP):
    assert rig.step() is None
  assert rig.step() is not None


@pytest.mark.parametrize('speed,curvature', [(math.nan, 0.), (8.5, math.inf)])
def test_non_finite_car_inputs_never_reach_the_head(speed, curvature):
  rig = Rig()
  rig.warm()
  for _ in range(pd.HOLD_FRAMES + 1):
    rig.step(speed=speed, curvature=curvature)
  assert rig.drive.command() is None and rig.drive.state == State.FALLBACK and rig.drive.phase == pd.DRIVE


def test_a_camera_gap_starts_the_head_over():
  rig = Rig()
  rig.warm()
  rig.frame_id += 10   # ten camera frames never arrived (modeld restarted its count: not reported as dropped here)
  assert rig.step() is None
  assert rig.drive.state == State.FALLBACK and rig.drive.incidents == 1


def test_an_unpublished_status_means_the_head_did_not_drive():
  rig = Rig()
  rig.warm()
  rig.drive.unpublished()
  assert rig.drive.command() is None
  status = rig.status()
  assert status.state == State.FALLBACK and status.reason == Reason.UNPUBLISHED and not status.drives


def test_nothing_the_head_does_raises_into_modeld(monkeypatch):
  rig = Rig()
  rig.warm()
  runner = rig.drive.session.runner
  for name in ('begin', 'finish', 'finish_missing', 'prepare_side', 'set_blindspot'):
    monkeypatch.setattr(runner, name, lambda *a, **k: 1 / 0)
  for _ in range(pd.MAX_INCIDENTS):
    assert rig.step(side=lambda: 1 / 0) is None
    assert rig.failed is None                 # the frame went out with Big's own action
    rig.status()
  assert rig.drive.state == State.DISABLED and rig.drive.reason == Reason.PERSISTENT


def test_side_strips_are_optional_and_a_failed_cut_costs_nothing():
  rig = Rig()
  rig.take_over()
  strips = np.random.RandomState(1).randint(0, 256, size=(2, 80, 80)).astype(np.uint8)
  for i in range(WARMUP + 5):
    rig.step(side=(lambda: strips) if i % 7 else (lambda: 1 / 0))
  assert rig.drive.state == State.ACTIVE and rig.drive.incidents == 0
  assert rig.drive.session.runner.context.side_tokens     # the strips were encoded


def test_the_log_says_when_frames_went_to_big_and_came_back():
  rig = Rig()
  rig.warm()
  note = rig.drive.timing_note()
  assert 'frame to Big +' in note and 'Big ran 38.5 ms' in note and 'row in modeld +' in note
  assert f'0 of the last {WARMUP + 1} answers later than 45 ms, 0 camera frames dropped' in note and f'{WARMUP + 1} frames driven' in note
  assert any('Parallax head driving' in line and 'Big ran' in line for line in rig.logs)
  # a timing line ten seconds after Big took over, then one a minute
  lines = lambda: [line for line in rig.logs if line.startswith('Parallax timing')]   # noqa: E731
  assert lines() == []
  for _ in range(int(pd.TIMING_FIRST / .05)):
    rig.step()
  assert len(lines()) == 1
  for _ in range(int(pd.TIMING_EVERY / .05)):
    rig.step()
  assert len(lines()) == 2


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
