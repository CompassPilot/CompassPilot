"""Follow Rivian Navigation: how a Rivian stop reaches StarPilot navigation, and who wins when both have one.

Everything runs against a real NavigationOwner in a temporary directory. No network.
"""

import base64
import json

import pytest

from openpilot.starpilot.car.rivian.nav_sync import bridge as rb
from openpilot.starpilot.car.rivian.nav_sync import handoff as ho
from openpilot.starpilot.car.rivian.nav_sync.feed import TRIP_INFO, TRIP_PROGRESS, Target, TripTracker
from openpilot.starpilot.car.rivian.nav_sync.handoff import FollowMemory, NavigationHandoff
from openpilot.starpilot.car.rivian.tests.test_nav_sync import (
  NOW, charger, choose, coordinates, destination, end_navigation, feed, navigation, place, trip_info, trip_progress,
)

def target(lat=45.5, lon=-122.6, label="Home", kind="place", index=0, count=1, trip_id="t1"):
  return Target(kind, lat, lon, label, index, count, trip_id)


class Clock:
  def __init__(self):
    self.now = 100.0

  def __call__(self):
    return self.now


# ---- names ----

def test_new_trip_sets_the_destination_with_its_place_name(tmp_path):
  t, owner = TripTracker(), navigation(tmp_path)
  w = NavigationHandoff(owner)
  feed(t, TRIP_INFO, trip_info(place(45.5, -122.6, name="Timberline Lodge")))
  assert w.apply(t.target()) == "set the destination to stop 1 of 1"
  dest = destination(owner)
  assert dest["name"] == "Timberline Lodge" and dest["source"] == "rivian" and coordinates(owner) == {"latitude": 45.5, "longitude": -122.6}
  assert owner.read()["recents"] == []


def test_a_charging_stop_rivian_added_is_followed_and_named(tmp_path):
  t, owner = TripTracker(), navigation(tmp_path)
  w = NavigationHandoff(owner)
  feed(t, TRIP_INFO, trip_info(charger(45.1, -122.1, label="Rivian Adventure Network", system_added=True, status=2),
                               place(45.5, -122.6, name="Cabin", status=3)))
  assert "charging stop 1 of 2" in w.apply(t.target())
  assert destination(owner)["name"] == "Charging: Rivian Adventure Network" and coordinates(owner)["latitude"] == pytest.approx(45.1)


@pytest.mark.parametrize("label, kind, expected", [
  ("", "place", "Rivian destination"),
  ("   ", "place", "Rivian destination"),
  ("", "chargingStop", "Charging stop"),
  ("Caf\u00e9 \u5c71\n\x00Annex\t2", "place", "Caf\u00e9 \u5c71 Annex 2"),
  ("x" * 400, "place", "x" * 256),
])
def test_stop_names_are_never_empty_unprintable_or_too_long(tmp_path, label, kind, expected):
  owner = navigation(tmp_path)
  stop = target(label=label, kind=kind)
  assert ho.place_name(stop) == expected
  assert NavigationHandoff(owner).apply(stop) is not None
  assert destination(owner)["name"] == expected


# ---- target changes ----

def test_a_new_rivian_destination_replaces_the_one_followed(tmp_path):
  t, owner = TripTracker(), navigation(tmp_path)
  w = NavigationHandoff(owner)
  feed(t, TRIP_INFO, trip_info(place(45.5, -122.6, name="Home"), trip_id="t1"))
  w.apply(t.target())
  feed(t, TRIP_INFO, trip_info(place(47.6, -122.3, name="Seattle"), trip_id="t2"), ts=NOW + 30, now=NOW + 30)
  assert w.apply(t.target()) == "set the destination to stop 1 of 1"
  assert destination(owner)["name"] == "Seattle" and destination(owner)["source"] == "rivian"


def test_the_destination_moves_to_the_next_stop_when_rivian_reports_it(tmp_path):
  t, owner = TripTracker(), navigation(tmp_path)
  w = NavigationHandoff(owner)
  feed(t, TRIP_INFO, trip_info(place(1.0, 1.0, "Bakery"), charger(2.0, 2.0, label="Fast Charge", system_added=True), place(3.0, 3.0, "Cabin")))
  w.apply(t.target())
  assert destination(owner)["name"] == "Bakery"
  end_navigation(owner)   # StarPilot arrived at the bakery and ended its route
  feed(t, TRIP_PROGRESS, trip_progress(1), ts=NOW + 60, now=NOW + 60)
  assert "charging stop 2 of 3" in w.apply(t.target())
  assert destination(owner)["name"] == "Charging: Fast Charge"
  feed(t, TRIP_PROGRESS, trip_progress(2), ts=NOW + 120, now=NOW + 120)
  assert "stop 3 of 3" in w.apply(t.target())
  assert destination(owner)["name"] == "Cabin" and coordinates(owner) == {"latitude": 3.0, "longitude": 3.0}


def test_the_same_target_is_written_once(tmp_path):
  owner = navigation(tmp_path)
  w = NavigationHandoff(owner)
  w.apply(target())
  revision = owner.read()["revision"]
  for _ in range(50):
    assert w.apply(target()) is None
  assert owner.read()["revision"] == revision, "a rewrite would make StarPilot navigation route again"


# ---- precedence between the Rivian's stop and a destination picked in StarPilot ----

def test_a_destination_picked_in_starpilot_after_the_sync_wins_until_the_rivian_target_changes(tmp_path):
  t, owner = TripTracker(), navigation(tmp_path)
  w = NavigationHandoff(owner)
  feed(t, TRIP_INFO, trip_info(place(1.0, 1.0, "Airport"), place(3.0, 3.0, "Hotel")))
  w.apply(t.target())
  choose(owner, "Parking garage", 1.01, 1.01)
  for step in range(1, 30):   # the Rivian keeps reporting the same stop (reroutes, replays)
    feed(t, TRIP_INFO, trip_info(place(1.0, 1.0, "Airport"), place(3.0, 3.0, "Hotel")), ts=NOW + step, now=NOW + step)
    assert w.apply(t.target()) is None
  assert destination(owner)["name"] == "Parking garage"
  feed(t, TRIP_PROGRESS, trip_progress(1), ts=NOW + 60, now=NOW + 60)   # the Rivian moves on to its next stop
  assert "stop 2 of 2" in w.apply(t.target())
  assert destination(owner)["name"] == "Hotel" and destination(owner)["source"] == "rivian"


def test_a_destination_picked_in_starpilot_before_the_rivian_trip_is_replaced_by_it(tmp_path):
  t, owner = TripTracker(), navigation(tmp_path)
  w = NavigationHandoff(owner)
  choose(owner, "Yesterday's errand", 10.0, 10.0)
  assert w.apply(t.target()) is None and destination(owner)["name"] == "Yesterday's errand", "no Rivian trip: nothing is touched"
  feed(t, TRIP_INFO, trip_info(place(45.5, -122.6, name="Home")))
  w.apply(t.target())
  assert destination(owner)["name"] == "Home"


def test_ending_navigation_in_starpilot_sticks_until_the_rivian_target_changes(tmp_path):
  t, owner = TripTracker(), navigation(tmp_path)
  w = NavigationHandoff(owner)
  feed(t, TRIP_INFO, trip_info(place(1.0, 1.0, "A"), place(3.0, 3.0, "B")))
  w.apply(t.target())
  end_navigation(owner)
  assert w.apply(t.target()) is None and destination(owner) is None
  feed(t, TRIP_PROGRESS, trip_progress(1), ts=NOW + 5, now=NOW + 5)
  w.apply(t.target())
  assert destination(owner)["name"] == "B"


def test_cancelling_the_rivian_trip_leaves_the_same_place_when_the_driver_picked_it_by_hand(tmp_path):
  t, owner = TripTracker(), navigation(tmp_path)
  w = NavigationHandoff(owner)
  feed(t, TRIP_INFO, trip_info(place(45.5, -122.6, name="Home")))
  w.apply(t.target())
  choose(owner, "Home", 45.5, -122.6)   # same coordinates, but now it is the driver's own destination
  feed(t, TRIP_INFO, b"", ts=NOW + 10, now=NOW + 10)
  t.tick(NOW + 20)
  assert "left it" in w.apply(t.target())
  assert destination(owner)["name"] == "Home"


def test_cancelling_the_rivian_trip_after_starpilot_already_ended_navigation_changes_nothing(tmp_path):
  t, owner = TripTracker(), navigation(tmp_path)
  w = NavigationHandoff(owner)
  feed(t, TRIP_INFO, trip_info(place(45.5, -122.6)))
  w.apply(t.target())
  end_navigation(owner)
  revision = owner.read()["revision"]
  feed(t, TRIP_INFO, b"", ts=NOW + 10, now=NOW + 10)
  t.tick(NOW + 20)
  assert "left it" in w.apply(t.target())
  assert owner.read()["revision"] == revision and w.apply(t.target()) is None


# ---- revision conflicts, refusals and retries ----

class Meddling:
  """A NavigationOwner where something else changes navigation between this caller's read and its write."""

  def __init__(self, owner, times, change):
    self.owner, self.times, self.change = owner, times, change
    self.follows = self.unfollows = 0

  def read_routing(self):
    return self.owner.read_routing()

  def _meddle(self):
    if self.times > 0:
      self.times -= 1
      self.change(self.owner)

  def follow(self, *args, **kwargs):
    self.follows += 1
    self._meddle()
    return self.owner.follow(*args, **kwargs)

  def unfollow(self, *args, **kwargs):
    self.unfollows += 1
    self._meddle()
    return self.owner.unfollow(*args, **kwargs)


def save_a_favorite(owner):
  owner.favorite({"name": "Work", "latitude": 20.0, "longitude": 20.0}, owner.read()["revision"], True)


def test_a_change_between_reading_and_writing_is_decided_again_not_overwritten(tmp_path):
  owner = navigation(tmp_path)
  meddling = Meddling(owner, 1, save_a_favorite)
  w = NavigationHandoff(meddling)
  assert w.apply(target()) == "set the destination to stop 1 of 1"
  assert meddling.follows == 2, "the first write named an old revision and was refused"
  assert destination(owner)["name"] == "Home" and [row["name"] for row in owner.read()["favorites"]] == ["Work"], "neither change is lost"


def test_navigation_that_keeps_changing_is_left_alone_and_tried_again_later(tmp_path):
  owner, clock, logs = navigation(tmp_path), Clock(), []
  meddling = Meddling(owner, 100, lambda o: choose(o, "Driver is typing", 30.0, 30.0))
  w = NavigationHandoff(meddling, clock=clock)
  logs.append(w.apply(target()))
  assert logs == ["could not set the destination (navigation_busy)"] and w.error == ho.BUSY and w.key is None
  assert meddling.follows == ho.ATTEMPTS and destination(owner)["name"] == "Driver is typing", "state is whatever the other writer left"
  json.loads((tmp_path / "navigation" / "settings.json").read_text())   # still a whole, valid document
  for _ in range(20):   # ticks inside the retry delay do nothing at all
    assert w.apply(target()) is None
  assert meddling.follows == ho.ATTEMPTS
  clock.now += ho.RETRY_S
  assert w.apply(target()) is None and meddling.follows == 2 * ho.ATTEMPTS, "tried again, same reason is not logged twice"
  meddling.times = 0
  clock.now += ho.RETRY_S
  assert w.apply(target()) == "set the destination to stop 1 of 1"
  assert w.error is None and destination(owner)["name"] == "Home"


def test_a_write_is_refused_when_the_gate_closed_meanwhile(tmp_path):
  owner, clock, allowed = navigation(tmp_path), Clock(), [False]
  w = NavigationHandoff(owner, authorized=lambda: allowed[0], clock=clock)
  revision = owner.read()["revision"]
  assert w.apply(target()) == "could not set the destination (not_allowed)"
  assert destination(owner) is None and owner.read()["revision"] == revision and w.key is None
  allowed[0] = True
  clock.now += ho.RETRY_S
  assert w.apply(target()) == "set the destination to stop 1 of 1"


def test_nothing_is_handed_over_while_starpilot_navigation_is_off(tmp_path):
  owner, clock = navigation(tmp_path, enabled=False), Clock()
  w = NavigationHandoff(owner, clock=clock)
  assert not w.ready()
  assert w.apply(target()) == "could not set the destination (navigation_off)" and w.error == ho.NAVIGATION_OFF
  assert destination(owner) is None
  owner.configure({"enabled": True, "token": "pk.test"}, owner.read()["revision"], True)
  assert w.ready()
  clock.now += ho.RETRY_S
  assert w.apply(target()) == "set the destination to stop 1 of 1", "the stop is handed over once navigation is on"


def test_unreadable_navigation_settings_are_reported_not_raised(tmp_path):
  owner, clock = navigation(tmp_path), Clock()
  w = NavigationHandoff(owner, clock=clock)
  (tmp_path / "navigation" / "settings.json").write_text("{not json")
  assert not w.ready()
  assert w.apply(target()) == "could not set the destination (navigation_unavailable)"
  assert (tmp_path / "navigation" / "settings.json").read_text() == "{not json", "never replaced by a guess"


def test_a_cancel_that_could_not_be_written_is_tried_again(tmp_path):
  t, owner, clock = TripTracker(), navigation(tmp_path), Clock()

  class Flaky(Meddling):
    def unfollow(self, *args, **kwargs):
      self.unfollows += 1
      if self.unfollows == 1:
        raise OSError("disk")
      return self.owner.unfollow(*args, **kwargs)

  w = NavigationHandoff(Flaky(owner, 0, None), clock=clock)
  feed(t, TRIP_INFO, trip_info(place(45.5, -122.6)))
  w.apply(t.target())
  feed(t, TRIP_INFO, b"", ts=NOW + 10, now=NOW + 10)
  t.tick(NOW + 20)
  assert w.apply(t.target()) == "could not clear the destination (navigation_unavailable)"
  assert destination(owner) is not None and w.apply(t.target()) is None
  clock.now += ho.RETRY_S
  assert w.apply(t.target()) == "cleared the destination (Rivian trip ended)"
  assert destination(owner) is None and w.error is None and w.apply(t.target()) is None


# ---- restarts: the bridge starts again every drive ----

def restarted(owner, tmp_path):
  return NavigationHandoff(owner, memory=FollowMemory(str(tmp_path / "rivian" / "followed.json")))


def test_a_restart_is_not_a_target_change(tmp_path):
  owner = navigation(tmp_path)
  restarted(owner, tmp_path).apply(target(label="Airport", trip_id="trip-9"))
  choose(owner, "Parking garage", 1.0, 1.0)   # picked at a coffee stop, after the sync's write
  revision = owner.read()["revision"]
  w = restarted(owner, tmp_path)               # next drive: the Rivian still reports the same stop of the same trip
  assert "same Rivian stop as before the restart" in w.apply(target(label="Airport", trip_id="trip-9"))
  assert destination(owner)["name"] == "Parking garage" and owner.read()["revision"] == revision
  assert w.apply(target(label="Airport", trip_id="trip-9")) is None
  # the Rivian's next stop still takes over
  assert w.apply(target(46.0, -121.0, "Gate B", index=1, count=2, trip_id="trip-9")) is not None
  assert destination(owner)["name"] == "Gate B"


def test_a_restart_with_the_followed_destination_still_there_does_not_route_again(tmp_path):
  owner = navigation(tmp_path)
  restarted(owner, tmp_path).apply(target(trip_id="trip-9"))
  revision = owner.read()["revision"]
  assert restarted(owner, tmp_path).apply(target(trip_id="trip-9")) is not None
  assert owner.read()["revision"] == revision and destination(owner)["source"] == "rivian"
  # also without a trip id to remember it by: the destination itself shows it is already the one
  (tmp_path / "rivian" / "followed.json").unlink()
  assert "already following" in restarted(owner, tmp_path).apply(target(trip_id="trip-9"))
  assert owner.read()["revision"] == revision


def test_a_new_rivian_trip_after_a_restart_is_followed(tmp_path):
  owner = navigation(tmp_path)
  restarted(owner, tmp_path).apply(target(trip_id="monday"))
  end_navigation(owner)   # arrived
  assert restarted(owner, tmp_path).apply(target(trip_id="tuesday")) == "set the destination to stop 1 of 1"
  assert destination(owner)["name"] == "Home"


def test_trips_without_an_id_are_followed_again_after_a_restart(tmp_path):
  # without a trip id a new trip to the same place looks like the old one, so nothing is remembered for it
  owner = navigation(tmp_path)
  restarted(owner, tmp_path).apply(target(trip_id=None))
  assert not (tmp_path / "rivian" / "followed.json").exists()
  end_navigation(owner)
  assert restarted(owner, tmp_path).apply(target(trip_id=None)) == "set the destination to stop 1 of 1"


def test_the_follow_memory_holds_no_place_and_is_private(tmp_path):
  owner = navigation(tmp_path)
  restarted(owner, tmp_path).apply(target(33.12345, -97.45678, "Grandma's house", trip_id="trip-9"))
  path = tmp_path / "rivian" / "followed.json"
  text = path.read_text()
  assert oct(path.stat().st_mode & 0o777) == "0o600"
  assert set(json.loads(text)) == {"stop"} and len(json.loads(text)["stop"]) == 16
  assert not any(part in text for part in ("33.1", "97.4", "Grandma", "trip-9"))
  path.write_text("[1, 2")   # a damaged file is the same as none
  assert FollowMemory(str(path)).value is None


def test_a_destination_followed_last_drive_ends_when_rivian_says_no_trip_is_running(tmp_path):
  owner = navigation(tmp_path)
  restarted(owner, tmp_path).apply(target(trip_id="trip-9"))
  w = restarted(owner, tmp_path)   # the trip was cancelled on the Rivian while the comma was off
  assert w.apply(None) is None and destination(owner) is not None, "silence proves nothing"
  assert w.no_trip() == "cleared the destination (no Rivian trip)"
  assert destination(owner) is None and not (tmp_path / "rivian" / "followed.json").exists()
  assert w.no_trip() is None


def test_no_trip_never_ends_a_destination_the_driver_picked(tmp_path):
  owner = navigation(tmp_path)
  restarted(owner, tmp_path).apply(target(trip_id="trip-9"))
  choose(owner, "By hand", 10.0, 10.0)
  revision = owner.read()["revision"]
  w = restarted(owner, tmp_path)
  assert w.no_trip() is None
  assert destination(owner)["name"] == "By hand" and owner.read()["revision"] == revision


# ---- through the bridge, as frames arrive from Rivian ----

def bridge(tmp_path, owner, logs, wall):
  return rb.Bridge({"user_session_token": "TOKEN-abc", "vehicle_id": "V1"}, restarted(owner, tmp_path),
                   lambda event, **kw: logs.append((event, kw)), rb.StatusFile(str(tmp_path / "rivian" / "status.json")),
                   clock=lambda: 0.0, wall=lambda: wall[0], sleep=lambda s: None)


def send(b, rvm, raw, ts):
  frame = {"rvm": rvm, "timestamp": str(int(ts * 1000)), "payload": base64.b64encode(raw).decode()}
  return b.handle_text(None, json.dumps({"type": "next", "payload": {"data": {"parallaxMessages": frame}}}))


def test_a_whole_trip_through_the_bridge(tmp_path):
  owner, logs, wall = navigation(tmp_path), [], [NOW]
  b = bridge(tmp_path, owner, logs, wall)
  assert send(b, TRIP_INFO, b"", NOW) == "next" and destination(owner) is None    # no trip yet
  send(b, TRIP_INFO, trip_info(place(33.123, -97.456, "Grandma's house"), charger(34.0, -98.0, label="Supercharge"),
                               place(35.0, -99.0, "Lake")), NOW + 1)
  assert destination(owner)["name"] == "Grandma's house" and destination(owner)["source"] == "rivian"
  wall[0] = NOW + 100
  send(b, TRIP_PROGRESS, trip_progress(1), NOW + 100)
  assert destination(owner)["name"] == "Charging: Supercharge"
  wall[0] = NOW + 200
  send(b, TRIP_INFO, b"", NOW + 200)                 # cancelled on the Rivian's screen
  b.update()
  assert destination(owner) is not None, "5 s grace: it may be a change of destination"
  wall[0] = NOW + 206
  b.update()
  assert destination(owner) is None
  changes = [kw["change"] for event, kw in logs if event == "rivian_bridge.destination"]
  assert changes == ["set the destination to stop 1 of 3", "set the destination to charging stop 2 of 3",
                     "cleared the destination (Rivian trip ended)"]
  status = (tmp_path / "rivian" / "status.json").read_text()
  for text in (str(logs), status):
    assert not any(part in text for part in ("33.1", "97.4", "Grandma", "Supercharge", "Lake", "TOKEN-abc"))
  assert json.loads(status)["trip"] == "no trip" and json.loads(status).get("error") is None


def test_the_bridge_ends_last_drives_destination_only_when_the_feed_reports_no_trip(tmp_path):
  owner, logs, wall = navigation(tmp_path), [], [NOW]
  restarted(owner, tmp_path).apply(target(trip_id="trip-9"))
  b = bridge(tmp_path, owner, logs, wall)
  b.update()
  b.update()
  assert destination(owner) is not None, "a new process that has heard nothing ends nothing"
  send(b, TRIP_PROGRESS, trip_progress(0), NOW)
  assert destination(owner) is not None
  send(b, TRIP_INFO, b"", NOW + 1)
  assert destination(owner) is None
  assert [kw["change"] for event, kw in logs if event == "rivian_bridge.destination"] == ["cleared the destination (no Rivian trip)"]


def test_the_bridge_reports_a_handoff_problem_in_its_status_and_clears_it(tmp_path):
  owner, logs, wall = navigation(tmp_path, enabled=False), [], [NOW]
  b = bridge(tmp_path, owner, logs, wall)
  send(b, TRIP_INFO, trip_info(place(45.5, -122.6)), NOW)
  assert json.loads((tmp_path / "rivian" / "status.json").read_text())["error"] == "navigation_off"
  owner.configure({"enabled": True, "token": "pk.test"}, owner.read()["revision"], True)
  b.writer.retry_at = 0.0
  b.update()
  assert destination(owner) is not None
  assert json.loads((tmp_path / "rivian" / "status.json").read_text())["error"] is None


# ---- with the real route runtime (navigationd) reading the same settings ----

def test_starpilot_navigation_routes_to_the_followed_stop_once_and_its_arrival_stands(tmp_path):
  from concurrent.futures import Future
  from types import SimpleNamespace
  from openpilot.starpilot.navigation.route_engine import NavigationRoute
  from openpilot.starpilot.navigation.runtime import RouteRuntime

  class Executor:
    def __init__(self):
      self.jobs = []

    def submit(self, *args):
      self.jobs.append(Future())
      return self.jobs[-1]

  route = NavigationRoute({'distance': 1112., 'duration': 100., 'geometry': {'coordinates': [[0., 0.], [.01, 0.]]}, 'legs': [{'steps': [
    {'distance': 1112., 'duration': 100., 'maneuver': {'type': 'depart', 'instruction': 'Head east'}},
    {'distance': 0., 'duration': 0., 'maneuver': {'type': 'arrive', 'instruction': 'You have arrived'}}]}]})
  owner, executor = navigation(tmp_path), Executor()
  w = NavigationHandoff(owner)
  runtime = RouteRuntime(owner, engine=SimpleNamespace(fetch=None), executor=executor)
  cabin = target(0., .01, "Cabin")

  def at(t, position=(.01, 0.), speed=0.):
    w.apply(cabin)   # the bridge's tick: the Rivian keeps reporting the same stop
    return runtime.update(t * 1_000_000_000, (t * 1_000_000_000 - 1_000_000, position, speed, 90.), 1_000_000_000)

  assert at(9, (0., 0.), 5.)['status'] == 'routing'
  assert at(10, (0., 0.), 5.)['destinationName'] == 'Cabin'
  executor.jobs[0].set_result(route)
  assert at(11, (0., 0.), 5.)['status'] == 'guiding'
  assert len(executor.jobs) == 1, 'one route request for one Rivian stop'
  at(12)
  for t in range(13, 40):
    at(t)
  assert destination(owner) is None, 'StarPilot ended navigation at the destination'
  assert at(41)['status'] == 'noDestination' and destination(owner) is None, 'and the sync does not set it again'
  assert len(executor.jobs) == 1


def test_a_problem_is_forgotten_when_the_trip_it_was_about_is_gone(tmp_path):
  owner, clock = navigation(tmp_path, enabled=False), Clock()
  w = NavigationHandoff(owner, clock=clock)
  w.apply(target())
  assert w.error == ho.NAVIGATION_OFF
  assert w.apply(None) is None and w.error is None


def test_an_unexpected_failure_in_navigation_never_reaches_the_bridge(tmp_path):
  class Broken:
    def read_routing(self):
      raise RuntimeError("something new")

  clock = Clock()
  w = NavigationHandoff(Broken(), clock=clock)
  assert not w.ready()
  assert w.apply(target()) == "could not set the destination (navigation_unavailable)"
  assert w.no_trip() is None and w.apply(None) is None


def test_a_cancel_still_being_waited_out_ends_nothing_from_an_earlier_drive(tmp_path):
  # last drive's followed destination is still there; this drive's stop cannot be handed over (navigation is off);
  # then the Rivian sends the empty frame that may be a cancel or the first half of a change of destination
  owner, logs, wall = navigation(tmp_path), [], [NOW]
  restarted(owner, tmp_path).apply(target(label="Yesterday", trip_id="trip-1"))
  owner.configure({"enabled": False}, owner.read()["revision"], True)
  b = bridge(tmp_path, owner, logs, wall)
  send(b, TRIP_INFO, trip_info(place(47.6, -122.3, "Seattle"), trip_id="trip-2"), NOW)
  assert b.writer.error == ho.NAVIGATION_OFF and destination(owner)["name"] == "Yesterday"
  b.writer.retry_at = 0.0
  send(b, TRIP_INFO, b"", NOW + 1)
  assert destination(owner)["name"] == "Yesterday", "inside the 5 s wait the trip has not ended yet"


def test_a_fingerprint_is_only_trusted_for_trips_with_an_id(tmp_path):
  owner = navigation(tmp_path)
  path = tmp_path / "rivian" / "followed.json"
  path.parent.mkdir()
  path.write_text(json.dumps({"stop": ho.fingerprint(target(trip_id=None).key)}))   # as if an older version had remembered it
  assert restarted(owner, tmp_path).apply(target(trip_id=None)) == "set the destination to stop 1 of 1"
