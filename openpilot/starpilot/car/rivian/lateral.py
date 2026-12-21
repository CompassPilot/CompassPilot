"""Rivian lateral helpers owned by Controls.

The Extreme harness drives a hybrid EPS: the car controller selects torque or
angle each frame and reports the active channel in carOutput. While angle is
active the torque controller must not wind up, the angle controller owns the
published lateral state, and safety limiting is judged on angle. The R1T's
long wheelbase also needs its front path widened so its rear axle tracks the
model's line like a typical car's does.
"""
import math

import numpy as np

from opendbc.car.structs import car
from opendbc.car.rivian.values import CAR, RivianFlags
from openpilot.selfdrive.controls.lib.latcontrol_angle import LatControlAngle, STEER_ANGLE_SATURATION_THRESHOLD

LateralControlMode = car.CarControl.Actuators.LateralControlMode
# The driving model has no vehicle-size input; it plans the line a typical
# fleet car drives, whose rear axle offtracks for a ~2.8 m wheelbase.
REFERENCE_WHEELBASE = 2.8


def offtracking_length(wheelbase: float, reference_wheelbase: float = REFERENCE_WHEELBASE) -> float:
  return float(np.sqrt(max(wheelbase * wheelbase - reference_wheelbase * reference_wheelbase, 0.0)))


def compensate_rear_axle_offtracking(curvature: float, wheelbase: float,
                                     reference_wheelbase: float = REFERENCE_WHEELBASE) -> float:
  # Widen the front path so the rear axle tracks where a reference-wheelbase car's
  # rear axle would on the model's path: sqrt(R'^2 - L^2) = sqrt(R^2 - Lr^2)
  # => R' = sqrt(R^2 + L_eff^2), L_eff^2 = L^2 - Lr^2 => k' = k / sqrt(1 + (k L_eff)^2).
  L_eff = offtracking_length(wheelbase, reference_wheelbase)
  if L_eff <= 0.0:
    return float(curvature)
  kl = curvature * L_eff
  return float(curvature / np.sqrt(1.0 + kl * kl))


class RivianLateral:
  def __init__(self, CP, CI, dt):
    self.compensate_offtracking = CP.carFingerprint == CAR.RIVIAN_R1T
    self.wheelbase = float(CP.wheelbase)
    self.CP = CP
    self.angle_controller = LatControlAngle(CP, CI, dt) if CP.flags & RivianFlags.ANGLE_HARNESS else None
    self.angle_steering = False
    self.angle_log = None
    from openpilot.starpilot.car.rivian.signal_turn import TurnFollow, TurnHold, applies
    self.turn_follow = TurnFollow() if applies(CP) else None
    self.turn_hold = TurnHold() if applies(CP) else None
    self.enhanced_turns_enabled = False
    from openpilot.starpilot.car.rivian.curb_margin import CurbMargin
    self.curb_margin = CurbMargin(dt) if applies(CP) else None
    self.curb_margin_enabled = False
    from openpilot.starpilot.car.rivian.lane_guard import RIVIAN, LaneGuard
    self.lane_guard = LaneGuard(RIVIAN, dt) if applies(CP) else None
    self.lane_guard_enabled = False
    self._lane_guard_frame = 0
    self._params = None

  def _read_lane_guard_setting(self):
    # Galaxy toggles, read once a second so they apply without a restart.
    if self._lane_guard_frame % 100 == 0:
      try:
        if self._params is None:
          from openpilot.common.params import Params
          self._params = Params()
        self.lane_guard_enabled = bool(self._params.get_bool('RivianLaneGuard'))
        self.enhanced_turns_enabled = bool(self._params.get_bool('RivianEnhancedTurns'))
        self.curb_margin_enabled = bool(self._params.get_bool('RivianCurbMargin'))
      except Exception:
        self.lane_guard_enabled = self.enhanced_turns_enabled = self.curb_margin_enabled = False
    self._lane_guard_frame += 1

  def lane_guard_curvature(self, CS, model_v2, lat_active: bool) -> float:
    """Extra curvature that keeps the body off the lines and road edges (0 when Lane Guard is off)."""
    if self.lane_guard is None:
      return 0.0
    self._read_lane_guard_setting()
    return self.lane_guard.update(CS.vEgo, model_v2, bool(lat_active and self.lane_guard_enabled),
                                  blinker=bool(CS.leftBlinker or CS.rightBlinker), driver_steering=bool(CS.steeringPressed))

  def signal_turn(self, curvature: float, CS, model_v2, automatic_turn: bool, lat_active: bool) -> float:
    """Follow the model's own plan into a signalled low-speed turn (see signal_turn.py), then keep the Curb Margin."""
    if self.turn_follow is None:
      return curvature
    if not lat_active:
      self.turn_follow.reset()
      self.turn_hold.reset()
      self.curb_margin.reset()
      return curvature
    from openpilot.starpilot.car.rivian.signal_turn import plan_curvature, plan_heading, turn_direction
    rate = model_v2.orientationRate
    plan_k = plan_curvature(list(rate.t), list(rate.z), list(model_v2.velocity.x))
    direction = turn_direction(CS, automatic_turn)
    turned = self.turn_follow.update(curvature, CS.vEgo, direction, plan_k)
    if not self.enhanced_turns_enabled and not self.curb_margin_enabled:
      # Both Rivian turn toggles off (the default): exactly the turn above.
      self.turn_hold.reset()
      self.curb_margin.reset()
      return turned
    # Measured path curvature from the wheel angle, in the model's sign (positive = right).
    measured = -math.tan(math.radians(CS.steeringAngleDeg) / max(float(self.CP.steerRatio), 1.0)) / self.wheelbase
    if self.enhanced_turns_enabled:
      heading = None
      if direction != 0.0:
        orientation = model_v2.orientation
        heading = plan_heading(list(orientation.t), list(orientation.z))
      turned = self.turn_hold.update(turned, CS.vEgo, direction, heading, measured)
    else:
      self.turn_hold.reset()
    if not self.curb_margin_enabled:
      self.curb_margin.reset()
      return turned
    return turned + self.curb_margin.update(CS.vEgo, model_v2, turned, True, bool(CS.steeringPressed),
                                            left_turn=direction < 0.0, measured_curvature=measured)

  def desired_curvature(self, curvature: float, lat_active: bool) -> float:
    if self.compensate_offtracking and lat_active:
      return compensate_rear_axle_offtracking(curvature, self.wheelbase)
    return curvature

  def observe_output(self, lat_active: bool, car_output) -> bool:
    # Zero torque is a valid Extreme torque-mode command; only the reported channel selects angle.
    self.angle_steering = bool(self.angle_controller is not None and lat_active and
                               car_output.actuatorsOutput.lateralControlMode == LateralControlMode.angle)
    return self.angle_steering

  def update_angle(self, active, CS, VM, params, steer_limited_by_safety, desired_curvature, curvature_limited, lat_delay):
    if self.angle_controller is None:
      self.angle_log = None
      return None
    _, angle_output, angle_log = self.angle_controller.update(active, CS, VM, params, steer_limited_by_safety,
                                                              desired_curvature, curvature_limited, lat_delay)
    if self.angle_steering:
      self.angle_log = angle_log
    else:
      self.angle_log = None
      self.angle_controller.reset()
    return float(angle_output)

  def steer_limited(self, actuators, car_output) -> bool | None:
    if not self.angle_steering:
      return None
    return abs(actuators.steeringAngleDeg - car_output.actuatorsOutput.steeringAngleDeg) > STEER_ANGLE_SATURATION_THRESHOLD
