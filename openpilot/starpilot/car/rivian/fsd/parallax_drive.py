"""Parallax Driving in modeld (Rivian-FSD): comma's V4 head on the tapped Big graph, beside the StarPilot model.

modeld runs its normal StarPilot model every frame exactly as without this. When Parallax is armed (parallax_gate), the same
frame also goes to the Big process (parallax_big) and the head's forecast replaces modelV2.action for that frame. Whenever
the head has no command, modelV2.action is the StarPilot model's own action, untouched.

This module is modeld's side: the head (comma's ParallaxRunner on V4Context / V4Head, driven the way parallax-v3's modeld
drives it: parallax_begin / parallax_step / parallax_hold / parallax_output, ported here as HeadSession), the per-frame order
(ParallaxDrive) and the failure rules. It imports no messaging and no tinygrad, so it runs anywhere.

Per camera frame, in modeld's order:
  start_frame()   the Big process state, the head's continuity check, then the frame goes to the Big process
  in_wait()       while modeld's own model runs on the GPU: cut and encode the wide camera's side strips, then the head's
                  whole forecast (V4 reads no output of this frame's Big run: begin())
  finish()        wait for Big's row until the frame budget ends, add it to the head's context (finish()), decide who drives
  command()       the head's action, or None: modeld then leaves the StarPilot model's action in modelV2
  status()        the parallax_wire.Status of this frame

Failure rules (every one ends with the StarPilot model's action in modelV2):
  no command yet, or inputs missing     the head warms up (1.5 s of valid frames after a reset); not a failure
  a frame without Big's row in time     the head's last command is held for at most HOLD_FRAMES frames, then given up; after
                                        more than MAX_BRIDGE such frames in a row the head warms up again
  an exception or a non-finite value    the head is reset and gives up its command at once
  the Big process dead, hung or wrong   off for the rest of the drive
  each time the head gives up a command it had, or raises, counts as an incident: MAX_INCIDENTS within INCIDENT_WINDOW
  seconds, or more than MAX_LATE late frames in the last LATE_WINDOW, switch the head off for the rest of the drive.
"""
from collections import deque
from dataclasses import dataclass
import math
import time

import numpy as np

from openpilot.starpilot.car.rivian.fsd.parallax_gate import HEAD_DIR, head_package
from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason, State, Status

# ---- the judgment calls of the integration, one constant each -------------------------------------------------------------
# up to this many skipped or invalid frames in a row are bridged by the head's context (comma's PARALLAX_MAX_BRIDGE)
MAX_BRIDGE = 2
# frames the head's last command is held while a frame has no forecast (comma holds it: switching the command to another
# model and back within 100 ms jerks the wheel). 0 gives the StarPilot model's action on the first frame without a forecast.
HOLD_FRAMES = 2
# s from the camera frame's receipt in modeld: the latest Big's row may arrive and still be used for that frame. The rest
# of the 50 ms frame is left for adding the row to the head and publishing, so a slow Chestnut never delays modelV2.
# Measured on the R1T with the truck on (cameras and modeld's own model running): Big answers 40.0 ms after it gets the
# frame (median; 41.2 at most in 1,200 frames, whatever its core or priority). modeld hands the frame over first thing,
# about a millisecond after receipt, so standalone answers land near 41-43 ms. In the real loop none came by .046 on three
# starts (route 0000009b: modeld asked for the answer about 3 ms before that and moved on), so they run a few ms later
# there, by how much is not known yet. .0475 is the last moment that still leaves modeld the ~2 ms it needs to publish
# before the next camera frame, 50 ms after this one; every incident now logs what the answers really took.
ANSWER_BUDGET = .0475
# s: a side-strip cut slower than this is stored but not encoded on its frame (comma's SIDE_CUT_LIMIT)
SIDE_CUT_LIMIT = .015
INCIDENT_WINDOW = 60.   # s
MAX_INCIDENTS = 3       # incidents within INCIDENT_WINDOW that switch the head off for the rest of the drive
LATE_WINDOW = 200       # frames (10 s)
MAX_LATE = 40           # frames without Big's row in time within LATE_WINDOW that count as one more incident
LOG_EVERY = 10.         # s between logged tracebacks of the same kind: one per frame would slow modeld down
BLINKER_T = (0., 2., 4., 6., 8., 10.)   # horizons of the head's blinker forecast (runner.BLINKER_T)


@dataclass(frozen=True)
class Frame:
  frame_id: int
  timestamp_eof: int
  v_ego: float
  curvature: float          # controlsState.curvature: measured, right-positive
  left_blinker: bool
  right_blinker: bool
  left_blindspot: bool
  right_blindspot: bool
  rhd: bool
  # cameras paired within 10 ms, calibration seen, carState and controlsState checks pass (parallax-v3's parallax_valid)
  valid: bool


def packaged_shapes() -> dict:
  """Key -> (shape, dtype) of the packaged V4 weights: what an override must match."""
  from openpilot.selfdrive.modeld.parallax.heads import v4 as v4_module
  with np.load(v4_module.PACKAGE_WEIGHTS, allow_pickle=False) as z:
    return {k: (z[k].shape, z[k].dtype) for k in z.files}


def validate_head(npz, manifest) -> str:
  """Raise ValueError unless (npz, manifest) is a V4 head this runtime can run: the manifest's SHA-256 is the file's, and
  the file has exactly the packaged head's keys with the same shapes and dtype. Returns the SHA-256."""
  import hashlib
  import io
  import json
  payload = npz.read_bytes()
  digest = hashlib.sha256(payload).hexdigest()
  try:
    expected = json.loads(manifest.read_text())['sha256']
  except (OSError, ValueError, KeyError, TypeError) as e:
    raise ValueError(f'Parallax head manifest unreadable: {e}') from None
  if digest != expected:
    raise ValueError('Parallax head weights do not match their manifest SHA-256')
  want = packaged_shapes()
  with np.load(io.BytesIO(payload), allow_pickle=False) as z:
    have = {k: (z[k].shape, z[k].dtype) for k in z.files}
  if set(have) != set(want):
    missing, extra = sorted(set(want) - set(have))[:4], sorted(set(have) - set(want))[:4]
    raise ValueError(f'Parallax head weights have other keys (missing {missing}, unknown {extra})')
  wrong = [k for k in want if have[k] != want[k]]
  if wrong:
    raise ValueError(f'Parallax head weights have other shapes: {wrong[:4]}')
  return digest


def load_head(head_dir=HEAD_DIR):
  """comma's ParallaxRunner on the V4 head: the packaged weights, or the override in head_dir when both of its files exist.
  An override that does not validate raises (the caller then does not arm Parallax): it never silently becomes the packaged
  head. The Model-Y-only fits of parallax-v3 (LongFit / LateralFit) are not part of this fork and are never loaded."""
  from openpilot.selfdrive.modeld.parallax.context.v4 import V4Context
  from openpilot.selfdrive.modeld.parallax.heads import v4 as v4_module
  from openpilot.selfdrive.modeld.parallax.heads.v4 import V4Head
  from openpilot.selfdrive.modeld.parallax.runner import ParallaxRunner
  package = head_package(head_dir)
  name = v4_module.NAME
  try:
    if package is None:
      v4_module.use_package(v4_module.PACKAGE_WEIGHTS, v4_module.PACKAGE_MANIFEST)
    else:
      digest = validate_head(*package)
      v4_module.use_package(*package)
      name = f'custom {digest[:8]}'
    runner = ParallaxRunner(context=V4Context(max_bridge=MAX_BRIDGE), heads=V4Head())
  except Exception:
    v4_module.use_package(v4_module.PACKAGE_WEIGHTS, v4_module.PACKAGE_MANIFEST)
    raise
  runner.heads.name = name
  return runner


def cut_side(strips, rpy, buf):
  """The wide camera's two side strips of one frame (parallax-v3 modeld.prepare_side): strips = vision.side.SideStrips."""
  strips.calibrate(rpy)
  luma = np.frombuffer(buf.data, dtype=np.uint8, count=buf.stride * buf.height).reshape(buf.height, buf.stride)
  return strips.extract(luma[:, :buf.width])


def failure_reason(error: Exception) -> Reason:
  text = str(error)
  return Reason.NON_FINITE if isinstance(error, ValueError) and ('Invalid prediction' in text or 'Nonfinite' in text) else Reason.EXCEPTION


class HeadSession:
  """One head stream, driven as parallax-v3's modeld drives a head whose context has EARLY (V4)."""

  def __init__(self, runner):
    self.runner = runner
    self.early = (False, None)

  @property
  def name(self) -> str:
    return self.runner.heads.name

  def reset(self) -> None:
    self.runner.reset()
    self.early = (False, None)

  def continuity(self, frame: Frame) -> bool:
    """Before a frame: a gap the context cannot bridge starts the head over. False for a frame it cannot take at all."""
    self.runner.context.rhd = frame.rhd
    try:
      if self.runner.context.discontinuous(int(frame.frame_id), int(frame.timestamp_eof)):
        self.runner.reset()
    except ValueError:
      self.runner.reset()
      return False
    return True

  def prepare_side(self, frame_id: int, cut, encode: bool) -> None:
    self.runner.prepare_side(frame_id, cut, encode=encode)

  def begin(self, frame: Frame, valid: bool, audio=None) -> None:
    """parallax_begin: this frame's forecast from the car state and the history, before its Big row exists. Raises what the
    runner raises (the runner has reset itself)."""
    self.early = (False, None)
    if not (valid and math.isfinite(frame.v_ego) and math.isfinite(frame.curvature)):
      return
    speed = max(0., frame.v_ego)   # small negative speeds when stopped or rolling back
    try:
      self.runner.set_blindspot(frame.left_blindspot, frame.right_blindspot)
      forecast = self.runner.begin(int(frame.frame_id), int(frame.timestamp_eof), speed, float(frame.curvature),
                                   bool(frame.left_blinker), bool(frame.right_blinker), audio=audio)
    except Exception:
      self.runner.reset()
      raise
    self.early = (True, forecast)

  def finish(self, row, valid: bool) -> bool:
    """parallax_step for an early head, then parallax_hold: add the frame's Big row (or mark the frame missing) and keep or
    give up the command. True while the head drives. Raises what the runner raises, after giving up the command."""
    begun, forecast = self.early
    self.early = (False, None)
    result = None
    if begun:
      try:
        if valid and row is not None:
          self.runner.finish(row)
          result = forecast
        elif self.runner.context.last_inputs is None:
          self.runner.reset()   # no Big row yet to hold for a frame without one: start over
        else:
          # no Big row for this frame: it is held as a skipped frame and its forecast is not used
          self.runner.finish_missing()
      except Exception:
        self.runner.reset()
        self.hold(None, 0)
        raise
    return self.hold(result)

  def hold(self, result, frames: int = HOLD_FRAMES) -> bool:
    """Keep this frame's forecast as the head's command, or hold its last one through a short skip (parallax_hold)."""
    runner = self.runner
    if result is not None:
      runner.last_action, runner.last_plan, runner.held = result.as_action(), result.ui_plan(), 0
      runner.last_distance_plan, runner.last_requests, runner.last_reverse = result.ui_distance_plan(), result.blinker, result.reverse
      runner.last_scene = result.scene
    elif runner.last_action is not None and runner.held < frames:
      runner.held += 1
    else:
      runner.last_action = runner.last_plan = runner.last_distance_plan = runner.last_requests = runner.last_reverse = None
      runner.last_scene = None
    return runner.last_action is not None

  def action(self) -> dict | None:
    """The head's command (desiredAcceleration, desiredCurvature, shouldStop), or None when it has none."""
    return self.runner.last_action

  def requests(self):
    """(left, right) blinker probabilities at BLINKER_T, or None."""
    probs = self.runner.last_requests
    if probs is None:
      return None
    left, right = np.asarray(probs, dtype=float).T.tolist()
    return tuple(left), tuple(right)


class ParallaxDrive:
  """modeld's Parallax object for one drive. big: a parallax_big.BigClient (or anything with its poll_ready / submit /
  collect / close). clock: the clock of the `received` times modeld passes to start_frame."""

  def __init__(self, big, runner, *, clock=time.perf_counter, log=None):
    self.big = big
    self.session = HeadSession(runner)
    self.clock = clock
    self.log = log
    self.state, self.reason = State.LOADING, Reason.NONE
    self.frame: Frame | None = None
    self.received = 0.
    self.stepping = False          # the Big process is ready and this frame is given to the head
    self.drives = False
    self.episode = Reason.NONE     # why the head gave up its command, until it drives again
    self.incident_times: deque[float] = deque()
    self.incidents = 0
    self.late: deque[bool] = deque(maxlen=LATE_WINDOW)
    # s after a frame's receipt: when it was handed to Big, and when Big's answer for it was read (the last 2 s of each)
    self.handed: deque[float] = deque(maxlen=40)
    self.answered: deque[float] = deque(maxlen=40)
    self.asked: deque[float] = deque(maxlen=40)      # when modeld came to ask for Big's answer
    self.missing_run = 0           # frames in a row the head began without getting Big's row
    self.big_ms = 0.
    self.frame_error: Reason | None = None
    self.logged: dict[str, float] = {}
    self.submitted = self.waited = False

  # ---- logging -------------------------------------------------------------------------------------------------------------
  def _log(self, kind: str, message: str, *, exception: bool = False, always: bool = False) -> None:
    now = self.clock()
    if not always and now - self.logged.get(kind, -math.inf) < LOG_EVERY:
      return
    self.logged[kind] = now
    if self.log is not None:
      (self.log.exception if exception else self.log.warning)(message)

  # ---- failure rules -------------------------------------------------------------------------------------------------------
  def disable(self, reason: Reason, note: str = '') -> None:
    """Off for the rest of the drive: the Big process is closed and the head is never stepped again."""
    if self.state == State.DISABLED:
      return
    self._log('disable', f'Parallax off for the rest of the drive: {reason.name} {note}'.rstrip() + self.timing_note(), always=True)
    self.state, self.reason, self.drives, self.stepping = State.DISABLED, reason, False, False
    try:
      self.session.reset()
      self.session.hold(None, 0)
    except Exception:
      pass
    try:
      self.big.close()
    except Exception:
      pass

  def incident(self, reason: Reason) -> None:
    now = self.clock()
    self.incidents += 1
    self.episode = reason
    self.incident_times.append(now)
    while self.incident_times and now - self.incident_times[0] > INCIDENT_WINDOW:
      self.incident_times.popleft()
    self._log('incident', f'Parallax incident {self.incidents}: {reason.name}{self.timing_note()}', always=True)
    if len(self.incident_times) >= MAX_INCIDENTS:
      self.disable(Reason.PERSISTENT, f'({len(self.incident_times)} incidents in {INCIDENT_WINDOW:.0f} s, last {reason.name})')

  def timing_note(self) -> str:
    """For the log: when the last frames reached Big and when its answers came back, in ms after the frame's receipt."""
    def middle(values):
      ordered = sorted(values)
      return ordered[len(ordered) // 2]
    parts = []
    if self.handed:
      parts.append(f'frame to Big +{middle(self.handed) * 1e3:.1f} ms')
    if self.asked:
      parts.append(f'modeld asked at +{middle(self.asked) * 1e3:.1f} ms (earliest +{min(self.asked) * 1e3:.1f})')
    try:
      took = self.big.timing() if hasattr(self.big, 'timing') else None
    except Exception:
      took = None
    if took:
      parts.append(f"Big ran {took['run']:.1f} ms (most {took['run_max']:.1f}) and had its answer ready {took['ready']:.1f} ms after "
                   f"it got the frame (most {took['ready_max']:.1f}), over {took['n']} answers")
    if self.answered:
      parts.append(f'answers +{middle(self.answered) * 1e3:.1f} ms (latest +{max(self.answered) * 1e3:.1f})')
    parts.append(f'{sum(self.late)} of the last {len(self.late)} frames without one by +{ANSWER_BUDGET * 1e3:.1f} ms')
    return ' [' + ', '.join(parts) + ']'

  # ---- the frame -----------------------------------------------------------------------------------------------------------
  def start_frame(self, frame: Frame, received: float, narrow, wide, tfm, desire, traffic_convention, action_t,
                  dropped_frames: int = 0) -> None:
    """Before modeld's own model runs. narrow / wide: the two camera buffers; tfm [2, 3, 3]: their warp transforms; desire:
    lane changes only, not edge-detected; action_t: parallax-v3's [lateral, longitudinal] action times."""
    self.frame, self.received = frame, received
    self.frame_error, self.big_ms, self.stepping, self.waited = None, 0., False, False
    if self.state == State.DISABLED:
      return
    try:
      ready = self.big.poll_ready()
    except Exception as e:
      reason = getattr(e, 'reason', None)
      self.disable(Reason(reason) if reason in tuple(Reason) else Reason.LOAD_FAILED, str(e))
      return
    if not ready:
      self.state, self.reason = State.LOADING, Reason.NONE
      return
    # camera frames modeld itself dropped while Parallax runs count as late frames: Parallax must not cost the normal path
    for _ in range(min(int(dropped_frames), LATE_WINDOW)):
      self.late.append(True)
    self.stepping = self.session.continuity(frame)
    try:
      self.submitted = self.big.submit(frame.frame_id, narrow, wide, tfm, desire, traffic_convention, action_t)
    except Exception as e:
      self.disable(Reason.WORKER_DIED, str(e))
    else:
      self.handed.append(self.clock() - received)

  def in_wait(self, side=None, audio=None) -> None:
    """While modeld's own model runs. side: a callable returning this frame's side strips [2, 80, 80] (cut_side), or None
    without a paired wide camera frame. A failed or slow cut only leaves this frame without side tokens."""
    if not self.stepping or self.state == State.DISABLED or self.waited:
      return
    self.waited = True
    frame = self.frame
    if side is not None and getattr(self.session.runner.heads, 'side', None) is not None:
      start = self.clock()
      try:
        cut = side()
        self.session.prepare_side(frame.frame_id, cut, encode=self.clock() - start < SIDE_CUT_LIMIT)
      except Exception:
        self._log('side', 'Parallax side strips failed', exception=True)
    try:
      self.session.begin(frame, frame.valid, audio)
    except Exception as e:
      self.frame_error = failure_reason(e)
      self._log('begin', 'Parallax head forecast failed', exception=True)

  def finish(self) -> bool:
    """After modeld's own model: Big's row, the head's context, and who drives this frame. True when the head drives."""
    if self.state == State.DISABLED:
      return False
    if not self.stepping:
      self.drives = False
      if self.state != State.LOADING:
        self._settle(drove=self.drives_before(), lost=Reason.INPUTS)
      return False
    self.in_wait()   # a model that never called the wait hook: the forecast is made here
    frame = self.frame
    drove = self.drives_before()
    row, late = None, False
    # only a frame the head began needs Big's row: wait for it until the budget ends. Any other answer is just taken if there
    need = self.session.early[0]
    if need:
      self.asked.append(self.clock() - self.received)
    try:
      answer = self.big.collect(frame.frame_id, self.received + ANSWER_BUDGET - self.clock() if need else 0.)
    except Exception as e:
      self.disable(Reason.WORKER_DIED, str(e))
      return False
    if answer is None:
      late = need
    else:
      self.answered.append(self.clock() - self.received)
      row, self.big_ms, status = answer
      if status != 0:
        row = None
        self.session.reset()
        self.frame_error = self.frame_error or Reason.NON_FINITE
    if need:
      self.late.append(late)
      self.missing_run = self.missing_run + 1 if row is None else 0
    try:
      self.drives = self.session.finish(row, frame.valid)
    except Exception as e:
      self.drives = False
      self.frame_error = self.frame_error or failure_reason(e)
      self._log('finish', 'Parallax frame rejected', exception=True)
    action = self.session.action()
    if self.drives and not (action is not None and math.isfinite(action['desiredAcceleration']) and
                            math.isfinite(action['desiredCurvature'])):
      self.session.reset()
      self.session.hold(None, 0)
      self.drives = False
      self.frame_error = self.frame_error or Reason.NON_FINITE
    if self.missing_run > MAX_BRIDGE and not self.drives:
      # more frames in a row without Big's row than the context bridges: the head starts over when the rows come back
      self.missing_run = 0
      self.session.reset()
    if sum(self.late) > MAX_LATE:
      # too many frames without Big's row: the head would mostly read held inputs. One incident, and it starts over
      self.late.clear()
      self.session.reset()
      self.session.hold(None, 0)
      self.drives = False
      self.frame_error = self.frame_error or Reason.TIMING
    self._settle(drove, lost=Reason.TIMING if late else Reason.INPUTS, bridging=late or not frame.valid)
    return self.drives

  def drives_before(self) -> bool:
    return self.state == State.ACTIVE

  def _settle(self, drove: bool, lost: Reason, bridging: bool = False) -> None:
    """This frame's state, and the incident when the head raised or gave up a command it had."""
    if self.frame_error is not None:
      self.incident(self.frame_error)
    elif drove and not self.drives:
      self.incident(lost)
    if self.state == State.DISABLED:
      return
    if self.drives:
      if not drove:   # the head takes over: say when its frames reach Big and come back, at most once per LOG_EVERY
        self._log('driving', f'Parallax head driving{self.timing_note()}')
      self.episode = Reason.NONE
      self.state, self.reason = State.ACTIVE, (lost if bridging else Reason.NONE)
    elif self.episode != Reason.NONE:
      self.state, self.reason = State.FALLBACK, self.episode
    else:
      self.state, self.reason = State.WARMUP, (Reason.NONE if self.frame is not None and self.frame.valid else Reason.INPUTS)

  def command(self) -> dict | None:
    """The head's action for modelV2 this frame, or None: the StarPilot model's action stays."""
    return self.session.action() if self.drives and self.state == State.ACTIVE else None

  def unpublished(self) -> None:
    """modeld could not encode this frame's status, so it published the StarPilot model's action: the head did not drive."""
    if self.drives:
      self.drives = False
      self.incident(Reason.UNPUBLISHED)
      if self.state != State.DISABLED:
        self.state, self.reason = State.FALLBACK, Reason.UNPUBLISHED

  def status(self, model_action) -> Status:
    """model_action: the StarPilot model's own action of this frame (desiredCurvature, desiredAcceleration, shouldStop)."""
    action = self.session.action() if self.state != State.DISABLED else None
    requests = self.session.requests() if action is not None else None
    def finite(value):
      return float(value) if math.isfinite(value) else 0.
    return Status(
      state=self.state, reason=self.reason, drives=bool(self.drives and self.state == State.ACTIVE), head_name=self.session.name[:24],
      head_valid=action is not None,
      head_curvature=finite(action['desiredCurvature']) if action is not None else 0.,
      head_acceleration=finite(action['desiredAcceleration']) if action is not None else 0.,
      head_should_stop=bool(action['shouldStop']) if action is not None else False,
      model_curvature=finite(model_action.desiredCurvature), model_acceleration=finite(model_action.desiredAcceleration),
      model_should_stop=bool(model_action.shouldStop),
      request_t=BLINKER_T if requests is not None else (),
      left_blinker_probs=requests[0] if requests is not None else (),
      right_blinker_probs=requests[1] if requests is not None else (),
      big_millis=finite(self.big_ms), incidents=min(self.incidents, 2**16 - 1))

  def close(self) -> None:
    try:
      self.big.close()
    except Exception:
      pass
