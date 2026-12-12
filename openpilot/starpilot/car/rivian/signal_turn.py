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
The R1T rear-axle widening and clip_curvature still apply after this, and the car's angle envelope
after that. Curvature sign is the model's: positive = right.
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
TURN_EXIT_RATE = 4.0                            # 1/s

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
    self.exit = 0.0

  def _smooth_plan(self, plan_k):
    if plan_k is None:
      return self.plan_k
    if self.plan_k is None:
      self.plan_k = plan_k
    else:
      self.plan_k += DT_CTRL / (TURN_PLAN_SMOOTH_TAU + DT_CTRL) * (plan_k - self.plan_k)
    return self.plan_k

  def update(self, curvature: float, v_ego: float, direction: float, plan_k: float | None) -> float:
    plan_k = self._smooth_plan(plan_k)
    if direction != 0.0 and direction != self.direction:
      self.direction = direction
      self.blend = self.peak = self.exit = 0.0
    target = 1.0 if direction != 0.0 else 0.0
    step = TURN_BLEND_RATE * DT_CTRL
    self.blend = float(np.clip(target, self.blend - step, self.blend + step))
    if self.blend <= 0.0:
      self.direction = self.peak = self.exit = 0.0
      return curvature

    s_action = self.direction * curvature
    self.peak = max(self.peak, s_action)
    if self.exit > 0.0 or (self.peak >= TURN_EXIT_MIN_PEAK and s_action < TURN_EXIT_FRACTION * self.peak):
      self.exit = min(1.0, self.exit + TURN_EXIT_RATE * DT_CTRL)

    follow = self.blend * (1.0 - self.exit) * float(np.interp(v_ego, TURN_PLAN_SPEED_BP, TURN_PLAN_SPEED_V))
    if plan_k is not None and follow > 0.0:
      s, p = self.direction * curvature, self.direction * plan_k
      if p > TURN_PLAN_MIN_CURVATURE and p > s:
        target = min(p, max(s, TURN_PLAN_MAX_CURVATURE))
        if self.direction > 0.0:
          target = min(target, max(s, TURN_RIGHT_MAX_RATIO * s, TURN_RIGHT_MIN_CAP))
        curvature = self.direction * (s + follow * (target - s))
    return curvature
