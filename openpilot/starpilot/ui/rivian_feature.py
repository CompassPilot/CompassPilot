"""Rivian Extreme-harness steering and Always On Lateral preferences, selected at startup, and Follow Rivian Navigation for every Rivian."""
import math

from opendbc.car.rivian.harness_aol import HARNESS_FLAGS
from opendbc.car.rivian.values import RivianFlags
from openpilot.starpilot.saved_document import commit_exact
from openpilot.starpilot.saved_source import read_saved
from openpilot.starpilot.ui.feature_settings_state import FeatureRow

ANGLE_KEYS = ('RivianAngleControl', 'RivianAngleSpeedControl', 'RivianAngleMinimumSpeed')
AOL_KEYS = ('AOLBrakeBehavior', 'AOLStartupBehavior')
LANE_GUARD = 'RivianLaneGuard'
ENHANCED_TURNS = 'RivianEnhancedTurns'
NAV_TURN_PROMPTS = 'RivianNavTurnPrompts'  # Rivian-FSD: openpilot/starpilot/car/rivian/fsd/nav_prompt.py
PARALLAX_DRIVE = 'RivianParallaxDrive'     # Rivian-FSD: openpilot/starpilot/car/rivian/fsd/parallax_gate.py
NAV_SYNC = 'RivianNavSync'                 # every Rivian: openpilot/starpilot/car/rivian/nav_sync/gate.py
KEYS = frozenset(ANGLE_KEYS + AOL_KEYS + (LANE_GUARD, ENHANCED_TURNS, NAV_TURN_PROMPTS, PARALLAX_DRIVE, NAV_SYNC))
# Matches Rivian-src: whole display-unit speeds from 0 (angle at every speed) to 99.
SPEED_MINIMUM, SPEED_MAXIMUM = 0, 99
BRAKE_CHOICES = {b'1': 'Remain Active', b'0': 'Disengage'}
STARTUP_CHOICES = {b'0': 'On Entering Drive', b'1': 'After Engagement'}
APPLIES = ' Applies after the next startup.'


def _choice(table, raw, default):
  return table.get(default if raw is None else raw)


def _speed(raw):
  """Saved or requested whole speed in display units; None when out of range."""
  if raw is None:
    return 20
  try:
    number = float(raw)
  except ValueError:
    return None
  if not math.isfinite(number) or number != int(number) or not SPEED_MINIMUM <= number <= SPEED_MAXIMUM:
    return None
  return int(number)


class RivianFeature:
  def __init__(self, owner):
    self.params = owner.params
    self.authority = owner.authority
    self.vehicle_params = owner.vehicle_params
    self.vehicle_fingerprint = owner.vehicle_fingerprint

  def capability(self):
    cp = self.vehicle_params()
    try:
      if cp is None or cp.brand != 'rivian' or not int(cp.flags) & HARNESS_FLAGS:
        return None
      return (str(cp.carFingerprint), str(cp.brand), int(cp.flags), bool(cp.openpilotLongitudinalControl))
    except (AttributeError, TypeError, ValueError):
      return None

  def brand_capability(self):
    """Any Rivian: R1T or R1S, with the stock harness or the Extreme harness."""
    cp = self.vehicle_params()
    try:
      if cp is None or cp.brand != 'rivian':
        return None
      return (str(cp.carFingerprint), str(cp.brand), int(cp.flags), bool(cp.openpilotLongitudinalControl))
    except (AttributeError, TypeError, ValueError):
      return None

  def _metric(self):
    return read_saved(self.params, 'IsMetric', 8)[0] == b'1'

  def _nav_sync_row(self, allowed, capability):
    raw, readable = read_saved(self.params, NAV_SYNC, 8)
    valid = readable and raw in (None, b'0', b'1')
    return FeatureRow(NAV_SYNC, 'Follow Rivian Navigation', ('On' if raw == b'1' else 'Off') if valid else 'Invalid saved choice',
                      source=raw, choices=('Off', 'On') if valid else (), default_value='Off',
                      available=allowed and valid, capability=capability,
                      reason=("When you start a route on the Rivian's screen, its next stop becomes the StarPilot navigation " +
                              "destination, charging stops included, and changes or ends with the Rivian's route. A destination " +
                              "you pick in StarPilot stays until the Rivian's next stop changes. Needs a Rivian sign-in " +
                              '(Rivian navigation, on the Vehicle page), StarPilot navigation on, and internet while driving. ' +
                              'Applies right away.') if valid else 'Invalid saved choice')

  def rows(self, parked):
    capability = self.capability()
    if capability is None:
      brand = self.brand_capability()
      # A Rivian on the stock harness has none of the harness preferences below, only this one.
      return () if brand is None else (self._nav_sync_row(parked and self.authority('parked_preferences'), brand),)
    allowed = parked and self.authority('parked_preferences')
    saved = {key: read_saved(self.params, key, 8) for key in KEYS}
    rows = []
    if capability[2] & RivianFlags.ANGLE_HARNESS:
      for key, label, reason in (
        ('RivianAngleControl', 'Angle Steering',
         'Steer through the Extreme harness angle channel. Driver input hands control back to torque.'),
        ('RivianAngleSpeedControl', 'Speed-Based Angle Steering',
         'Use angle steering only above the minimum speed below, and torque at lower speeds.'),
      ):
        raw, readable = saved[key]
        valid = readable and raw in (None, b'0', b'1')
        enabled_parent = key == 'RivianAngleControl' or saved['RivianAngleControl'][0] == b'1'
        rows.append(FeatureRow(key, label, ('On' if raw == b'1' else 'Off') if valid else 'Invalid saved choice',
                               source=raw, choices=('Off', 'On') if valid else (), default_value='Off',
                               available=allowed and valid and enabled_parent, capability=capability,
                               reason=(reason + APPLIES) if valid else 'Invalid saved choice'))
      raw, readable = saved['RivianAngleMinimumSpeed']
      value = _speed(raw)
      valid = readable and value is not None
      unit = 'km/h' if self._metric() else 'mph'
      rows.append(FeatureRow('RivianAngleMinimumSpeed', 'Angle Steering Minimum Speed',
                             str(value) if valid else 'Invalid saved choice', source=raw,
                             step=1.0 if valid else 0.0, minimum=SPEED_MINIMUM, maximum=SPEED_MAXIMUM,
                             unit=unit, default_value='20', capability=capability,
                             available=allowed and valid and saved['RivianAngleSpeedControl'][0] == b'1',
                             reason=('Speed at or above which Speed-Based Angle Steering selects angle. '
                                     '0 selects angle at every speed.' + APPLIES)
                             if valid else 'Invalid saved choice'))
      raw, readable = saved[LANE_GUARD]
      valid = readable and raw in (None, b'0', b'1')
      rows.append(FeatureRow(LANE_GUARD, 'Lane Guard', ('On' if raw == b'1' else 'Off') if valid else 'Invalid saved choice',
                             source=raw, choices=('Off', 'On') if valid else (), default_value='Off',
                             available=allowed and valid, capability=capability,
                             reason=('Steers the truck back when its body gets within 0.25 m of a lane line or road edge, '
                                     'and leaves it alone otherwise. Pauses with the blinker or your hands on the wheel. '
                                     'Applies right away.') if valid else 'Invalid saved choice'))
      raw, readable = saved[ENHANCED_TURNS]
      valid = readable and raw in (None, b'0', b'1')
      rows.append(FeatureRow(ENHANCED_TURNS, 'Enhanced Turns', ('On' if raw == b'1' else 'Off') if valid else 'Invalid saved choice',
                             source=raw, choices=('Off', 'On') if valid else (), default_value='Off',
                             available=allowed and valid, capability=capability,
                             reason=('Starts a signalled turn below 20 mph a little later and wider, to keep the rear wheels '
                                     'off the inside curb. Needs Automatic Turn Initiation. Applies right away.')
                             if valid else 'Invalid saved choice'))
      raw, readable = saved[NAV_TURN_PROMPTS]
      valid = readable and raw in (None, b'0', b'1')
      rows.append(FeatureRow(NAV_TURN_PROMPTS, 'Navigation Turn Prompts',
                             ('On' if raw == b'1' else 'Off') if valid else 'Invalid saved choice',
                             source=raw, choices=('Off', 'On') if valid else (), default_value='Off',
                             available=allowed and valid, capability=capability,
                             reason=('Experimental. While a StarPilot route is guiding, chimes and asks you to signal about '
                                     '8 seconds (at least 150 m) before each turn, exit or fork. Your blinker confirms the '
                                     'turn; turn assistance then works as usual. Applies right away.')
                             if valid else 'Invalid saved choice'))
      if capability[0] == 'RIVIAN_R1T':
        # R1T only: the head needs the truck's Chestnut and the tapped Big graph on the device (parallax_gate.py).
        raw, readable = saved[PARALLAX_DRIVE]
        valid = readable and raw in (None, b'0', b'1')
        rows.append(FeatureRow(PARALLAX_DRIVE, 'Parallax Driving (experimental)',
                               ('On' if raw == b'1' else 'Off') if valid else 'Invalid saved choice',
                               source=raw, choices=('Off', 'On') if valid else (), default_value='Off',
                               available=allowed and valid, capability=capability,
                               reason=("Experimental. comma's Parallax head steers and sets the acceleration from the big "
                                       'driving model on the Chestnut. The radar lead, the set speed and the steering limits '
                                       'stay in force. Needs the Chestnut and the Parallax model file on the device; without '
                                       'them, or after a failure, the normal model drives. Lane Guard, lane centering and '
                                       'turn assistance do not act while it drives. Applies after the next startup.')
                               if valid else 'Invalid saved choice'))
    rows.append(self._nav_sync_row(allowed, capability))
    for key, label, table, default, reason in (
      ('AOLBrakeBehavior', 'AOL While Braking', BRAKE_CHOICES, b'1',
       'Keep Always On Lateral steering while you brake, or disengage it with the brake pedal.'),
      ('AOLStartupBehavior', 'AOL Startup', STARTUP_CHOICES, b'0',
       'Arm Always On Lateral when you shift into Drive, or wait for cruise engagement or the half-up stalk.'),
    ):
      raw, readable = saved[key]
      value = _choice(table, raw, default) if readable else None
      rows.append(FeatureRow(key, label, value or 'Invalid saved choice', source=raw,
                             choices=tuple(table.values()) if value else (), default_value=table[default],
                             available=allowed and value is not None, capability=capability,
                             reason=(reason + APPLIES) if value else 'Invalid saved choice'))
    return tuple(rows)

  def _encode(self, key, value):
    if key in ('RivianAngleControl', 'RivianAngleSpeedControl', LANE_GUARD, ENHANCED_TURNS, NAV_TURN_PROMPTS, PARALLAX_DRIVE, NAV_SYNC):
      return {'Off': b'0', 'On': b'1'}.get(value)
    if key == 'RivianAngleMinimumSpeed':
      speed = _speed(value.encode()) if isinstance(value, str) else None
      return f'{float(speed):.1f}'.encode() if speed is not None else None
    table = BRAKE_CHOICES if key == 'AOLBrakeBehavior' else STARTUP_CHOICES
    return next((raw for raw, label in table.items() if label == value), None)

  def apply(self, request):
    raw = self._encode(request.key, request.value) if request.key in KEYS else None
    # Boolean rows are confirmed through the shared vehicle-preference question.
    confirmed = request.confirmation or request.key not in ('RivianAngleControl', 'RivianAngleSpeedControl')
    if (raw is None or not confirmed or request.related_source is not None or request.direction or
        (request.expected is not None and (type(request.expected) is not bytes or len(request.expected) > 8))):
      return False

    # Follow Rivian Navigation is offered on every Rivian; the rest need the harness.
    capability = self.brand_capability if request.key == NAV_SYNC else self.capability

    def authorized():
      return (self.authority('parked_preferences') and bool(request.vehicle_fingerprint) and
              self.vehicle_fingerprint() == request.vehicle_fingerprint and request.capability is not None and
              capability() == request.capability)

    result = commit_exact(self.params, key=request.key, max_bytes=8, expected=request.expected, raw=raw,
                          authorized=authorized, temp_prefix='.rivian-')
    return result.committed and result.verified
