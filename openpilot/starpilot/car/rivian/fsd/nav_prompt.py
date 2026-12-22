"""Navigation turn prompts (Rivian-FSD, R1T Extreme/XNR angle harness only).

The truck cannot turn its own blinker on, so when a StarPilot route has a turn coming up, selfdrived asks the driver
to signal ("Signal Left for turn") with a short chime. The driver's stalk is the confirmation: with the matching
blinker on, the existing TurnIntent / signal_turn path takes the turn exactly as before. Nothing here steers,
brakes or changes a desire; it only adds an alert. Shown engaged or not, while the toggle is on and a route is guiding.

Adapted from comma's model_requests.py (a request turns on, clears when the driver does it or after a timeout, and
blinker requests stay quiet while a blinker is on), driven by the route instead of a model probability:
- a prompt starts once the maneuver is within clip(PROMPT_LEAD_TIME * speed, PROMPT_MIN_DISTANCE, PROMPT_MAX_DISTANCE),
  but never closer than PROMPT_LATEST_START (too late to be useful: the driver is already at the turn);
- it clears when the matching blinker comes on, the maneuver is passed or replaced (next step, reroute, new
  destination), or after PROMPT_MAX_TIME; after any of these it never comes back for that maneuver;
- a matching blinker already on when the window opens counts as confirmed: no prompt at all. A blinker before the
  window opens (a lane change) or one still on from the previous maneuver confirms nothing;
- no prompt starts while any blinker is on or within RECENT_BLINKER_TIME after one was on; an active prompt hides
  while only the other blinker (or the hazards) is on, and its timeout keeps running;
- the chime plays once per maneuver, however often the prompt is hidden and shown again.

Maneuvers (route_engine's Mapbox vocabulary; Google routes are mapped into it). Modifiers left/slightLeft/sharpLeft
prompt left and right/slightRight/sharpRight prompt right for:
  turn ("turn"), end of road ("turn"), off ramp ("exit"), on ramp ("ramp"), fork ("fork").
Nothing else prompts: continue, new name, merge, depart, arrive, roundabouts/rotaries, notifications, use lane, and
any straight or U-turn modifier (a U-turn is the driver's own maneuver; the turn logic does not take U-turns).

A maneuver is identified by the drive, the navigation session and revision, its type/modifier/text, and its anchor:
the route distance left after the maneuver point (remainingDistanceMeters - distanceMeters), which stays constant for
a step and moves when the route is recalculated.
"""
from collections import deque
from dataclasses import dataclass
import math

from openpilot.common.realtime import DT_CTRL
from openpilot.starpilot.car.rivian.signal_turn import applies
from openpilot.starpilot.navigation.intent import MAX_AGE_NS, SERVICE
from openpilot.starpilot.navigation.wire import navigation_state

KEY = 'RivianNavTurnPrompts'
EVENT_TYPE = 'rivianNavTurnPrompt'
ALERT_TYPES = {'left': 'rivianNavTurnPromptLeft/warning', 'right': 'rivianNavTurnPromptRight/warning'}

PROMPT_LEAD_TIME = 8.0          # s before the maneuver point at the current speed
PROMPT_MIN_DISTANCE = 150.      # m, the window never opens later than this
PROMPT_MAX_DISTANCE = 300.      # m, nor earlier than this (8 s at 84 mph)
PROMPT_LATEST_START = 50.       # m, a prompt never starts closer than this
PROMPT_MAX_TIME = 15.0          # s, a prompt the driver ignores clears after this (150 m at 22 mph)
RECENT_BLINKER_TIME = 1.0       # s, no prompt starts this soon after either blinker was on
CHIME_TIME = 0.5                # s the prompt is shown with its chime; soundd samples at 20 Hz
ANCHOR_TOLERANCE = 30.          # m, a route anchor further off than this is a different maneuver
MAX_DT = 0.5                    # s, longest step counted toward the timers (selfdrived runs at DT_CTRL)
DONE_MEMORY = 16                # maneuvers remembered as done

LEFT = ('left', 'slightLeft', 'sharpLeft')
RIGHT = ('right', 'slightRight', 'sharpRight')
NOUNS = {'turn': 'turn', 'end of road': 'turn', 'off ramp': 'exit', 'on ramp': 'ramp', 'fork': 'fork'}


def prompt_side(maneuver_type, modifier) -> str | None:
  """'left', 'right' or None (no prompt) for a navigation maneuver."""
  if str(maneuver_type) not in NOUNS:
    return None
  return 'left' if modifier in LEFT else 'right' if modifier in RIGHT else None


def trigger_distance(speed: float) -> float:
  speed = speed if math.isfinite(speed) and speed > 0. else 0.
  return min(PROMPT_MAX_DISTANCE, max(PROMPT_MIN_DISTANCE, PROMPT_LEAD_TIME * speed))


@dataclass(frozen=True)
class Upcoming:
  key: tuple            # (drive, session, revision, type, modifier, text)
  anchor: float         # m of route left after the maneuver point
  side: str             # 'left' or 'right'
  noun: str             # 'turn', 'exit', 'ramp', 'fork'
  distance: float       # m to the maneuver point now

  def same(self, other) -> bool:
    return other is not None and self.key == other.key and abs(self.anchor - other.anchor) <= ANCHOR_TOLERANCE


def guiding_route(sm, now_ns: int):
  """The navigation state while a StarPilot route of this drive is guiding and fresh, else None."""
  try:
    nav, device = navigation_state(sm[SERVICE]), sm['deviceState']
    stamp = sm.logMonoTime[SERVICE]
    if (nav is None or not sm.valid[SERVICE] or not sm.alive[SERVICE] or not nav.enabled or not nav.controlValid or
        nav.status != 'guiding' or not nav.sessionId or not nav.revision or
        not 0 < nav.frameMonoTime <= stamp <= now_ns <= nav.frameMonoTime + MAX_AGE_NS or
        not device.started or not 0 < device.startedMonoTime == nav.startedMonoTime or
        not nav.startedMonoTime <= nav.locationMonoTime <= now_ns <= nav.locationMonoTime + MAX_AGE_NS):
      return None
    return nav
  except (KeyError, AttributeError, TypeError, ValueError):
    return None


def upcoming_maneuver(sm, now_ns: int, v_ego: float) -> Upcoming | None:
  """The guiding route's next maneuver when it is one that prompts; None for anything stale, invalid or not a turn."""
  try:
    nav = guiding_route(sm, now_ns)
    if nav is None:
      return None
    instruction = nav.instruction
    kind, modifier = str(instruction.maneuverType), str(instruction.maneuverModifier)
    side = prompt_side(kind, modifier)
    distance, remaining = float(instruction.distanceMeters), float(instruction.remainingDistanceMeters)
    if side is None or not math.isfinite(distance) or not math.isfinite(remaining) or distance < 0:
      return None
    # Route distance is measured at the last location fix (published at 1 Hz).
    speed = v_ego if math.isfinite(v_ego) and v_ego > 0. else 0.
    now_distance = distance - speed * (now_ns - nav.locationMonoTime) / 1e9
    key = (int(nav.startedMonoTime), str(nav.sessionId), str(nav.revision), kind, modifier, str(instruction.text))
    return Upcoming(key, remaining - distance, side, NOUNS[kind], now_distance)
  except (KeyError, AttributeError, TypeError, ValueError):
    return None


class PromptState:
  """Per-maneuver prompt state machine. update() returns the side being prompted, or None."""

  def __init__(self):
    self.done = deque(maxlen=DONE_MEMORY)
    self.reset()

  def reset(self):
    self.done.clear()
    self.current: Upcoming | None = None
    self.active = False
    self.active_time = 0.
    self.blinker_off_time = math.inf  # s since either blinker was last on
    self.chime_time = 0.  # s the current maneuver's prompt was on screen with its chime
    self.carried = False  # a blinker on since before this maneuver became current (the last turn's)
    self.last_ns = None

  @property
  def chimed(self) -> bool:
    return self.chime_time >= CHIME_TIME

  def is_done(self, maneuver: Upcoming) -> bool:
    return any(maneuver.same(row) for row in self.done)

  def finish(self):
    if self.current is not None and not self.is_done(self.current):
      self.done.append(self.current)
    self.active = False

  def update(self, upcoming: Upcoming | None, left: bool, right: bool, speed: float, now_ns: int) -> str | None:
    dt = 0. if self.last_ns is None else min(MAX_DT, max(0., (now_ns - self.last_ns) / 1e9))
    self.last_ns = now_ns
    signaling = bool(left or right)
    self.blinker_off_time = 0. if signaling else self.blinker_off_time + dt
    if upcoming is None:
      # Stale or non-turn guidance: show nothing, but keep what this maneuver already did.
      return None
    if not upcoming.same(self.current):
      if self.active:
        self.finish()  # passed (next step) or rerouted while prompting
      self.carried = signaling and self.current is not None
      self.current, self.active, self.active_time, self.chime_time = upcoming, False, 0., 0.
    else:
      self.current = upcoming  # same maneuver, newer distance
    self.carried = self.carried and signaling
    if self.is_done(upcoming):
      return None
    if upcoming.distance <= 0.:
      self.finish()  # passed
      return None
    matching = (left and not right) if upcoming.side == 'left' else (right and not left)
    # Only a blinker inside the window confirms: one far before it is a lane change, and one left on from the
    # previous turn is not for this one (no prompt starts until it is off).
    if matching and not self.carried and (self.active or upcoming.distance <= trigger_distance(speed)):
      self.finish()  # confirmed, or already on when the window opened
      return None
    if self.active:
      self.active_time += dt
      if self.active_time >= PROMPT_MAX_TIME:
        self.finish()
        return None
      return None if signaling else upcoming.side
    if (PROMPT_LATEST_START <= upcoming.distance <= trigger_distance(speed) and not signaling and
        self.blinker_off_time >= RECENT_BLINKER_TIME):
      self.active, self.active_time = True, 0.
      return upcoming.side
    return None


def prompt_alert(side: str, noun: str, *, chime: bool):
  from openpilot.selfdrive.selfdrived.events import Alert, AlertSize, AlertStatus, AudibleAlert, Priority, VisualAlert
  alert = Alert(f"Signal {side.title()} for {noun}", "", AlertStatus.normal, AlertSize.small, Priority.LOW,
                VisualAlert.none, AudibleAlert.prompt if chime else AudibleAlert.none, .1)
  alert.alert_type, alert.event_type = ALERT_TYPES[side], EVENT_TYPE
  return alert


class NavTurnPrompt:
  """selfdrived hook: update() each cycle for the alerts to add, then selected() with the alert that was chosen."""

  def __init__(self):
    self.state = PromptState()

  def update(self, cp, sm, cs, *, enabled: bool, now_ns: int) -> list:
    if not enabled or not applies(cp) or SERVICE not in sm.valid:
      self.state.reset()
      return []
    try:
      device = sm['deviceState']
      drive = int(device.startedMonoTime) if device.started else 0
      if drive <= 0 or (self.state.current is not None and self.state.current.key[0] != drive):
        self.state.reset()
      in_drive = cs.canValid and not cs.canTimeout and str(cs.gearShifter) == 'drive'
      upcoming = upcoming_maneuver(sm, now_ns, float(cs.vEgo)) if drive > 0 and in_drive else None
      side = self.state.update(upcoming, bool(cs.leftBlinker), bool(cs.rightBlinker), float(cs.vEgo), now_ns)
    except (KeyError, AttributeError, TypeError, ValueError):
      return []
    if side is None or self.state.current is None:
      return []
    return [prompt_alert(side, self.state.current.noun, chime=not self.state.chimed)]

  def selected(self, current):
    """Counts how long the chiming prompt was the alert on screen, so the chime plays once per maneuver."""
    from openpilot.selfdrive.selfdrived.events import AudibleAlert
    if current.alert_type in ALERT_TYPES.values() and current.audible_alert == AudibleAlert.prompt:
      self.state.chime_time += DT_CTRL
