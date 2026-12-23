"""selfdrived's alerts for Parallax Driving (Rivian-FSD): the head's blinker request and a short notice when it takes over
or gives up. Nothing here steers, brakes or changes engagement; like nav_prompt.py it only adds alerts.

Blinker request (comma's selfdrive/selfdrived/model_requests.py, the blinker rows). The head forecasts the probability
that the driver has each blinker on at 0, 2, ... 10 s. A request turns on when the highest probability up to
REQUEST_HORIZON ahead stays above ON_PROB for ON_TIME, and clears when either blinker comes on, when it stays below
OFF_PROB for OFF_TIME, or after MAX_TIME; it comes back only once the probability has been low again. No request starts
while a blinker is on or was on in the last RECENT_BLINKER_TIME. The truck cannot turn its own blinker on, so the alert
("Left Blinker Requested") asks the driver, with one chime per request.

The navigation turn prompts (nav_prompt.py) ask for the same blinker from the route. When both could fire for a turn the
route's prompt wins: while the navigation prompts are on and a route is guiding, the head's requests are followed but not
shown. Requests are read only while the head drives; anything else resets them.

State notice: "Parallax Driving" for NOTICE_TIME when the head takes over, and "Parallax Off" with the reason and one chime
when it gives up a command it had (the tapped Big model's own action drives until the head is back) or when Parallax ends
for the rest of the drive (the StarPilot small model drives; if Big was driving, selfdrived's own "Big Model Failed" comes
with it, as for any Chestnut model that fails). comma's "Reverse Requested" alert and its "Blinker seen" alert (which
replaces the lane-change prompts while a head drives) are not ported.
"""
import math

from openpilot.common.realtime import DT_CTRL
from openpilot.starpilot.car.rivian.fsd.parallax_wire import REASON_TEXT, Reason, State

REQUEST_EVENT = 'rivianParallaxBlinker'
STATE_EVENT = 'rivianParallaxState'
EVENT_TYPES = (REQUEST_EVENT, STATE_EVENT)
REQUEST_ALERTS = {'left': 'rivianParallaxBlinkerLeft/warning', 'right': 'rivianParallaxBlinkerRight/warning'}
STATE_ALERT = 'rivianParallaxState/warning'

REQUEST_HORIZON = 2.0       # s, a request uses the highest probability at the horizons up to this far ahead
ON_PROB = 0.75              # a request turns on after its probability stays above this for ON_TIME
ON_TIME = 0.5               # s
OFF_PROB = 0.375            # a request clears after its probability stays below this for OFF_TIME
OFF_TIME = 1.0              # s
MAX_TIME = 8.0              # s, a request clears after this even if the probability stays high
RECENT_BLINKER_TIME = 10.0  # s, no blinker request starts this soon after either blinker was on
CHIME_TIME = 0.5            # s an alert is shown with its chime; soundd samples at 20 Hz
NOTICE_TIME = 3.0           # s the state notice stays up
SIDES = ('left', 'right')


def request_score(t, probs) -> float:
  """Highest probability at the horizons up to REQUEST_HORIZON. 0 when the lists are empty or do not match."""
  if len(t) == 0 or len(t) != len(probs):
    return 0.
  score = 0.
  for horizon, prob in zip(t, probs, strict=True):
    if horizon <= REQUEST_HORIZON and math.isfinite(prob):
      score = max(score, prob)
  return score


class RequestState:
  def __init__(self):
    self.active = False
    self.armed = True
    self.high_time = 0.
    self.low_time = 0.
    self.active_time = 0.

  def update(self, score: float, done: bool, can_start: bool = True) -> bool:
    self.high_time = self.high_time + DT_CTRL if score > ON_PROB else 0.
    self.low_time = self.low_time + DT_CTRL if score < OFF_PROB else 0.
    if self.low_time >= OFF_TIME:
      self.armed = True

    if self.active:
      self.active_time += DT_CTRL
      if done or self.low_time >= OFF_TIME or self.active_time >= MAX_TIME:
        self.active = False
        self.armed = self.low_time >= OFF_TIME
    elif self.armed and can_start and not done and self.high_time >= ON_TIME:
      self.active = True
      self.armed = False
      self.active_time = 0.
    return self.active


class BlinkerRequests:
  """update() every selfdrived cycle (DT_CTRL): the sides whose request is on."""

  def __init__(self):
    self.reset()

  def reset(self):
    self.states = [RequestState() for _ in SIDES]
    self.scores = [0., 0.]
    self.blinker_off_time = float('inf')   # s since either blinker was last on

  def update(self, status, left_blinker: bool, right_blinker: bool) -> list[str]:
    """status: the parallax_wire.Status of the current model frame while the head drives, else None."""
    signaling = bool(left_blinker or right_blinker)
    self.blinker_off_time = 0. if signaling else self.blinker_off_time + DT_CTRL
    if status is None or not status.drives:
      self.states = [RequestState() for _ in SIDES]
      self.scores = [0., 0.]
      return []
    self.scores = [request_score(status.request_t, status.left_blinker_probs),
                   request_score(status.request_t, status.right_blinker_probs)]
    blinker_quiet = self.blinker_off_time < RECENT_BLINKER_TIME
    return [side for side, state, score in zip(SIDES, self.states, self.scores, strict=True)
            if state.update(score, signaling, not blinker_quiet)]


def _events():
  from openpilot.selfdrive.selfdrived import events
  return events


def _alert(text1: str, text2: str, alert_type: str, event_type: str, *, chime: bool):
  e = _events()
  alert = e.Alert(text1, text2, e.AlertStatus.normal, e.AlertSize.small if not text2 else e.AlertSize.mid, e.Priority.LOW,
                  e.VisualAlert.none, e.AudibleAlert.prompt if chime else e.AudibleAlert.none, .1)
  alert.alert_type, alert.event_type = alert_type, event_type
  return alert


class ParallaxAlerts:
  """selfdrived hook: update() each cycle for the alerts to add, then selected() with the alert that was chosen."""

  def __init__(self):
    self.requests = BlinkerRequests()
    self.request_chime = dict.fromkeys(SIDES, 0.)   # s each side's request was on screen with its chime
    self.requested: set[str] = set()
    self.last_state = None
    self.notice = None            # (text1, text2, chime)
    self.notice_time = 0.
    self.notice_chime = 0.

  def _notice(self, status):
    """The state notice to start on this cycle's state change, if any."""
    if status is None:
      return   # a cycle without this frame's status says nothing about the head
    state, previous = status.state, self.last_state
    self.last_state = state
    if state == previous:
      return
    if state == State.ACTIVE:
      self.notice, self.notice_time, self.notice_chime = ('Parallax Driving', status.head_name, False), 0., 0.
    elif state == State.DISABLED or (state == State.FALLBACK and previous == State.ACTIVE):
      reason = REASON_TEXT.get(status.reason, '') if status.reason != Reason.NONE else ''
      text = ('StarPilot model driving' if state == State.DISABLED else 'Big model driving') + (f': {reason}' if reason else '')
      self.notice, self.notice_time, self.notice_chime = ('Parallax Off', text, True), 0., 0.

  def update(self, link, sm, cs, *, route_prompts: bool) -> list:
    """link: this process's parallax_wire.Link (None where Parallax cannot run). route_prompts: the navigation turn prompts
    are on and a route is guiding, so the route asks for the blinkers and the head's requests stay silent."""
    if link is None:
      return []
    try:
      status = link.status(sm)
      sides = self.requests.update(status, bool(cs.leftBlinker), bool(cs.rightBlinker))
    except (KeyError, AttributeError, TypeError, ValueError):
      return []
    alerts = []
    self._notice(status)
    if self.notice is not None:
      self.notice_time += DT_CTRL
      if self.notice_time > NOTICE_TIME:
        self.notice = None
      else:
        text1, text2, chime = self.notice
        alerts.append(_alert(text1, text2, STATE_ALERT, STATE_EVENT, chime=chime and self.notice_chime < CHIME_TIME))
    for side in SIDES:
      if side not in sides:
        self.request_chime[side] = 0.
    self.requested = set(sides)
    if not route_prompts:
      for side in sides:
        alerts.append(_alert(f'{side.title()} Blinker Requested', '', REQUEST_ALERTS[side], REQUEST_EVENT,
                             chime=self.request_chime[side] < CHIME_TIME))
    return alerts

  def selected(self, current) -> None:
    """Counts how long a chiming alert was the one on screen, so each chime plays once."""
    if current.audible_alert != _events().AudibleAlert.prompt:
      return
    if current.alert_type == STATE_ALERT:
      self.notice_chime += DT_CTRL
    for side, alert_type in REQUEST_ALERTS.items():
      if current.alert_type == alert_type:
        self.request_chime[side] += DT_CTRL
