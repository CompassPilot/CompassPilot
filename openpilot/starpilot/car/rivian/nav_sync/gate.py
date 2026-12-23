"""When Follow Rivian Navigation runs. Imported by the manager, so it imports nothing but os.

The bridge process exists only when all of these hold, checked in this order so that every other car, and a
Rivian with the toggle off, costs nothing beyond one param read:
  1. the car is on (started),
  2. the car is a Rivian: R1T or R1S, stock harness or the angle/longitudinal harness (CP.brand == 'rivian'),
  3. the RivianNavSync toggle is on (Galaxy: Vehicle Settings > Follow Rivian Navigation; off by default),
  4. a Rivian session has been saved by a sign-in (/data/rivian/session.json).
"""

import os

KEY = "RivianNavSync"
PROCESS = "rivian_nav_sync"
MODULE = "openpilot.starpilot.car.rivian.nav_sync.bridge"


def session_path() -> str:
  # the same rule as feed.SESSION_FILE, without importing the feed into the manager
  return os.path.join(os.environ.get("RIVIAN_DIR", "/data/rivian"), "session.json")


def applies(CP) -> bool:
  try:
    return CP is not None and CP.brand == "rivian"
  except AttributeError:
    return False


def toggle_on(params) -> bool:
  try:
    return bool(params.get_bool(KEY))
  except Exception:   # e.g. a params library built before this key existed: that is the toggle off, not a manager crash
    return False


def enabled(params, CP) -> bool:
  """Rivian and the toggle is on. The param is read only for a Rivian."""
  return applies(CP) and toggle_on(params)


def should_run(started: bool, params, CP) -> bool:
  return bool(started) and enabled(params, CP) and os.path.isfile(session_path())
