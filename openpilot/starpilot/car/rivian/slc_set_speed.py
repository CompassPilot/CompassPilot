"""Rivian: SLC owns the Extreme-harness software SET.

Dom's SLC rework made SLC a planner ceiling under the driver's SET on every
native-cruise (pcmCruise) car, and engagement adoption non-pcmCruise only. The
Rivian's SET is software state in the harness (ACM engages, openpilot drives), so
keep the behavior these cars had before: SET follows the accepted limit plus
offset, with no button press. Dom's own SLC rules pick every target:

* On engagement: the limit on screen (`engagement_target(current_only=True)`,
  never an earlier acceptance that differs from it); else a limit accepted within ENGAGE_ACCEPTED_MAX_AGE_NS (short
  data gaps such as Mapd's ambiguous I-95 stretches still set SET); else a
  current valid reading from an enabled source, in the saved order, plus its
  offset; else SET stays at the engagement speed. 2026-12-16 (route 00000082):
  testing's SLC follows the source with the newest number and hands nothing over
  when it goes quiet, so with no source on screen engagement used a 40 sign
  accepted 14 minutes earlier and pulled SET to 47 at 71 mph on a 55 road.
  History from previous drives never initializes SET.
* While engaged, each change of the accepted adjusted limit moves SET once; the
  driver's +/- keeps its value until the next change.
"""
from opendbc.car import structs
from openpilot.selfdrive.car.cruise import slc_target_kph
from openpilot.starpilot.speed_limits import physical_actions as slc_physical
from openpilot.starpilot.speed_limits.acceptance import number
from openpilot.starpilot.speed_limits import speed_domain

ButtonType = structs.CarState.ButtonEvent.Type
CRUISE_BUTTONS = (ButtonType.accelCruise, ButtonType.decelCruise)
# The stalk press that engages ACC raises the harness SET to vEgo while held.
ENGAGE_HOLD_NS = 2_000_000_000
TARGET_EPSILON_MPS = 0.01
ENGAGE_ACCEPTED_MAX_AGE_NS = 120_000_000_000


def _rounded_mps(target_mps: float, is_metric: bool) -> float:
  return slc_target_kph(target_mps, is_metric) / 3.6


def accepted_target(sm, now_ns: int, *, after_ns: int = 0) -> float | None:
  state = slc_physical._state(sm, now_ns)
  if (state is None or int(state.frameMonoTime) <= after_ns or not state.hasAccepted or
      not state.hasAcceptedAdjustedLimit or int(state.acceptedMonoTime) <= 0 or state.acceptedIsPreview):
    return None
  target = float(state.acceptedAdjustedLimit)
  return target if number(target, positive=True) else None


def engagement_fallback(sm, now_ns: int, settings, dashboard=None, *, after_ns: int = 0) -> float | None:
  """The SET target when nothing is on screen: a recent acceptance, else a current reading plus offset."""
  state = slc_physical._state(sm, now_ns)
  if state is None or int(state.frameMonoTime) <= after_ns:
    return None
  if (state.hasAccepted and state.hasAcceptedAdjustedLimit and not state.acceptedIsPreview and
      0 < int(state.acceptedMonoTime) <= now_ns and now_ns - int(state.acceptedMonoTime) <= ENGAGE_ACCEPTED_MAX_AGE_NS and
      number(float(state.acceptedAdjustedLimit), positive=True)):
    return float(state.acceptedAdjustedLimit)
  offsets = getattr(settings, 'offsets', None)
  selection = getattr(settings, 'selection', None)
  if offsets is None or selection is None:
    return None
  readings = {str(r.source): r for r in state.sourceReadings}
  for source in (s for s in getattr(selection, 'slots', ()) if s is not None):
    name = str(getattr(source, 'value', source))
    if name == 'dashboard':
      # Only Card's own current ACM packet counts for the dashboard.
      speed = (float(dashboard.speed_mps) if dashboard is not None and str(getattr(dashboard.status, 'value', dashboard.status)) == 'valid'
               and 0 < int(dashboard.observed_ns) <= now_ns <= int(dashboard.valid_until_ns) else None)
    else:
      reading = readings.get(name)
      speed = float(reading.speedLimit) if reading is not None and str(reading.observationKind) == 'valid' else None
    if speed is not None and number(speed, positive=True):
      target = speed_domain.adjusted_limit(speed, offsets)
      if target is not None:
        return target
  return None


class RivianSlcSetSpeed:
  def __init__(self):
    self.engaged = False
    self.engage_ns = 0
    self.engage_target: float | None = None
    self.last_target: float | None = None

  def reset(self) -> None:
    self.engaged = False
    self.engage_target = None
    self.last_target = None

  def update(self, card, cs, now_ns: int, set_cruise_speed) -> float | None:
    """Return the SET (m/s) pushed to the harness this cycle, if any."""
    if not (getattr(card, 'slc_control_enabled', False) and card.CP.openpilotLongitudinalControl and
            cs.canValid and not cs.canTimeout and cs.cruiseState.available and cs.cruiseState.enabled):
      self.reset()
      return None
    after_ns = int(getattr(card, 'slc_source_floor_ns', 0))
    is_metric = bool(getattr(card, 'is_metric', False))
    if not self.engaged:
      self.engaged, self.engage_ns = True, now_ns
      # Dashboard (ACM sign) limits only qualify against Card's own matching packet.
      evidence = getattr(getattr(getattr(card, 'CI', None), 'CS', None), 'dashboard_limit', None)
      observation = evidence.observation if evidence is not None else None
      # The limit on screen, never an earlier acceptance that differs from it (as for Tesla's set-speed rule).
      target, current = slc_physical.engagement_target(card.sm, observation, getattr(card, 'slc_producer_session', ''),
                                                       now_ns, after_ns=after_ns, current_only=True)
      if current is None:
        # Nothing on screen: never a stale acceptance (see module docstring).
        settings = getattr(card, 'slc_configuration', (False, None))[1]
        target = engagement_fallback(card.sm, now_ns, settings, observation, after_ns=after_ns)
      self.engage_target = _rounded_mps(target, is_metric) if target is not None else None
      self.last_target = self.engage_target
      if self.last_target is None:
        # An older acceptance left unused is the baseline, not a change to follow right after engaging.
        baseline = accepted_target(card.sm, now_ns, after_ns=after_ns)
        self.last_target = _rounded_mps(baseline, is_metric) if baseline is not None else None
    if any(b.type in CRUISE_BUTTONS for b in cs.buttonEvents):
      self.engage_target = None
    if self.engage_target is not None and now_ns - self.engage_ns <= ENGAGE_HOLD_NS:
      if abs(float(cs.cruiseState.speed) - self.engage_target) > TARGET_EPSILON_MPS:
        set_cruise_speed(self.engage_target)
        return self.engage_target
      return None
    self.engage_target = None
    accepted = accepted_target(card.sm, now_ns, after_ns=after_ns)
    if accepted is None:
      return None
    target = _rounded_mps(accepted, is_metric)
    if self.last_target is not None and abs(target - self.last_target) <= TARGET_EPSILON_MPS:
      return None
    self.last_target = target
    set_cruise_speed(target)
    return target
