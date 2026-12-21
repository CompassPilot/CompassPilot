"""Rivian Curb Margin: room from the inside curb in right curves and signalled left turns."""
import math
from types import SimpleNamespace

import numpy as np
import pytest

from opendbc.car.rivian.values import CAR, RivianFlags
from openpilot.starpilot.car.rivian import curb_margin as cm

T = np.array([0.0, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0, 10.0])
X = np.array([0.0, 2.0, 5.0, 10.0, 20.0, 40.0, 80.0])
OFF = cm.LaneChangeState.off


def model(curve=0.0, start=0.0, v=5.0, left_line=None, left_edge=None, right_line=None, right_edge=None, lane_change=OFF):
  """A plan that runs straight until `start` s and then curves at `curve` 1/m (positive = right)."""
  k = np.where(T >= start, curve, 0.0)
  line = lambda y: SimpleNamespace(x=X, y=np.full(len(X), 0.0 if y is None else y))  # noqa: E731
  prob = lambda y: 0.0 if y is None else 0.9  # noqa: E731
  return SimpleNamespace(
    position=SimpleNamespace(x=v * T, y=np.zeros(len(T)), t=T),
    orientationRate=SimpleNamespace(t=T, z=k * v), velocity=SimpleNamespace(x=np.full(len(T), v)),
    laneLines=[line(None), line(left_line), line(right_line), line(None)],
    laneLineProbs=[0.0, prob(left_line), prob(right_line), 0.0], laneLineStds=[1.0, 0.1, 0.1, 1.0],
    roadEdges=[line(left_edge), line(right_edge)], roadEdgeStds=[2.0 if left_edge is None else 0.5, 2.0 if right_edge is None else 0.5],
    meta=SimpleNamespace(laneChangeState=lane_change))


def run(g, md, base=0.0, v=5.0, seconds=4.0, **kw):
  out = []
  for _ in range(int(seconds / cm.DT_CTRL)):
    out.append(g.update(v, md, base, True, **kw))
  return np.array(out)


class TestPlanReading:
  def test_strongest_curvature_toward_the_side_within_the_horizon(self):
    yaw = np.array([0.0, 0.0, 0.05, 0.10, 0.10, 0.02, 0.0, 0.0, 0.0, 0.5])
    vel = np.full(len(T), 5.0)
    assert cm.curve_ahead(T, yaw, vel, 1.0) == pytest.approx(0.02)
    assert cm.curve_ahead(T, yaw, vel, -1.0) == 0.0
    assert cm.curve_ahead(T, -yaw, vel, -1.0) == pytest.approx(0.02)
    assert cm.curve_ahead(T[:1], yaw[:1], vel[:1], 1.0) == 0.0
    assert cm.curve_ahead(T, yaw[:-1], vel, 1.0) == 0.0

  def test_room_is_unlimited_without_a_trusted_line_or_edge(self):
    assert cm.room(model(), -1.0) == math.inf
    assert cm.room(model(), 1.0) == math.inf

  def test_room_stops_short_of_a_trusted_line_and_edge(self):
    assert cm.room(model(left_line=-1.6), -1.0) == pytest.approx(1.6 - cm.HALF_WIDTH - cm.LINE_GAP)
    assert cm.room(model(left_edge=-1.6), -1.0) == pytest.approx(1.6 - cm.HALF_WIDTH - cm.EDGE_GAP)
    assert cm.room(model(right_line=1.5, right_edge=1.4), 1.0) == pytest.approx(1.4 - cm.HALF_WIDTH - cm.EDGE_GAP)
    assert cm.room(model(right_line=1.5), -1.0) == math.inf        # the other side's line does not count


class TestRightCurves:
  def test_nothing_on_a_straight_road_or_a_gentle_curve(self):
    g = cm.CurbMargin()
    assert not run(g, model()).any()
    assert not run(g, model(curve=cm.CURVE_ENGAGE - 0.002), base=cm.CURVE_ENGAGE - 0.002).any()
    assert g.shift == 0.0

  def test_moves_left_before_a_right_curve_and_back_after_it(self):
    g = cm.CurbMargin()
    out = run(g, model(curve=0.05, start=2.0))                      # a right curve 2 s ahead, still driving straight
    assert out[np.nonzero(out)[0][0]] < 0.0                           # first steers left
    assert cm.MARGIN - 0.06 < g.shift <= cm.MARGIN + 0.01             # holds just under the margin against the model's pull-back
    assert abs(out[-1]) < 0.004
    back = run(g, model(), seconds=5.0)
    assert back[np.nonzero(back)[0][0]] > 0.0                         # steers right to come back
    assert g.shift == 0.0 and back[-1] == 0.0

  def test_the_move_is_gentle(self):
    g = cm.CurbMargin()
    v = 5.0
    out = run(g, model(curve=0.05, start=2.0), v=v)
    assert np.abs(out).max() <= cm.MAX_CURVATURE + 1e-9
    assert np.abs(out).max() * v * v <= cm.MAX_LAT_ACCEL + 1e-9
    assert np.abs(np.diff(out)).max() * v * v / cm.DT_CTRL <= cm.MAX_LAT_JERK + 1e-6

  def test_holds_through_the_curve_itself(self):
    g = cm.CurbMargin()
    run(g, model(curve=0.05), base=0.05, seconds=6.0)                 # plan and request both in the curve
    assert g.shift > cm.MARGIN - 0.06

  def test_not_while_the_truck_is_curving_left(self):
    g = cm.CurbMargin()
    assert not run(g, model(curve=0.05, start=1.5), base=-cm.OPPOSITE_NONE - 0.005).any()
    # once the left curve is over the move starts
    assert run(g, model(curve=0.05, start=1.0), base=0.0).min() < 0.0

  def test_a_wiggle_of_the_plan_moves_nothing(self):
    g = cm.CurbMargin()
    assert not run(g, model(curve=cm.CURVE_START + 0.002, start=1.0), seconds=2.0).any()

  def test_fades_out_with_speed(self):
    assert not run(cm.CurbMargin(), model(curve=0.03, start=2.0, v=cm.SPEED_NONE + 0.5), v=cm.SPEED_NONE + 0.5).any()
    g = cm.CurbMargin()
    run(g, model(curve=0.03, start=2.0, v=11.25), v=11.25, seconds=6.0)
    assert 0.08 < g.shift < cm.MARGIN / 2 + 0.02

  def test_stays_off_a_close_left_line_or_edge(self):
    g = cm.CurbMargin()
    run(g, model(curve=0.05, start=2.0, left_line=-(cm.HALF_WIDTH + cm.LINE_GAP + 0.10)))
    assert 0.05 < g.shift <= 0.10 + 0.01
    g = cm.CurbMargin()
    assert not run(g, model(curve=0.05, start=2.0, left_edge=-(cm.HALF_WIDTH + 0.1))).any()

  def test_tight_turn_may_use_more_steering_at_crawl_speed(self):
    g = cm.CurbMargin()
    out = run(g, model(curve=0.12, v=2.2), base=0.12, v=2.2, seconds=3.0)
    assert cm.MAX_CURVATURE < np.abs(out).max() <= cm.MAX_CURVATURE_TURN + 1e-9
    assert g.shift > 0.2


class TestLeftTurns:
  def test_an_unsignalled_left_curve_gets_nothing(self):
    assert not run(cm.CurbMargin(), model(curve=-0.08), base=-0.08).any()

  def test_a_signalled_left_turn_moves_right_then_lets_go_through_the_turn(self):
    g = cm.CurbMargin()
    out = run(g, model(curve=-0.08), base=-0.08, seconds=1.5, left_turn=True, measured_curvature=0.0)
    assert out[np.nonzero(out)[0][0]] > 0.0 and g.shift < -0.15       # moved right, away from the inside
    # 0.08 1/m at 5 m/s turns 0.4 rad/s: past LEFT_FADE_END after ~3.5 s
    run(g, model(curve=-0.08), base=-0.08, seconds=6.0, left_turn=True, measured_curvature=-0.08)
    assert g.target == 0.0 and abs(g.shift) < 0.02

  def test_left_turn_stays_off_a_close_right_line(self):
    g = cm.CurbMargin()
    assert not run(g, model(curve=-0.08, right_line=cm.HALF_WIDTH + 0.1), base=-0.08, left_turn=True).any()

  def test_switching_sides_starts_clean(self):
    g = cm.CurbMargin()
    run(g, model(curve=0.05, start=2.0))
    assert g.shift > 0.2
    run(g, model(), seconds=0.02, left_turn=True)
    assert g.side == -1.0 and g.curve == 0.0 and not g.engaged


class TestPauses:
  def test_driver_steering_or_no_steering_resets_it(self):
    g = cm.CurbMargin()
    run(g, model(curve=0.05, start=2.0))
    assert g.update(5.0, model(curve=0.05, start=2.0), 0.0, True, driver_steering=True) == 0.0 and g.shift == 0.0
    run(g, model(curve=0.05, start=2.0))
    assert g.update(5.0, model(curve=0.05, start=2.0), 0.0, False) == 0.0 and g.shift == 0.0

  def test_a_lane_change_brings_it_back(self):
    g = cm.CurbMargin()
    run(g, model(curve=0.05, start=2.0))
    run(g, model(curve=0.05, start=2.0, lane_change=cm.LaneChangeState.laneChangeStarting), seconds=5.0)
    assert g.target == 0.0 and g.shift == 0.0

  def test_frozen_while_crawling(self):
    g = cm.CurbMargin()
    run(g, model(curve=0.05, start=2.0), seconds=1.0)
    held = g.shift
    assert not run(g, model(curve=0.05, start=2.0), v=cm.MIN_SPEED - 0.2, seconds=2.0).any()
    assert g.shift == held

  def test_bad_inputs_add_nothing(self):
    g = cm.CurbMargin()
    assert g.update(float('nan'), model(curve=0.05), 0.0, True) == 0.0
    out = run(g, model(curve=0.05, start=2.0), base=float('nan'), seconds=1.0)
    assert np.isfinite(out).all()


class TestToggle:
  def _lateral(self, enabled, flags=RivianFlags.ANGLE_HARNESS):
    from unittest import mock
    from openpilot.starpilot.car.rivian import lateral as rl
    cp = SimpleNamespace(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, wheelbase=3.45, steerRatio=15.2, flags=flags)
    with mock.patch.object(rl, 'LatControlAngle', lambda *a: object()):
      obj = rl.RivianLateral(cp, None, cm.DT_CTRL)
    obj._params = SimpleNamespace(get_bool=lambda key: enabled if key == 'RivianCurbMargin' else False)
    return obj

  def _drive(self, obj, md, base=0.0, seconds=4.0, **cs):
    state = SimpleNamespace(vEgo=5.0, steeringAngleDeg=0.0, steeringPressed=False, leftBlinker=False, rightBlinker=False,
                            leftBlindspot=False, rightBlindspot=False)
    for k, v in cs.items():
      setattr(state, k, v)
    out = []
    for _ in range(int(seconds / cm.DT_CTRL)):
      obj._read_lane_guard_setting()                                 # controlsd reads the toggles here each cycle
      out.append(obj.signal_turn(base, state, md, True, True))
    return np.array(out)

  def test_off_is_exactly_the_request(self):
    obj = self._lateral(False)
    assert (self._drive(obj, model(curve=0.05, start=2.0)) == 0.0).all() and obj.curb_margin.shift == 0.0

  def test_on_adds_the_move_to_the_request(self):
    obj = self._lateral(True)
    out = self._drive(obj, model(curve=0.05, start=2.0))
    assert out.min() < 0.0 and obj.curb_margin.shift > 0.2

  def test_a_signalled_left_turn_moves_right_and_an_unsignalled_one_does_not(self):
    obj = self._lateral(True)
    self._drive(obj, model(curve=-0.08), base=-0.08, seconds=1.5, leftBlinker=True)
    assert obj.curb_margin.shift < -0.1
    obj = self._lateral(True)
    self._drive(obj, model(curve=-0.08), base=-0.08, seconds=1.5)
    assert obj.curb_margin.shift == 0.0

  def test_hands_on_the_wheel_or_no_steering_pauses_it(self):
    obj = self._lateral(True)
    assert (self._drive(obj, model(curve=0.05, start=2.0), steeringPressed=True) == 0.0).all()
    self._drive(obj, model(curve=0.05, start=2.0))
    state = SimpleNamespace(vEgo=5.0, steeringAngleDeg=0.0, steeringPressed=False, leftBlinker=False, rightBlinker=False,
                            leftBlindspot=False, rightBlindspot=False)
    assert obj.signal_turn(0.0, state, model(curve=0.05, start=2.0), True, False) == 0.0 and obj.curb_margin.shift == 0.0

  def test_only_the_angle_harness(self):
    obj = self._lateral(True, flags=0)
    assert obj.curb_margin is None
    state = SimpleNamespace(vEgo=5.0)
    assert obj.signal_turn(0.01, state, None, True, True) == 0.01


def test_the_plan_is_read_once_per_model_frame(monkeypatch):
  calls = []
  real = cm.curve_ahead
  monkeypatch.setattr(cm, 'curve_ahead', lambda *a, **k: calls.append(1) or real(*a, **k))
  g = cm.CurbMargin()
  md = model(curve=0.05, start=2.0)
  md.frameId = 7
  for _ in range(5):
    g.update(5.0, md, 0.0, True)
  assert len(calls) == 1
  md.frameId = 8
  g.update(5.0, md, 0.0, True)
  assert len(calls) == 2
