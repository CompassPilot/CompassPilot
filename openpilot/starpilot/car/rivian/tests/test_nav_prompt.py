"""Rivian-FSD navigation turn prompts: maneuver mapping, timing, clearing, gating and registration."""
import json
import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from opendbc.car.rivian.values import CAR, RivianFlags
from openpilot.common.realtime import DT_CTRL
from openpilot.starpilot.car.rivian.fsd import nav_prompt as npm
from openpilot.starpilot.car.rivian.fsd.nav_prompt import (
  ALERT_TYPES, CHIME_TIME, EVENT_TYPE, KEY, PROMPT_LATEST_START, PROMPT_MAX_TIME, PROMPT_MIN_DISTANCE,
  RECENT_BLINKER_TIME, NavTurnPrompt, prompt_side, trigger_distance,
)

ROOT = Path(__file__).resolve().parents[5]
DRIVE = 10_000_000_000
STEP_NS = int(DT_CTRL * 1e9)
R1T_ANGLE = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=int(RivianFlags.ANGLE_HARNESS))
R1S_STOCK = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1, flags=0)
LONG_ONLY = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=int(RivianFlags.LONGITUDINAL_HARNESS))


class SM(dict):
  def __init__(self, **kwargs):
    super().__init__(**kwargs)
    self.valid = dict.fromkeys(kwargs, True)
    self.alive = dict.fromkeys(kwargs, True)
    self.logMonoTime = dict.fromkeys(kwargs, DRIVE)


class Drive:
  """A truck driving toward a maneuver: selfdrived steps at 100 Hz, navigation publishes once a second."""

  def __init__(self, distance=400., speed=15., kind='turn', modifier='right', text='Turn right onto Main St',
               cp=R1T_ANGLE, enabled=True, remaining_after=2000.):
    self.now = DRIVE + 60_000_000_000
    self.distance, self.speed, self.cp, self.enabled = distance, speed, cp, enabled
    self.remaining_after = remaining_after
    self.instruction = NS(text=text, maneuverType=kind, maneuverModifier=modifier, distanceMeters=distance,
                          remainingDistanceMeters=distance + remaining_after)
    self.nav = NS(version=2, enabled=True, controlValid=True, status='guiding', sessionId='session', revision='one',
                  frameMonoTime=self.now, startedMonoTime=DRIVE, locationMonoTime=self.now, instruction=self.instruction)
    self.sm = SM(starpilotNavigation=NS(navigation=self.nav), deviceState=NS(started=True, startedMonoTime=DRIVE))
    self.cs = NS(canValid=True, canTimeout=False, gearShifter='drive', vEgo=speed, leftBlinker=False, rightBlinker=False)
    self.prompt = NavTurnPrompt()
    self.next_fix = self.now
    self.publish = True

  def maneuver(self, *, kind=None, modifier=None, text=None, distance=None, remaining_after=None):
    if distance is not None:
      self.distance = distance
    if remaining_after is not None:
      self.remaining_after = remaining_after
    for field, value in (('maneuverType', kind), ('maneuverModifier', modifier), ('text', text)):
      if value is not None:
        setattr(self.instruction, field, value)
    self.next_fix = self.now  # publish right away

  def step(self):
    """One selfdrived cycle; returns the alerts the prompt adds, after the alert manager selected the first."""
    self.now += STEP_NS
    self.distance -= self.speed * DT_CTRL
    self.cs.vEgo = self.speed
    if self.publish and self.now >= self.next_fix:
      self.next_fix = self.now + 1_000_000_000
      self.instruction.distanceMeters = max(0., self.distance)
      self.instruction.remainingDistanceMeters = max(0., self.distance) + self.remaining_after
      self.nav.frameMonoTime = self.nav.locationMonoTime = self.now
      self.sm.logMonoTime['starpilotNavigation'] = self.now
    alerts = self.prompt.update(self.cp, self.sm, self.cs, enabled=self.enabled, now_ns=self.now)
    from openpilot.selfdrive.selfdrived.events import EmptyAlert
    self.prompt.selected(alerts[0] if alerts else EmptyAlert)
    return alerts

  def row(self):
    alerts = self.step()
    return self.distance, alerts

  def run(self, seconds):
    """[(distance after the cycle, alerts)] for each cycle."""
    return [self.row() for _ in range(round(seconds / DT_CTRL))]

  def until(self, distance):
    rows = []
    while self.distance > distance:
      rows.append(self.row())
    return rows


def shown(rows):
  return [distance for distance, alerts in rows if alerts]


# --- maneuver mapping ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize('kind,modifier,side', [
  ('turn', 'left', 'left'), ('turn', 'sharpLeft', 'left'), ('turn', 'slightLeft', 'left'),
  ('turn', 'right', 'right'), ('turn', 'sharpRight', 'right'), ('turn', 'slightRight', 'right'),
  ('end of road', 'left', 'left'), ('off ramp', 'slightRight', 'right'), ('on ramp', 'left', 'left'),
  ('fork', 'slightLeft', 'left'), ('fork', 'right', 'right'),
])
def test_turn_like_maneuvers_prompt(kind, modifier, side):
  assert prompt_side(kind, modifier) == side


@pytest.mark.parametrize('kind,modifier', [
  ('turn', 'straight'), ('turn', 'uturn'), ('continue', 'straight'), ('continue', 'left'), ('continue', 'slightRight'),
  ('new name', 'left'), ('merge', 'slightLeft'), ('depart', 'right'), ('arrive', 'right'), ('arrive', 'left'),
  ('roundabout', 'right'), ('rotary', 'left'), ('roundabout turn', 'right'), ('exit roundabout', 'right'),
  ('notification', 'right'), ('use lane', 'left'), ('', 'left'), ('turn', ''), ('turn', 'none'),
])
def test_straight_continue_arrive_and_other_maneuvers_never_prompt(kind, modifier):
  assert prompt_side(kind, modifier) is None
  drive = Drive(kind=kind, modifier=modifier)
  assert not shown(drive.until(0.))


def test_trigger_distance_is_eight_seconds_with_a_150_m_floor_and_300_m_cap():
  assert trigger_distance(0.) == trigger_distance(float('nan')) == trigger_distance(-3.) == PROMPT_MIN_DISTANCE == 150.
  assert trigger_distance(10.) == 150.
  assert trigger_distance(25.) == pytest.approx(200.)
  assert trigger_distance(50.) == 300.


# --- timing -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('speed,window', [(8., 150.), (15., 150.), (25., 200.), (31., 248.)])
def test_prompt_starts_at_the_trigger_distance_and_says_which_way(speed, window):
  drive = Drive(distance=window + 150., speed=speed)
  rows = drive.until(PROMPT_LATEST_START)
  distances = shown(rows)
  assert distances, 'no prompt'
  # Dead-reckoned between 1 Hz fixes: starts within one cycle of the window.
  assert window - speed * DT_CTRL * 2 <= distances[0] <= window + 1e-6
  alert = next(alerts for _, alerts in rows if alerts)[0]
  assert alert.alert_text_1 == 'Signal Right for turn'
  assert alert.alert_type == ALERT_TYPES['right'] and alert.event_type == EVENT_TYPE


@pytest.mark.parametrize('kind,modifier,text', [('turn', 'left', 'Signal Left for turn'),
                                                ('end of road', 'right', 'Signal Right for turn'),
                                                ('off ramp', 'slightRight', 'Signal Right for exit'),
                                                ('on ramp', 'left', 'Signal Left for ramp'),
                                                ('fork', 'slightLeft', 'Signal Left for fork')])
def test_prompt_text(kind, modifier, text):
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 10., kind=kind, modifier=modifier)
  alerts = [alerts for _, alerts in drive.until(100.) if alerts]
  assert alerts and alerts[0][0].alert_text_1 == text


def test_no_prompt_starts_closer_than_the_latest_start_distance():
  drive = Drive(distance=PROMPT_LATEST_START - 1., speed=5.)
  assert not shown(drive.until(0.))
  # An active prompt keeps going inside it until the maneuver point.
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=12.)
  distances = shown(drive.until(-5.))
  assert distances[0] > PROMPT_LATEST_START and min(distances) < 2.


def test_chime_plays_once_per_maneuver_for_the_chime_time():
  from openpilot.selfdrive.selfdrived.events import AudibleAlert
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 1., speed=10.)
  sounds = [alerts[0].audible_alert for _, alerts in drive.until(100.) if alerts]
  chimes = [sound == AudibleAlert.prompt for sound in sounds]
  assert chimes[0] and not chimes[-1]
  assert sum(chimes) == round(CHIME_TIME / DT_CTRL)
  assert chimes == sorted(chimes, reverse=True)
  # Hidden by a stale route and shown again: no second chime.
  drive.publish = False
  assert not drive.run(3.)[-1][1]
  drive.publish = True
  sounds = [alerts[0].audible_alert for _, alerts in drive.run(1.) if alerts]
  assert sounds and AudibleAlert.prompt not in sounds


# --- clearing -----------------------------------------------------------------------------------------------------

def test_matching_blinker_clears_and_the_prompt_never_returns_for_that_maneuver():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 20., speed=10.)
  assert shown(drive.until(120.))
  drive.cs.rightBlinker = True
  assert not drive.step()
  assert not shown(drive.run(2.))
  drive.cs.rightBlinker = False  # e.g. cancelled after a lane change into the turn lane
  assert not shown(drive.until(0.))


def test_matching_blinker_already_on_never_prompts():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 20., speed=10., modifier='left')
  drive.cs.leftBlinker = True
  assert not shown(drive.until(100.))
  drive.cs.leftBlinker = False
  assert not shown(drive.until(0.))


def test_matching_blinker_before_the_window_is_a_lane_change_not_a_confirmation():
  drive = Drive(distance=400., speed=10.)
  drive.cs.rightBlinker = True  # moving into the right lane early
  assert not shown(drive.until(300.))
  drive.cs.rightBlinker = False
  distances = shown(drive.until(50.))
  assert distances and distances[0] <= PROMPT_MIN_DISTANCE
  # Kept on into the window instead: confirmed there.
  drive = Drive(distance=400., speed=10.)
  drive.cs.rightBlinker = True
  drive.until(140.)
  drive.cs.rightBlinker = False
  assert not shown(drive.until(0.))


def test_blinker_left_on_from_the_previous_turn_does_not_confirm_the_next():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=8.)
  assert shown(drive.until(100.))
  drive.cs.rightBlinker = True
  drive.until(2.)
  # Next step right after the turn, while the blinker is still on: quiet until it self-cancels, then prompt.
  drive.maneuver(text='Turn right onto 2nd St', distance=120., remaining_after=900.)
  assert not shown(drive.run(1.))
  drive.cs.rightBlinker = False
  assert not shown(drive.run(RECENT_BLINKER_TIME - .05))
  alerts = [alerts for _, alerts in drive.run(.2) if alerts]
  assert alerts and alerts[0][0].alert_text_1 == 'Signal Right for turn'


def test_other_blinker_or_hazards_hold_the_start_and_hide_an_active_prompt():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 20., speed=10.)
  drive.cs.leftBlinker = True  # changing lanes away first
  assert not shown(drive.until(130.))
  drive.cs.leftBlinker = False
  quiet = drive.run(RECENT_BLINKER_TIME - .05)
  assert not shown(quiet)
  assert shown(drive.run(.2))
  drive.cs.leftBlinker = drive.cs.rightBlinker = True  # hazards are not a confirmation
  assert not shown(drive.run(1.))
  drive.cs.leftBlinker = drive.cs.rightBlinker = False
  assert shown(drive.run(.1))


def test_timeout_clears_without_reraising():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=4.)
  rows = drive.until(0.)
  distances = shown(rows)
  assert distances
  shown_time = len(distances) * DT_CTRL
  assert shown_time == pytest.approx(PROMPT_MAX_TIME, abs=.05)
  assert distances[-1] > 50.  # gave up well before the turn at 4 m/s, and stayed quiet after


def test_passing_the_maneuver_clears_and_the_next_one_prompts_on_its_own():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10.)
  assert shown(drive.until(60.))
  # The route moves on to the next step: a left turn 140 m later.
  drive.maneuver(modifier='left', text='Turn left onto Oak Ave', distance=140., remaining_after=1500.)
  alerts = drive.step()
  assert alerts and alerts[0].alert_text_1 == 'Signal Left for turn'
  # The next maneuver is a non-turn: nothing.
  drive.maneuver(kind='arrive', modifier='right', text='Arrive', distance=120., remaining_after=0.)
  assert not shown(drive.until(0.))


def test_distance_reaching_the_maneuver_point_clears_even_before_the_next_fix():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10.)
  assert shown(drive.until(1.))
  drive.publish = False  # last fix said ~1 m: dead reckoning reaches 0 before nav moves on
  rows = drive.run(.5)
  assert not rows[-1][1]


def test_route_change_clears_and_a_rerouted_turn_is_a_new_maneuver():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10.)
  assert shown(drive.until(120.))
  drive.nav.revision = 'two'  # new destination: the next maneuver is far away
  drive.maneuver(modifier='left', text='Turn left onto Elm St', distance=800., remaining_after=5000.)
  assert not drive.step()
  assert not shown(drive.run(2.))
  # Off route, recalculated: same street, but the route ahead changed, so it is a new maneuver.
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10.)
  assert shown(drive.until(120.))
  drive.cs.rightBlinker = True
  assert not drive.step()
  drive.cs.rightBlinker = False
  drive.maneuver(distance=130., remaining_after=1200.)
  drive.run(RECENT_BLINKER_TIME + .1)
  assert shown(drive.run(.5))


def test_gps_and_route_length_jitter_keep_the_same_maneuver():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10.)
  assert shown(drive.until(120.))
  drive.cs.rightBlinker = True
  drive.step()
  drive.cs.rightBlinker = False
  drive.maneuver(remaining_after=drive.remaining_after + 20.)  # step lengths rescaled a little
  assert not shown(drive.until(0.))


@pytest.mark.parametrize('field,value', [('controlValid', False), ('enabled', False), ('status', 'routing'),
                                        ('status', 'arrived'), ('sessionId', ''), ('revision', ''),
                                        ('startedMonoTime', 1), ('version', 1)])
def test_invalid_or_stale_navigation_shows_nothing(field, value):
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10.)
  setattr(drive.nav, field, value)
  assert not shown(drive.until(50.))


def test_stale_navigation_hides_and_resumes_the_same_prompt():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10.)
  assert shown(drive.until(140.))
  drive.publish = False
  rows = drive.run(4.)
  assert shown(rows) and not rows[-1][1]  # shown until the last fix is 2.5 s old
  drive.publish = True
  assert shown(drive.run(.5))


@pytest.mark.parametrize('field,value', [('gearShifter', 'reverse'), ('gearShifter', 'park'), ('canValid', False),
                                        ('canTimeout', True)])
def test_only_in_drive_with_valid_can(field, value):
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10.)
  setattr(drive.cs, field, value)
  assert not shown(drive.until(50.))


def test_new_drive_forgets_old_maneuvers():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10.)
  drive.cs.rightBlinker = True
  drive.until(120.)
  drive.cs.rightBlinker = False
  state = drive.prompt.state
  assert state.done
  drive.sm['deviceState'].startedMonoTime = drive.nav.startedMonoTime = DRIVE + 1
  drive.step()
  assert not state.done


# --- gating -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('cp,expected', [(R1T_ANGLE, True), (R1S_STOCK, False), (LONG_ONLY, False),
                                         (NS(brand='ford', flags=int(RivianFlags.ANGLE_HARNESS)), False), (None, False)])
def test_only_the_r1t_angle_harness(cp, expected):
  assert npm.applies(cp) == expected
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10., cp=cp)
  assert bool(shown(drive.until(60.))) == expected


def test_off_shows_nothing_and_turning_it_off_clears_the_prompt():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10., enabled=False)
  assert not shown(drive.until(120.))
  drive.enabled = True
  assert shown(drive.run(.2))
  drive.enabled = False
  assert not drive.step()


def test_unsubscribed_navigation_is_inert():
  drive = Drive(distance=PROMPT_MIN_DISTANCE + 5., speed=10.)
  del drive.sm.valid['starpilotNavigation']
  assert not shown(drive.until(60.))


# --- Galaxy toggle and registration ---------------------------------------------------------------------------------

class Params:
  def __init__(self, root):
    self.root = root

  def get_param_path(self, key):
    return str(self.root / key)


def feature(tmp_path, cp):
  from openpilot.starpilot.ui.rivian_feature import RivianFeature
  owner = NS(params=Params(tmp_path), authority=lambda _: True, vehicle_params=lambda: cp, vehicle_fingerprint=lambda: 'fp')
  return RivianFeature(owner)


def test_galaxy_toggle_is_r1t_angle_harness_only_and_off_by_default(tmp_path):
  from openpilot.starpilot.ui.rivian_feature import KEYS, NAV_TURN_PROMPTS
  assert NAV_TURN_PROMPTS == KEY and KEY in KEYS
  cp = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=int(RivianFlags.ANGLE_HARNESS), openpilotLongitudinalControl=False)
  rows = {row.key: row for row in feature(tmp_path, cp).rows(parked=True)}
  row = rows[KEY]
  assert row.label == 'Navigation Turn Prompts'
  assert row.value == 'Off' and row.default_value == 'Off' and row.choices == ('Off', 'On') and row.available
  (tmp_path / KEY).write_bytes(b'1')
  assert {row.key: row for row in feature(tmp_path, cp).rows(parked=True)}[KEY].value == 'On'
  assert not {row.key: row for row in feature(tmp_path, cp).rows(parked=False)}[KEY].available
  for other in (NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1, flags=0, openpilotLongitudinalControl=False),
                NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=int(RivianFlags.LONGITUDINAL_HARNESS),
                   openpilotLongitudinalControl=True)):
    assert KEY not in {row.key for row in feature(tmp_path, other).rows(parked=True)}
  rivian = feature(tmp_path, cp)
  assert rivian._encode(KEY, 'On') == b'1' and rivian._encode(KEY, 'Off') == b'0' and rivian._encode(KEY, 'x') is None


def test_param_and_description_are_registered():
  header = (ROOT / 'openpilot/common/params_keys.h').read_text()
  assert re.search(r'\{"' + KEY + r'", \{PERSISTENT, BOOL, "0"\}\}', header)
  from openpilot.starpilot.galaxy.setting_descriptions import DESCRIPTIONS
  assert KEY in DESCRIPTIONS
  inventory = json.loads((ROOT / 'openpilot/starpilot/galaxy/tests/description-key-inventory.json').read_text())
  assert KEY in inventory
  from openpilot.starpilot.ui.vehicle_bool import VEHICLE_BOOL_KEYS
  assert KEY not in VEHICLE_BOOL_KEYS  # applies right away, no startup confirmation


def test_selfdrived_subscribes_only_where_it_applies_and_wires_the_hooks():
  source = (ROOT / 'openpilot/selfdrive/selfdrived/selfdrived.py').read_text()
  assert 'nav_prompt_services = [nav_prompt.SERVICE] if nav_prompt.applies(self.CP) else []' in source
  assert 'ignore += nav_prompt_services' in source
  assert source.count('self.nav_turn_prompts_enabled = nav_prompt.applies(self.CP) and self.params.get_bool(nav_prompt.KEY)') == 2
  assert 'self.nav_turn_prompt.selected(self.AM.current_alert)' in source
  assert 'clear_event_types.add(nav_prompt.EVENT_TYPE)' in source


def test_actual_selfdrived_alert_path_prompts_disengaged_and_clears_on_the_blinker(monkeypatch):
  from opendbc.car import structs
  from openpilot.cereal import messaging
  from openpilot.selfdrive.selfdrived.alertmanager import AlertManager
  from openpilot.selfdrive.selfdrived.events import AudibleAlert, Events
  from openpilot.selfdrive.selfdrived.selfdrived import SelfdriveD
  from openpilot.selfdrive.selfdrived.state import StateMachine
  from openpilot.starpilot.aol.runtime import AxisDecision
  from openpilot.starpilot.controllers.mode_actions import SwitchbackCooldown
  from openpilot.starpilot.longitudinal.enhanced_stop_alert import HoldAlertState
  from openpilot.starpilot.navigation.wire import navigation_envelope
  daemon = SelfdriveD.__new__(SelfdriveD)
  daemon.aol_axis_decision = AxisDecision()
  daemon.CP = structs.CarParams(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=int(RivianFlags.ANGLE_HARNESS))
  daemon.AM = AlertManager()
  daemon.sm = messaging.SubMaster(['deviceState', 'starpilotNavigation'])
  daemon.events, daemon.enabled, daemon.personality, daemon.is_metric = Events(), False, 1, True
  daemon.state_machine = StateMachine()
  daemon.switchback_capable = False
  daemon.switchback_cooldown = SwitchbackCooldown()
  daemon.force_stop_hold_alert = HoldAlertState()
  daemon.nav_turn_prompts_enabled = True
  now = [DRIVE + 60_000_000_000]
  daemon.switchback_setting_ns = now[0] + 100_000_000_000
  daemon.switchback_cooldown_ns = 0
  monkeypatch.setattr('openpilot.selfdrive.selfdrived.selfdrived.time.monotonic_ns', lambda: now[0])
  car_state = structs.CarState(gearShifter="drive", canValid=True, vEgo=10.)

  def publish(distance):
    device = messaging.new_message('deviceState', valid=True, logMonoTime=now[0])
    device.deviceState.started, device.deviceState.startedMonoTime = True, DRIVE
    nav = messaging.new_message('starpilotNavigation', valid=True, logMonoTime=now[0])
    nav.starpilotNavigation = navigation_envelope({
      'sessionId': 'session', 'frameMonoTime': now[0], 'startedMonoTime': DRIVE, 'revision': 'one', 'enabled': True,
      'status': 'guiding', 'controlValid': True, 'locationMonoTime': now[0],
      'instruction': {'text': 'Turn left onto Main St', 'maneuverType': 'turn', 'maneuverModifier': 'left',
                      'distanceMeters': distance, 'remainingDistanceMeters': distance + 900.}})
    daemon.sm.update_msgs(now[0] / 1e9, [device.as_reader(), nav.as_reader()])

  def tick(frame, distance):
    now[0] += STEP_NS
    if frame % 100 == 0:
      publish(distance)
    daemon.sm.frame = frame
    daemon.update_alerts(car_state)
    return daemon.AM.current_alert

  current = [tick(frame, 165. - frame * .1) for frame in range(300)]
  types = [alert.alert_type for alert in current]
  assert ALERT_TYPES['left'] in types
  first = types.index(ALERT_TYPES['left'])
  assert 150. - 1.5 <= 165. - first * .1 <= 150.
  assert current[first].alert_text_1 == 'Signal Left for turn' and current[first].audible_alert == AudibleAlert.prompt
  assert current[-1].alert_type == ALERT_TYPES['left'] and current[-1].audible_alert == AudibleAlert.none
  car_state.leftBlinker = True
  assert tick(300, 135.).alert_type != ALERT_TYPES['left']
  car_state.leftBlinker = False
  assert all(tick(frame, 165. - frame * .1).alert_type != ALERT_TYPES['left'] for frame in range(301, 1100))
