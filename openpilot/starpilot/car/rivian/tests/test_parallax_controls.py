"""What controlsd and the planner do while the Parallax head drives (parallax_controls.py): its curvature skips the plan
reshapers and keeps the limits; its acceleration is one more candidate, so the planner's own caps always win."""
import math
import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from opendbc.car.rivian.values import RivianFlags
from openpilot.selfdrive.controls.lib.drive_helpers import smooth_value
from openpilot.starpilot.car.rivian import smoothing
from openpilot.starpilot.car.rivian.fsd import parallax_controls as pc
from openpilot.starpilot.car.rivian.fsd import parallax_modeld as pm
from openpilot.starpilot.car.rivian.lateral import compensate_rear_axle_offtracking
from openpilot.starpilot.car.subaru.smoothing import filter_action

ROOT = Path(__file__).resolve().parents[5]


class Link:
  def __init__(self, drives=True, error=None):
    self.answer, self.error = drives, error

  def drives(self, sm):
    if self.error is not None:
      raise self.error
    return self.answer


def action(curvature=.02, accel=.5, stop=False):
  return NS(desiredCurvature=curvature, desiredAcceleration=accel, shouldStop=stop)


# ---- lateral ----------------------------------------------------------------------------------------------------------------

def test_the_heads_curvature_is_the_request_only_while_it_drives_an_engaged_frame():
  assert pc.head_curvature(Link(), None, action(.02), True, False) == .02
  assert pc.head_curvature(None, None, action(), True, False) is None              # every other car and drive
  assert pc.head_curvature(Link(False), None, action(), True, False) is None       # the StarPilot model drives this frame
  assert pc.head_curvature(Link(), None, action(), False, False) is None           # not steering: the measured curvature stands
  assert pc.head_curvature(Link(), None, action(), True, True) is None             # a lateral maneuver plan replaces the request
  assert pc.head_curvature(Link(), None, action(math.nan), True, False) is None
  assert pc.head_curvature(Link(error=KeyError('modelV2')), None, action(), True, False) is None


def test_the_r1t_rear_axle_compensation_is_one_constant():
  rivian = NS(desired_curvature=lambda k, active: compensate_rear_axle_offtracking(k, 3.45) if active else k)
  assert pc.REAR_AXLE_COMPENSATION is True
  widened = pc.steering_request(.18, rivian, True)
  assert 0.93 * .18 < widened < .18                    # at most 6 % less curvature at the tightest turn
  assert pc.steering_request(.01, rivian, True) == pytest.approx(.01, rel=1e-3)
  assert pc.steering_request(.18, None, True) == .18


def test_without_the_constant_the_curvature_goes_through_unchanged(monkeypatch):
  monkeypatch.setattr(pc, 'REAR_AXLE_COMPENSATION', False)
  rivian = NS(desired_curvature=lambda k, active: 0.)
  assert pc.steering_request(.18, rivian, True) == .18


def test_controlsd_puts_the_heads_curvature_after_every_reshaper_and_before_the_limits():
  source = (ROOT / 'openpilot/selfdrive/controls/controlsd.py').read_text()
  body = source[source.index('  def state_control('):source.index('  def publish(')]
  read = body.index('parallax_k = parallax_controls.head_curvature(')
  apply = body.index('new_desired_curvature = parallax_controls.steering_request(parallax_k, rivian_lateral, CC.latActive)')
  clip = body.index('self.desired_curvature, curvature_limited = clip_curvature(')
  reshapers = ['self.turn_unlock.departure_curvature(', 'self.turn_unlock.resume_curvature(', 'self.highway_correction_gain.update(',
               'self.lane_centering_controller.update(', 'new_desired_curvature = limit_rate(v_ego, previous_curvature, new_desired_curvature, factor)',
               'rivian_lateral.lane_guard_curvature(', 'rivian_lateral.signal_turn(', 'new_desired_curvature = rivian_lateral.desired_curvature(turned']
  for text in reshapers:
    assert read < body.index(text) < apply, text
  assert apply < clip
  # nothing between the head's curvature and the limits
  between = body[apply:clip]
  assert between.count('new_desired_curvature') == 1 and 'accel_limit' in between
  # the lane-centering guard after the limits cannot touch it either, nor the torque turn assist request
  assert 'if parallax_k is None and self.last_lane_centering_result is not None and self.last_lane_centering_result.correction != 0.0:' in body
  assert 'self.LaC.turn_assist_maneuver = turn_admitted and direction * self.desired_curvature > 0.0 and parallax_k is None' in body
  # modeld filters the head's command at crawl speed as any model's, so the filter's time is in the lateral delay as always
  assert 'rivian_smooth_seconds(v_ego, rivian_smooth_maximum(self.CP)))' in body
  assert 'rivian_smooth_maximum(self.CP) if parallax_k' not in body
  # a maneuver plan still wins, and only an engaged frame is the head's
  assert re.search(r"parallax_controls\.head_curvature\(getattr\(self, 'parallax_link', None\), self\.sm, model_action, CC\.latActive,\s+"
                   r"self\.sm\.valid\['lateralManeuverPlan'\]\)", body)
  # the hard limits are untouched
  assert body.count('clip_curvature(') == 2


# ---- the R1T's crawl-speed filter on the head's command (parallax_modeld.publish) -----------------------------------------

R1T = NS(longitudinalActuatorDelay=.3, brand='rivian', flags=int(RivianFlags.ANGLE_HARNESS))
TOP = smoothing.RIVIAN_LAT_SMOOTH_MAX


class Drive:
  """What ModeldParallax.publish reads of a ParallaxDrive."""
  def __init__(self, speed=1.5):
    self.frame, self.head, self.seen, self.unpublished_calls = NS(v_ego=speed), None, [], 0

  def finish(self):
    pass

  def status(self, model_action):
    self.seen.append(float(model_action.desiredCurvature))
    return 'status'

  def command(self):
    return None if self.head is None else {'desiredCurvature': self.head, 'desiredAcceleration': -.4, 'shouldStop': True}

  def unpublished(self):
    self.unpublished_calls += 1


def published(hook, model_curvature, head=None, speed=None):
  if speed is not None:
    hook.drive.frame = NS(v_ego=speed)
  hook.drive.head = head
  message = NS(action=action(model_curvature, .5, False))
  assert hook.publish(message) == 'status'
  return message


def test_the_crawl_filter_is_modelds_own_for_any_model_and_ends_at_8_m_s():
  assert pm.DT_MDL == .05 and TOP == .4 and smoothing.LAT_SMOOTH_BP == [2.0, 8.0]
  for speed in (.31, 1., 2., 3.5, 5., 7.9):
    tau = smoothing.seconds(speed, TOP)
    assert 0 < tau <= TOP
    got = pm.crawl_smoothed(.02, -.01, speed, TOP)
    assert got == pytest.approx(float(smooth_value(.02, -.01, tau)), rel=1e-12)
    model = action(.02)
    filter_action(model, action(-.01), speed, tau)          # what modeld does to a model's action at this speed
    assert got == pytest.approx(model.desiredCurvature, rel=1e-12)
  assert pm.crawl_smoothed(.02, -.01, 1., TOP) == pytest.approx(-.01 + .03 * (1 - math.exp(-.05 / .4)))   # 0.4 s below 2 m/s
  for speed in (8., 12., 30.):                               # from 18 mph the head's command is published as it is
    assert pm.crawl_smoothed(.02, -.01, speed, TOP) == .02
  for speed in (0., .3, -1., math.nan, math.inf):            # standing: as filter_action, no filter
    assert pm.crawl_smoothed(.02, -.01, speed, TOP) == .02
  assert pm.crawl_smoothed(.02, None, 1., TOP) == .02        # nothing published before
  assert pm.crawl_smoothed(.02, math.nan, 1., TOP) == .02
  assert pm.crawl_smoothed(.02, -.01, 1., 0.) == .02         # a car without the filter


def test_the_heads_command_is_filtered_from_the_curvature_the_frame_before_published():
  hook = pm.ModeldParallax(Drive(speed=1.5), R1T)
  assert hook.crawl_maximum == TOP
  # a frame the model drives: its own action stays
  first = published(hook, .004)
  assert (first.action.desiredCurvature, first.action.desiredAcceleration, first.action.shouldStop) == (.004, .5, False)
  # the head takes over: filtered from what the frame before published, the model's
  alpha = 1 - math.exp(-.05 / TOP)
  want = .004
  for head in (.010, -.002, .010, -.002, .006):
    message = published(hook, .5, head=head)                 # the model's own action of these frames is not used
    want = alpha * head + (1 - alpha) * want
    assert message.action.desiredCurvature == pytest.approx(want, rel=1e-12)
    assert (message.action.desiredAcceleration, message.action.shouldStop) == (-.4, True)   # the rest of the command as it is
  assert hook.drive.seen == [.004, .5, .5, .5, .5, .5]       # the status is made from the model's own action, before the head's
  # a frame the model drives again: its action, and the head's next frame starts from it
  assert published(hook, -.003).action.desiredCurvature == -.003
  assert published(hook, .5, head=.02).action.desiredCurvature == pytest.approx(alpha * .02 + (1 - alpha) * -.003, rel=1e-12)


def test_the_wobble_of_the_first_drive_is_damped_and_higher_speeds_are_untouched():
  # route 000000a2 at 416 s: the command swung between 0 and -10 degrees of steering wheel every 0.4 s at 1.3 to 4 mph
  swing = [0.] * 4 + [-.0033] * 4
  hook = pm.ModeldParallax(Drive(speed=1.5), R1T)
  published(hook, 0.)
  out = [published(hook, 0., head=swing[i % 8]).action.desiredCurvature for i in range(160)]
  settled = out[80:]
  assert max(settled) - min(settled) < .3 * .0033
  assert -.0033 < min(settled) and max(settled) < 0.                      # between the two, never beyond
  # the same command at 20 mph is the head's own
  hook = pm.ModeldParallax(Drive(speed=9.), R1T)
  published(hook, 0.)
  assert [published(hook, 0., head=swing[i % 8]).action.desiredCurvature for i in range(16)] == [swing[i % 8] for i in range(16)]
  # the filter fades with speed: at 5 m/s (0.2 s) the command comes through sooner than at walking pace
  def after_three(speed):
    hook = pm.ModeldParallax(Drive(speed=speed), R1T)
    published(hook, 0.)
    return [published(hook, 0., head=.01).action.desiredCurvature for _ in range(3)][-1]
  assert after_three(1.5) < after_three(5.) < after_three(7.5) < after_three(8.) == .01


def test_an_unpublished_or_failed_frame_carries_the_models_action_and_the_filter_restarts_from_it():
  alpha = 1 - math.exp(-.05 / TOP)
  hook = pm.ModeldParallax(Drive(speed=1.5), R1T)
  published(hook, .001)
  message = published(hook, .002, head=.02)
  hook.unpublished(message)                                 # modeld: the status did not encode
  assert message.action.desiredCurvature == .002 and hook.drive.unpublished_calls == 1
  assert published(hook, .5, head=.02).action.desiredCurvature == pytest.approx(alpha * .02 + (1 - alpha) * .002, rel=1e-12)


def test_a_car_without_the_crawl_filter_gets_the_heads_command_as_it_is():
  for cp in (NS(longitudinalActuatorDelay=.3, brand='rivian', flags=0), NS(longitudinalActuatorDelay=.3, brand='tesla', flags=1 << 30),
             NS(longitudinalActuatorDelay=.3)):
    hook = pm.ModeldParallax(Drive(speed=1.5), cp)
    assert hook.crawl_maximum == 0.
    published(hook, .001)
    assert published(hook, .5, head=.02).action.desiredCurvature == .02


def test_modeld_filters_the_models_action_before_the_heads_command_replaces_it():
  modeld = (ROOT / 'openpilot/selfdrive/modeld/modeld.py').read_text()
  publish = modeld.index('parallax_status = parallax.publish(modelv2_send.modelV2)')
  # the low-speed filter and the creep turn correction act on the StarPilot model's action, before the head's replaces it
  # (the head's command gets the same low-speed filter inside publish)
  assert modeld.index('filter_action(action, prev_action, v_ego, steering_smoothing)') < publish
  assert modeld.index('modelv2_send.modelV2.action.desiredCurvature += correction') < publish
  assert publish < modeld.index('fill_driving_model_data(drivingdata_send, modelv2_send)')
  # the turn desire and its re-sent pulse go to the StarPilot model only: Big gets DesireHelper's lane changes
  assert 'lane_desire=DH.desire' in modeld
  assert 'rivian_turn_pulse.update(desire, sm["carState"])' in modeld


# ---- longitudinal -----------------------------------------------------------------------------------------------------------

MPC, CRUISE, E2E = 'lead', 'cruise', 'e2e'


def plan(candidates):
  """longitudinal_planner.update: the lowest acceleration wins, and any candidate's stop request stops."""
  accel, source, _ = min(candidates, key=lambda c: c[0])
  return accel, source, any(stop for _, _, stop in candidates)


def test_a_lead_caps_a_head_that_asks_for_more():
  candidates = [(-1.2, MPC, False), (0.6, CRUISE, False)]           # the radar lead MPC brakes for a lead
  head = pc.accel_candidate(Link(), None, 1.5, False)                 # the head asks to accelerate
  assert plan(pc.with_head(candidates, head, E2E)) == (-1.2, MPC, False)


def test_the_set_speed_caps_a_head_that_asks_for_more():
  candidates = [(1.0, MPC, False), (-0.3, CRUISE, False)]           # at the set speed, coasting down
  assert plan(pc.with_head(candidates, pc.accel_candidate(Link(), None, 2.0, False), E2E)) == (-0.3, CRUISE, False)


def test_the_head_wins_only_when_it_asks_for_less():
  candidates = [(0.8, MPC, False), (0.6, CRUISE, False)]
  assert plan(pc.with_head(candidates, pc.accel_candidate(Link(), None, -0.7, False), E2E)) == (-0.7, E2E, False)
  assert len(candidates) == 3 and candidates[0] == (0.8, MPC, False) and candidates[1] == (0.6, CRUISE, False)


def test_the_heads_stop_request_stops_and_a_planner_stop_stays():
  stop = plan(pc.with_head([(0.5, MPC, False), (0.5, CRUISE, False)], pc.accel_candidate(Link(), None, -0.4, True), E2E))
  assert stop == (-0.4, E2E, True)
  kept = plan(pc.with_head([(-0.8, MPC, True), (0.5, CRUISE, False)], pc.accel_candidate(Link(), None, 1.0, False), E2E))
  assert kept == (-0.8, MPC, True)


@pytest.mark.parametrize('link,accel', [(None, 1.5), (Link(False), 1.5), (Link(error=KeyError('x')), 1.5), (Link(), math.nan),
                                        (Link(), math.inf)])
def test_no_candidate_unless_the_head_drives_with_a_finite_acceleration(link, accel):
  candidates = [(0.3, MPC, False), (0.6, CRUISE, False)]
  assert pc.accel_candidate(link, None, accel, False) is None
  assert pc.with_head(candidates, pc.accel_candidate(link, None, accel, False), E2E) == [(0.3, MPC, False), (0.6, CRUISE, False)]


@pytest.mark.parametrize('path', ['openpilot/selfdrive/controls/lib/longitudinal_planner.py',
                                  'openpilot/starpilot/longitudinal/upstream/planner.py'])
def test_both_planners_keep_their_candidates_and_add_the_heads_before_taking_the_lowest(path):
  source = (ROOT / path).read_text()
  lead = source.index('candidates = [(output_a_target_mpc, self.mpc.source, output_should_stop_mpc),')
  cruise = source.index('(self.a_cruise, LongitudinalPlanSource.cruise, cruise_should_stop)]')
  add = source.index('parallax_controls.with_head(candidates,')
  lowest = source.index('output_a_target, self.mpc.source, _ = min(candidates, key=lambda c: c[0])')
  assert lead < cruise < add < lowest
  assert 'self.parallax_link, sm, output_a_target_e2e, output_should_stop_e2e)' in source
  assert source.count('min(candidates, key=lambda c: c[0])') == 1
  # the car's acceleration limits still clip the result
  assert re.search(r'self\.output_a_target = (clip_float64|np\.clip)\(output_a_target, ACCEL_MIN', source)


def test_the_starpilot_planner_takes_the_heads_value_before_any_boost():
  source = (ROOT / 'openpilot/selfdrive/controls/lib/longitudinal_planner.py').read_text()
  taken = source.index('parallax_accel = parallax_controls.accel_candidate(')
  assert source.index('output_a_target_e2e = max(output_a_target_e2e, 0.2)') < taken     # after the resume override
  for boost in ('encouraged_model = self.encouragement.update(', 'self.personality_accel_boost.update(', 'self.accel_boost.update('):
    assert taken < source.index(boost), boost
  # in Experimental mode or not
  block = source[source.index('    if e2e_active:\n      candidates.append((output_a_target_e2e'):source.index('output_a_target, self.mpc.source, _ = min(')]
  assert '\n    parallax_controls.with_head(candidates, parallax_accel, LongitudinalPlanSource.e2e)\n' in block


def test_the_heads_own_acceleration_range_is_the_rivians():
  from openpilot.selfdrive.modeld.parallax import runner
  from opendbc.car.rivian.values import CarControllerParams
  assert (runner.MIN_ACCEL, runner.MAX_ACCEL) == (-3.5, 2.0)
  assert CarControllerParams.ACCEL_MIN <= runner.MIN_ACCEL and runner.MAX_ACCEL <= CarControllerParams.ACCEL_MAX
