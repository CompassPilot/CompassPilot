"""A Parallax drive as modeld runs it: the real client (BigClient) and a real Big process with a stand-in for the graph
(parallax_fake_big), modeld's own SubMaster, action function and message filling, and the hooks in modeld's order.

Loop.frame() is the part of modeld.main's frame loop that involves the model and Parallax, statement for statement;
test_the_loop_here_is_modelds_loop holds it to modeld.py. What is not here: the camera, a real small model (SmallModel
stands in for the catalog model, with its own action and plan so the two can be told apart) and the Chestnut."""
import math
import re
import time
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

from openpilot.cereal import log, messaging
from openpilot.selfdrive.controls.lib.drive_helpers import smooth_value
from openpilot.selfdrive.modeld.fill_model_msg import PublishState, fill_model_msg
from openpilot.starpilot.car.rivian.fsd import parallax_big as pb
from openpilot.starpilot.car.rivian.fsd import parallax_drive as pd
from openpilot.starpilot.car.rivian.fsd import parallax_modeld as pm
from openpilot.starpilot.car.rivian.fsd import parallax_stock, parallax_wire
from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason, State
from openpilot.starpilot.car.rivian.tests.parallax_fake_big import ACTION, LAYOUT, MARK, SPEED, model_row
from openpilot.starpilot.car.rivian.tests.test_parallax_big import Sched
from openpilot.starpilot.lateral.lane_change_status_wire import Direction, LaneChangeStatus, Phase, encode_optional as encode_lane_status

try:
  from openpilot.selfdrive.modeld import modeld
except ImportError as e:   # a host without tinygrad cannot import modeld
  pytest.skip(f'openpilot.selfdrive.modeld.modeld does not import here ({e})', allow_module_level=True)

ROOT = Path(__file__).resolve().parents[5]
MODELD = (ROOT / 'openpilot/selfdrive/modeld/modeld.py').read_text()
TESTS = 'openpilot.starpilot.car.rivian.tests.parallax_fake_big'
FRAME = 4096
WARMUP = 30           # frames of valid inputs without a forecast: the V4 head has its first on the 31st
PREWARM = 3
STEP_NS = 50_000_000
V_EGO = 8.5
LAT_DELAY, LONG_DELAY = .2, .3
SMALL_ACTION, SMALL_SPEED = (-.6, -.25), 3.
SLICES = {name: slice(*bounds) for name, bounds in LAYOUT.items()}
TFM = np.stack([np.eye(3), 2 * np.eye(3)]).astype(np.float32)
# modeld's own SubMaster: the same services, and no frequency= (so all_checks() is never true for the 100 Hz messages)
_SM = MODELD.index('  sm = SubMaster([')
# the quoted names up to where the list's optional services start (their names are not literals in that line)
SERVICES = re.findall(r'"(\w+)"', MODELD[_SM:MODELD.index('*', _SM)])
assert 'carState' in SERVICES and 'controlsState' in SERVICES and 'frequency=' not in MODELD[_SM:MODELD.index('\n\n', _SM)]


class SmallModel:
  """modeld's small catalog model, as far as the loop reads it."""
  chestnut = False
  vision_input_names = ('img', 'big_img')
  model_id = 'small-stand-in'
  get_action_from_model = staticmethod(modeld.get_action_from_model)

  def __init__(self):
    self.npy = {'desire': np.zeros((1, 8), np.float32)}
    self.runs = 0
    self.history = 0    # frames in its recurrent history
    self.resets = 0

  def run(self, bufs, transforms, inputs, after_enqueue=None):
    self.runs += 1
    self.history += 1
    if after_enqueue is not None:
      after_enqueue()
    return parallax_stock.parse(model_row(SMALL_SPEED, SMALL_ACTION), SLICES)

  def reset(self):
    self.history, self.resets = 0, self.resets + 1


class Log:
  def __init__(self):
    self.lines = []

  def warning(self, message):
    self.lines.append(message)

  exception = warning


def message(which, valid=True, **fields):
  msg = messaging.new_message(which)
  msg.valid = valid
  for name, value in fields.items():
    setattr(getattr(msg, which), name, value)
  return msg


class Loop:
  def __init__(self, monkeypatch, *, big='FakeBig', prewarm=PREWARM, refuse=(), reset='own', standby=True, cp=None, v_ego=V_EGO):
    self.sched = Sched(monkeypatch, refuse=refuse)
    self.log = Log()
    self.v_ego = v_ego
    armed = pm.Armed(cp or NS(longitudinalActuatorDelay=LONG_DELAY), pd.load_head(head_dir=Path('/nonexistent')), self.log)
    self.client = pb.BigClient('/nonexistent/model.pkl', 1344, 760, big=f'{TESTS}:{big}', power_wait=False, frame_size=FRAME)
    self.proc, self.pid = self.client.proc, self.client.pid
    self.rows = {}
    collect = self.client.collect
    def recording(frame_id, timeout):
      answer = collect(frame_id, timeout)
      if answer is not None:
        self.rows[frame_id] = answer[0].copy()
      return answer
    self.client.collect = recording
    self.parallax = armed.start(1344, 760, big=self.client, prewarm=prewarm)
    self.drive = self.parallax.drive
    self.small_model = SmallModel()
    self.model = self.small_model
    self.receipts = []
    self.receipt_owner = NS(loaded=lambda prepared, variant, reason=None, **kw: self.receipts.append((prepared, str(variant), reason)))
    if standby:
      self.parallax.standby(self.model, self.small_model, modeld.get_action_from_model, self.receipt_owner,
                            **({'reset': self.small_model.reset} if reset == 'own' else {}))
    self.sm = messaging.SubMaster(SERVICES)
    self.prev_action = log.ModelDataV2.Action()
    self.publish_state = PublishState()
    self.frame_id, self.last_vipc_frame_id, self.t = 500, 500, 20.
    self.run_count = 0
    self.sequence = 0
    self.fallbacks = []
    self.records = []
    self.car = {'carState': True, 'controlsState': True}     # which of the two arrive this frame

  def close(self):
    self.parallax.drive.close()
    try:
      self.proc.wait(5.)
    except Exception:
      self.proc.kill()

  def frame(self, *, control=0, dropped=0, lane_desire=0, paired=True, calibrated=True, curvature=0.):
    self.frame_id += 1 + dropped
    self.t += .05 * (1 + dropped)
    msgs = [message('driverMonitoringState', isRHD=False), message('lateralDelay', lateralDelay=LAT_DELAY), message('carControl', latActive=True)]
    if self.car['carState']:
      msgs.append(message('carState', vEgo=self.v_ego))
    if self.car['controlsState']:
      msgs.append(message('controlsState', curvature=curvature))
    self.sm.update_msgs(self.t, msgs)
    narrow = bytearray(FRAME)
    if control:
      narrow[0], narrow[1] = MARK, control
    buf_main, buf_extra = NS(data=bytes(narrow)), NS(data=bytes(FRAME))
    meta_main = meta_extra = NS(frame_id=self.frame_id, timestamp_eof=self.frame_id * STEP_NS, timestamp_sof=self.frame_id * STEP_NS - 30_000_000)
    sm, parallax, small_model = self.sm, self.parallax, self.small_model
    model, prev_action = self.model, self.prev_action
    record = NS(frame_id=self.frame_id, published=False, big=None, action=None, own=None, status=None, raised=None, wire=None,
                prev_accel=prev_action.desiredAcceleration, speed=None)

    # ---- modeld.main's frame, from the frame's receipt ----
    received = time.perf_counter()
    parallax_convention = np.zeros(2)
    parallax_convention[int(sm["driverMonitoringState"].isRHD)] = 1
    parallax.start_frame(sm, meta_main, meta_extra, buf_main, buf_extra, TFM[0], TFM[1],
                         paired=paired, calibrated=calibrated, received=received,
                         lane_desire=lane_desire, traffic_convention=parallax_convention,
                         dropped_frames=max(0, meta_main.frame_id - self.last_vipc_frame_id - 1))
    model = parallax.driving(model)
    record.turn_supported = all(state.npy.get('desire') is not None and state.npy['desire'].shape[-1] == 8 for state in (model,))
    v_ego = max(sm["carState"].vEgo, 0.)
    vipc_dropped_frames = max(0, meta_main.frame_id - self.last_vipc_frame_id - 1)
    self.run_count += 1
    bufs = {name: buf_extra if 'big' in name else buf_main for name in model.vision_input_names}
    transforms = {name: TFM[1] if 'big' in name else TFM[0] for name in model.vision_input_names}
    lat_action_t, long_action_t = LAT_DELAY + .075, LONG_DELAY + modeld.LONG_SMOOTH_SECONDS + .075
    inputs = {'desire_pulse': np.zeros(8, np.float32), 'traffic_convention': parallax_convention,
              'action_t': np.array([lat_action_t, long_action_t], dtype=np.float32)}
    model.lat_delay = LAT_DELAY
    model.frame_drop_ratio = 0.
    try:
      after_enqueue = None
      if parallax is not None:
        after_enqueue = parallax.wait_hook(after_enqueue, buf_extra)
      model_output = model.run(bufs, transforms, inputs, after_enqueue)
    except Exception as e:
      if not model.chestnut:
        raise
      # fallback to small model
      record.raised = e
      self.fallbacks.append(e)
      model = small_model
      self.receipt_owner.loaded('small artifact', 'small', "chestnut-load-failed", model_id=model.model_id)
      self.run_count = 0
      model_output = None
    published = model_output is not None and vipc_dropped_frames == 0
    if published:
      modelv2_send = messaging.new_message('modelV2')
      action = model.get_action_from_model(model_output, prev_action, lat_action_t, long_action_t, v_ego)
      prev_action = action
      fill_model_msg(modelv2_send, model_output, action, self.publish_state, meta_main.frame_id, meta_extra.frame_id, meta_main.frame_id,
                     0., meta_main.timestamp_eof, .04, True)
      modelv2_send.modelV2.big = model.chestnut
      record.own = (action.desiredCurvature, action.desiredAcceleration, action.shouldStop)
      lane_status = LaneChangeStatus('session', self.sequence, int(modelv2_send.modelV2.frameId), int(modelv2_send.modelV2.timestampEof),
                                     1_000, 2_000, Phase.MANUAL_REQUIRED, Direction.NONE, False, True)
      self.sequence += 1
      parallax_status = parallax.publish(modelv2_send.modelV2) if parallax is not None else None
      status_bytes = encode_lane_status(lane_status, parallax_status)
      if status_bytes is None and parallax is not None:
        parallax.unpublished(modelv2_send.modelV2)
      sent = modelv2_send.modelV2
      record.published, record.big, record.status = True, bool(sent.big), parallax_status
      record.action = (sent.action.desiredCurvature, sent.action.desiredAcceleration, sent.action.shouldStop)
      record.speed = sent.velocity.x[0]
      record.wire = parallax_wire.decode(status_bytes) if status_bytes is not None else None
    else:
      if parallax is not None:
        parallax.skip()
    self.last_vipc_frame_id = meta_main.frame_id
    # ---- end of modeld's frame ----

    self.model, self.prev_action = model, prev_action
    record.model = model
    self.records.append(record)
    return record

  def until(self, done, limit=3000, **kwargs):
    for _ in range(limit):
      record = self.frame(**kwargs)
      if done(record):
        return record
      if self.drive.phase in (pd.LOAD, pd.WARM):
        time.sleep(.002)    # the process is another program: give it the moment a camera frame would
    raise AssertionError('never happened')

  def to_big(self):
    """To the frame Big takes over."""
    return self.until(lambda r: r.big)

  def to_head(self):
    """To the first frame the head drives."""
    self.to_big()
    return self.until(lambda r: r.status is not None and r.status.drives)


@pytest.fixture
def loop(monkeypatch):
  made = []
  def make(**kwargs):
    made.append(Loop(monkeypatch, **kwargs))
    return made[-1]
  yield make
  for one in made:
    one.close()


def big_action(prev_accel):
  """Big's own action as modeld publishes it: get_action_from_model on the 'action' output."""
  return (pytest.approx(ACTION[0] / V_EGO ** 2), pytest.approx(smooth_value(ACTION[1], prev_accel, modeld.LONG_SMOOTH_SECONDS)), False)


def small_action(prev_accel):
  return (pytest.approx(SMALL_ACTION[0] / V_EGO ** 2), pytest.approx(smooth_value(SMALL_ACTION[1], prev_accel, modeld.LONG_SMOOTH_SECONDS)), False)


# ---- one whole drive -----------------------------------------------------------------------------------------------------------

def test_a_drive_from_the_load_to_the_head_driving(loop):
  drive = loop(big='SlowLoad')
  pid = drive.pid
  assert drive.sched.take() == [('core', pid, 6)]                   # the load: its core, normal scheduling
  assert not drive.client.ready

  # the load: the small model drives, exactly its own action and plan; Big gets nothing
  first = drive.frame()
  assert first.model is drive.small_model and first.published and first.big is False
  assert first.action == first.own == small_action(0.) and first.speed == SMALL_SPEED
  assert first.status.state == State.LOADING and not first.status.drives and first.turn_supported
  taken = drive.to_big()
  loading = [r for r in drive.records if r.status.state == State.LOADING]
  assert len(loading) == len(drive.records) - 1 and len(loading) > PREWARM
  for r in loading:
    assert r.model is drive.small_model and r.big is False and r.action == r.own == small_action(r.prev_accel) and r.speed == SMALL_SPEED
    assert r.raised is None and r.wire[2].state == State.LOADING
  assert drive.small_model.runs == len(loading) and drive.receipts == [(None, 'chestnut', None)]

  # Big's first frames, without driving: the last PREWARM frames before it took over went to it and were not waited for
  assert drive.client.warm == PREWARM + 1 and len(drive.rows) == 1
  assert any(f'it drives after {PREWARM} answered frames' in line for line in drive.log.lines)

  # the take-over: realtime on core 7 only now, then the small model emptied; modelV2 is Big's from this frame
  assert drive.sched.take() == [('core', pid, 7), ('fifo', pid, 55)]
  assert drive.small_model.resets == 1 and drive.small_model.history == 0
  assert taken.model is drive.parallax.big_model and taken.big is True and taken.model.chestnut
  assert taken.action == taken.own == big_action(taken.prev_accel) and taken.speed == SPEED
  assert taken.status.state == State.WARMUP and not taken.status.drives and not taken.turn_supported
  assert (taken.status.model_curvature, taken.status.model_acceleration) == taken.own[:2]
  assert any('Big drives from frame' in line and 'core 7, realtime priority 55' in line for line in drive.log.lines)

  # the head's warm-up: Big's own action, treated as any model's (smoothed from the frame before)
  ahead = drive.to_head()
  warming = drive.records[len(loading) + 1:-1]
  assert len(warming) == WARMUP - 1
  for r in warming:
    assert r.big and r.action == r.own == big_action(r.prev_accel) and r.status.state == State.WARMUP and not r.status.drives
  assert drive.small_model.runs == len(loading)                     # the small model has not run since

  # the head drives: its command in modelV2.action, Big's own action and plan beside it
  assert ahead.big and ahead.status.state == State.ACTIVE and ahead.status.drives
  assert ahead.action == (ahead.status.head_curvature, ahead.status.head_acceleration, ahead.status.head_should_stop)
  assert ahead.action[:2] != ahead.own[:2] and ahead.own == big_action(ahead.prev_accel)
  assert (ahead.status.model_curvature, ahead.status.model_acceleration) == ahead.own[:2] and ahead.speed == SPEED
  frame_id, eof, status = ahead.wire
  assert (frame_id, eof) == (ahead.frame_id, ahead.frame_id * STEP_NS) and status.drives and status.head_name == 'V4.2.10'
  assert status.big_millis >= 0. and len(status.left_blinker_probs) == 6

  # a head failure (non-finite taps): Big's own action again on that frame, and the head comes back
  failed = drive.frame(control=7)
  assert failed.big and failed.action == failed.own == big_action(failed.prev_accel) and failed.raised is None
  assert failed.status.state == State.FALLBACK and failed.status.reason == Reason.NON_FINITE and not failed.status.drives
  back = drive.until(lambda r: r.status.drives)
  assert back.frame_id == failed.frame_id + WARMUP + 1 and drive.fallbacks == [] and drive.sched.calls == []
  assert drive.proc.poll() is None and drive.small_model.runs == len(loading) and drive.receipts == [(None, 'chestnut', None)]


def test_on_the_r1t_at_walking_pace_the_heads_command_is_published_through_the_crawl_filter(loop):
  from opendbc.car.rivian.values import RivianFlags
  from openpilot.starpilot.car.rivian import smoothing
  r1t = NS(longitudinalActuatorDelay=LONG_DELAY, brand='rivian', flags=int(RivianFlags.ANGLE_HARNESS))
  drive = loop(cp=r1t, v_ego=1.5)
  assert drive.parallax.crawl_maximum == smoothing.RIVIAN_LAT_SMOOTH_MAX == .4
  first = drive.to_head()
  alpha = 1 - math.exp(-.05 / .4)
  previous = drive.records[-2].action[0]                              # Big's own action, published the frame before
  assert not drive.records[-2].status.drives and previous == drive.records[-2].own[0]
  frames = [first] + [drive.frame(curvature=.001 * (i % 5)) for i in range(40)]
  moved = 0
  for r in frames:
    assert r.status.drives and r.big and r.raised is None
    head = r.status.head_curvature                                     # the status keeps the head's own command
    want = alpha * head + (1 - alpha) * previous
    assert r.action[0] == pytest.approx(want, rel=1e-6, abs=1e-9)
    assert r.action[1:] == (r.status.head_acceleration, r.status.head_should_stop)   # the rest of the command as it is
    moved += abs(r.action[0] - head) > 1e-7
    previous = r.action[0]
  assert moved >= 1                                                    # the filter acted: not the head's command as it was
  # the same drive at 20 mph: the head's command as it is (the drive test above, at 8.5 m/s)
  fast = loop(cp=r1t)
  ahead = fast.to_head()
  assert ahead.action == (ahead.status.head_curvature, ahead.status.head_acceleration, ahead.status.head_should_stop)


def test_big_gets_lane_changes_only_and_comma_action_times(loop):
  drive = loop()
  drive.to_big()
  desires = {0: None, 1: None, 2: None, 3: 3, 4: 4, 5: None, 6: None}   # log.Desire: turns and keeps never reach Big
  for desire, index in desires.items():
    drive.frame()                                   # the pulse is a rising edge: a frame without one between them
    row = drive.rows[drive.frame(lane_desire=desire).frame_id]
    pulse = row[20:28]
    assert pulse.sum() == (0 if index is None else 1)
    if index is not None:
      assert pulse[index] == 1
    np.testing.assert_allclose(row[30:32], [LAT_DELAY + .075, LONG_DELAY + .3 + .075])   # parallax-v3: delay + smoothing + 1.5 frames
    np.testing.assert_array_equal(row[2:20], TFM.ravel())
    np.testing.assert_array_equal(row[28:30], [1., 0.])
  enumerants = log.Desire.schema.enumerants
  assert (enumerants['laneChangeLeft'], enumerants['laneChangeRight']) == pm.LANE_CHANGE_DESIRES


# ---- Big gives up: the small model drives from the next frame -----------------------------------------------------------------

def fell_back(drive, failing, reason, *, head_drove):
  pid = drive.pid
  small_runs = drive.small_model.runs
  # the failing frame: model.run() raised, modeld published nothing and took its small model
  assert failing.raised is not None and not failing.published and failing.model is drive.small_model
  assert len(drive.fallbacks) == 1 and drive.drive.phase == pd.OFF
  # off its realtime placement before it is ended, and ended
  assert drive.sched.take() == [('other', pid, 0), ('core', pid, 6)]
  assert drive.proc.wait(5.) is not None and drive.client.pid is None
  assert drive.receipts[-1] == ('small artifact', 'small', 'chestnut-load-failed')
  line = next(line for line in drive.log.lines if 'off for the rest of the drive' in line)
  assert reason.name in line and 'Big ran' in line and 'frames driven' in line
  # the next frame: the small model, from an empty history, with its own action
  after = drive.frame()
  assert after.model is drive.small_model and after.published and after.big is False and after.raised is None
  assert drive.small_model.history == 1 and drive.small_model.runs == small_runs + 1
  assert after.action == after.own == small_action(after.prev_accel) and after.speed == SMALL_SPEED and after.turn_supported
  assert after.status.state == State.DISABLED and after.status.reason == reason and not after.status.drives and not after.status.head_valid
  for _ in range(40):
    r = drive.frame(control=3)        # whatever the frames hold now: nothing reaches a Big process
    assert r.published and r.model is drive.small_model and r.status.state == State.DISABLED and r.raised is None
  assert len(drive.fallbacks) == 1 and drive.sched.calls == []
  return True


@pytest.mark.parametrize('control,reason', [(8, Reason.WORKER_DIED), (4, Reason.WORKER_DIED), (5, Reason.WORKER_DIED), (3, Reason.NON_FINITE)],
                         ids=['the process dies', 'the run fails', 'the process hangs', 'non-finite stock outputs'])
@pytest.mark.parametrize('head_drove', [False, True], ids=['in the head warm-up', 'while the head drives'])
def test_a_big_failure_ends_in_the_small_model_driving_from_the_next_frame(loop, control, reason, head_drove):
  drive = loop()
  drive.to_head() if head_drove else drive.to_big()
  drive.sched.take()
  start = time.monotonic()
  failing = drive.frame(control=control)
  waited = time.monotonic() - start
  if control == 5:
    assert pd.WAIT_MAX <= waited < pd.WAIT_MAX + .25      # modeld waited for the row, and no longer than that
    assert f'within {pd.WAIT_MAX * 1e3:.0f} ms' in str(failing.raised)
  else:
    assert waited < pd.WAIT_MAX + .25
  assert fell_back(drive, failing, reason, head_drove=head_drove)


def test_persistent_slowness_ends_in_the_small_model(loop):
  drive = loop()
  drive.to_head()
  drive.sched.take()
  for _ in range(pd.MAX_SLOW):                      # 60 ms answers: each frame still goes out, with the head's command
    slow = drive.frame(control=6)
    assert slow.published and slow.big and slow.status.drives and slow.raised is None
  failing = drive.frame(control=6)
  assert f'{pd.MAX_SLOW + 1} of the last' in str(failing.raised)
  assert fell_back(drive, failing, Reason.TIMING, head_drove=True)


def test_a_slow_answer_now_and_then_changes_nothing(loop):
  drive = loop()
  drive.to_head()
  for i in range(60):
    r = drive.frame(control=6 if i % 15 == 0 else 0)
    assert r.published and r.big and r.status.drives
  assert 4 <= sum(drive.drive.slow) <= pd.MAX_SLOW and drive.fallbacks == []


def test_a_second_dropped_camera_frame_ends_in_the_small_model(loop):
  drive = loop()
  drive.to_head()
  drive.sched.take()
  one = drive.frame(dropped=1)                      # modeld does not publish a frame after a gap; Big ran it all the same
  assert not one.published and one.raised is None and drive.drive.phase == pd.DRIVE
  assert drive.frame().status.drives                # one dropped frame: the head's context bridges it
  failing = drive.frame(dropped=1)
  assert 'dropped 2 camera frames' in str(failing.raised)
  assert fell_back(drive, failing, Reason.TIMING, head_drove=True)


def test_a_head_that_keeps_failing_ends_in_the_small_model(loop):
  drive = loop()
  drive.to_head()
  drive.sched.take()
  for count in range(1, pd.MAX_INCIDENTS + 1):
    r = drive.frame(control=7)
    assert r.published and r.big and r.action == r.own and r.raised is None        # Big's own action on each of them
    drive.frame()
  assert drive.drive.phase == pd.OFF and drive.drive.reason == Reason.PERSISTENT
  failing = drive.records[-1]                        # the frame after the last incident: modeld's fallback
  assert fell_back(drive, failing, Reason.PERSISTENT, head_drove=True)


# ---- Big never drives: nothing about the small model's drive changes -----------------------------------------------------------

def never_drove(drive, reason, frames=60, patience=30.):
  # at least `frames` frames, and on until the Big process has reported its failure: a comma four takes over a second to
  # start the process (60 quick frames were over before it had), a Mac a tenth of that. The small model drives throughout.
  end, n = time.monotonic() + patience, 0
  while True:
    r = drive.frame()
    n += 1
    assert r.model is drive.small_model and r.published and r.big is False and r.raised is None
    assert r.action == r.own == small_action(r.prev_accel) and r.speed == SMALL_SPEED and r.turn_supported
    time.sleep(.002)
    if n >= frames and (r.status.state == State.DISABLED or time.monotonic() > end):
      break
  assert r.status.state == State.DISABLED and r.status.reason == reason
  assert drive.small_model.resets == 0 and drive.small_model.history == drive.small_model.runs == len(drive.records)
  assert drive.fallbacks == [] and drive.receipts == []
  assert all(call[0] != 'fifo' for call in drive.sched.calls)
  assert drive.proc.wait(5.) is not None
  return True


@pytest.mark.parametrize('big,reason', [('NoModelFile', Reason.MODEL_FILE), ('BrokenLoad', Reason.LOAD_FAILED),
                                        ('NoLayout', Reason.LOAD_FAILED), ('OtherLayout', Reason.LOAD_FAILED)])
def test_a_big_that_does_not_load_or_cannot_be_parsed_never_drives(loop, big, reason):
  drive = loop(big=big)
  assert never_drove(drive, reason)
  assert drive.sched.calls == [('core', drive.pid, 6)]


def test_a_big_that_cannot_be_made_realtime_never_drives(loop):
  drive = loop(refuse={'fifo'})
  assert never_drove(drive, Reason.LOAD_FAILED)
  # it was tried once, after READY, and undone; the small model was not emptied
  assert drive.sched.calls == [('core', drive.pid, 6), ('core', drive.pid, 7), ('other', drive.pid, 0), ('core', drive.pid, 6)]
  assert any('priority not set (PermissionError)' in line for line in drive.log.lines)


def test_a_big_that_dies_before_it_drives_never_drives(loop):
  drive = loop(prewarm=50)
  drive.until(lambda r: drive.drive.phase == pd.WARM)
  drive.frame(control=8)
  assert never_drove(drive, Reason.WORKER_DIED)


def test_non_finite_stock_outputs_before_big_drives_end_it_there(loop):
  drive = loop(prewarm=50)
  drive.until(lambda r: drive.drive.phase == pd.WARM)
  drive.frame(control=3)
  assert never_drove(drive, Reason.NON_FINITE)


def test_without_a_small_model_that_can_stand_by_cold_big_is_ended_at_once(loop, monkeypatch):
  # StarPilot's reset knows its catalog models only: for anything else there is none, and Big must never take over
  monkeypatch.setattr(pm, 'small_history_reset', lambda small: None)
  drive = loop(reset='the adapter')
  assert drive.drive.phase == pd.OFF and drive.drive.reason == Reason.LOAD_FAILED and drive.parallax.big_model is None
  assert never_drove(drive, Reason.LOAD_FAILED)
  monkeypatch.setattr(pm, 'small_history_reset', lambda small: 1 / 0)
  drive = loop(reset='the adapter')
  assert never_drove(drive, Reason.LOAD_FAILED)
  # modeld driving anything but its small model when it stands by
  drive = loop(standby=False)
  drive.parallax.standby(object(), drive.small_model, modeld.get_action_from_model, drive.receipt_owner, reset=drive.small_model.reset)
  assert never_drove(drive, Reason.LOAD_FAILED)


def test_standby_uses_starpilots_own_reset_of_its_small_model(monkeypatch):
  from openpilot.starpilot.models import jetlink_adapter
  small, prepared = object(), object()
  seen = []
  monkeypatch.setattr(jetlink_adapter, 'adapter', lambda: NS(small_reset=lambda model: seen.append(model) or prepared))
  assert pm.small_history_reset(small) is prepared and seen == [small]


# ---- what the rest of the system makes of it --------------------------------------------------------------------------------

class SelfdrivedSM(dict):
  seen = alive = valid = {'modelV2': True, 'carControl': True}


def selfdrived_events(drive, records, *, chestnut_active):
  """selfdrived's own big-model bookkeeping (helpers.update_big_model_status) over the modelV2.big of these frames, engaged
  the whole time. chestnut_active: the ChestnutActive param per frame, as modeld leaves it (None) or writes it."""
  from openpilot.selfdrive.selfdrived.helpers import update_big_model_status
  events = []
  sm = SelfdrivedSM(modelV2=NS(big=False), deviceState=NS(chestnutPresent=True), carControl=NS(latActive=True, longActive=True))
  owner = NS(chestnut_active=None, sm=sm, big_model_chestnut=False, big_model_active=False, big_model_failed=False, big_model_ready_t=0.,
             enabled=True, events=NS(add=events.append))
  seen = []
  for record, active in zip(records, chestnut_active, strict=True):
    sm['modelV2'].big, owner.chestnut_active = bool(record.big), active
    failed = update_big_model_status(owner)
    seen.append((failed, owner.big_model_active, list(events)))
    events.clear()
  return seen


def test_selfdrived_sees_a_chestnut_model_that_starts_late_and_its_own_big_model_failure(loop):
  drive = loop(big='SlowLoad')
  drive.to_head()
  for _ in range(5):
    drive.frame()
  good = [r for r in drive.records if r.published]
  # the load, the take-over and the head driving: no "big model" event of any kind, and the big model counts as active
  seen = selfdrived_events(drive, good, chestnut_active=[None] * len(good))
  assert all(not failed and events == [] for failed, _, events in seen)
  first_big = next(i for i, r in enumerate(good) if r.big)
  assert [active for _, active, _ in seen] == [False] * first_big + [True] * (len(good) - first_big)
  # Big gives up: modeld's fallback writes ChestnutActive False and publishes the small model again
  drive.frame(control=8)
  after = [drive.frame() for _ in range(5)]
  seen = selfdrived_events(drive, good + after, chestnut_active=[None] * len(good) + [False] * len(after))
  failed_at = len(good)
  assert seen[failed_at][0] and seen[failed_at][2] == [log.OnroadEvent.EventName.bigModelFailed]   # StarPilot's own soft disable
  assert all(not failed and events == [] for failed, _, events in seen[:failed_at])
  # ChestnutActive is never True while the small model publishes (selfdrived would call that a failed load)
  modeld_source = MODELD[MODELD.index('def main('):]
  assert modeld_source.count('params.put_bool("ChestnutActive", model is not None)') == 1
  assert 'ChestnutActive' not in (ROOT / 'openpilot/starpilot/car/rivian/fsd/parallax_modeld.py').read_text()
  assert 'ChestnutActive' not in (ROOT / 'openpilot/starpilot/car/rivian/fsd/parallax_drive.py').read_text()


def test_the_model_status_while_big_drives_claims_no_catalog_model(loop):
  """modeld's load receipt is retired at the take-over, so the status projection (Galaxy's model status) says the identity
  is unavailable rather than calling the small model's receipt failed or a catalog big model loaded."""
  from openpilot.starpilot.models.status import ModelHealth, ModelLoad, ModelOutput, ModelProcess, ModelVariant, project_status
  drive = loop()
  drive.to_big()
  assert drive.receipts == [(None, 'chestnut', None)]            # receipt_owner.loaded(None, CHESTNUT): no prepared artifact
  now = 10_000_000_000
  process = ModelProcess(77, 5, True)
  fresh_big = ModelOutput(now - 10_000_000, True, now - 10_000_000, True, True, None)
  assert project_status(None, process, None, fresh_big, now).health == ModelHealth.IDENTITY_UNAVAILABLE
  # had the small model's receipt been left in place, the same output would read as a failed model
  small = ModelLoad(77, 5, now - 1_000_000_000, project_status(None, process, None, fresh_big, now).requested_id, ModelVariant.SMALL, 'a' * 64)
  assert project_status(None, process, small, fresh_big, now).health == ModelHealth.FAILED


# ---- no hook raises into modeld -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('broken', ['start_frame', 'in_wait', 'finish', 'status', 'command', 'unpublished', 'run_big'])
@pytest.mark.parametrize('phase', ['load', 'head'])
def test_a_failing_hook_never_raises_into_modeld(loop, monkeypatch, broken, phase):
  """modeld restarts with the toggle still on, so a hook that raised would be a crash loop. The one exception is by
  design: Big's run() raising is how modeld learns its big model failed."""
  drive = loop(big='SlowLoad' if phase == 'load' else 'FakeBig')
  if phase == 'head':
    drive.to_head()
  else:
    drive.frame()
  monkeypatch.setattr(drive.drive, broken, lambda *a, **k: 1 / 0)
  if broken == 'unpublished':
    monkeypatch.setattr(drive.drive, 'status', lambda *a, **k: NS())      # a status that cannot be encoded: unpublished() is called
  for _ in range(4):
    r = drive.frame()                # Loop.frame re-raises anything that is not modeld's own fallback
    drive.parallax.calibration(None, object())
  if phase == 'head':
    # Big was driving: one fallback, then the small model's own action
    assert len(drive.fallbacks) == 1 and drive.drive.phase == pd.OFF and drive.proc.wait(5.) is not None
    assert r.model is drive.small_model and r.published and r.action == r.own == small_action(r.prev_accel)
  else:
    assert drive.fallbacks == [] and r.model is drive.small_model and r.action == r.own == small_action(r.prev_accel)
    if broken in ('start_frame', 'finish', 'status', 'command'):
      assert drive.drive.phase == pd.OFF
  monkeypatch.undo()


def test_a_car_state_without_the_fields_the_head_reads_ends_parallax(loop):
  drive = loop()
  drive.parallax.start_frame({}, None, None, None, None, None, None, paired=True, calibrated=True, received=0., lane_desire=0,
                             traffic_convention=None)
  assert drive.drive.state == State.DISABLED and drive.drive.reason == Reason.EXCEPTION


# ---- the head's inputs, on modeld's own SubMaster ----------------------------------------------------------------------------

def test_the_head_starts_on_modelds_submaster_where_the_frequency_check_of_100_hz_messages_fails(loop):
  """The first drive (route 00000098): every frame was 'inputs not valid' because all_checks() is never true in this modeld."""
  assert 'frequency=' not in MODELD[_SM:MODELD.index('\n\n', _SM)]
  drive = loop()
  drive.to_head()
  assert drive.drive.frame.valid is True
  # carState and controlsState arrive once per 20 Hz frame here, as modeld samples them: never "frequency ok"
  assert drive.sm.all_alive(['carState', 'controlsState']) and drive.sm.all_valid(['carState', 'controlsState'])
  assert not drive.sm.all_checks(['carState', 'controlsState'])


@pytest.mark.parametrize('kwargs', [{'paired': False}, {'calibrated': False}, {'curvature': math.nan}])
def test_a_frame_without_its_inputs_is_not_valid_for_the_head(loop, kwargs):
  drive = loop()
  drive.to_head()
  r = drive.frame(**kwargs)
  assert drive.drive.frame.valid is False and r.published and r.big        # held by the head, Big drives on
  assert r.status.reason == Reason.INPUTS


@pytest.mark.parametrize('service', ['carState', 'controlsState'])
def test_a_car_message_that_stops_arriving_is_not_valid_for_the_head(loop, service):
  drive = loop()
  drive.to_head()
  drive.car[service] = False
  for _ in range(pd.HOLD_FRAMES + 2):       # 100 ms without it: no longer alive
    r = drive.frame()
  assert drive.drive.frame.valid is False and not r.status.drives and r.big and r.action == r.own
  assert r.status.state == State.FALLBACK and r.status.reason == Reason.INPUTS


# ---- the loop above is modeld's ------------------------------------------------------------------------------------------------

def test_the_loop_here_is_modelds_loop():
  def order(*parts):
    at = [MODELD.index(part) for part in parts]
    assert at == sorted(at), parts
  # before the frame loop: the small model stands by before modeld goes realtime
  order('    small_model, small_prepared, selected_small_failed = load_small()\n  initial_chestnut_fallback',
        '    parallax.standby(model, small_model, get_action_from_model, receipt_owner)\n',
        '  config_realtime_process(7, 54)\n')
  # the frame: Big gets it first thing, then modeld's model is chosen, then everything that reads `model`
  order('    received = time.perf_counter()\n    sm.update(0)\n', '      parallax.start_frame(', '      model = parallax.driving(model)\n',
        '    turn_models = (model.lateral, model.longitudinal)', '    desire = navigation_turn.select(',
        '    bufs = {name: buf_extra if \'big\' in name else buf_main for name in model.vision_input_names}',
        '    model.frame_drop_ratio = frame_drop_ratio\n',
        '        after_enqueue = parallax.wait_hook(after_enqueue, buf_extra)\n',
        '        model_output = model.run(bufs, transforms, inputs, after_enqueue)\n',
        '    except Exception:\n      if not model.chestnut:\n        raise\n',
        '      cloudlog.exception("big model failed, fall back to small")\n      model = small_model\n',
        '      receipt_owner.loaded(small_prepared, ModelVariant.SMALL, fallback_reason, model_id=model.model_id)\n',
        '      run_count = 0\n      model_output = None\n',
        '    published = model_output is not None and vipc_dropped_frames == 0\n',
        '        action = model.get_action_from_model(model_output, prev_action, lat_action_t, long_action_t, v_ego)\n',
        '      fill_model_msg(modelv2_send, model_output, action,', '      modelv2_send.modelV2.big = model.chestnut\n',
        '      parallax_status = parallax.publish(modelv2_send.modelV2) if parallax is not None else None\n',
        '      status_bytes = encode_lane_status(lane_status, parallax_status)\n',
        '        parallax.unpublished(modelv2_send.modelV2)\n', '        parallax.skip()\n',
        '    last_vipc_frame_id = meta_main.frame_id\n')
  # one model object per frame: nothing but these assigns `model` in the loop
  loop_source = MODELD[MODELD.index('  while True:\n    loop_started'):]
  assert re.findall(r'^ +model = (.+)$', loop_source, re.MULTILINE) == ['parallax.driving(model)', 'small_model']
  # the small model's own inputs are set only for the model types it is: Big is none of them, and Big's action counts as a
  # stock one for the creep-speed correction
  assert "uses_accel_action = (type(model) is ModelState or getattr(model, 'stock_action', False) or" in MODELD
  assert pm.BigModel.stock_action is True and pm.BigModel.chestnut is True
  assert modeld.ModelState.get_action_from_model is modeld.get_action_from_model
