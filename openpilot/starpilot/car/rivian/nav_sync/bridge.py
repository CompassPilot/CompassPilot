#!/usr/bin/env python3
"""rivian_nav_sync: set StarPilot's navigation destination from the Rivian's own navigation.

Adapted from evpilotgo/openpilot (MIT), openpilot/selfdrive/navigation/rivian_bridge.py at d8578d7c5, which
includes the fix for a connection left dead by a network change (1eb5c952e: home wifi to the car's). The
websocket client, reconnects and limits are his. What changed: the stop goes to StarPilot navigation through
handoff.py instead of the NavDestination param, the process is gated by gate.py, it waits while StarPilot
navigation is off, and nothing it raises reaches the crash reporter.

Runs onroad on a Rivian with Follow Rivian Navigation on and a saved session (gate.py). Listens to the
Rivian's navigation feed in Rivian's cloud over one websocket, works out the stop the car is driving to next
(place or charging stop), and hands it to StarPilot navigation with its name. Ends that destination when the
Rivian's trip is cancelled, but only if it is still the one this process set.

Needs internet on the comma while driving (StarPilot navigation needs it too) and a Rivian session
(Galaxy > Vehicle > Rivian navigation, or cli.py over SSH). Uses only what the comma already has
(websocket_client); nothing to install.

Never logs coordinates, place names or the session token.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import socket
import time
import uuid
from collections.abc import Callable
from typing import Any

import websocket  # websocket_client, already used by athenad

from openpilot.starpilot.car.rivian.nav_sync.feed import (
  APOLLO_CLIENT_NAME, FOLLOW_FILE, GRAPHQL_WEBSOCKET, NAV_TOPICS, SESSION_FILE, STATUS_FILE,
  SUBSCRIPTION_QUERY, TRIP_INFO, USER_AGENT, DecodeError, TripTracker, decode_frame,
)

ACK_TIMEOUT = 15.0
QUIET_RESUBSCRIBE = 60.0     # rivian-python-client resubscribes after a quiet minute; so do we
CONNECTS_PER_HOUR = 20
STEADY_S = 60.0              # a subscription that lasted this long resets the reconnect backoff
UNAUTHENTICATED = "Unauthenticated"
RATE_LIMITED = "Rate limited"
FORBIDDEN = 4403
DEAD_LINK_S = 20             # give up on a connection whose other end stopped answering, like athenad's keepalive
STATUS_WRITE_S = 30.0   # "last heard from Rivian" goes to flash at most this often
NAVIGATION_OFF_S = 30.0  # StarPilot navigation is off: look again this often, without connecting to Rivian


def dead_link_sockopt() -> list[tuple[int, int, int]]:
  """Socket options that end a connection left behind by a network change (home wifi to the car's).
  Nothing tells us the old path is gone. Keepalive alone misses it: a resubscribe waiting for its
  ack stops the probes, and TCP then retries for about 15 minutes. TCP_USER_TIMEOUT covers that."""
  opts = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
  for name, value in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 2), ("TCP_USER_TIMEOUT", DEAD_LINK_S * 1000)):
    if hasattr(socket, name):   # not all on macOS
      opts.append((socket.IPPROTO_TCP, getattr(socket, name), value))
  return opts


def token_id(token: str) -> str:
  return hashlib.sha256(token.encode()).hexdigest()[:12]


def load_session(path: str = SESSION_FILE) -> dict[str, Any] | None:
  try:
    with open(path) as f:
      s = json.load(f)
    return s if s.get("user_session_token") and s.get("vehicle_id") else None
  except (OSError, ValueError, AttributeError):
    return None


def read_status(path: str = STATUS_FILE) -> dict[str, Any]:
  try:
    with open(path) as f:
      data = json.load(f)
    return data if isinstance(data, dict) else {}
  except (OSError, ValueError):
    return {}


class StatusFile:
  """Small, log-safe status for Galaxy's Rivian panel and `cli.py status`. No token, names or coordinates."""

  def __init__(self, path: str = STATUS_FILE) -> None:
    self.path = path
    # keep Rivian's sign-out mark across drives so a dead token isn't retried every other drive,
    # and when Rivian was last heard from so Galaxy can still show it between drives
    self.data: dict[str, Any] = {k: v for k, v in read_status(path).items() if k in ("signed_out_token", "last_frame_at")}

  def update(self, **kw: Any) -> None:
    if kw.get("state") == "listening":
      self.data.pop("signed_out_token", None)
    changed = any(self.data.get(k) != v for k, v in kw.items() if k != "last_frame_at")
    stale = time.time() - self.data.get("updated_at", 0) > STATUS_WRITE_S  # noqa: TID251 - wall-clock stamp shown to the user
    self.data.update(kw)
    if changed or ("last_frame_at" in kw and stale):
      self.data["updated_at"] = time.time()  # noqa: TID251 - wall-clock stamp shown to the user
      try:
        parent = os.path.dirname(self.path)
        if parent:
          os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
          json.dump(self.data, f)
        os.replace(tmp, self.path)
      except OSError:
        pass


class Bridge:
  def __init__(self, session: dict[str, Any], handoff: Any, log: Callable[..., None],
               status: StatusFile, ws_url: str = GRAPHQL_WEBSOCKET,
               clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,  # noqa: TID251 - see below
               sleep: Callable[[float], None] = time.sleep) -> None:
    # two clocks: [clock] times the bridge itself (deadlines, backoff, the connect limit) and can't jump; [wall] is
    # compared with the epoch timestamps in Rivian's frames (the trip tracker's freshness checks) and shown to the user
    self.session = session
    self.tracker = TripTracker()
    self.writer = handoff   # handoff.NavigationHandoff: apply(target), no_trip(), ready(), error
    self.log = log
    self.status = status
    self.ws_url = ws_url
    self.clock = clock
    self.wall = wall
    self.sleep = sleep
    self._stop: Callable[[], bool] = lambda: False
    self.sub_id = str(uuid.uuid4())
    self.connects: list[float] = []
    self.attempt = 0
    self.last_desc: str | None = None
    self.last_stops: int | None = None
    self.last_error: str | None = None

  # -- trip handling -----------------------------------------------------------

  def update(self) -> None:
    self.tracker.tick(self.wall())
    target = self.tracker.target()
    change = self.writer.apply(target)
    if change:
      self.log("rivian_bridge.destination", change=change)
    desc = target.describe() if target else "no trip"
    if desc != self.last_desc:
      self.last_desc = desc
      self.status.update(trip=desc)
    error = getattr(self.writer, "error", None)
    if error != self.last_error:
      self.last_error = error
      self.status.update(error=error)

  def handle_text(self, ws: Any, text: str) -> str | None:
    """Returns "auth" when Rivian ends the session, "closed" when the subscription ends, or "next" on frame data."""
    try:
      msg = json.loads(text)
    except ValueError:
      return None
    kind = msg.get("type")
    if kind == "ping":
      ws.send(json.dumps({"type": "pong"}))
    elif kind == "next":
      payload = msg.get("payload") or {}
      for err in payload.get("errors") or []:
        if isinstance(err, dict) and (err.get("extensions") or {}).get("code") == "UNAUTHENTICATED":
          return "auth"
        code = (err.get("extensions") or {}).get("code") if isinstance(err, dict) else None
        self.log("rivian_bridge.feed_error", error=str(code)[:40])
      frame = (payload.get("data") or {}).get("parallaxMessages")
      if frame:
        self.on_frame(frame)
        return "next"
    elif kind == "error":
      self.log("rivian_bridge.subscription_error")
      raw = msg.get("payload")
      errors = raw if isinstance(raw, list) else [raw] if isinstance(raw, dict) else []
      for err in errors:
        if isinstance(err, dict) and (err.get("extensions") or {}).get("code") == "UNAUTHENTICATED":
          return "auth"
      return "closed"
    elif kind == "complete" and msg.get("id") == self.sub_id:
      return "closed"
    return None

  def on_frame(self, frame: dict[str, Any]) -> None:
    try:
      result = decode_frame(frame)
    except (DecodeError, Exception) as err:  # a bad frame is skipped, never fatal
      self.log("rivian_bridge.decode_failed", error=type(err).__name__)
      return
    if result is None:
      return
    rvm, decoded = result
    now = self.wall()
    if rvm == TRIP_INFO:
      stops = len(decoded.get("waypoints") or [])
      if stops != self.last_stops:   # 0: Rivian says no trip is running
        self.last_stops = stops
        self.log("rivian_bridge.trip_info", stops=stops)
      note = self.tracker.on_trip_info(decoded, now)
      if note:
        self.log("rivian_bridge.skipped", note=note)
      elif stops == 0 and not self.tracker.stops:
        # Rivian itself says no trip is running: a destination followed in an earlier drive, whose trip
        # ended while this process was not running, ends now (only if it is still that one)
        change = self.writer.no_trip()
        if change:
          self.log("rivian_bridge.destination", change=change)
    else:
      self.tracker.on_progress(decoded, now)
    self.status.update(last_frame_at=now)
    self.update()

  # -- connection --------------------------------------------------------------

  def subscribe_msg(self) -> str:
    return json.dumps({"id": self.sub_id, "type": "subscribe", "payload": {
      "operationName": "ParallaxMessages", "query": SUBSCRIPTION_QUERY,
      "variables": {"vehicleId": self.session["vehicle_id"], "rvms": NAV_TOPICS}}})

  def connect_once(self) -> tuple[str, float]:
    """One websocket session. Returns (outcome, seconds it stayed subscribed).
    outcome: "auth", "rate_limited", "closed" or "error"."""
    self.sub_id = str(uuid.uuid4())
    started = self.clock()
    acked = False
    try:
      ws = websocket.create_connection(self.ws_url, subprotocols=["graphql-transport-ws"],
                                       header=[f"User-Agent: {USER_AGENT}"], timeout=ACK_TIMEOUT,
                                       sockopt=dead_link_sockopt())
    except Exception as err:
      self.log("rivian_bridge.connect_failed", error=type(err).__name__)
      return "error", 0.0
    try:
      ws.send(json.dumps({"type": "connection_init", "payload": {
        "client-name": APOLLO_CLIENT_NAME, "client-version": "1.13.0-1494",
        "dc-cid": f"m-ios-{uuid.uuid4()}", "u-sess": self.session["user_session_token"]}}))
      ws.settimeout(1.0)
      deadline = self.clock() + ACK_TIMEOUT
      last_data_rx = self.clock()
      while not self._stop():
        now = self.clock()
        if not acked and now > deadline:
          self.log("rivian_bridge.no_ack")
          return "error", 0.0
        try:
          opcode, data = ws.recv_data(control_frame=True)
        except websocket.WebSocketTimeoutException:
          opcode, data = None, b""
        except websocket.WebSocketConnectionClosedException:
          return "closed", (self.clock() - started) if acked else 0.0

        if opcode == websocket.ABNF.OPCODE_CLOSE:
          code = int.from_bytes(data[:2], "big") if len(data) >= 2 else None
          reason = data[2:].decode("utf-8", "replace") if len(data) > 2 else ""
          self.log("rivian_bridge.closed", code=code, reason=reason[:40])
          if reason == UNAUTHENTICATED or (code == FORBIDDEN and not acked):
            return "auth", 0.0
          if reason == RATE_LIMITED:
            return "rate_limited", 0.0
          return "closed", (self.clock() - started) if acked else 0.0
        if opcode == websocket.ABNF.OPCODE_TEXT:
          text = data.decode("utf-8", "replace")
          if not acked:
            try:
              if json.loads(text).get("type") == "connection_ack":
                acked = True
                last_data_rx = self.clock()
                ws.send(self.subscribe_msg())
                self.status.update(state="listening")
                self.log("rivian_bridge.subscribed")
                continue
            except ValueError:
              pass
          res = self.handle_text(ws, text)
          if res == "auth":
            return "auth", 0.0
          if res == "closed":
            return "closed", (self.clock() - started) if acked else 0.0
          if res == "next":
            last_data_rx = self.clock()

        if acked and self.clock() - last_data_rx > QUIET_RESUBSCRIBE:
          self.resubscribe(ws)   # Rivian replays the latest frames on subscribe
          last_data_rx = self.clock()
        self.update()
      return "closed", (self.clock() - started) if acked else 0.0
    except Exception as err:
      self.log("rivian_bridge.connection_lost", error=type(err).__name__)
      return "error", (self.clock() - started) if acked else 0.0
    finally:
      try:
        ws.close()
      except Exception:
        pass

  def resubscribe(self, ws: Any) -> None:
    """graphql-transport-ws: an id still in use can't be subscribed again (the server closes
    with 4409), so end the old subscription and start one with a new id."""
    ws.send(json.dumps({"id": self.sub_id, "type": "complete"}))
    self.sub_id = str(uuid.uuid4())
    ws.send(self.subscribe_msg())
    self.log("rivian_bridge.resubscribed")

  def backoff(self, outcome: str) -> float:
    if outcome == "rate_limited":
      base, cap = 30.0, 900.0
    else:
      base, cap = 5.0, 600.0
    delay = min(base * 2 ** self.attempt, cap) * random.uniform(0.8, 1.2)
    self.attempt += 1
    return delay

  def wait(self, seconds: float) -> None:
    end = self.clock() + seconds
    while self.clock() < end and not self._stop():
      self.update()     # keeps a pending cancel moving while offline
      self.sleep(min(1.0, max(end - self.clock(), 0)))

  def idle(self, stop: Callable[[], bool]) -> None:
    """Signed out by Rivian: never exit, or manager would restart us and we'd reconnect. A new sign-in applies next drive."""
    self._stop = stop
    while not stop():
      self.wait(60)

  def run(self, stop: Callable[[], bool] = lambda: False) -> None:
    self._stop = stop
    tid = token_id(self.session["user_session_token"])
    if read_status(self.status.path).get("signed_out_token") == tid:
      self.status.update(state="signed_out")
      self.log("rivian_bridge.signed_out_idle")
      return self.idle(stop)
    while not stop():
      if not self.writer.ready():   # nowhere to hand a stop to: stay off Rivian's servers until there is
        self.status.update(state="waiting (StarPilot navigation is off)")
        self.wait(NAVIGATION_OFF_S)
        continue
      now = self.clock()
      self.connects = [t for t in self.connects if now - t < 3600]
      if len(self.connects) >= CONNECTS_PER_HOUR:
        self.status.update(state="waiting (connect limit)")
        self.wait(self.connects[0] + 3600 - now)
        continue
      self.connects.append(now)
      self.status.update(state="connecting", connects_last_hour=len(self.connects))
      outcome, lasted = self.connect_once()
      if outcome == "auth":
        self.status.update(state="signed_out", signed_out_token=tid)
        self.log("rivian_bridge.signed_out")
        return self.idle(stop)
      if lasted > STEADY_S:
        self.attempt = 0
      delay = self.backoff(outcome)
      self.status.update(state=f"reconnecting ({outcome})")
      self.wait(delay)


def run_bridge(log: Callable[..., None], warn: Callable[[str], None]) -> None:
  """Everything that touches the session. Returns only when there is nothing (more) to do this drive."""
  from openpilot.common.params import Params
  from openpilot.starpilot.car.rivian.nav_sync import gate
  from openpilot.starpilot.car.rivian.nav_sync.handoff import FollowMemory, NavigationHandoff
  from openpilot.starpilot.navigation.owner import NavigationOwner

  status = StatusFile(STATUS_FILE)
  session = load_session(SESSION_FILE)
  if session is None:
    status.update(state="no session")
    warn("rivian_nav_sync: no usable Rivian session")
    return
  params = Params()

  def authorized() -> bool:
    # asked by NavigationOwner at the moment of each write: the toggle is still on and the session still saved
    return gate.toggle_on(params) and os.path.isfile(SESSION_FILE)

  owner = NavigationOwner(runtime_source=lambda: None)   # no route status needed here, so no message sockets
  try:
    Bridge(session, NavigationHandoff(owner, authorized, FollowMemory(FOLLOW_FILE)), log, status).run()
  except Exception as err:
    status.update(state="stopped (error)", error=type(err).__name__[:40])
    raise
  finally:
    owner.close()


def main() -> None:
  from openpilot.common.swaglog import cloudlog

  def log(event: str, **kw: Any) -> None:
    cloudlog.event(event, **kw)

  try:
    run_bridge(log, cloudlog.warning)
  except Exception as err:
    # Only the error's class is logged and nothing is re-raised: the manager's crash reporter records the
    # failing frames' variables, and those hold the session token.
    log("rivian_bridge.stopped", error=type(err).__name__)
  while True:   # never exit: the manager stops this process when the drive ends or the gate closes
    time.sleep(60)


if __name__ == "__main__":
  main()
