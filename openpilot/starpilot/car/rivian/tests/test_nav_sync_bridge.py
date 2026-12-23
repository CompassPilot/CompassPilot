"""Follow Rivian Navigation: the connection to Rivian, with Rivian replaced by a scripted websocket.

Covers the reconnect after a network change (home wifi to the car's), Rivian ending the session, the limits on
reconnecting, and that the session token, password and 2FA code never reach a log, the status file or the
terminal. Nothing here opens a socket to anywhere: websocket.create_connection is always replaced.
"""

import json
import logging
import os
import socket
import stat

import pytest
import websocket

from openpilot.starpilot.car.rivian.nav_sync import auth as rivian_auth
from openpilot.starpilot.car.rivian.nav_sync import bridge as rb
from openpilot.starpilot.car.rivian.nav_sync import cli
from openpilot.starpilot.car.rivian.nav_sync.feed import GRAPHQL_WEBSOCKET, NAV_TOPICS, TRIP_INFO
from openpilot.starpilot.car.rivian.nav_sync.handoff import FollowMemory, NavigationHandoff
from openpilot.starpilot.car.rivian.tests.test_nav_sync import (
  NOW, FakeHTTP, RecordingHandoff, destination, frame, navigation, place, rivian_files, trip_info,
)

TOKEN = "SESSION-TOKEN-0123456789abcdef"
PASSWORD = "correct horse battery staple"
OTP = "915204"
SECRETS = (TOKEN, PASSWORD, OTP)
TEXT, CLOSE = websocket.ABNF.OPCODE_TEXT, websocket.ABNF.OPCODE_CLOSE


def text(message):
  return TEXT, json.dumps(message).encode()


def close(code, reason=""):
  return CLOSE, code.to_bytes(2, "big") + reason.encode()


ACK = text({"type": "connection_ack"})


def trip_frame(raw, ts=NOW):
  return text({"type": "next", "payload": {"data": {"parallaxMessages": frame(TRIP_INFO, raw, ts)}}})


class FakeWS:
  """One websocket connection to "Rivian": answers recv_data from a script, then stays silent."""

  def __init__(self, script, clock, on_silence=None):
    self.script, self.clock, self.on_silence = list(script), clock, on_silence
    self.sent, self.closed = [], False

  def send(self, message):
    self.sent.append(json.loads(message))

  def settimeout(self, seconds):
    self.timeout = seconds

  def recv_data(self, control_frame=True):
    if self.script:
      item = self.script.pop(0)
      if isinstance(item, BaseException):
        raise item
      return item
    self.clock.now += 1.0   # the socket's one-second receive timeout
    if self.on_silence is not None:
      self.on_silence(self)
    raise websocket.WebSocketTimeoutException()

  def close(self):
    self.closed = True


class Clock:
  def __init__(self):
    self.now = 1000.0

  def __call__(self):
    return self.now


class Runaway(BaseException):
  """The bridge is connecting in a loop that time does not end. Not an Exception, so the bridge cannot swallow it."""


class Rivian:
  """Stands in for websocket.create_connection: hands out the scripted connections in order."""

  def __init__(self, monkeypatch, clock, *scripts, on_silence=None):
    self.clock, self.scripts, self.on_silence = clock, list(scripts), on_silence
    self.connections, self.calls = [], []
    monkeypatch.setattr(rb.websocket, "create_connection", self.connect)
    monkeypatch.setattr(rb.random, "uniform", lambda low, high: 1.0)

  def connect(self, url, **kwargs):
    self.calls.append((url, kwargs, self.clock.now))
    if len(self.calls) > 2000:
      raise Runaway
    if not self.scripts:
      raise OSError("no more scripted connections")
    script = self.scripts.pop(0)
    if isinstance(script, BaseException):
      raise script
    self.connections.append(FakeWS(script, self.clock, self.on_silence))
    return self.connections[-1]


def make_bridge(tmp_path, clock, handoff=None, token=TOKEN, logs=None):
  logs = logs if logs is not None else []

  def sleep(seconds):
    clock.now += seconds

  b = rb.Bridge({"user_session_token": token, "vehicle_id": "VEHICLE-1"}, handoff if handoff is not None else RecordingHandoff(),
                lambda event, **kw: logs.append((event, kw)), rb.StatusFile(str(tmp_path / "rivian" / "status.json")),
                clock=clock, wall=lambda: NOW, sleep=sleep)
  b.logs = logs
  b.states = []   # every state the status file went through; run_until's own stop leaves "reconnecting (closed)" last
  update = b.status.update

  def record(**kw):
    if "state" in kw:
      b.states.append(kw["state"])
    update(**kw)

  b.status.update = record
  return b


def status(tmp_path):
  return json.loads((tmp_path / "rivian" / "status.json").read_text())


def run_until(b, clock, seconds):
  end = clock.now + seconds
  b.run(stop=lambda: clock.now >= end)


# ---- one connection ----

def test_it_subscribes_to_the_chosen_vehicle_and_follows_the_trip(tmp_path, monkeypatch):
  clock, owner = Clock(), navigation(tmp_path)
  rivian = Rivian(monkeypatch, clock, [ACK, text({"type": "ping"}), trip_frame(trip_info(place(45.5, -122.6, "Cabin")))])
  b = make_bridge(tmp_path, clock, NavigationHandoff(owner))
  b._stop = lambda: clock.now >= 1010.0
  assert b.connect_once()[0] == "closed"
  url, kwargs, _ = rivian.calls[0]
  assert url == GRAPHQL_WEBSOCKET and kwargs["subprotocols"] == ["graphql-transport-ws"] and kwargs["timeout"] == rb.ACK_TIMEOUT
  init, subscribe, pong = rivian.connections[0].sent[:3]
  assert init["type"] == "connection_init" and init["payload"]["u-sess"] == TOKEN
  assert subscribe["type"] == "subscribe" and subscribe["payload"]["variables"] == {"vehicleId": "VEHICLE-1", "rvms": NAV_TOPICS}
  assert pong == {"type": "pong"}
  assert destination(owner)["name"] == "Cabin" and destination(owner)["source"] == "rivian"
  assert rivian.connections[0].closed and status(tmp_path)["state"] == "listening" and status(tmp_path)["trip"] == "stop 1 of 1"


def test_a_connection_that_is_never_acknowledged_is_given_up(tmp_path, monkeypatch):
  clock = Clock()
  rivian = Rivian(monkeypatch, clock, [])
  b = make_bridge(tmp_path, clock)
  assert b.connect_once() == ("error", 0.0)
  assert clock.now - 1000.0 == pytest.approx(rb.ACK_TIMEOUT, abs=2) and rivian.connections[0].closed
  assert [m["type"] for m in rivian.connections[0].sent] == ["connection_init"], "never subscribed"


def test_a_quiet_minute_ends_the_subscription_and_starts_a_new_one(tmp_path, monkeypatch):
  clock = Clock()
  rivian = Rivian(monkeypatch, clock, [ACK])
  b = make_bridge(tmp_path, clock)
  b._stop = lambda: clock.now >= 1000.0 + 2.5 * rb.QUIET_RESUBSCRIBE
  b.connect_once()
  sent = rivian.connections[0].sent
  kinds = [m["type"] for m in sent]
  assert kinds == ["connection_init", "subscribe", "complete", "subscribe", "complete", "subscribe"]
  assert sent[2]["id"] == sent[1]["id"] and sent[3]["id"] != sent[1]["id"], "the old id is completed before a new one is used"
  assert len(rivian.calls) == 1, "resubscribing is not reconnecting"


# ---- the network changes under it (home wifi to the car's hotspot) ----

def test_the_socket_is_told_to_give_up_on_a_dead_path(tmp_path, monkeypatch):
  clock = Clock()
  rivian = Rivian(monkeypatch, clock, [ACK])
  b = make_bridge(tmp_path, clock)
  b._stop = lambda: clock.now >= 1003.0
  b.connect_once()
  options = rivian.calls[0][1]["sockopt"]
  assert options == rb.dead_link_sockopt() and (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in options
  for name, value in (("TCP_USER_TIMEOUT", 20_000), ("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 2)):
    if hasattr(socket, name):   # Linux, so the comma; macOS has only some of them
      assert (socket.IPPROTO_TCP, getattr(socket, name), value) in options
  assert rb.DEAD_LINK_S < rb.QUIET_RESUBSCRIBE, "or each resubscribe would restart the wait for the dead path"


def test_on_the_comma_the_dead_path_timeout_is_set(monkeypatch):
  # this Mac has no TCP_USER_TIMEOUT; give the socket module the Linux constants and check they would be used
  for name, number in (("TCP_USER_TIMEOUT", 18), ("TCP_KEEPIDLE", 4), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 6)):
    monkeypatch.setattr(rb.socket, name, number, raising=False)
  assert rb.dead_link_sockopt() == [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1), (socket.IPPROTO_TCP, 4, 10), (socket.IPPROTO_TCP, 5, 5),
                                    (socket.IPPROTO_TCP, 6, 2), (socket.IPPROTO_TCP, 18, 20_000)]


@pytest.mark.parametrize("failure", [TimeoutError("ETIMEDOUT"), OSError(110, "Connection timed out"), ConnectionResetError(),
                                     websocket.WebSocketConnectionClosedException()])
def test_a_connection_killed_by_a_network_change_is_replaced_and_the_stop_arrives(tmp_path, monkeypatch, failure):
  # Leaving home: the old connection dies without a close. With the socket options above the kernel ends it
  # after 20 s, which reaches the bridge as an error from recv. It must reconnect and pick the trip up again.
  clock, owner = Clock(), navigation(tmp_path)
  rivian = Rivian(monkeypatch, clock, [ACK, failure], [ACK, trip_frame(trip_info(place(45.5, -122.6, "Cabin")))])
  b = make_bridge(tmp_path, clock, NavigationHandoff(owner))
  run_until(b, clock, 30.0)
  assert len(rivian.calls) == 2, "reconnected"
  assert rivian.calls[1][2] - rivian.calls[0][2] <= 6.0, "after the first short backoff, not minutes later"
  assert all("sockopt" in kwargs for _, kwargs, _ in rivian.calls)
  first, second = (c.sent[1] for c in rivian.connections)
  assert first["type"] == second["type"] == "subscribe" and first["id"] != second["id"]
  assert rivian.connections[0].closed
  assert destination(owner)["name"] == "Cabin", "Rivian replays the trip on the new subscription"
  assert b.states[:4] == ["connecting", "listening", "reconnecting (error)" if not isinstance(failure, websocket.WebSocketConnectionClosedException)
                          else "reconnecting (closed)", "connecting"] and b.states[4] == "listening"


def test_a_trip_followed_before_the_network_change_is_not_written_twice(tmp_path, monkeypatch):
  clock, owner = Clock(), navigation(tmp_path)
  cabin = trip_frame(trip_info(place(45.5, -122.6, "Cabin")))
  Rivian(monkeypatch, clock, [ACK, cabin, TimeoutError()], [ACK, cabin])
  b = make_bridge(tmp_path, clock, NavigationHandoff(owner))
  run_until(b, clock, 8.0)
  revision = owner.read()["revision"]
  run_until(b, clock, 30.0)
  assert owner.read()["revision"] == revision and destination(owner)["name"] == "Cabin"


def test_no_network_at_all_backs_off_and_stays_under_the_connect_limit(tmp_path, monkeypatch):
  clock = Clock()
  rivian = Rivian(monkeypatch, clock)   # every connect fails, as with no internet
  b = make_bridge(tmp_path, clock)
  run_until(b, clock, 3 * 3600.0)
  times = [at for _, _, at in rivian.calls]
  gaps = [round(b - a) for a, b in zip(times, times[1:], strict=False)]
  assert gaps[:8] == [5, 10, 20, 40, 80, 160, 320, 600] and max(gaps) == 600, "doubles, then every ten minutes"
  for start in times:
    assert sum(1 for at in times if start <= at < start + 3600) <= rb.CONNECTS_PER_HOUR
  assert all(event == "rivian_bridge.connect_failed" and kw == {"error": "OSError"} for event, kw in b.logs)


def test_the_connect_limit_holds_even_when_every_connection_drops_at_once(tmp_path, monkeypatch):
  clock = Clock()
  rivian = Rivian(monkeypatch, clock)
  b = make_bridge(tmp_path, clock)
  b.backoff = lambda outcome: 0.0   # worst case: no backoff at all
  run_until(b, clock, 1800.0)
  assert len(rivian.calls) == rb.CONNECTS_PER_HOUR and status(tmp_path)["state"] == "waiting (connect limit)"
  run_until(b, clock, 1900.0)       # past the hour since the first connect
  assert rb.CONNECTS_PER_HOUR < len(rivian.calls) <= 2 * rb.CONNECTS_PER_HOUR


def test_a_steady_minute_resets_the_backoff_and_rate_limiting_backs_off_longer(tmp_path, monkeypatch):
  clock = Clock()
  Rivian(monkeypatch, clock)
  b = make_bridge(tmp_path, clock)
  assert [b.backoff("error") for _ in range(3)] == [5.0, 10.0, 20.0]
  assert b.backoff("rate_limited") == 240.0 and b.backoff("rate_limited") == 480.0 and b.backoff("rate_limited") == 900.0
  rivian = Rivian(monkeypatch, clock, [ACK, close(1000, "Rate limited")])
  b = make_bridge(tmp_path, clock)
  assert b.connect_once() == ("rate_limited", 0.0)
  rivian = Rivian(monkeypatch, clock, [ACK], [ACK])
  b = make_bridge(tmp_path, clock)
  b.attempt = 5
  drop_at = clock.now + rb.STEADY_S + 5   # the first connection holds for over a minute, then dies
  rivian.on_silence = lambda ws: ws.script.append(TimeoutError()) if clock.now >= drop_at and ws is rivian.connections[0] else None
  run_until(b, clock, rb.STEADY_S + 20)
  assert len(rivian.calls) == 2, "a connection that held for a minute starts the backoff over"
  assert rivian.calls[1][2] - drop_at <= 7.0, "5 s, not the 160 s the sixth attempt would have waited"


# ---- Rivian ends the session ----

def unauthenticated():
  return {
    "close frame": [ACK, close(1000, "Unauthenticated")],
    "refused before the ack": [close(4403, "Forbidden")],
    "error in a frame": [ACK, text({"type": "next", "payload": {"errors": [{"message": "x", "extensions": {"code": "UNAUTHENTICATED"}}]}})],
    "subscription error": [ACK, text({"type": "error", "payload": [{"extensions": {"code": "UNAUTHENTICATED"}}]})],
  }


@pytest.mark.parametrize("script", unauthenticated().values(), ids=unauthenticated().keys())
def test_when_rivian_ends_the_session_the_bridge_goes_quiet_until_a_new_sign_in(tmp_path, monkeypatch, script):
  clock = Clock()
  rivian = Rivian(monkeypatch, clock, script, [ACK], [ACK])
  b = make_bridge(tmp_path, clock)
  run_until(b, clock, 3600.0)
  assert len(rivian.calls) == 1, "never reconnects with a token Rivian refused"
  saved = status(tmp_path)
  assert saved["state"] == "signed_out" and saved["signed_out_token"] == rb.token_id(TOKEN)
  assert len(saved["signed_out_token"]) == 12 and TOKEN not in json.dumps(saved), "a fingerprint, not the token"
  assert ("rivian_bridge.signed_out", {}) in b.logs
  # the next drive: a new process with the same saved session does not even try
  again = make_bridge(tmp_path, clock)
  run_until(again, clock, 3600.0)
  assert len(rivian.calls) == 1 and ("rivian_bridge.signed_out_idle", {}) in again.logs
  # after signing in again (a new token) it connects, and the mark is dropped once it is listening
  fresh = make_bridge(tmp_path, clock, token="NEW-" + TOKEN)
  run_until(fresh, clock, 5.0)
  assert len(rivian.calls) == 2 and "signed_out_token" not in status(tmp_path) and fresh.states[:2] == ["connecting", "listening"]


def test_galaxy_and_the_cli_see_that_rivian_ended_the_session(tmp_path, monkeypatch, capsys):
  rivian_files(tmp_path, monkeypatch)
  rivian_auth.save_session(TOKEN, rivian_auth.Vehicle("VEHICLE-1", "R1T"), "driver@example.com")
  clock = Clock()
  Rivian(monkeypatch, clock, [ACK, close(1000, "Unauthenticated")])
  run_until(make_bridge(tmp_path, clock), clock, 120.0)
  summary = rivian_auth.summary()
  assert summary["signed_in"] and summary["signed_out_by_rivian"] and TOKEN not in json.dumps(summary)
  assert cli.main(["status"]) == 0
  out = capsys.readouterr().out
  assert "Rivian ended the session" in out and TOKEN not in out
  rivian_auth.save_session("NEW-" + TOKEN, rivian_auth.Vehicle("VEHICLE-1", "R1T"), "driver@example.com")
  assert not rivian_auth.summary()["signed_out_by_rivian"], "a new sign-in forgets the old mark"


def test_other_closes_and_errors_are_not_taken_for_a_sign_out(tmp_path, monkeypatch):
  clock = Clock()
  for script, outcome in (([ACK, close(1001, "Going away")], "closed"), ([ACK, close(4403, "Forbidden")], "closed"),
                          ([ACK, text({"type": "error", "payload": [{"message": "boom"}]})], "closed"),
                          ([ACK, text({"type": "next", "payload": {"errors": [{"extensions": {"code": "FORBIDDEN"}}]}})], None)):
    Rivian(monkeypatch, clock, script)
    b = make_bridge(tmp_path, clock)
    b._stop = lambda end=clock.now + 3: clock.now >= end
    assert b.connect_once()[0] == (outcome or "closed")
    assert "signed_out_token" not in status(tmp_path)


# ---- StarPilot navigation is off ----

def test_it_stays_off_rivians_servers_while_starpilot_navigation_is_off(tmp_path, monkeypatch):
  clock, owner = Clock(), navigation(tmp_path, enabled=False)
  rivian = Rivian(monkeypatch, clock, [ACK, trip_frame(trip_info(place(45.5, -122.6, "Cabin")))])
  b = make_bridge(tmp_path, clock, NavigationHandoff(owner, clock=clock))
  run_until(b, clock, 600.0)
  assert rivian.calls == [] and status(tmp_path)["state"] == "waiting (StarPilot navigation is off)"
  owner.configure({"enabled": True, "token": "pk.test"}, owner.read()["revision"], True)
  run_until(b, clock, 60.0)
  assert len(rivian.calls) == 1 and destination(owner)["name"] == "Cabin"


# ---- the session token, the password and the 2FA code stay out of everything ----

class Captured:
  def __init__(self):
    self.records = []

  def event(self, name, **kw):
    self.records.append(("event", name, kw))

  def warning(self, message, *args):
    self.records.append(("warning", message, args))

  def exception(self, message, *args):
    self.records.append(("exception", message, args))


def everything_written(tmp_path, capsys, caplog, *more):
  out = capsys.readouterr()
  files = "".join(path.read_text() for path in sorted((tmp_path / "rivian").glob("*")) if path.name != "session.json")
  return "\n".join([out.out, out.err, caplog.text, files, *(str(item) for item in more)])


def test_the_saved_session_is_private_and_holds_only_what_it_must(tmp_path, monkeypatch):
  root = rivian_files(tmp_path, monkeypatch)
  root.mkdir(mode=0o755)
  os.chmod(root, 0o755)
  (root / "session.json.tmp").write_text("leftover")
  os.chmod(root / "session.json.tmp", 0o644)
  rivian_auth.save_session(TOKEN, rivian_auth.Vehicle("VEHICLE-1", "R1T"), "Driver.Name@example.com")
  path = root / "session.json"
  assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(root.stat().st_mode) == 0o700
  assert not (root / "session.json.tmp").exists()
  saved = json.loads(path.read_text())
  assert set(saved) == {"user_session_token", "vehicle_id", "vehicle_name", "account", "created_at"}
  assert saved["user_session_token"] == TOKEN and saved["vehicle_id"] == "VEHICLE-1" and saved["vehicle_name"] == "R1T"
  assert saved["account"] == "D***@e***.com" and "Driver.Name" not in path.read_text() and "example.com" not in path.read_text()
  rivian_auth.set_vehicle(rivian_auth.Vehicle("VEHICLE-2", "R1S"))
  assert stat.S_IMODE(path.stat().st_mode) == 0o600
  rivian_auth.sign_out()
  assert list(root.iterdir()) == [], "signing out leaves nothing behind"


@pytest.mark.parametrize("email, masked", [("driver@example.com", "d***@e***.com"), (" a@b.co.uk ", "a***@b***.uk"), ("x@localhost", "x***@l***"),
                                           ("no-at-sign", ""), ("@example.com", ""), ("", "")])
def test_only_a_masked_email_is_kept(email, masked):
  assert rivian_auth.mask_email(email) == masked


def test_the_status_and_follow_files_are_private_too(tmp_path, monkeypatch):
  clock, owner = Clock(), navigation(tmp_path)
  Rivian(monkeypatch, clock, [ACK, trip_frame(trip_info(place(45.5, -122.6, "Cabin")))])
  memory = FollowMemory(str(tmp_path / "rivian" / "followed.json"))
  run_until(make_bridge(tmp_path, clock, NavigationHandoff(owner, memory=memory)), clock, 5.0)
  for name in ("status.json", "followed.json"):
    assert stat.S_IMODE((tmp_path / "rivian" / name).stat().st_mode) == 0o600


def test_nothing_the_bridge_logs_or_writes_holds_the_token_a_name_or_a_position(tmp_path, monkeypatch, capsys, caplog):
  caplog.set_level(logging.DEBUG)
  clock, owner, logs = Clock(), navigation(tmp_path), []
  Rivian(monkeypatch, clock,
         [ACK, trip_frame(trip_info(place(33.123, -97.456, "Grandma's house"))), text({"type": "next", "payload": {"data": {"parallaxMessages": {
           "rvm": TRIP_INFO, "payload": "!!not base64!!", "timestamp": "x"}}}}), TimeoutError(TOKEN)],
         OSError(TOKEN),
         [ACK, trip_frame(b"", NOW + 50), close(1000, "Unauthenticated")])
  memory = FollowMemory(str(tmp_path / "rivian" / "followed.json"))
  b = make_bridge(tmp_path, clock, NavigationHandoff(owner, memory=memory), logs=logs)
  run_until(b, clock, 400.0)
  assert {event for event, _ in logs} >= {"rivian_bridge.subscribed", "rivian_bridge.destination", "rivian_bridge.connection_lost",
                                          "rivian_bridge.connect_failed", "rivian_bridge.signed_out"}
  written = everything_written(tmp_path, capsys, caplog, logs)
  for secret in (TOKEN, "Grandma", "VEHICLE-1"):
    assert secret not in written
  # the stop's position, also rounded: 33.1… / 97.4… standing as a number of their own, not the tail of another one
  # (a clock value such as 1797.4 in a status file made the plain substring check fail by coincidence)
  import re
  for coordinate in (r"33\.1", r"97\.4"):
    assert re.search(rf"(?<![\d.]){coordinate}", written) is None, coordinate


def test_a_failure_inside_the_bridge_never_reaches_the_crash_reporter(tmp_path, monkeypatch, capsys, caplog):
  # the manager's launcher reports an escaping exception with the failing frames' variables (the session):
  # main() must log the error's class only and never let it out
  import openpilot.common.swaglog as swaglog
  caplog.set_level(logging.DEBUG)
  rivian_files(tmp_path, monkeypatch)
  log = Captured()
  monkeypatch.setattr(swaglog, "cloudlog", log)

  class EndOfTest(BaseException):
    pass

  def no_sleep(seconds):
    raise EndOfTest

  def explode(log_event, warn):
    raise RuntimeError(f"connection_init failed for {TOKEN}")

  monkeypatch.setattr(rb, "run_bridge", explode)
  monkeypatch.setattr(rb.time, "sleep", no_sleep)
  with pytest.raises(EndOfTest):   # reached the idle loop instead of raising RuntimeError
    rb.main()
  assert log.records == [("event", "rivian_bridge.stopped", {"error": "RuntimeError"})]
  assert TOKEN not in everything_written(tmp_path, capsys, caplog, log.records)


def test_the_real_entry_point_checks_the_gate_again_at_every_write_and_reports_a_crash_by_class(tmp_path, monkeypatch, capsys, caplog):
  from openpilot.common.params import Params
  from openpilot.starpilot.car.rivian.nav_sync import gate
  from openpilot.starpilot.navigation import owner as owner_module
  caplog.set_level(logging.DEBUG)
  root = rivian_files(tmp_path, monkeypatch)
  monkeypatch.setenv("PARAMS_ROOT", str(tmp_path / "params"))
  nav = navigation(tmp_path)
  monkeypatch.setattr(owner_module, "NavigationOwner", lambda **kwargs: nav)
  seen, log = {}, Captured()

  def run(self, stop=lambda: False):
    seen.update(bridge=self, allowed=self.writer.authorized())
    raise ValueError(f"unexpected reply while using {self.session['user_session_token']}")

  monkeypatch.setattr(rb.Bridge, "run", run)
  # no session saved: nothing is built at all
  rb.run_bridge(log.event, log.warning)
  assert seen == {} and status(tmp_path)["state"] == "no session"
  rivian_auth.save_session(TOKEN, rivian_auth.Vehicle("VEHICLE-1", "R1T"), "driver@example.com")
  Params().put_bool(gate.KEY, True)
  with pytest.raises(ValueError):
    rb.run_bridge(log.event, log.warning)
  writer = seen["bridge"].writer
  assert seen["allowed"] and isinstance(writer, NavigationHandoff) and writer.owner is nav
  assert writer.memory.path == str(root / "followed.json")
  assert status(tmp_path)["state"] == "stopped (error)" and status(tmp_path)["error"] == "ValueError"
  Params().put_bool(gate.KEY, False)
  assert not writer.authorized(), "toggle turned off while driving"
  Params().put_bool(gate.KEY, True)
  assert writer.authorized()
  rivian_auth.sign_out()
  assert not writer.authorized(), "signed out while driving"
  assert TOKEN not in everything_written(tmp_path, capsys, caplog, log.records)


def test_signing_in_over_ssh_keeps_the_password_and_code_off_the_terminal_and_disk(tmp_path, monkeypatch, capsys, caplog):
  caplog.set_level(logging.DEBUG)
  root = rivian_files(tmp_path, monkeypatch)
  http = FakeHTTP([
    {"data": {"createCsrfToken": {"csrfToken": "c", "appSessionToken": "a"}}},
    {"data": {"login": {"otpToken": "otp-token", "targetChannel": {"phone": "***1234"}}}},
    {"errors": [{"extensions": {"code": "BAD_USER_INPUT", "reason": "INVALID_OTP"}}]},
    {"data": {"loginWithOTP": {"userSessionToken": TOKEN}}},
    {"data": {"currentUser": {"vehicles": [{"id": "V1", "name": "R1S"}, {"id": "V2", "name": "R1T"}]}}},
  ])
  real_login = rivian_auth.RivianLogin
  monkeypatch.setattr(cli.rivian_auth, "RivianLogin", lambda: real_login(http))
  answers = iter(["driver@example.com", "000000", OTP, "7", "2"])
  monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
  monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": PASSWORD)
  assert cli.main(["login"]) == 0
  saved = json.loads((root / "session.json").read_text())
  assert saved["user_session_token"] == TOKEN and saved["vehicle_id"] == "V2" and saved["account"] == "d***@e***.com"
  assert http.sent[1][1] == {"email": "driver@example.com", "password": PASSWORD}, "the password went to Rivian, in the request body"
  out = capsys.readouterr()
  assert "R1T" in out.out and "didn't work" in out.out
  for secret in SECRETS:
    assert secret not in out.out + out.err + caplog.text
    assert secret not in "".join(p.read_text() for p in root.iterdir() if p.name != "session.json")
  assert PASSWORD not in (root / "session.json").read_text() and OTP not in (root / "session.json").read_text()
  assert cli.main(["status"]) == 0
  assert TOKEN not in capsys.readouterr().out
  assert cli.main(["logout"]) == 0 and not (root / "session.json").exists()
  assert cli.main(["status"]) == 1


def test_a_refused_sign_in_says_why_without_repeating_what_was_typed(monkeypatch, capsys):
  http = FakeHTTP([{"errors": [{"extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]},
                   {"errors": [{"message": f"bad password {PASSWORD}", "extensions": {"code": "BAD_CURRENT_PASSWORD", "reason": PASSWORD}}]}])
  real_login = rivian_auth.RivianLogin
  monkeypatch.setattr(cli.rivian_auth, "RivianLogin", lambda: real_login(http))
  monkeypatch.setattr("builtins.input", lambda prompt="": "driver@example.com")
  monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": PASSWORD)
  assert cli.main(["login"]) == 1
  out = capsys.readouterr()
  assert "didn't accept" in out.out and PASSWORD not in out.out + out.err


def test_listen_is_a_dry_run_that_never_touches_navigation(tmp_path, monkeypatch, capsys):
  from openpilot.starpilot.navigation import owner as owner_module
  rivian_files(tmp_path, monkeypatch)
  rivian_auth.save_session(TOKEN, rivian_auth.Vehicle("VEHICLE-1", "R1T"), "driver@example.com")

  def forbidden(*args, **kwargs):
    raise AssertionError("listen used StarPilot navigation")

  for name in ("follow", "unfollow", "select", "clear", "read", "read_routing", "__init__"):
    monkeypatch.setattr(owner_module.NavigationOwner, name, forbidden)
  rivian = Rivian(monkeypatch, Clock(), [ACK, trip_frame(trip_info(place(45.5, -122.6, "Cabin")), NOW)])
  before = sorted(p.name for p in (tmp_path / "rivian").iterdir())
  assert cli.main(["listen", "--minutes", "0.001"]) == 0   # 60 ms against the scripted connection
  out = capsys.readouterr().out
  assert 'StarPilot navigation would be sent to stop 1 of 1: "Cabin" (45.50000, -122.60000)' in out
  assert len(rivian.calls) == 1 and rivian.connections[0].sent[1]["payload"]["variables"]["vehicleId"] == "VEHICLE-1"
  assert TOKEN not in out
  assert sorted(p.name for p in (tmp_path / "rivian").iterdir()) == before, "the bridge's own status file is not touched either"


def test_the_ssh_tool_needs_nothing_of_starpilot_navigation():
  # login, status, listen and logout must work from a plain shell on the comma: no navigation, no messaging
  import subprocess
  import sys
  from pathlib import Path
  root = Path(__file__).resolve().parents[5]
  code = ('import sys; from openpilot.starpilot.car.rivian.nav_sync import cli, bridge; ' +
          'bad = [m for m in sys.modules if m.startswith(("openpilot.starpilot.navigation", "openpilot.cereal", "msgq", "capnp"))]; ' +
          'print(bad); sys.exit(1 if bad else 0)')
  done = subprocess.run([sys.executable, '-c', code], env=dict(os.environ, PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE='1'),
                        capture_output=True, text=True, timeout=60)
  assert done.returncode == 0, done.stdout + done.stderr
