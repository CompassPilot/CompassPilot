"""Signalled low-speed turns on the Rivian Extreme harness (ported from evpilotgo dev e6f0598f)."""
import math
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

  def test_stops_following_once_the_request_and_the_plan_unwind(self):
    f = st.TurnFollow()
    settle(f, -0.08, 5.0, -1.0, plan(-0.12))
    # request below 0.8 x its peak and the plan below 0.8 x the strongest steering: exiting
    out = settle(f, -0.05, 5.0, -1.0, plan(-0.06), steps=300)
    assert out == pytest.approx(-0.05, abs=1e-6) and f.exit == 1.0

  def test_a_dip_in_the_request_does_not_end_a_turn_the_plan_still_wants(self):
    # route 00000091, 686-688 s: request 0.041 -> 0.030 while the plan rose to 0.086 and the truck followed it
    f = st.TurnFollow()
    settle(f, 0.041, 2.0, 1.0, plan(0.07, 2.0))
    out = settle(f, 0.030, 2.0, 1.0, plan(0.086, 2.0), steps=150)
    assert f.exit == 0.0 and out == pytest.approx(st.TURN_RIGHT_MIN_CAP, abs=1e-3)

  def test_a_request_that_has_clearly_unwound_ends_the_turn_whatever_the_plan_says(self):
    f = st.TurnFollow()
    settle(f, -0.08, 5.0, -1.0, plan(-0.12))
    out = settle(f, -0.08 * st.TURN_EXIT_FRACTION_FINAL + 0.005, 5.0, -1.0, plan(-0.12), steps=300)
    assert f.exit == 1.0 and out == pytest.approx(-0.08 * st.TURN_EXIT_FRACTION_FINAL + 0.005, abs=1e-6)

  def test_added_steering_is_taken_away_gradually(self):
    f = st.TurnFollow()
    settle(f, -0.05, 5.0, -1.0, plan(-0.12))
    outs = [f.update(-0.05, 5.0, 0.0, plan(-0.12)) for _ in range(250)]          # blinker off mid-turn
    steps = [b - a for a, b in zip(outs, outs[1:], strict=False)]
    assert max(steps) <= st.TURN_RELEASE_RATE * st.DT_CTRL + 1e-12 and min(steps) >= 0.0
    assert outs[0] < -0.11 and outs[-1] == pytest.approx(-0.05, abs=1e-9)
    # the same when the turn exits, and when speed takes following away
    f = st.TurnFollow()
    settle(f, -0.08, 5.0, -1.0, plan(-0.12))
    outs = [f.update(-0.05, 5.0, -1.0, plan(-0.06)) for _ in range(50)]
    assert max(b - a for a, b in zip(outs, outs[1:], strict=False)) <= st.TURN_RELEASE_RATE * st.DT_CTRL + 1e-12
    f = st.TurnFollow()
    settle(f, -0.03, 5.0, -1.0, plan(-0.10))
    outs = [f.update(-0.03, 8.5, -1.0, plan(-0.10, 8.5)) for _ in range(50)]
    assert max(b - a for a, b in zip(outs, outs[1:], strict=False)) <= st.TURN_RELEASE_RATE * st.DT_CTRL + 1e-12

  def test_adding_is_not_slowed_and_the_request_is_never_loosened(self):
    f = st.TurnFollow()
    first = f.update(-0.03, 5.0, -1.0, plan(-0.10))
    assert first == pytest.approx(-0.03 - st.TURN_BLEND_RATE * st.DT_CTRL * 0.07, abs=1e-4)
    settle(f, -0.03, 5.0, -1.0, plan(-0.10))
    assert f.update(-0.20, 5.0, -1.0, plan(-0.10)) == -0.20                       # a stronger request passes straight through

  def test_a_turn_the_other_way_starts_from_the_request(self):
    f = st.TurnFollow()
    settle(f, -0.05, 5.0, -1.0, plan(-0.12))
    assert f.update(0.01, 5.0, 1.0, plan(0.0)) == 0.01
    assert f.added == 0.0

  def test_no_steering_resets_everything(self):
    f = st.TurnFollow()
    settle(f, -0.05, 5.0, -1.0, plan(-0.12))
    f.reset()
    assert f.update(-0.05, 5.0, 0.0, None) == -0.05

  def test_reset_and_direction_change_restart_the_blend(self):
    f = st.TurnFollow()
    settle(f, -0.03, 5.0, -1.0, plan(-0.10))
    assert f.blend == 1.0
    f.update(0.03, 5.0, 1.0, plan(0.06))
    assert f.direction == 1.0 and f.blend == pytest.approx(st.TURN_BLEND_RATE * st.DT_CTRL)
    f.reset()
    assert f.blend == 0.0 and f.plan_k is None


COMMIT = st.HOLD_ARM_HEADING + 0.2       # a plan that shows the turn
ARM = int(round((st.HOLD_CONFIRM + st.HOLD_RAMP) / st.DT_CTRL)) + 2


def held(h, curvature, direction, heading=COMMIT, v=5.0, measured=0.0, steps=ARM):
  out = curvature
  for _ in range(steps):
    out = h.update(curvature, v, direction, heading, measured)
  return out


class TestTurnHold:
  def test_plan_heading_reads_the_plan_ahead(self):
    t = [0.0, 2.0, 4.0, 6.0]
    assert st.plan_heading(t, [0.0, 0.2, 0.8, 1.2]) == pytest.approx(0.8)
    assert st.plan_heading(t, [0.0, 0.2, 0.8]) is None
    assert st.plan_heading([0.0], [0.0]) is None

  def test_nothing_until_the_plan_commits_to_the_turn(self):
    h = st.TurnHold()
    assert held(h, 0.05, 1.0, heading=st.HOLD_ARM_HEADING - 0.05) == 0.05
    assert held(h, 0.05, 1.0, heading=None) == 0.05
    assert not h.armed

  def test_one_noisy_plan_frame_does_not_arm_it(self):
    h = st.TurnHold()
    for _ in range(int(st.HOLD_CONFIRM / st.DT_CTRL) - 2):
      h.update(0.05, 5.0, 1.0, COMMIT, 0.0)
    h.update(0.05, 5.0, 1.0, 0.0, 0.0)
    assert not h.armed and held(h, 0.05, 1.0, heading=0.0, steps=50) == 0.05

  def test_takes_the_hold_off_a_right_and_a_left_turn(self):
    assert held(st.TurnHold(), 0.05, 1.0) == pytest.approx(0.05 - st.HOLD_RIGHT)
    assert held(st.TurnHold(), -0.05, -1.0, heading=-COMMIT) == pytest.approx(-(0.05 - st.HOLD_LEFT))

  def test_ramps_in_over_half_a_second(self):
    h = st.TurnHold()
    held(h, 0.05, 1.0, steps=int(round(st.HOLD_CONFIRM / st.DT_CTRL)))        # just armed
    half = held(h, 0.05, 1.0, steps=int(round(st.HOLD_RAMP / st.DT_CTRL / 2)))
    assert half == pytest.approx(0.05 - st.HOLD_RIGHT / 2, abs=st.HOLD_RIGHT * 0.05)

  def test_turn_in_waits_for_the_request_to_pass_the_hold_and_never_steers_away(self):
    h = st.TurnHold()
    assert held(h, st.HOLD_RIGHT / 2, 1.0) == 0.0
    assert h.update(-0.01, 5.0, 1.0, COMMIT, 0.0) == -0.01                    # request the other way: untouched
    assert h.update(0.0, 5.0, 1.0, COMMIT, 0.0) == 0.0

  def test_fades_out_through_the_turn_and_is_used_once_per_blinker(self):
    h = st.TurnHold()
    held(h, 0.08, 1.0)
    # 0.08 1/m at 5 m/s turns 0.4 rad/s: past HOLD_FADE_END after ~2.6 s
    mid_steps = int((st.HOLD_FADE_START + st.HOLD_FADE_END) / 2 / 0.4 / st.DT_CTRL)
    mid = held(h, 0.08, 1.0, heading=0.3, measured=0.08, steps=mid_steps)
    assert 0.08 - st.HOLD_RIGHT < mid < 0.08
    done = held(h, 0.08, 1.0, heading=0.0, measured=0.08, steps=300)
    assert done == 0.08 and h.spent and not h.armed
    assert held(h, 0.05, 1.0) == 0.05                                          # same blinker: no second hold
    held(h, 0.0, 0.0, heading=0.0, steps=5)                                     # blinker off
    assert held(h, 0.05, 1.0) == pytest.approx(0.05 - st.HOLD_RIGHT)           # next turn gets it again

  def test_lets_go_when_the_plan_drops_the_turn(self):
    h = st.TurnHold()
    held(h, 0.01, 1.0)
    out = held(h, 0.01, 1.0, heading=0.05, steps=int(2 * st.HOLD_RAMP / st.DT_CTRL) + 5)
    assert out == 0.01 and not h.armed and not h.spent
    assert held(h, 0.05, 1.0) == pytest.approx(0.05 - st.HOLD_RIGHT)           # and can arm again

  def test_waiting_at_a_light_does_not_use_it_up_but_driving_on_does(self):
    h = st.TurnHold()
    held(h, 0.0, 1.0, v=0.0, steps=int(2 * st.HOLD_TIMEOUT / st.DT_CTRL))
    assert h.armed and held(h, 0.05, 1.0, steps=5) == pytest.approx(0.05 - st.HOLD_RIGHT)
    h = st.TurnHold()
    held(h, 0.0, 1.0, v=5.0, steps=int(st.HOLD_TIMEOUT / st.DT_CTRL) + ARM)
    assert h.spent and held(h, 0.05, 1.0) == 0.05

  def test_signal_off_releases_smoothly_and_the_other_side_starts_clean(self):
    h = st.TurnHold()
    held(h, 0.05, 1.0)
    first = h.update(0.05, 5.0, 0.0, None, 0.0)
    assert 0.05 - st.HOLD_RIGHT < first < 0.05
    assert held(h, 0.05, 0.0, heading=None, steps=int(st.HOLD_RAMP / st.DT_CTRL) + 2) == 0.05
    h = st.TurnHold()
    held(h, 0.05, 1.0)
    assert h.update(-0.05, 5.0, -1.0, 0.0, 0.0) == -0.05 and h.level == 0.0

  def test_bad_inputs_change_nothing(self):
    h = st.TurnHold()
    held(h, 0.05, 1.0)
    assert math.isnan(h.update(float('nan'), 5.0, 1.0, COMMIT, 0.0))
    assert h.update(0.05, float('nan'), 1.0, float('nan'), float('nan')) == pytest.approx(0.05 - st.HOLD_RIGHT)


class TestEnhancedTurnsToggle:
  def _lateral(self, enabled):
    from unittest import mock
    from opendbc.car.rivian.values import CAR
    from openpilot.starpilot.car.rivian import lateral as rl
    cp = SimpleNamespace(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, wheelbase=3.45, steerRatio=15.2, flags=RivianFlags.ANGLE_HARNESS)
    with mock.patch.object(rl, 'LatControlAngle', lambda *a: object()):
      obj = rl.RivianLateral(cp, None, st.DT_CTRL)
    obj._params = SimpleNamespace(get_bool=lambda key: enabled if key == 'RivianEnhancedTurns' else False)
    return obj

  @staticmethod
  def _model(heading):
    t = [0.0, 2.0, 4.0, 6.0]
    return SimpleNamespace(orientationRate=SimpleNamespace(t=t, z=[0.0] * 4), velocity=SimpleNamespace(x=[5.0] * 4),
                           orientation=SimpleNamespace(t=t, z=[0.0, heading / 2, heading, heading]))

  def _turn(self, obj, curvature, steps=ARM, **kw):
    state = cs(v=5.0, right=True, **kw)
    state.steeringPressed = False
    out = curvature
    for _ in range(steps):
      obj._read_lane_guard_setting()                                            # controlsd reads the toggles here each cycle
      out = obj.signal_turn(curvature, state, self._model(COMMIT), True, True)
    return out

  def test_off_is_exactly_the_existing_turn(self):
    obj = self._lateral(False)
    assert self._turn(obj, 0.05) == 0.05 and obj.turn_hold.level == 0.0

  def test_on_starts_the_turn_later(self):
    assert self._turn(self._lateral(True), 0.05) == pytest.approx(0.05 - st.HOLD_RIGHT)
    assert self._turn(self._lateral(True), st.HOLD_RIGHT / 2) == 0.0

  def test_needs_automatic_turns_and_steering_active(self):
    obj = self._lateral(True)
    state = cs(v=5.0, right=True)
    state.steeringPressed = False
    for _ in range(ARM):
      obj._read_lane_guard_setting()
      assert obj.signal_turn(0.05, state, self._model(COMMIT), False, True) == 0.05     # Automatic Turn Initiation off
    self._turn(obj, 0.05)
    assert obj.signal_turn(0.05, state, self._model(COMMIT), True, False) == 0.05        # steering not active
    assert obj.turn_hold.level == 0.0

  def test_switching_it_off_mid_drive_drops_the_hold(self):
    obj = self._lateral(True)
    self._turn(obj, 0.05)
    obj._params = SimpleNamespace(get_bool=lambda key: False)
    assert self._turn(obj, 0.05, steps=101) == 0.05
