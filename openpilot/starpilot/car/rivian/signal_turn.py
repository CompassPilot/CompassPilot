"""Signalled low-speed turns on the Rivian Extreme harness.

Ported from evpilotgo/openpilot `dev` (e6f0598f, 2026-12-11):
`selfdrive/controls/lib/desire_helper.py` (turn desire re-pulse, started latch, cooldown) and
`sunnypilot/selfdrive/controls/lib/lane_turn_gain.py` (follow the model's planned path in the turn).
Only runs where StarPilot already sends a turn desire: Automatic Turn Initiation on, one blinker,
openpilot steering.

TurnPulse (modeld). The model only reacts to the rising edge of a turn desire and forgets it about
6.5 s later, so a turn signalled early (approaching, waiting at a light) is gone before the truck turns.
Until the truck has actually started turning, the desire is dropped for one model frame every
TURN_REPULSE_INTERVAL frames so the next frame is a fresh edge. A pulse once the turn has started reads
as a request for another turn (evpilotgo route 0000009c: phantom turns), so pulses stop for good once
the heading has turned TURN_STARTED_HEADING toward the signal or the wheel passed TURN_STARTED_ANGLE,
and never fire with the wheel past TURN_REPULSE_MAX_ANGLE. After a completed turn, a blinker that comes
back on within TURN_COOLDOWN gets no turn desire for that whole blinker episode (evpilotgo route
00000057: blinker back on 1.5 s after a right turn sent the truck toward the next side street).

TurnFollow (controlsd). The model's steering request lags its own planned path in turns (evpilotgo
route 0000009e: action 0.003-0.025 1/m while the plan 1 s ahead was 0.036-0.076 and the driver steered
0.110-0.163). While the turn is signalled, steer toward the plan's curvature TURN_PLAN_LEAD ahead when
it bends further toward the signalled side than the request:
- only plans bending more than TURN_PLAN_MIN_CURVATURE toward the signal, never past
  TURN_PLAN_MAX_CURVATURE, never loosening the request;
- full up to TURN_PLAN_SPEED_BP[0], none from TURN_PLAN_SPEED_BP[1];
- blended in and out over 0.5 s; the plan curvature is low-passed (raw it jitters ~3x the request);
- right turns at most TURN_RIGHT_MAX_RATIO x the request (but always up to TURN_RIGHT_MIN_CAP):
  right turns at 1.5-1.9x the model clipped the curb with the rear wheels tracking inside;
- only on the way in: once the request unwinds below TURN_EXIT_FRACTION of its peak, following fades
  out (otherwise the wheel held ~-250 deg after a right turn);
- 0.3 s lead: 0.7 s turned in too early.
Two changes after the owner's R1T let the truck finish turns hands-off (2026-12-21, route 00000091):
- the request also dips when following already supplies the steering. At 686-688 s the request fell
  from 0.041 to 0.030 while the plan rose to 0.086 and the command to 0.073; the dip ended following,
  the command fell to 0.030 in 0.2 s and the wheel went from -218 to -97 deg in 0.4 s, mid-turn. So
  following now ends only when the request has unwound AND the plan itself (raw, not low-passed)
  bends less than TURN_EXIT_FRACTION of the strongest steering so far, or once the request is under
  TURN_EXIT_FRACTION_FINAL of its peak whatever the plan says (so the wheel is not held after a turn);
- whatever ends or shrinks the added steering (the exit, the blinker, speed, the right-turn cap), it
  is taken away no faster than TURN_RELEASE_RATE, about 120 deg/s of wheel, instead of in one step.
The R1T rear-axle widening and clip_curvature still apply after this, and the car's angle envelope
after that. Curvature sign is the model's: positive = right.

TurnHold (controlsd, Rivian Enhanced Turns toggle, default off). The owner's R1T drives (2026-12,
routes 00000082-0000008d, 55 tight turns) show two things. In turns the truck started by itself in
angle mode, the driver pushed the wheel back out and turned in 0.5-1.2 s later (0000008a--5,
00000082--78, 00000086--69). And below ~8 mph the model's planned line runs inside the driver's:
about 0.5 m at 9 m and 0.8 m at 12 m on right turns, more on left turns, which is a curvature
difference of about 0.012 1/m. So once the model's plan commits to the signalled turn (its heading
HOLD_AHEAD_T ahead points HOLD_ARM_HEADING toward the signal), HOLD_RIGHT / HOLD_LEFT is taken off
the request toward the turn. HOLD_RIGHT is half the measured right-turn difference and HOLD_LEFT is
1.5x HOLD_RIGHT, well under the left-turn difference: replayed over those drives the full value
started the wheel about 1 m later than the driver does in a typical turn; half starts it about
0.6 m later than today (0.2 s) in a typical right turn and 1-2.5 m later at 15-18 mph, where the
early turn-ins were.
The hold:
- the request must exceed the hold before the wheel moves, so turn-in starts later;
- it never steers away from the turn and never touches a request pointing the other way;
- it ramps in and out over HOLD_RAMP, fades out between HOLD_FADE_START and HOLD_FADE_END of truck
  heading into the turn so the second half of the turn has the model's full request, and is used
  once per blinker episode;
- it lets go if the plan drops the turn (turn driven plus turn still planned under
  HOLD_RELEASE_HEADING) or after HOLD_TIMEOUT of moving, which bounds how long a signal held
  along a curving road can hold small requests toward that side at zero.
The gap was measured with the driver steering, so the strength is a starting point for road tests.
"""
import math

import numpy as np

from openpilot.cereal import log
from openpilot.common.constants import CV
from openpilot.common.realtime import DT_CTRL, DT_MDL

from opendbc.car.rivian.values import RivianFlags

TURN_REPULSE_MAX_ANGLE = 30.                    # deg
TURN_REPULSE_INTERVAL = 60                      # model frames (3 s), well under the ~6.5 s forget time
TURN_STARTED_HEADING = math.radians(30.)        # rad toward the signal, latched until the desire ends
TURN_STARTED_ANGLE = 150.                       # deg, lining up reaches ~80; latched
TURN_COOLDOWN = 5.                              # s

TURN_MAX_SPEED = 20. * CV.MPH_TO_MS             # signalled turns, not lane changes
TURN_BLEND_RATE = 2.0                           # 1/s
TURN_PLAN_LEAD = 0.3                            # s
TURN_PLAN_MIN_CURVATURE = 0.02                  # 1/m
TURN_PLAN_MAX_CURVATURE = 0.18                  # 1/m (~5.5 m radius)
TURN_PLAN_SPEED_BP = [5.4, 8.0]                 # m/s
TURN_PLAN_SPEED_V = [1.0, 0.0]
TURN_PLAN_SMOOTH_TAU = 0.3                      # s
TURN_RIGHT_MAX_RATIO = 1.3
TURN_RIGHT_MIN_CAP = 0.08                       # 1/m
TURN_EXIT_FRACTION = 0.8
TURN_EXIT_MIN_PEAK = 0.04                       # 1/m
TURN_EXIT_FRACTION_FINAL = 0.5                  # of the request's peak: under this the turn is over whatever the plan says
TURN_EXIT_RATE = 4.0                            # 1/s
TURN_RELEASE_RATE = 0.04                        # 1/m per s the added steering is taken away at most

# Rivian Enhanced Turns: later, slightly wider turn-in (see TurnHold).
HOLD_AHEAD_T = 4.0                              # s into the model plan
HOLD_ARM_HEADING = math.radians(35.)            # plan heading toward the signal that shows a committed turn
HOLD_RIGHT = 0.006                              # 1/m taken off a right turn's request
HOLD_LEFT = 0.009                               # 1/m taken off a left turn's request
HOLD_RAMP = 0.5                                 # s to reach or release the full hold
HOLD_FADE_START = math.radians(30.)             # truck heading into the turn where the hold starts to fade
HOLD_FADE_END = math.radians(60.)               # ... and is gone
HOLD_RELEASE_HEADING = math.radians(25.)        # turn driven + turn still planned below this: the plan dropped the turn
HOLD_CONFIRM = 0.2                              # s the plan must show the turn before arming
HOLD_MIN_SPEED = 0.5                            # m/s; waiting at a light does not use up the hold
HOLD_TIMEOUT = 8.                               # s moving while armed without finishing the turn

TURN_DESIRES = (log.Desire.turnLeft, log.Desire.turnRight)


def applies(cp) -> bool:
  try:
    return bool(cp.brand == 'rivian' and int(cp.flags) & RivianFlags.ANGLE_HARNESS)
  except (AttributeError, TypeError, ValueError):
    return False


class TurnPulse:
  """Re-sends a held turn desire to the model until the truck has turned (modeld, DT_MDL)."""

  def __init__(self, steer_ratio: float, wheelbase: float):
    self.steer_ratio = max(float(steer_ratio), 1.0)
    self.wheelbase = max(float(wheelbase), 1.0)
    self.frames = 0
    self.started = False
    self.heading = 0.0
    self.cooldown = 0.0
    self.suppressed = False
    self.prev_signaling = False

  def update(self, desire, cs):
    signaling = bool(cs.leftBlinker or cs.rightBlinker)
    if signaling and not self.prev_signaling:
      # a new blinker episode: no turn desire for it if it came on right after a completed turn
      self.suppressed = self.cooldown > 0.0
    self.prev_signaling = signaling
    self.cooldown = max(0.0, self.cooldown - DT_MDL)
    if not signaling:
      self.suppressed = False

    if desire not in TURN_DESIRES or self.suppressed:
      if self.started:
        self.cooldown = TURN_COOLDOWN
      self.frames = 0
      self.started = False
      self.heading = 0.0
      return log.Desire.none if desire in TURN_DESIRES else desire

    self.frames += 1
    sign = 1. if desire == log.Desire.turnLeft else -1.  # steering angle positive = left
    angle = float(cs.steeringAngleDeg)
    v_ego = max(float(cs.vEgo), 0.0)
    yaw_rate = v_ego * math.tan(math.radians(angle) / self.steer_ratio) / self.wheelbase
    self.heading += sign * yaw_rate * DT_MDL
    if self.heading > TURN_STARTED_HEADING or abs(angle) > TURN_STARTED_ANGLE:
      self.started = True
    before_turn = not self.started and abs(angle) < TURN_REPULSE_MAX_ANGLE
    if self.frames >= TURN_REPULSE_INTERVAL and before_turn:
      self.frames = 0
      return log.Desire.none  # one-frame gap so the next frame is a fresh rising edge
    return desire


def plan_curvature(t, yaw_rate, vel_x, lead: float = TURN_PLAN_LEAD) -> float | None:
  """Curvature of the model's planned path `lead` s ahead (orientationRate.z / velocity.x, positive = right)."""
  if len(t) < 2 or len(yaw_rate) != len(t) or len(vel_x) != len(t):
    return None
  k = float(np.interp(lead, t, yaw_rate)) / max(float(np.interp(lead, t, vel_x)), 1.0)
  return k if math.isfinite(k) else None


def plan_heading(t, yaw, ahead: float = HOLD_AHEAD_T) -> float | None:
  """Heading of the model's planned path `ahead` s from now (orientation.z, positive = right)."""
  if len(t) < 2 or len(yaw) != len(t):
    return None
  heading = float(np.interp(ahead, t, yaw))
  return heading if math.isfinite(heading) else None


def turn_direction(cs, automatic_turn: bool) -> float:
  """+1 right, -1 left, 0 none: the turns StarPilot signals to the model (one blinker, slow, clear blind spot)."""
  if not automatic_turn or not math.isfinite(cs.vEgo) or cs.vEgo >= TURN_MAX_SPEED or cs.leftBlinker == cs.rightBlinker:
    return 0.0
  if cs.rightBlinker and not cs.rightBlindspot:
    return 1.0
  if cs.leftBlinker and not cs.leftBlindspot:
    return -1.0
  return 0.0


class TurnFollow:
  """Pulls a signalled turn's curvature toward the model's own plan (controlsd, DT_CTRL)."""

  def __init__(self):
    self.reset()

  def reset(self):
    self.blend = 0.0
    self.direction = 0.0
    self.plan_k = None
    self.peak = 0.0
    self.peak_out = 0.0
    self.exit = 0.0
    self.added = 0.0        # 1/m steered beyond the request, toward added_sign
    self.added_sign = 0.0
    self.last = 0.0         # last curvature returned

  def _smooth_plan(self, plan_k):
    if plan_k is None:
      return self.plan_k
    if self.plan_k is None:
      self.plan_k = plan_k
    else:
      self.plan_k += DT_CTRL / (TURN_PLAN_SMOOTH_TAU + DT_CTRL) * (plan_k - self.plan_k)
    return self.plan_k

  def update(self, curvature: float, v_ego: float, direction: float, plan_k: float | None) -> float:
    return self._release(curvature, self._follow(curvature, v_ego, direction, plan_k))

  def _release(self, curvature: float, followed: float) -> float:
    """Steering added beyond the request may grow freely but is only taken away at TURN_RELEASE_RATE."""
    if not math.isfinite(curvature) or not math.isfinite(followed):
      self.added = 0.0
      return followed
    if self.direction != 0.0 and self.direction != self.added_sign:
      # a turn to the other side starts from the request, not from the last turn's leftover
      self.added, self.added_sign = 0.0, self.direction
    wanted = max(self.added_sign * (followed - curvature), 0.0)
    # What is left over shrinks at TURN_RELEASE_RATE and never lifts the command above where it already was:
    # a request that catches up replaces it.
    leftover = min(self.added - TURN_RELEASE_RATE * DT_CTRL, self.added_sign * (self.last - curvature))
    self.added = max(wanted, leftover, 0.0)
    self.last = curvature + self.added_sign * self.added
    return self.last

  def _follow(self, curvature: float, v_ego: float, direction: float, raw_plan_k: float | None) -> float:
    plan_k = self._smooth_plan(raw_plan_k)
    if direction != 0.0 and direction != self.direction:
      self.direction = direction
      self.blend = self.peak = self.peak_out = self.exit = 0.0
    target = 1.0 if direction != 0.0 else 0.0
    step = TURN_BLEND_RATE * DT_CTRL
    self.blend = float(np.clip(target, self.blend - step, self.blend + step))
    if self.blend <= 0.0:
      self.direction = self.peak = self.peak_out = self.exit = 0.0
      return curvature

    s_action = self.direction * curvature
    self.peak = max(self.peak, s_action)
    self.peak_out = max(self.peak_out, s_action)
    # The request also dips when following already supplies the steering, so its unwinding alone does not end
    # the turn: the plan must have come down too.
    request_done = self.peak >= TURN_EXIT_MIN_PEAK and s_action < TURN_EXIT_FRACTION * self.peak
    plan_done = raw_plan_k is None or self.direction * raw_plan_k < TURN_EXIT_FRACTION * self.peak_out
    request_over = self.peak >= TURN_EXIT_MIN_PEAK and s_action < TURN_EXIT_FRACTION_FINAL * self.peak
    if self.exit > 0.0 or (request_done and plan_done) or request_over:
      self.exit = min(1.0, self.exit + TURN_EXIT_RATE * DT_CTRL)

    follow = self.blend * (1.0 - self.exit) * float(np.interp(v_ego, TURN_PLAN_SPEED_BP, TURN_PLAN_SPEED_V))
    if plan_k is not None and follow > 0.0:
      s, p = self.direction * curvature, self.direction * plan_k
      if p > TURN_PLAN_MIN_CURVATURE and p > s:
        target = min(p, max(s, TURN_PLAN_MAX_CURVATURE))
        if self.direction > 0.0:
          target = min(target, max(s, TURN_RIGHT_MAX_RATIO * s, TURN_RIGHT_MIN_CAP))
        curvature = self.direction * (s + follow * (target - s))
        self.peak_out = max(self.peak_out, self.direction * curvature)
    return curvature


class TurnHold:
  """Starts a signalled turn later and a little wider, the way the driver takes it (controlsd, DT_CTRL)."""

  def __init__(self):
    self.reset()

  def reset(self):
    self.sign = 0.0
    self.level = 0.0
    self.armed = False
    self.spent = False
    self.progress = 0.0
    self.timer = 0.0
    self.seen = 0.0
    self.lost = 0.0

  def _disarm(self, spent: bool):
    self.armed = False
    self.spent = spent
    self.seen = self.lost = 0.0

  def update(self, curvature: float, v_ego: float, direction: float, heading: float | None, measured_curvature: float) -> float:
    if direction == 0.0:
      # blinker off, too fast, or not a turn StarPilot signals: release, and allow the next episode
      self._disarm(False)
    elif direction != self.sign:
      # a new signalled side never inherits the other side's hold
      self.reset()
      self.sign = direction

    ahead = direction * heading if heading is not None and math.isfinite(heading) else 0.0
    moving = math.isfinite(v_ego) and v_ego > HOLD_MIN_SPEED
    if direction != 0.0 and not self.armed and not self.spent:
      # the plan must show the turn for HOLD_CONFIRM, not one noisy frame
      self.seen = self.seen + DT_CTRL if ahead >= HOLD_ARM_HEADING else 0.0
      if self.seen >= HOLD_CONFIRM:
        self.armed = True
        self.progress = self.timer = self.lost = 0.0

    target = 0.0
    if self.armed:
      if moving and math.isfinite(measured_curvature):
        self.progress += max(direction * measured_curvature, 0.0) * v_ego * DT_CTRL
        self.timer += DT_CTRL
      # the turn still ahead plus the part already driven; a plan that drops the turn lets go
      self.lost = self.lost + DT_CTRL if self.progress + ahead < HOLD_RELEASE_HEADING else 0.0
      if self.progress >= HOLD_FADE_END or self.timer >= HOLD_TIMEOUT:
        self._disarm(True)
      elif self.lost >= HOLD_RAMP:
        self._disarm(False)
      else:
        target = float(np.interp(self.progress, [HOLD_FADE_START, HOLD_FADE_END], [1.0, 0.0]))

    step = DT_CTRL / HOLD_RAMP
    self.level = float(np.clip(target, self.level - step, self.level + step))
    if self.level <= 0.0 or self.sign == 0.0:
      return curvature

    request = self.sign * curvature
    if not math.isfinite(request) or request <= 0.0:
      return curvature
    hold = self.level * (HOLD_RIGHT if self.sign > 0.0 else HOLD_LEFT)
    return self.sign * max(request - hold, 0.0)
