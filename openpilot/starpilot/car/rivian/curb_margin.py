"""Rivian Curb Margin: keep the truck further from the inside curb in right curves and signalled left turns.

The driving model has no vehicle-size input: it plans the line of an ordinary car. On the owner's R1T
(2026-12-21, route 0000008e, about 11:28 in) the truck steered itself at 10 mph through a left-then-right
bend around a grass island and its right side met the island's curb; drawn on the wide camera, the plan's
right body edge runs onto the curb nose, a line an ordinary car would clear by roughly 0.1 m. The body is
0.1 m wider per side than such a car and the rear wheels track further inside. Across 55 tight turns the
driver also runs 0.5-1 m outside the plan late in right turns and 1-2 m in left turns. Lane Guard does not
cover this: it is off below 8 m/s and the model's road-edge estimate was 0.8 m or more off at that curb.

With the Curb Margin toggle on (default off) the truck is moved MARGIN off the model's line, away from
the inside of the curve, and brought back when the curve is over.

Right curves, signalled or not: moved left when a right curve of at least CURVE_START is in the plan's
next CURVE_LOOKAHEAD_T or is being driven; full up to SPEED_FULL, none from SPEED_NONE (faster curves are
gentler than CURVE_START anyway, and Lane Guard works there).

Left turns, only the ones StarPilot signals to the model (left blinker, below 20 mph, Automatic Turn
Initiation): moved right the same way, and released between LEFT_FADE_START and LEFT_FADE_END of heading
turned so the truck does not finish wide in the new lane. An unsignalled left bend gets nothing: its
outside is the right-hand edge, where the model already sits closest.

Both:
- never toward the inside of the curve the truck is driving at that moment (OPPOSITE_NONE/OPPOSITE_FULL),
  so an S-bend's first half is not cut;
- never past a trusted lane line or road edge on the side it moves to: that body edge keeps LINE_GAP /
  EDGE_GAP at the checked point of the plan, which shrinks the margin, to zero if needed;
- a second-order move limited to MAX_LAT_ACCEL, MAX_LAT_JERK and MAX_CURVATURE (more in a tight turn,
  where crawl speed would otherwise make the move too slow to matter), so it is a change of lane
  position, not a swerve; paused by the driver's hands or a lane change, frozen below MIN_SPEED.
The model's plan is anchored at the truck every frame, so the shift cannot be measured against it. It is
tracked here by integrating the push that was added, and it leaks away with PULLBACK_TAU because the model
slowly steers back to its own line (at 9-20 mph it plans to keep 87% of a sideways offset after 2 s).
Curvature sign is the model's: positive = right. The shift is positive to the left.
"""
import math

import numpy as np

from openpilot.cereal import log
from openpilot.common.realtime import DT_CTRL

LaneChangeState = log.LaneChangeState

MARGIN = 0.30                        # m off the model's line
HALF_WIDTH = 2.014 / 2               # m, R1T/R1S body without mirrors
CURVE_START = 0.008                  # 1/m of curvature where the margin starts (125 m radius)
CURVE_ENGAGE = 0.012                 # 1/m the curve must reach before anything moves; then it follows down to CURVE_START
CURVE_FULL = 0.020                   # 1/m where it is full (50 m radius)
CURVE_LOOKAHEAD_T = 3.0              # s of the plan searched for the curve
CURVE_TAU = 0.3                      # s low-pass on that curvature, the plan jitters
OPPOSITE_NONE = 0.012                # 1/m: curving the other way at least this much, no shift into that curve
OPPOSITE_FULL = 0.004                # 1/m: from here down the shift is allowed in full
SPEED_FULL = 9.0                     # m/s (20 mph)
SPEED_NONE = 13.5                    # m/s (30 mph)
MIN_SPEED = 1.0                      # m/s, below it the shift is frozen
LEFT_FADE_START = math.radians(50.)  # heading turned in a signalled left turn where the margin starts to go
LEFT_FADE_END = math.radians(80.)    # ... and is gone
NATURAL_FREQ = 2.5                   # rad/s of the critically damped move
MAX_LAT_ACCEL = 0.6                  # m/s^2
MAX_LAT_JERK = 2.0                   # m/s^3
MAX_CURVATURE = 0.03                 # 1/m added at most on a gentle request ...
MAX_CURVATURE_TURN = 0.06            # ... and in a tight turn, where the wheel is already far over
TURN_CURVATURE_SHARE = 0.3           # of the request, on top of MAX_CURVATURE, up to MAX_CURVATURE_TURN
PULLBACK_TAU = 8.0                   # s, the model steering back to its own line
MIN_LINE_PROB = 0.7
MAX_LINE_STD = 0.3                   # m
MAX_EDGE_STD = 1.0                   # m
LINE_GAP = 0.25                      # m kept between the body and a trusted lane line on the side it moves to
EDGE_GAP = 0.30                      # m kept to a trusted road edge on that side
ROOM_T = 1.5                         # s into the plan where that room is measured
ROOM_MIN_X = 6.0                     # m, ... but at least this far ahead
EPS = 1e-6


def curve_ahead(t, yaw_rate, vel_x, side: float, horizon: float = CURVE_LOOKAHEAD_T) -> float:
  """Strongest curvature toward `side` (+1 right, -1 left) of the planned path within `horizon` s (1/m, >= 0)."""
  if len(t) < 2 or len(yaw_rate) != len(t) or len(vel_x) != len(t):
    return 0.0
  t, yaw_rate, vel_x = (np.asarray(a, dtype=float) for a in (t, yaw_rate, vel_x))
  near = t <= horizon
  k = side * yaw_rate[near] / np.maximum(vel_x[near], 1.0)
  k = k[np.isfinite(k)]
  return float(max(k.max(), 0.0)) if len(k) else 0.0


def room(model_v2, toward: float) -> float:
  """How far the truck may move off the plan toward `toward` (+1 right, -1 left) before its body nears a trusted line or edge (m)."""
  position = model_v2.position
  px, py, pt = position.x, position.y, position.t
  if len(px) < 2 or len(py) != len(px) or len(pt) != len(px):
    return 0.0
  x = max(float(np.interp(ROOM_T, pt, px)), ROOM_MIN_X)
  y = float(np.interp(x, px, py))
  free = math.inf
  line_idx, edge_idx = (2, 1) if toward > 0.0 else (1, 0)
  lines, probs, stds = model_v2.laneLines, model_v2.laneLineProbs, model_v2.laneLineStds
  if len(lines) == 4 and len(probs) == 4 and len(stds) == 4 and probs[line_idx] > MIN_LINE_PROB and stds[line_idx] < MAX_LINE_STD:
    free = min(free, toward * (float(np.interp(x, lines[line_idx].x, lines[line_idx].y)) - y) - HALF_WIDTH - LINE_GAP)
  edges, edge_stds = model_v2.roadEdges, model_v2.roadEdgeStds
  if len(edges) == 2 and len(edge_stds) == 2 and edge_stds[edge_idx] < MAX_EDGE_STD:
    free = min(free, toward * (float(np.interp(x, edges[edge_idx].x, edges[edge_idx].y)) - y) - HALF_WIDTH - EDGE_GAP)
  return free if not math.isnan(free) else 0.0


class CurbMargin:
  def __init__(self, dt: float = DT_CTRL):
    self.dt = dt
    self.reset()

  def reset(self):
    self.curve = 0.0        # low-passed curvature ahead toward the guarded side
    self.side = 0.0         # +1 right curve guarded, -1 signalled left turn guarded
    self.engaged = False    # the curve has reached CURVE_ENGAGE and not yet dropped under CURVE_START
    self.progress = 0.0     # rad turned in the signalled left turn
    self.shift = 0.0        # m the truck has been moved off the model's line, positive = left (estimate)
    self.rate = 0.0         # m/s of that move
    self.accel = 0.0        # m/s^2 commanded, positive = left
    self.target = 0.0       # m, positive = left
    self.curvature = 0.0    # 1/m added, negative = left
    self._frame = None      # model frame the plan was last read from (it changes at 20 Hz, this runs at 100 Hz)
    self._plan_curve = 0.0
    self._room = 0.0

  def _target(self, v_ego: float, model_v2, base_curvature: float, left_turn: bool, measured_curvature: float) -> float:
    side = -1.0 if left_turn else 1.0
    if side != self.side:
      # the other side starts from scratch; what was already moved is brought back by the controller
      self.side, self.curve, self.progress, self.engaged = side, 0.0, 0.0, False
    base = base_curvature if math.isfinite(base_curvature) else 0.0
    frame = (getattr(model_v2, 'frameId', None), side)
    if frame[0] is None or frame != self._frame:
      rate = model_v2.orientationRate
      self._plan_curve = curve_ahead(rate.t, rate.z, model_v2.velocity.x, side)
      self._room = max(room(model_v2, -side), 0.0)
      self._frame = frame
    ahead = max(self._plan_curve, side * base)
    self.curve += (ahead - self.curve) * min(self.dt / CURVE_TAU, 1.0)
    # a brief wiggle of the plan just over CURVE_START moves nothing
    self.engaged = self.curve >= CURVE_ENGAGE or (self.engaged and self.curve > CURVE_START)
    if not self.engaged:
      return 0.0
    weight = float(np.interp(self.curve, [CURVE_START, CURVE_FULL], [0.0, 1.0]))
    weight *= float(np.interp(v_ego, [SPEED_FULL, SPEED_NONE], [1.0, 0.0]))
    # not into the inside of a curve the truck is driving the other way right now
    weight *= float(np.interp(-side * base, [OPPOSITE_FULL, OPPOSITE_NONE], [1.0, 0.0]))
    if left_turn:
      if math.isfinite(measured_curvature):
        self.progress += max(-measured_curvature, 0.0) * max(v_ego, 0.0) * self.dt
      weight *= float(np.interp(self.progress, [LEFT_FADE_START, LEFT_FADE_END], [1.0, 0.0]))
    wanted = MARGIN * weight
    if wanted <= 0.0:
      return 0.0
    # a right curve moves the truck left (positive), a left turn moves it right (negative)
    return side * float(min(wanted, self._room))

  def update(self, v_ego: float, model_v2, base_curvature: float, active: bool, driver_steering: bool = False,
             left_turn: bool = False, measured_curvature: float = 0.0) -> float:
    """Curvature to add to the request (1/m, negative = left). base_curvature is the request it is added to."""
    if not active or driver_steering or not math.isfinite(v_ego):
      # Not steering, or the driver is: the shift estimate means nothing any more.
      self.reset()
      return 0.0
    if model_v2.meta.laneChangeState != LaneChangeState.off:
      self.target = 0.0
    else:
      self.target = self._target(v_ego, model_v2, base_curvature, left_turn, measured_curvature)

    if v_ego < MIN_SPEED:
      # Crawling or stopped: hold what has been done, add nothing.
      self.rate = self.accel = self.curvature = 0.0
      return 0.0

    wanted = NATURAL_FREQ ** 2 * (self.target - self.shift) - 2.0 * NATURAL_FREQ * self.rate
    wanted = float(np.clip(wanted, -MAX_LAT_ACCEL, MAX_LAT_ACCEL))
    step = MAX_LAT_JERK * self.dt
    accel = float(np.clip(wanted, self.accel - step, self.accel + step))
    # What the steering may add at this speed bounds the move actually made.
    base = abs(base_curvature) if math.isfinite(base_curvature) else 0.0
    limit = min(MAX_CURVATURE + TURN_CURVATURE_SHARE * base, MAX_CURVATURE_TURN)
    curvature = float(np.clip(-accel / (v_ego * v_ego), -limit, limit))
    self.accel = -curvature * v_ego * v_ego
    self.rate += self.accel * self.dt
    self.shift += (self.rate - self.shift / PULLBACK_TAU) * self.dt
    if self.target == 0.0 and abs(self.shift) < 0.005 and abs(self.rate) < 0.005 and abs(self.accel) < 0.01:
      self.shift = self.rate = self.accel = 0.0
      curvature = 0.0
    self.curvature = curvature if abs(curvature) > EPS else 0.0
    return self.curvature
