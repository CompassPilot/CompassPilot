"""What controlsd and the longitudinal planner do differently while the Parallax head drives a model frame (Rivian-FSD).

"Drives" is per model frame: parallax_wire.Link says whether the modelV2 this process holds carries the head's command.
For every other frame, car and drive both functions return None and the callers run exactly as before: also on the frames
the tapped Big drives with its own action, which is a model's action like any other.

Lateral (controlsd.state_control). The head's curvature is its own complete steering request: comma's runtime gives it to
the car with no second plan blended in and no smoother. So it goes from modelV2.action straight to the limits, and what
StarPilot adds between the model's action and those limits for a model is left out. The one filter it does get is in
modeld, before modelV2: the R1T's crawl-speed filter (parallax_modeld.crawl_smoothed), which every model's action gets on
this truck and without which the head's command made the wheel oscillate below 11 mph (route 000000a2):

  left out (they reshape the request, most of them toward the StarPilot model's path, which the head does not follow)
    Turn Unlock departure / resume curvature          openpilot/starpilot/lateral/turn_unlock.py
    highway smoothing gain                            openpilot/selfdrive/controls/lib/highway_correction_gain.py
    lane centering and its applied-correction guard   openpilot/starpilot/lateral/lane_centering.py
    lane-change rate limit (LaneChangeSmoother)       openpilot/starpilot/lateral/lane_change_smoothing.py
    Rivian Lane Guard                                 openpilot/starpilot/car/rivian/lane_guard.py
    Rivian signalled-turn follow (TurnFollow)         openpilot/starpilot/car/rivian/signal_turn.py
    torque turn assist request                        LaC.turn_assist_maneuver
  kept
    the R1T crawl-speed filter on the command (in modeld) and its time in the lateral delay, as for any model
    a lateral maneuver plan (the test tool) still replaces the request
    clip_curvature: lateral jerk, lateral acceleration and maximum curvature
    the Rivian carcontroller's angle, rate and torque limits, and the panda's
    the R1T rear-axle compensation, by REAR_AXLE_COMPENSATION below

They still run every frame and keep their own state, so a frame a model's own action drives again continues from where
they are; only their result is not used.

Longitudinal (longitudinal_planner.update). comma's planner for this head has no lead MPC. Ours keeps every candidate it
has (the radar lead MPC, the cruise set speed and its ceilings, forced stops) and adds the head's acceleration as one more,
in Experimental mode or not; the lowest wins, so the head can only ask for less than the planner allows, never more. The
head's value takes the planner's resume override (the driver's RES at a stop) and nothing that raises it: no encouragement,
personality or acceleration boost. The final clip to the car's acceleration limits is unchanged.
"""
import math

# The R1T's long wheelbase makes its rear axle cut inside the line a typical car's rear axle follows, so controlsd widens
# the front path (rivian/lateral.py compensate_rear_axle_offtracking: at most 6 % less curvature at 0.18 1/m, under 2 % below
# 0.1 1/m). A head trained on another car's wheel (the packaged Model Y head) plans that typical line, so the widening
# applies. A head trained on the R1T's own wheel already holds it and would be widened twice: set this False for such a
# head. True is the conservative choice (the truck's existing geometry, away from the inside curb).
REAR_AXLE_COMPENSATION = True


def head_curvature(link, sm, model_action, lat_active: bool, maneuver_plan: bool) -> float | None:
  """The head's curvature when it drives the model frame controlsd holds, else None (controlsd's own pipeline stands)."""
  if link is None or not lat_active or maneuver_plan:
    return None
  try:
    if not link.drives(sm):
      return None
    curvature = float(model_action.desiredCurvature)
  except Exception:
    return None
  return curvature if math.isfinite(curvature) else None


def steering_request(curvature: float, rivian_lateral, lat_active: bool) -> float:
  """The head's curvature as the request clip_curvature limits."""
  if REAR_AXLE_COMPENSATION and rivian_lateral is not None:
    return rivian_lateral.desired_curvature(curvature, lat_active)
  return curvature


def accel_candidate(link, sm, accel: float, should_stop: bool) -> tuple[float, bool] | None:
  """(acceleration, should stop) of the head when it drives the model frame the planner holds, else None. accel /
  should_stop: modelV2.action's values after the planner's resume override, before any boost."""
  if link is None:
    return None
  try:
    if not link.drives(sm):
      return None
    accel = float(accel)
  except Exception:
    return None
  return (accel, bool(should_stop)) if math.isfinite(accel) else None


def with_head(candidates: list, candidate, source) -> list:
  """The planner's candidates with the head's added: the planner then takes the lowest of them, as it always does."""
  if candidate is not None:
    candidates.append((candidate[0], source, candidate[1]))
  return candidates
