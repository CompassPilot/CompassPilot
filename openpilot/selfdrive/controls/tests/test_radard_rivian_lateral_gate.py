"""Rivian radar-camera lead matching, from route 0000005b--ac98f523f0 at 500.2-501.1 s.

The car was at about 21.5 mph on a curve behind a moving lead that the camera placed
4-8 m to the left. The radar's in-path candidates were stationary roadside points at
-1.7..+1.3 m. A stationary point passes the upstream 10 m/s speed check against any
lead slower than 22 mph, and nothing compares lateral position, so radard swapped the
moving lead for a 0 mph one 12-17 m ahead: the planner asked for -3.5 m/s^2 and FCW fired.

Every distance, lateral offset and speed below is a logged value (radarState, modelV2
and liveTracks). The only exception is the camera lead's lateral offset on the frames
where radard matched clutter: radarState then reports the track's y, so the camera's
own y is taken from the nearest unmatched frame, choosing the one closest to the clutter.
The model's xStd/yStd/vStd were not logged; the values in camera_lead are synthetic and
only affect how candidates rank against each other.
"""
from types import SimpleNamespace

import pytest

from openpilot.cereal import log
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.controls.radard import (KalmanParams, RIVIAN_LEAD_LATERAL_GATE_M, Track, get_lead,
                                                  lead_lateral_gate, match_vision_to_track)

MPH = 0.44704
# Stationary tracks read vRel -21.4..-21.7 mph, so the car was doing about 21.6 mph.
V_EGO = 21.6 * MPH


def camera_lead(x, y, v, prob=0.9):
  """A modelV2 lead. radard compares track.yRel with -lead.y, so y here is the negated radarState y."""
  lead = log.ModelDataV2.LeadDataV3.new_message()
  lead.prob = prob
  lead.x, lead.y, lead.v, lead.a = [x] * 6, [y] * 6, [v] * 6, [0.0] * 6
  lead.xStd, lead.yStd, lead.vStd, lead.aStd = [1.0] * 6, [0.5] * 6, [1.0] * 6, [0.5] * 6
  return lead.as_reader()


def track(identifier, d_rel, y_rel, v_rel, v_ego=V_EGO):
  t = Track(identifier, v_ego + v_rel, KalmanParams(DT_MDL))
  t.update(d_rel, y_rel, v_rel, v_ego + v_rel)
  return t


# 500.27 s: radard matched 12879. Camera lead x 15.7 m, 21.4 mph; its y was +6.4 at 500.22 s and +7.2 at 500.32 s.
LEAD_A = camera_lead(15.7, -6.4, 21.4 * MPH)
CLUTTER_A = {12880: track(12880, 13.9, -0.6, -21.2 * MPH), 12878: track(12878, 16.2, 0.8, -21.7 * MPH),
             12879: track(12879, 16.8, 1.3, -21.6 * MPH)}

# 500.72 s: radard matched 12893. Camera lead x 15.6 m, 22.3 mph; its y was +4.8 at 500.57 s and +4.3 at 500.92 s.
LEAD_B = camera_lead(15.6, -4.3, 22.3 * MPH)
CLUTTER_B = {12893: track(12893, 12.1, -1.6, -21.4 * MPH), 12886: track(12886, 29.4, -2.8, -21.6 * MPH)}

# 501.05 s: the radar has the real car (12911) next to a far roadside point. Camera lead x 17.3 m, 23.4 mph;
# its y was +3.9 at 500.97 s, the last unmatched frame.
REAL_LEAD = camera_lead(17.3, -3.9, 23.4 * MPH)
REAL_CAR = track(12911, 16.7, 2.9, 2.3 * MPH)
CLUTTER_C = {12916: track(12916, 31.3, -0.0, -21.7 * MPH)}


@pytest.mark.parametrize('lead,clutter,matched_id', [(LEAD_A, CLUTTER_A, 12879), (LEAD_B, CLUTTER_B, 12893)])
def test_upstream_match_reproduces_the_logged_stationary_match(lead, clutter, matched_id):
  # Unchanged upstream behavior, still used by every other car.
  matched = match_vision_to_track(V_EGO, lead, clutter)
  assert matched is clutter[matched_id]
  assert abs(matched.vLead) < 0.5


@pytest.mark.parametrize('lead,clutter', [(LEAD_A, CLUTTER_A), (LEAD_B, CLUTTER_B)])
def test_rivian_gate_rejects_the_roadside_points_and_keeps_the_camera_lead_moving(lead, clutter):
  assert match_vision_to_track(V_EGO, lead, clutter, RIVIAN_LEAD_LATERAL_GATE_M) is None
  out = get_lead(V_EGO, True, clutter, lead, V_EGO, 0.9, low_speed_override=True, lateral_gate_m=RIVIAN_LEAD_LATERAL_GATE_M)
  assert out['present'] and not out['radar']
  assert out['vLead'] == pytest.approx(lead.v[0], abs=0.5)


def test_rivian_gate_still_confirms_the_real_car():
  tracks = {**CLUTTER_C, REAL_CAR.identifier: REAL_CAR}
  assert match_vision_to_track(V_EGO, REAL_LEAD, tracks, RIVIAN_LEAD_LATERAL_GATE_M) is REAL_CAR
  out = get_lead(V_EGO, True, tracks, REAL_LEAD, V_EGO, 0.9, lateral_gate_m=RIVIAN_LEAD_LATERAL_GATE_M)
  assert out['radar'] and out['vLead'] == pytest.approx(V_EGO + 2.3 * MPH, abs=0.5)


def test_rivian_gate_still_matches_a_stopped_car_in_lane():
  # Synthetic: approaching a car stopped at a light, camera and radar agree laterally.
  v_ego = 15 * MPH
  stopped = {1: track(1, 18.5, 0.3, -v_ego, v_ego)}
  lead = camera_lead(20.0, -0.2, 0.0)
  assert match_vision_to_track(v_ego, lead, stopped, RIVIAN_LEAD_LATERAL_GATE_M) is stopped[1]
  out = get_lead(v_ego, True, stopped, lead, v_ego, 0.9, lateral_gate_m=RIVIAN_LEAD_LATERAL_GATE_M)
  assert out['radar'] and abs(out['vLead']) < 0.5


def test_a_better_scoring_point_outside_the_gate_cannot_crowd_out_an_inside_one():
  # Synthetic: the gate filters before scoring, so it never returns None while a valid point exists.
  lead = camera_lead(16.6, -2.0, 9.0)
  inside = track(1, 19.0, 2.0 + 2.4, 9.0 - V_EGO)     # 2.4 m off laterally, 3.9 m off in distance
  outside = track(2, 15.1, 2.0 - 2.6, 9.0 - V_EGO)    # distance matches, 2.6 m off laterally
  tracks = {1: inside, 2: outside}
  assert match_vision_to_track(V_EGO, lead, tracks) is outside
  assert match_vision_to_track(V_EGO, lead, tracks, RIVIAN_LEAD_LATERAL_GATE_M) is inside


@pytest.mark.parametrize('brand,radar_unavailable,expected', [
  ('rivian', False, RIVIAN_LEAD_LATERAL_GATE_M),
  ('rivian', True, None),
  ('toyota', False, None),
  ('honda', False, None),
])
def test_only_the_rivian_radar_uses_the_gate(brand, radar_unavailable, expected):
  assert lead_lateral_gate(SimpleNamespace(brand=brand, radarUnavailable=radar_unavailable)) == expected
