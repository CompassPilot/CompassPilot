"""Parallax Driving in modeld (Rivian-FSD): comma's tapped Big graph as the driving model, with comma's V4 head on it.

This is the arrangement StarPilot runs its own Chestnut model in: one model drives, the small model stands by. When
Parallax is armed (parallax_gate), a drive goes through these phases:

  LOAD    the Big process (parallax_big) loads on the Chestnut, an ordinary process on the load core. modeld runs its small
          model exactly as without Parallax.
  WARM    Big is ready. The small model still drives; every frame is also handed to Big, without waiting for the answer,
          until Big has answered PREWARM_FRAMES frames: its history is full before it steers anything.
  DRIVE   modeld stops running the small model. Each frame goes to Big first thing; modeld does the head's work while Big
          runs, then waits for Big's row (run_big, which is model.run() for modeld) and builds modelV2 from Big's own
          outputs (parallax_stock). modelV2.action is the head's command once the head has one, else Big's own action,
          which modeld treats like any model's action.
  OFF     Parallax is over for this drive: the Big process is ended and the small model drives. From DRIVE that is
          modeld's own "big model failed, fall back to small": run_big raises, modeld takes the small model from the next
          frame with an empty history, as it does for a Chestnut model.

This module is modeld's side: the head (comma's ParallaxRunner on V4Context / V4Head, driven the way parallax-v3's modeld
drives it: parallax_begin / parallax_step / parallax_hold / parallax_output, ported here as HeadSession), the per-frame order
(ParallaxDrive) and the failure rules. It imports no messaging and no tinygrad, so it runs anywhere.

Per camera frame in DRIVE, in modeld's order:
  start_frame()   the head's continuity check, then the frame goes to the Big process
  in_wait()       while Big runs: cut and encode the wide camera's side strips, then the head's whole forecast (V4 reads no
                  output of this frame's Big run: begin())
  run_big()       wait for Big's row, check it, parse Big's own outputs for modelV2
  finish()        add the row to the head's context (finish()), decide whether the head drives this frame
  command()       the head's action, or None: Big's own action stays in modelV2
  status()        the parallax_wire.Status of this frame

What ends Parallax for the drive (OFF), each with its numbers in the log (timing_note):
  the Big process dead, or answering for the wrong frame
  no answer WAIT_MAX after a frame was handed over (hung)
  a row whose stock outputs are not finite
  too slow for 20 Hz: more than MAX_SLOW of the last SLOW_WINDOW answers later than SLOW_MS, or more than MAX_DROPS camera
  frames dropped by modeld within DROP_WINDOW frames
  the placement for driving refused, the output layout unusable, or no small model standing by (Big then never drives)
  the head failing MAX_INCIDENTS times within INCIDENT_WINDOW, or a hook of ours raising

What only costs the head its command (Big's own action is published; the head warms up again):
  no command yet, or inputs missing     the head warms up (1.5 s of valid frames after a reset); not a failure
  a frame without valid inputs          the head's last command is held for at most HOLD_FRAMES frames, then given up
  an exception or a non-finite value    the head is reset and gives up its command at once
  each time the head gives up a command it had, or raises, counts as an incident
"""
from collections import deque
from dataclasses import dataclass
import math
import time

import numpy as np

from openpilot.selfdrive.modeld.parallax.vision.taps import STOCK, WIDTH
from openpilot.starpilot.car.rivian.fsd import parallax_stock
from openpilot.starpilot.car.rivian.fsd.parallax_gate import HEAD_DIR, head_package
from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason, State, Status

# ---- the judgment calls of the integration, one constant each -------------------------------------------------------------
# up to this many skipped or invalid frames in a row are bridged by the head's context (comma's PARALLAX_MAX_BRIDGE)
MAX_BRIDGE = 2
# frames the head's last command is held while a frame has no forecast (comma holds it: switching the command to another
# model and back within 100 ms jerks the wheel). 0 gives Big's own action on the first frame without a forecast.
HOLD_FRAMES = 2
# Frames Big answers before it drives. Its feature history holds 128 frames (the graph's state_feat_q, 6.4 s): with that
# many behind it, its first driving frame is not the output of an empty history. They run the way Big ran beside the small
# model on the R1T before (the load core, normal priority, 51-52 ms a frame, controlsd unaffected), so about 6.6 s.
PREWARM_FRAMES = 128
# s after a frame was handed over: no answer by then and Big is hung. Three frame periods, nearly four times the 39 ms
# Big takes: a row that late has already cost two camera frames, which the drop rule would not forgive either.
WAIT_MAX = .15
# ms from hand-over to a ready answer above which a frame cannot finish inside its 50 ms: about 1 ms passes before the
# hand-over and modeld needs about 4 ms after the row to parse it and publish. Big alone takes 39 ms (R1T: host copy 0.7,
# upload 12.0, warp 5.3, model 5.8, download 14.8); beside a running small model it took 50-57 ms, every frame.
SLOW_MS = 45.
SLOW_WINDOW = 100       # frames (5 s)
MAX_SLOW = 10           # slow answers within SLOW_WINDOW that are forgiven: at a steady 50 ms Big is off after 0.55 s
# Camera frames modeld may drop while Big drives. selfdrived soft-disables (modeldLagging) once modeld's filtered share of
# dropped frames passes 1 %, which three drops close together do; one is forgiven, a second within 6.5 s is not, so Big is
# off short of that line (the same line as Jetlink's DROP_LIMIT of 0.75 %).
DROP_WINDOW = 130       # frames (6.5 s)
MAX_DROPS = 1
# s: a side-strip cut slower than this is stored but not encoded on its frame (comma's SIDE_CUT_LIMIT)
SIDE_CUT_LIMIT = .015
INCIDENT_WINDOW = 60.   # s
MAX_INCIDENTS = 3       # incidents within INCIDENT_WINDOW that end Parallax for the rest of the drive
LOG_EVERY = 10.         # s between logged tracebacks of the same kind: one per frame would slow modeld down
TIMING_EVERY = 60.      # s between the timing lines while Big drives
TIMING_FIRST = 10.      # s after Big takes over: the first of them
BLINKER_T = (0., 2., 4., 6., 8., 10.)   # horizons of the head's blinker forecast (runner.BLINKER_T)
LOAD, WARM, DRIVE, OFF = 'load', 'warm', 'drive', 'off'


class GiveUp(RuntimeError):
  """Big cannot drive (any more). reason: a parallax_wire.Reason."""
  def __init__(self, reason: Reason, message: str):
    super().__init__(message)
    self.reason = int(reason)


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
  """modeld's Parallax object for one drive. big: a parallax_big.BigClient (or anything with its poll_ready / layout / warm /
  non_finite / busy / drain / submit / collect / drive / close). clock: the clock of the `received` times modeld passes to
  start_frame. reset_small: empties the small model's history in place (set by parallax_modeld.standby); without one Big
  never takes over, because the small model could not start cold after it."""

  def __init__(self, big, runner, *, clock=time.perf_counter, log=None, prewarm: int = PREWARM_FRAMES, reset_small=None):
    self.big = big
    self.session = HeadSession(runner)
    self.clock = clock
    self.log = log
    self.prewarm = prewarm
    self.reset_small = reset_small
    self.phase = LOAD
    self.state, self.reason = State.LOADING, Reason.NONE
    self.note = ''                 # why Parallax ended, in words
    self.slices: dict[str, slice] | None = None
    self.frame: Frame | None = None
    self.received = self.sent_at = 0.
    self.sent = False              # this frame is with Big, as the frame it drives
    self.ran = False               # modeld ran Big for this frame (run_big)
    self.row = None                # Big's row of this frame, for the head
    self.stepping = False          # this frame is given to the head
    self.drives = False
    self.episode = Reason.NONE     # why the head gave up its command, until it drives again
    self.incident_times: deque[float] = deque()
    self.incidents = 0
    self.slow: deque[bool] = deque(maxlen=SLOW_WINDOW)
    self.dropped: deque[int] = deque(maxlen=DROP_WINDOW)
    self.drive_frames = 0
    # s after a frame's receipt: when it was handed to Big, and when Big's row was in modeld (the last 2 s of each)
    self.handed: deque[float] = deque(maxlen=40)
    self.answered: deque[float] = deque(maxlen=40)
    self.big_ms = 0.
    self.frame_error: Reason | None = None
    self.logged: dict[str, float] = {}
    self.waited = False

  # ---- logging -------------------------------------------------------------------------------------------------------------
  def _log(self, kind: str, message: str, *, exception: bool = False, always: bool = False, every: float = LOG_EVERY) -> None:
    now = self.clock()
    if not always and now - self.logged.get(kind, -math.inf) < every:
      return
    self.logged[kind] = now
    if self.log is not None:
      (self.log.exception if exception else self.log.warning)(message)

  def timing_note(self) -> str:
    """For the log: when the last frames reached Big, what Big took, and when its rows were in modeld."""
    def middle(values):
      ordered = sorted(values)
      return ordered[len(ordered) // 2]
    parts = []
    if self.handed:
      parts.append(f'frame to Big +{middle(self.handed) * 1e3:.1f} ms after receipt')
    try:
      took = self.big.timing() if hasattr(self.big, 'timing') else None
    except Exception:
      took = None
    if took:
      parts.append(f"Big ran {took['run']:.1f} ms (most {took['run_max']:.1f}) and had its answer ready {took['ready']:.1f} ms after "
                   f"it got the frame (most {took['ready_max']:.1f}), over {took['n']} answers")
    if self.answered:
      parts.append(f'row in modeld +{middle(self.answered) * 1e3:.1f} ms after receipt (latest +{max(self.answered) * 1e3:.1f})')
    if self.phase == DRIVE or self.drive_frames:
      parts.append(f'{sum(self.slow)} of the last {len(self.slow)} answers later than {SLOW_MS:.0f} ms, {sum(self.dropped)} camera frames '
                   f'dropped in the last {len(self.dropped)}, {self.drive_frames} frames driven')
    return ' [' + ', '.join(parts) + ']' if parts else ''

  # ---- failure rules -------------------------------------------------------------------------------------------------------
  def disable(self, reason: Reason, note: str = '') -> None:
    """Parallax is over for this drive: the Big process is taken off its placement and ended, the head is never stepped
    again. If Big was the driving model, modeld's next model.run() raises and modeld goes back to its small model."""
    if self.phase == OFF:
      return
    was = self.phase
    self._log('disable', f'Parallax off for the rest of the drive ({was}): {reason.name} {note}'.rstrip() + self.timing_note(), always=True)
    self.phase, self.state, self.reason, self.drives, self.stepping, self.sent = OFF, State.DISABLED, reason, False, False, False
    self.note = note
    try:
      self.session.reset()
      self.session.hold(None, 0)
    except Exception:
      pass
    try:
      self.big.close()
    except Exception:
      pass

  def _give_up(self, error: Exception, default: Reason) -> None:
    reason = getattr(error, 'reason', None)
    self.disable(Reason(reason) if reason in tuple(Reason) else default, str(error))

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

  # ---- the phases ----------------------------------------------------------------------------------------------------------
  def _loaded(self) -> bool:
    """LOAD: True on the frame the Big process is ready and its output layout is one modeld can publish from."""
    if not self.big.poll_ready():
      return False
    try:
      self.slices = parallax_stock.check_layout(self.big.layout)
    except ValueError as e:
      raise GiveUp(Reason.LOAD_FAILED, str(e)) from None
    self.phase = WARM
    self._log('ready', f'Parallax: Big is ready; it drives after {self.prewarm} answered frames', always=True)
    return True

  def _warmed(self) -> tuple[bool, bool]:
    """WARM: (Big may take over on this frame, this frame still goes to it for its history)."""
    self.big.drain()
    self.big.free()   # raises when a frame it was sent has had no answer for HUNG_TIMEOUT
    if self.big.non_finite:
      raise GiveUp(Reason.NON_FINITE, 'Big gave a row with non-finite stock outputs before it drove')
    enough = self.big.warm >= self.prewarm
    # with enough frames behind it nothing more is sent, so Big is idle when it is moved and gets its first driving frame
    return enough and not self.big.busy, not enough

  def _take_over(self) -> None:
    """WARM -> DRIVE, on modeld's thread at the start of a frame: Big, which is idle, gets the placement it drives with.
    A placement that is refused leaves the small model driving, untouched."""
    if self.reset_small is None:
      raise GiveUp(Reason.LOAD_FAILED, 'no small model stands by with an empty history')
    before = self.timing_note()   # what its frames took beside the running small model
    placed, how = self.big.drive()
    if not placed:
      raise GiveUp(Reason.LOAD_FAILED, f'Big could not be placed to drive: {how}')
    self.phase, self.state, self.reason = DRIVE, State.WARMUP, Reason.NONE
    self.slow.clear()
    self.dropped.clear()
    self.logged['timing'] = self.clock() - TIMING_EVERY + TIMING_FIRST
    self._log('takeover', f'Parallax: Big drives from frame {self.frame.frame_id}, the small model stands by; Big process on {how}; '
              f'before it drove{before}', always=True)

  def _stand_by(self) -> None:
    """The small model's history is emptied once Big has its first driving frame (while Big works on it): it stands by
    cold, as modeld's standby small model does beside a Chestnut model."""
    try:
      self.reset_small()
    except Exception as e:
      raise GiveUp(Reason.LOAD_FAILED, f'the small model could not be emptied to stand by: {type(e).__name__}: {e}') from None

  # ---- the frame -----------------------------------------------------------------------------------------------------------
  def start_frame(self, frame: Frame, received: float, narrow, wide, tfm, desire, traffic_convention, action_t,
                  dropped_frames: int = 0) -> None:
    """First thing in modeld's frame. narrow / wide: the two camera buffers; tfm [2, 3, 3]: their warp transforms; desire:
    lane changes only, not edge-detected; action_t: parallax-v3's [lateral, longitudinal] action times."""
    self.frame, self.received = frame, received
    self.frame_error, self.big_ms, self.stepping, self.waited, self.sent, self.ran, self.row = None, 0., False, False, False, False, None
    if self.phase == OFF:
      return
    inputs = (frame.frame_id, narrow, wide, tfm, desire, traffic_convention, action_t)
    try:
      if self.phase == LOAD and not self._loaded():
        return
      taking_over = self.phase == WARM
      if taking_over:
        take_over, feed = self._warmed()
        if not take_over:
          if feed:
            self.big.submit(*inputs)   # not waited for: a later frame takes its answer
          return
        self._take_over()
      else:
        self.dropped.append(min(int(dropped_frames), DROP_WINDOW))
        if sum(self.dropped) > MAX_DROPS:
          raise GiveUp(Reason.TIMING, f'modeld dropped {sum(self.dropped)} camera frames within {len(self.dropped)} frames while Big drove')
      self.stepping = self.session.continuity(frame)
      if not self.big.submit(*inputs):
        raise GiveUp(Reason.WORKER_DIED, f'Big still holds earlier frames at frame {frame.frame_id}')
      self.sent, self.sent_at = True, self.clock()
      self.handed.append(self.sent_at - received)
      if taking_over:
        self._stand_by()
    except Exception as e:
      self._give_up(e, Reason.LOAD_FAILED if self.phase == LOAD else Reason.WORKER_DIED)

  def in_wait(self, side=None, audio=None) -> None:
    """While Big runs. side: a callable returning this frame's side strips [2, 80, 80] (cut_side), or None without a paired
    wide camera frame. A failed or slow cut only leaves this frame without side tokens."""
    if not self.stepping or self.phase != DRIVE or self.waited:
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

  def run_big(self, after_enqueue=None) -> dict:
    """model.run() while Big drives: modeld's work for the wait (after_enqueue, which holds the head's forecast), then the
    wait for Big's row. Returns Big's own outputs, parsed for modelV2. Raises when Big cannot give this frame: Parallax is
    then off, and modeld falls back to its small model the way it does for a Chestnut model."""
    try:
      if self.phase != DRIVE or not self.sent:
        raise GiveUp(self.reason if self.reason != Reason.NONE else Reason.WORKER_DIED,
                     f'Parallax Big does not drive this frame: {self.reason.name} {self.note}'.rstrip())
      self.ran = True
      if after_enqueue is not None:
        after_enqueue()
      if self.phase != DRIVE:   # a hook of ours failed in the wait
        raise GiveUp(self.reason, f'Parallax ended during the frame: {self.reason.name} {self.note}'.rstrip())
      frame_id = self.frame.frame_id
      answer = self.big.collect(frame_id, self.sent_at + WAIT_MAX - self.clock())
      if answer is None:
        raise GiveUp(Reason.WORKER_DIED, f'Big gave no answer for frame {frame_id} within {WAIT_MAX * 1e3:.0f} ms')
      row, self.big_ms, status, ready_ms = answer
      self.answered.append(self.clock() - self.received)
      self.drive_frames += 1
      if status != 0 or row.shape != (WIDTH,) or not np.isfinite(row[:STOCK]).all():
        raise GiveUp(Reason.NON_FINITE, f'Big\'s stock outputs of frame {frame_id} are not finite')
      self.slow.append(ready_ms > SLOW_MS)
      if sum(self.slow) > MAX_SLOW:
        raise GiveUp(Reason.TIMING, f'{sum(self.slow)} of the last {len(self.slow)} answers came later than {SLOW_MS:.0f} ms after the '
                     f'hand-over (this one {ready_ms:.1f} ms)')
      outputs = parallax_stock.parse(row, self.slices)
      self.row = row
      self._log('timing', f'Parallax timing{self.timing_note()}', every=TIMING_EVERY)
      return outputs
    except Exception as e:
      self._give_up(e, Reason.WORKER_DIED if hasattr(e, 'reason') else Reason.EXCEPTION)
      raise

  def finish(self) -> bool:
    """After the model ran: Big's row goes into the head's context, and who drives this frame. True when the head drives."""
    if self.phase != DRIVE:
      self.drives = False
      return False
    if not self.ran:
      # Big has the frame but modeld ran another model: the two no longer agree on who drives
      self.disable(Reason.EXCEPTION, 'modeld did not run Big on a frame Big drives')
      return False
    if not self.stepping:
      drove, self.drives = self.drives_before(), False
      self._settle(drove, lost=Reason.INPUTS)
      return False
    self.in_wait()   # a model that never called the wait hook: the forecast is made here
    frame = self.frame
    drove = self.drives_before()
    row, self.row = self.row, None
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
    self._settle(drove, lost=Reason.INPUTS, bridging=not frame.valid)
    return self.drives

  def drives_before(self) -> bool:
    return self.state == State.ACTIVE

  def _settle(self, drove: bool, lost: Reason, bridging: bool = False) -> None:
    """This frame's state, and the incident when the head raised or gave up a command it had."""
    if self.frame_error is not None:
      self.incident(self.frame_error)
    elif drove and not self.drives:
      self.incident(lost)
    if self.phase != DRIVE:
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
    """The head's action for modelV2 this frame, or None: the driving model's own action stays."""
    return self.session.action() if self.drives and self.state == State.ACTIVE else None

  def unpublished(self) -> None:
    """modeld could not encode this frame's status, so it published the model's own action: the head did not drive."""
    if self.drives:
      self.drives = False
      self.incident(Reason.UNPUBLISHED)
      if self.phase == DRIVE:
        self.state, self.reason = State.FALLBACK, Reason.UNPUBLISHED

  def status(self, model_action) -> Status:
    """model_action: the driving model's own action of this frame (desiredCurvature, desiredAcceleration, shouldStop): the
    small model's while it drives, Big's while Big does."""
    action = self.session.action() if self.phase == DRIVE else None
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
