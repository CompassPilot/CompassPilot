"""Hands the Rivian's next stop to StarPilot navigation.

Takes the place of DestinationWriter in evpilotgo/openpilot's rivian_feed.py (which wrote the NavDestination
param) and keeps its rules; StarPilot navigation is driven through NavigationOwner.follow()/unfollow()
(openpilot/starpilot/navigation/owner.py) instead.

- Writes only when the Rivian target changes. StarPilot's own arrival clear, "End navigation", and a
  destination the driver picks in StarPilot afterwards are all left alone until the Rivian's next stop changes.
- The destination carries the stop's name and the mark source='rivian'. It is not added to recent places.
- Ends only a destination that still carries that mark, so never one the driver chose in StarPilot.
- Every write names the navigation revision it was decided on. A change made meanwhile (Galaxy, the screen,
  navigationd's arrival) refuses the write; it is decided again from the new state, a few times, then left
  for the next tick. Nothing is written blind.
- Restarts are not target changes. The bridge starts again every drive, so a fingerprint of the stop last
  followed is kept (no name, no coordinates) and the same stop of the same Rivian trip is not written twice.
  Only trips that carry a trip id are remembered: without one, a new trip to the same place would look the same.

Never logs coordinates or place names: what it returns for the log is Target.describe() and fixed text.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from typing import Any

from openpilot.starpilot.car.rivian.nav_sync.feed import FOLLOW_FILE, Target, place_name
from openpilot.starpilot.navigation.owner import ConflictError

SOURCE = "rivian"
ATTEMPTS = 3        # tries per tick when navigation changed between reading it and writing it
RETRY_S = 5.0       # a write that could not be made is tried again this much later, not every tick

# log-safe reasons a stop could not be handed over; shown in Galaxy as the last error
NAVIGATION_OFF = "navigation_off"            # StarPilot navigation is off or has no map key
NOT_ALLOWED = "not_allowed"                  # the toggle was turned off or the session removed meanwhile
UNAVAILABLE = "navigation_unavailable"       # navigation settings could not be read or written
BUSY = "navigation_busy"                     # navigation kept changing while the stop was being written


def fingerprint(key: tuple) -> str:
  return hashlib.sha256(repr(key).encode()).hexdigest()[:16]


class FollowMemory:
  """Which Rivian stop was last followed, as a fingerprint, so a restarted bridge can tell 'same as before'."""

  def __init__(self, path: str | None = FOLLOW_FILE) -> None:
    self.path = path
    self.value: str | None = None
    if path:
      try:
        with open(path) as f:
          saved = json.load(f).get("stop")
        self.value = saved if isinstance(saved, str) and len(saved) == 16 else None
      except (OSError, ValueError, AttributeError):
        pass

  def remember(self, target: Target) -> None:
    self._store(fingerprint(target.key) if target.trip_id else None)

  def forget(self) -> None:
    self._store(None)

  def _store(self, value: str | None) -> None:
    if value == self.value:
      return
    self.value = value
    if not self.path:
      return
    try:
      if value is None:
        os.remove(self.path)
        return
      os.makedirs(os.path.dirname(self.path) or ".", mode=0o700, exist_ok=True)
      tmp = self.path + ".tmp"
      fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
      with os.fdopen(fd, "w") as f:
        json.dump({"stop": value}, f)
      os.replace(tmp, self.path)
    except OSError:
      pass   # without it the worst case is one repeated write after a restart


class NavigationHandoff:
  """Applies Rivian targets to a NavigationOwner. `apply` has DestinationWriter's contract: it returns a
  log-safe description of what changed, or None."""

  def __init__(self, owner: Any, authorized: Callable[[], bool] = lambda: True,
               memory: FollowMemory | None = None, clock: Callable[[], float] = time.monotonic) -> None:
    self.owner = owner
    self.authorized = authorized    # the gate, asked again by the owner at the moment of each write
    self.memory = memory if memory is not None else FollowMemory(None)
    self.clock = clock
    self.key: tuple | None = None   # the Rivian target last applied in this run
    self.error: str | None = None   # why the latest write did not go through
    self.retry_at = 0.0
    self.ending = False             # the trip ended but its destination could not be ended yet

  # -- what the bridge calls ---------------------------------------------------

  def ready(self) -> bool:
    """StarPilot navigation is on and has its map key; without that there is nowhere to hand a stop to."""
    try:
      current = self.owner.read_routing()
      return bool(current["enabled"] and current["token"])
    except Exception:
      return False

  def apply(self, target: Target | None) -> str | None:
    if target is None:
      if self.key is not None:
        self.key = None
        self.memory.forget()
        self.ending = True
        self.retry_at = 0.0
      if not self.ending:
        self.error = None   # no trip and nothing of ours left to end: an earlier problem is over too
        return None
      if self.clock() < self.retry_at:
        return None
      return self._end("Rivian trip ended")
    if target.key == self.key:
      return None
    if self.clock() < self.retry_at:
      return None
    return self._set(target)

  def no_trip(self) -> str | None:
    """The feed itself reported that no trip is running (not silence, and not the tracker's debounce).
    Ends a followed destination left by an earlier run, whose trip ended while the bridge was not running."""
    self.memory.forget()
    if self.key is not None or self.clock() < self.retry_at:
      return None   # a trip of this run ends through apply(None)
    return self._end("no Rivian trip", quiet=True)

  # -- writes ------------------------------------------------------------------

  def _set(self, target: Target) -> str | None:
    value = {"name": place_name(target), "latitude": target.latitude, "longitude": target.longitude}
    for _ in range(ATTEMPTS):
      try:
        current = self.owner.read_routing()
        if not current["enabled"] or not current["token"]:
          return self._refused(NAVIGATION_OFF)
        if self.key is None and target.trip_id and self.memory.value == fingerprint(target.key):
          # The same stop of the same Rivian trip that was followed before this process started: not a change.
          # Whatever navigation holds now (still ours, ended, or the driver's own choice) stays.
          return self._applied(target, f"still following {target.describe()} (same Rivian stop as before the restart)")
        existing = current["destination"]
        if (existing is not None and existing.get("source") == SOURCE and existing.get("name") == value["name"] and
            abs(existing["latitude"] - target.latitude) < 1e-6 and abs(existing["longitude"] - target.longitude) < 1e-6):
          return self._applied(target, f"already following {target.describe()}")
        self.owner.follow(value, current["revision"], self.authorized, source=SOURCE)
      except PermissionError:
        return self._refused(NOT_ALLOWED)
      except ConflictError:
        continue   # navigation changed since it was read: decide again from what it is now
      except Exception:   # unreadable settings, a full disk, anything else: never the bridge's problem
        return self._refused(UNAVAILABLE)
      return self._applied(target, f"set the destination to {target.describe()}")
    return self._refused(BUSY)

  def _end(self, why: str, quiet: bool = False) -> str | None:
    for _ in range(ATTEMPTS):
      try:
        current = self.owner.read_routing()
        existing = current["destination"]
        if existing is None or existing.get("source") != SOURCE:
          self.ending = False
          self.error = None
          return None if quiet else f"{why}; destination wasn't ours anymore, left it"
        self.owner.unfollow(current["revision"], self.authorized, source=SOURCE)
      except PermissionError:
        return self._refused(NOT_ALLOWED, ending=True)
      except ConflictError:
        continue
      except Exception:
        return self._refused(UNAVAILABLE, ending=True)
      self.ending = False
      self.error = None
      return f"cleared the destination ({why})"
    return self._refused(BUSY, ending=True)

  def _applied(self, target: Target, note: str) -> str:
    self.key = target.key
    self.memory.remember(target)
    self.error = None
    self.ending = False
    self.retry_at = 0.0
    return note

  def _refused(self, code: str, ending: bool = False) -> str | None:
    """Keeps the target unapplied so it is tried again; reports a reason once, not every retry."""
    self.retry_at = self.clock() + RETRY_S
    self.ending = self.ending or ending
    if code == self.error:
      return None
    self.error = code
    return f"could not {'clear' if ending else 'set'} the destination ({code})"
