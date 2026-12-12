"""Signalled low-speed turns on the Rivian Extreme harness (ported from evpilotgo dev e6f0598f)."""
from types import SimpleNamespace

import pytest

from opendbc.car.rivian.values import RivianFlags
from openpilot.cereal import log
from openpilot.starpilot.car.rivian import signal_turn as st

LEFT, RIGHT, NONE = log.Desire.turnLeft, log.Desire.turnRight, log.Desire.none
MPH = 0.44704


def cs(v=5.0, angle=0.0, left=False, right=False, lbs=False, rbs=False):
  return SimpleNamespace(vEgo=v, steeringAngleDeg=angle, leftBlinker=left, rightBlinker=right,
                         leftBlindspot=lbs, rightBlindspot=rbs)


@pytest.mark.parametrize('brand,flags,expected', [
  ('rivian', RivianFlags.ANGLE_HARNESS | RivianFlags.LONGITUDINAL_HARNESS, True),
  ('rivian', RivianFlags.ANGLE_HARNESS, True),
  ('rivian', 0, False),
  ('ford', RivianFlags.ANGLE_HARNESS, False),
])
def test_only_the_rivian_angle_harness(brand, flags, expected):
  assert st.applies(SimpleNamespace(brand=brand, flags=flags)) == expected


class TestTurnPulse:
  def test_held_desire_is_resent_until_the_turn_starts(self):
    p = st.TurnPulse(15.2, 3.45)
    out = [p.update(LEFT, cs(left=True)) for _ in range(3 * st.TURN_REPULSE_INTERVAL)]
    gaps = [i for i, d in enumerate(out) if d == NONE]
    assert gaps == [st.TURN_REPULSE_INTERVAL - 1, 2 * st.TURN_REPULSE_INTERVAL - 1, 3 * st.TURN_REPULSE_INTERVAL - 1]
    assert all(d == LEFT for i, d in enumerate(out) if i not in gaps)

  def test_no_pulse_with_the_wheel_turned_or_once_the_turn_has_started(self):
    p = st.TurnPulse(15.2, 3.45)
    assert all(p.update(RIGHT, cs(right=True, angle=-45.)) == RIGHT for _ in range(2 * st.TURN_REPULSE_INTERVAL))
    p = st.TurnPulse(15.2, 3.45)
    p.update(RIGHT, cs(right=True, angle=-200.))   # past TURN_STARTED_ANGLE: latched
    assert p.started
    assert all(p.update(RIGHT, cs(right=True, angle=0.)) == RIGHT for _ in range(2 * st.TURN_REPULSE_INTERVAL))

  def test_heading_latch(self):
    p = st.TurnPulse(15.2, 3.45)
    # 100 deg of wheel at 5 m/s turns ~0.16 rad/s: 30 deg of heading in ~3.3 s, before the 150 deg wheel latch.
    for _ in range(80):
      p.update(LEFT, cs(left=True, angle=100.))
    assert p.started and p.heading > st.TURN_STARTED_HEADING

  def test_blinker_back_on_right_after_a_turn_gets_no_turn_desire(self):
    p = st.TurnPulse(15.2, 3.45)
    p.update(RIGHT, cs(right=True, angle=-200.))
    p.update(NONE, cs())                                # blinker off: completed turn, cooldown starts
    for _ in range(int(1.5 / st.DT_MDL)):
      p.update(NONE, cs())
    assert all(p.update(RIGHT, cs(right=True)) == NONE for _ in range(int(8 / st.DT_MDL)))  # whole episode
    p.update(NONE, cs())
    assert p.update(RIGHT, cs(right=True)) == RIGHT      # a later episode is a turn again

  def test_blinker_after_the_cooldown_is_a_turn(self):
    p = st.TurnPulse(15.2, 3.45)
    p.update(LEFT, cs(left=True, angle=200.))
    for _ in range(int((st.TURN_COOLDOWN + 0.5) / st.DT_MDL)):
      p.update(NONE, cs())
    assert p.update(LEFT, cs(left=True)) == LEFT

  def test_lane_changes_pass_through(self):
    p = st.TurnPulse(15.2, 3.45)
    p.update(RIGHT, cs(right=True, angle=-200.))
    p.update(NONE, cs())
    assert p.update(log.Desire.laneChangeRight, cs(right=True)) == log.Desire.laneChangeRight


def plan(k, v=5.0):
  t = [0.0, 0.5, 1.0, 2.0]
  return st.plan_curvature(t, [k * v] * 4, [v] * 4)


def settle(f, curvature, v, direction, plan_k, steps=200):
  out = curvature
  for _ in range(steps):
    out = f.update(curvature, v, direction, plan_k)
  return out


class TestTurnFollow:
  def test_direction_needs_automatic_turns_one_blinker_low_speed_and_a_clear_blind_spot(self):
    assert st.turn_direction(cs(right=True), True) == 1.0
    assert st.turn_direction(cs(left=True), True) == -1.0
    assert st.turn_direction(cs(right=True), False) == 0.0
    assert st.turn_direction(cs(left=True, right=True), True) == 0.0
    assert st.turn_direction(cs(right=True, rbs=True), True) == 0.0
    assert st.turn_direction(cs(v=21 * MPH, right=True), True) == 0.0

  def test_no_signal_no_change(self):
    f = st.TurnFollow()
    assert settle(f, 0.03, 5.0, 0.0, plan(0.1)) == 0.03

  def test_left_turn_follows_the_plan(self):
    f = st.TurnFollow()
    assert settle(f, -0.03, 5.0, -1.0, plan(-0.10)) == pytest.approx(-0.10, abs=1e-3)

  def test_right_turn_is_capped_near_the_model(self):
    f = st.TurnFollow()
    # 1.3 x 0.08 = 0.104 < plan 0.15: capped at 1.3x the request
    assert settle(f, 0.08, 5.0, 1.0, plan(0.15)) == pytest.approx(st.TURN_RIGHT_MAX_RATIO * 0.08, abs=1e-3)
    f = st.TurnFollow()
    # a lagging request can still reach TURN_RIGHT_MIN_CAP
    assert settle(f, 0.01, 5.0, 1.0, plan(0.15)) == pytest.approx(st.TURN_RIGHT_MIN_CAP, abs=1e-3)

  def test_never_loosens_never_past_the_max_and_leaves_lane_keeping_alone(self):
    f = st.TurnFollow()
    assert settle(f, -0.12, 5.0, -1.0, plan(-0.08)) == -0.12            # plan looser than the request
    f = st.TurnFollow()
    assert settle(f, -0.05, 5.0, -1.0, plan(-0.30)) == pytest.approx(-st.TURN_PLAN_MAX_CURVATURE, abs=1e-3)
    f = st.TurnFollow()
    assert settle(f, -0.005, 5.0, -1.0, plan(-0.015)) == -0.005         # under TURN_PLAN_MIN_CURVATURE
    f = st.TurnFollow()
    assert settle(f, 0.05, 5.0, -1.0, plan(0.10)) == 0.05               # plan bends the other way

  def test_fades_out_with_speed(self):
    f = st.TurnFollow()
    assert settle(f, -0.03, 8.5, -1.0, plan(-0.10, 8.5)) == -0.03
    f = st.TurnFollow()
    mid = settle(f, -0.03, 6.7, -1.0, plan(-0.10, 6.7))
    assert -0.10 < mid < -0.03

  def test_blends_in_over_half_a_second(self):
    f = st.TurnFollow()
    first = f.update(-0.03, 5.0, -1.0, plan(-0.10))
    assert first == pytest.approx(-0.03 - st.TURN_BLEND_RATE * st.DT_CTRL * 0.07, abs=1e-4)

  def test_stops_following_once_the_turn_unwinds(self):
    f = st.TurnFollow()
    settle(f, -0.08, 5.0, -1.0, plan(-0.12))
    out = settle(f, -0.05, 5.0, -1.0, plan(-0.12), steps=100)   # request below 0.8 x its peak: exiting
    assert out == pytest.approx(-0.05, abs=1e-6)

  def test_reset_and_direction_change_restart_the_blend(self):
    f = st.TurnFollow()
    settle(f, -0.03, 5.0, -1.0, plan(-0.10))
    assert f.blend == 1.0
    f.update(0.03, 5.0, 1.0, plan(0.06))
    assert f.direction == 1.0 and f.blend == pytest.approx(st.TURN_BLEND_RATE * st.DT_CTRL)
    f.reset()
    assert f.blend == 0.0 and f.plan_k is None
