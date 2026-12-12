"""Rivian lane centering: the high camera mount makes the model report lanes ~25% narrow.

12/11 drives: median 2.45 m at the lookahead (p10 2.2, p90 2.58), so 42% of the time lane centering
called the model unqualified purely on the 2.6 m floor. The Rivian controller accepts 2.0 m; other cars
keep 2.6 m. A real centering error is corrected the same way either way.
"""
from openpilot.starpilot.lateral.lane_centering import (LaneCenteringController, MIN_LANE_WIDTH, RIVIAN_MIN_LANE_WIDTH,
                                                       raw_correction)
from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
from openpilot.starpilot.lateral.tests.test_lane_centering import model, observation, settled

# A 2.45 m lane (the Rivian median) with the planned path 0.30 m left of its centre.
NARROW = dict(left=-1.525, right=0.925, path=-0.6)


def test_default_floor_is_unchanged():
  assert MIN_LANE_WIDTH == 2.6 and RIVIAN_MIN_LANE_WIDTH == 2.0
  assert raw_correction(model(**NARROW), 20.0, 0.0, 0.0) is None
  assert SingleLineTracker().min_lane_width == 2.6


def test_rivian_floor_accepts_the_narrow_lane_and_corrects_toward_its_centre():
  raw = raw_correction(model(**NARROW), 20.0, 0.0, 0.0, min_lane_width=RIVIAN_MIN_LANE_WIDTH)
  assert raw is not None and raw > 0.0   # model frame: + moves right, toward the centre


def test_rivian_floor_still_rejects_a_misdetection():
  assert raw_correction(model(left=-0.9, right=0.9, path=0.0), 20.0, 0.0, 0.0, min_lane_width=RIVIAN_MIN_LANE_WIDTH) is None


def test_controllers():
  m = model(**NARROW)
  default = settled(LaneCenteringController(), observation(m))
  rivian = settled(LaneCenteringController(min_lane_width=RIVIAN_MIN_LANE_WIDTH), observation(m))
  assert default.correction == 0.0 and default.reason == 'unqualified_model'
  assert rivian.correction > 0.0, rivian.reason
