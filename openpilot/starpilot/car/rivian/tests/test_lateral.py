import math
from types import SimpleNamespace

import pytest

from opendbc.car.car_helpers import interfaces
from opendbc.car.structs import car
from opendbc.car.rivian.values import CAR
from openpilot.starpilot.car.rivian.lateral import (REFERENCE_WHEELBASE, RivianLateral, compensate_rear_axle_offtracking,
                                                    offtracking_length)

LateralControlMode = car.CarControl.Actuators.LateralControlMode


def _ci(candidate=CAR.RIVIAN_R1, angle_harness=False):
  fingerprint = {bus: {} for bus in range(8)}
  fingerprint[0][0x321] = 8
  if angle_harness:
    fingerprint[1][0x1310] = 8
  CI = interfaces[candidate]
  return CI(CI.get_params(candidate, fingerprint, [], False, False, False))


def _output(mode):
  return SimpleNamespace(actuatorsOutput=SimpleNamespace(lateralControlMode=mode, steeringAngleDeg=0.0))


def test_rear_axle_offtracking_leaves_straight_and_highway_alone():
  assert compensate_rear_axle_offtracking(0.0, 3.45) == 0.0
  # A 100 m highway curve changes by under 0.03%.
  highway = compensate_rear_axle_offtracking(0.01, 3.45)
  assert abs(highway - 0.01) / 0.01 < 3e-4


def test_r1t_rear_axle_tracks_like_a_reference_car():
  # Route 55-5d intersection turns: the R1T's rear axle must sit where a 2.8 m car's would.
  wheelbase = 3.45
  assert offtracking_length(wheelbase) == pytest.approx(math.sqrt(wheelbase ** 2 - REFERENCE_WHEELBASE ** 2))
  for radius in (6.0, 8.0, 12.0, 20.0):
    widened = 1.0 / compensate_rear_axle_offtracking(1.0 / radius, wheelbase)
    assert math.sqrt(widened ** 2 - wheelbase ** 2) == pytest.approx(math.sqrt(radius ** 2 - REFERENCE_WHEELBASE ** 2))
  # An 8 m turn widens about 3%, which moves the rear axle about 0.25 m off the inside.
  assert 1.0 / compensate_rear_axle_offtracking(1.0 / 8.0, wheelbase) == pytest.approx(math.sqrt(64.0 + 3.45 ** 2 - 2.8 ** 2))


def test_rear_axle_offtracking_needs_a_longer_wheelbase_than_the_reference():
  assert offtracking_length(REFERENCE_WHEELBASE) == 0.0
  assert compensate_rear_axle_offtracking(0.1, 2.7) == 0.1


def test_rear_axle_offtracking_never_tightens_and_keeps_sign():
  for kappa in (-0.16, -0.05, 0.05, 0.16):
    got = compensate_rear_axle_offtracking(kappa, 3.45)
    assert math.copysign(1.0, got) == math.copysign(1.0, kappa)
    assert abs(got) < abs(kappa)


def test_rear_axle_offtracking_is_a_noop_without_wheelbase():
  assert compensate_rear_axle_offtracking(0.1, 0.0) == 0.1
  assert compensate_rear_axle_offtracking(0.1, -1.0) == 0.1


def test_offtracking_applies_only_to_active_r1t():
  ci = _ci(CAR.RIVIAN_R1T)
  r1t = RivianLateral(ci.CP, ci, 0.01)
  assert r1t.desired_curvature(0.1, True) < 0.1
  assert r1t.desired_curvature(0.1, False) == 0.1
  ci = _ci()
  assert RivianLateral(ci.CP, ci, 0.01).desired_curvature(0.1, True) == 0.1


def test_angle_channel_is_observed_only_on_the_angle_harness():
  ci = _ci()
  base = RivianLateral(ci.CP, ci, 0.01)
  assert base.angle_controller is None
  assert not base.observe_output(True, _output(LateralControlMode.angle))

  ci = _ci(angle_harness=True)
  harness = RivianLateral(ci.CP, ci, 0.01)
  assert harness.observe_output(True, _output(LateralControlMode.angle))
  assert not harness.observe_output(True, _output(LateralControlMode.torque))
  assert not harness.observe_output(False, _output(LateralControlMode.angle))
  assert harness.steer_limited(SimpleNamespace(steeringAngleDeg=10.0), _output(LateralControlMode.torque)) is None
