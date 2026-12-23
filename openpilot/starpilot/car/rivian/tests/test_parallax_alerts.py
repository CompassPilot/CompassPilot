"""selfdrived's Parallax alerts (parallax_alerts.py): the head's blinker request, the route's prompt winning over it, and
the notice when the head takes over or gives up."""
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from openpilot.common.realtime import DT_CTRL
from openpilot.starpilot.car.rivian.fsd import parallax_alerts as pa
from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason, State, Status

T = (0., 2., 4., 6., 8., 10.)
ROOT = Path(__file__).resolve().parents[5]


class FakeAlert:
  def __init__(self, text1, text2, status, size, priority, visual, audible, duration):
    self.alert_text_1, self.alert_text_2, self.alert_size, self.audible_alert = text1, text2, size, audible
    self.alert_type = self.event_type = ''


@pytest.fixture(autouse=True)
def events(monkeypatch):
  """selfdrived's events module, or a stand-in with the same names on a host where its messaging library is not built."""
  try:
    from openpilot.selfdrive.selfdrived import events as real
    return real
  except ImportError:
    enum = lambda *names: NS(**{name: name for name in names})  # noqa: E731
    fake = NS(Alert=FakeAlert, AlertStatus=enum('normal'), AlertSize=enum('small', 'mid'), Priority=enum('LOW'),
              VisualAlert=enum('none'), AudibleAlert=enum('none', 'prompt'))
    monkeypatch.setattr(pa, '_events', lambda: fake)
    return fake


def status(left=0., right=0., *, state=State.ACTIVE, reason=Reason.NONE, far_left=0.):
  drives = state == State.ACTIVE
  return Status(state, reason, drives, 'V4.2.10', drives, request_t=T if drives else (),
                left_blinker_probs=(left, left, far_left, far_left, far_left, far_left) if drives else (),
                right_blinker_probs=(right,) * 6 if drives else ())


class Link:
  def __init__(self):
    self.current = None

  def status(self, sm):
    return self.current


class Drive:
  """selfdrived stepping at 100 Hz with whatever status the model frame carries."""

  def __init__(self):
    self.link, self.alerts = Link(), pa.ParallaxAlerts()
    self.left = self.right = False
    self.route_prompts = False
    self.chimes = []

  def step(self, current, seconds=DT_CTRL):
    self.link.current = current
    shown = []
    for _ in range(max(1, round(seconds / DT_CTRL))):
      shown = self.alerts.update(self.link, None, NS(leftBlinker=self.left, rightBlinker=self.right), route_prompts=self.route_prompts)
      if shown:                                   # selfdrived shows one alert; here always the first
        if shown[0].audible_alert == pa._events().AudibleAlert.prompt:
          self.chimes.append(shown[0].alert_text_1)
        self.alerts.selected(shown[0])
    return shown

  def requests(self, current, seconds=DT_CTRL):
    return [alert.alert_text_1 for alert in self.step(current, seconds) if alert.event_type == pa.REQUEST_EVENT]


@pytest.fixture
def drive():
  d = Drive()
  d.step(status(), pa.NOTICE_TIME + 1.)   # past the "Parallax Driving" notice
  d.chimes.clear()
  return d


def test_scores_use_the_near_horizons_only():
  assert pa.request_score(T, (.1, .9, .2, .2, .2, .2)) == .9
  assert pa.request_score(T, (.1, .2, .99, .99, .99, .99)) == .2      # 4 s and beyond do not ask yet
  assert pa.request_score(T, ()) == 0. and pa.request_score((), (.9,)) == 0.
  assert pa.request_score(T, (float('nan'),) * 6) == 0.


def test_a_request_turns_on_after_half_a_second_of_high_probability(drive):
  assert drive.requests(status(left=.9), pa.ON_TIME - 2 * DT_CTRL) == []
  assert drive.requests(status(left=.9), 3 * DT_CTRL) == ['Left Blinker Requested']
  alert = drive.step(status(left=.9))[0]
  assert alert.alert_type == pa.REQUEST_ALERTS['left'] and alert.event_type == pa.REQUEST_EVENT


def test_a_short_spike_or_a_far_horizon_asks_nothing(drive):
  assert drive.requests(status(left=.9), .3) == []
  assert drive.requests(status(left=.1), .3) == []
  assert drive.requests(status(far_left=.99), 5.) == []


def test_the_blinker_clears_it_and_keeps_it_quiet_for_a_while(drive):
  assert drive.requests(status(right=.9), 1.) == ['Right Blinker Requested']
  drive.right = True
  assert drive.requests(status(right=.9)) == []                       # the driver did it
  drive.right = False
  assert drive.requests(status(right=.9), pa.RECENT_BLINKER_TIME - 1.) == []   # nothing right after a blinker
  # and it comes back only once the probability has been low again
  assert drive.requests(status(right=.9), 5.) == []
  drive.requests(status(right=.1), pa.OFF_TIME + .1)
  assert drive.requests(status(right=.9), 1.) == ['Right Blinker Requested']


def test_a_request_clears_when_the_probability_stays_low_or_after_the_timeout(drive):
  assert drive.requests(status(left=.9), 1.) == ['Left Blinker Requested']
  assert drive.requests(status(left=.1), pa.OFF_TIME - .1) == ['Left Blinker Requested']
  assert drive.requests(status(left=.1), .2) == []
  assert drive.requests(status(left=.9), 1.) == ['Left Blinker Requested']
  assert drive.requests(status(left=.9), pa.MAX_TIME) == []           # ignored for 8 s: gone until it has been low again
  assert drive.requests(status(left=.9), 3.) == []


def test_it_chimes_once_per_request(drive):
  drive.requests(status(left=.9), 4.)
  assert set(drive.chimes) == {'Left Blinker Requested'}
  assert len(drive.chimes) == round(pa.CHIME_TIME / DT_CTRL)           # half a second of the alert carries the sound
  drive.chimes.clear()
  drive.requests(status(left=.9), 2.)
  assert drive.chimes == []


def test_the_routes_prompt_wins_while_a_route_is_guiding(drive):
  drive.route_prompts = True
  assert drive.requests(status(left=.9), 3.) == []                    # followed, not shown
  assert drive.alerts.requested == {'left'}
  drive.route_prompts = False                                          # the route ended mid-request: it shows, without waiting again
  assert drive.requests(status(left=.9)) == ['Left Blinker Requested']


def test_requests_are_read_only_while_the_head_drives(drive):
  assert drive.requests(status(left=.9), 1.) == ['Left Blinker Requested']
  assert drive.requests(status(state=State.FALLBACK, reason=Reason.INPUTS)) == []
  assert drive.requests(None) == []
  assert drive.requests(status(left=.9), pa.ON_TIME - 2 * DT_CTRL) == []      # starts over


def test_the_notice_when_the_head_takes_over_and_when_it_gives_up():
  d = Drive()
  assert d.step(status(state=State.LOADING)) == [] and d.step(status(state=State.WARMUP), 2.) == []
  shown = d.step(status())
  assert [(a.alert_text_1, a.alert_text_2) for a in shown] == [('Parallax Driving', 'V4.2.10')]
  assert shown[0].event_type == pa.STATE_EVENT and d.chimes == []
  assert d.step(status(), pa.NOTICE_TIME + .1) == []
  shown = d.step(status(state=State.FALLBACK, reason=Reason.INPUTS))
  # the head gave up its command: the tapped Big's own action drives until the head is back
  assert [(a.alert_text_1, a.alert_text_2) for a in shown] == [('Parallax Off', 'Big model driving: inputs missing')]
  d.step(status(state=State.FALLBACK, reason=Reason.INPUTS), pa.NOTICE_TIME + .1)
  assert len(d.chimes) == round(pa.CHIME_TIME / DT_CTRL) and set(d.chimes) == {'Parallax Off'}
  # warming up again is not news; driving again is
  assert d.step(status(state=State.FALLBACK, reason=Reason.INPUTS), 1.) == []
  assert d.step(status())[0].alert_text_1 == 'Parallax Driving'
  # Parallax over for the drive: the small model drives, and the notice says why
  for reason, text in ((Reason.PERSISTENT, 'too many failures'), (Reason.TIMING, 'model too slow'), (Reason.WORKER_DIED, 'model process stopped'),
                       (Reason.NON_FINITE, 'invalid model output')):
    d = Drive()
    d.step(status())
    shown = d.step(status(state=State.DISABLED, reason=reason))
    assert (shown[0].alert_text_1, shown[0].alert_text_2) == ('Parallax Off', f'StarPilot model driving: {text}')


def test_a_cycle_without_a_status_is_not_a_state_change(drive):
  assert drive.step(None, 1.) == []
  assert drive.step(status(), 1.) == []        # still driving: no second "Parallax Driving"


def test_a_load_failure_before_the_head_ever_drove_is_told_once():
  d = Drive()
  shown = d.step(status(state=State.DISABLED, reason=Reason.MODEL_FILE))
  assert shown[0].alert_text_2 == 'StarPilot model driving: model file missing or changed'
  assert d.step(status(state=State.DISABLED, reason=Reason.MODEL_FILE), pa.NOTICE_TIME + .1) == []


def test_other_cars_get_nothing():
  alerts = pa.ParallaxAlerts()
  assert alerts.update(None, None, NS(leftBlinker=False, rightBlinker=False), route_prompts=False) == []


def test_selfdrived_wires_the_alerts_behind_the_link_and_lets_the_route_win():
  source = (ROOT / 'openpilot/selfdrive/selfdrived/selfdrived.py').read_text()
  block = source[source.index("parallax_link = getattr(self, 'parallax_link', None)"):source.index('availability_warning = bool(')]
  assert block.startswith("parallax_link = getattr(self, 'parallax_link', None)\n    if parallax_link is not None:")
  assert ("route_prompts = bool(getattr(self, 'nav_turn_prompts_enabled', False) and "
          "nav_prompt.guiding_route(self.sm, now_ns) is not None)") in block
  assert 'self.parallax_alerts.update(parallax_link, self.sm, CS, route_prompts=route_prompts)' in block
  assert 'clear_event_types.update(event for event in parallax_alerts.EVENT_TYPES' in block
  assert 'if parallax_link is not None:\n      self.parallax_alerts.selected(self.AM.current_alert)' in source
  # the navigation prompt itself is unchanged by a guiding route check that only moved into its own function
  nav = (ROOT / 'openpilot/starpilot/car/rivian/fsd/nav_prompt.py').read_text()
  assert 'nav = guiding_route(sm, now_ns)' in nav
