#!/usr/bin/env python3
"""Follow Rivian Navigation over SSH. The other way to sign in is Galaxy: Vehicle > Rivian navigation.

Adapted from evpilotgo/openpilot (MIT), openpilot/selfdrive/navigation/rivian_setup.py at d8578d7c5.

  cd /data/openpilot                                       # python3 below: the comma's own, /usr/local/venv/bin/python3
  python3 -m openpilot.starpilot.car.rivian.nav_sync.cli login     # email, password, 2FA code, pick the car
  python3 -m openpilot.starpilot.car.rivian.nav_sync.cli status    # what the bridge is doing
  python3 -m openpilot.starpilot.car.rivian.nav_sync.cli listen    # watch the Rivian feed for a few minutes (read only)
  python3 -m openpilot.starpilot.car.rivian.nav_sync.cli logout    # delete the saved session (turns the bridge off)

`listen` is a dry run: it connects exactly as the bridge does and prints the stop it would hand to StarPilot
navigation, but never touches navigation. It works parked, with the toggle off.

The bridge only runs on a Rivian, onroad, while /data/rivian/session.json exists and Follow Rivian Navigation
is on (Galaxy > Vehicle Settings). Your password and the 2FA code are never saved; only Rivian's session token,
in /data/rivian/session.json (readable only by the comma's user, not in Params, not uploaded).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import tempfile
import time
from typing import Any

import requests

from openpilot.starpilot.car.rivian.nav_sync import auth as rivian_auth
from openpilot.starpilot.car.rivian.nav_sync.feed import SESSION_FILE, STATUS_FILE

LOGIN_CMD = "/usr/local/venv/bin/python3 -m openpilot.starpilot.car.rivian.nav_sync.cli login"
SIGN_IN = f"Sign in in Galaxy (Vehicle > Rivian navigation) or run: {LOGIN_CMD}"


def login(_: argparse.Namespace) -> int:
  auth = rivian_auth.RivianLogin()
  email = input("Rivian email: ").strip()
  step = auth.start(email, getpass.getpass("Rivian password (hidden): "))
  token = step.token
  while not token:
    code = input(f"Enter the code Rivian sent to {step.otp_sent_to or 'your phone or email'}: ")
    try:
      token = auth.verify(code)
    except rivian_auth.RivianError as err:
      if (err.reason or err.code) == "INVALID_OTP":
        print(err.friendly)
        continue
      raise
  vehicles = auth.vehicles(token)
  if not vehicles:
    print("No vehicles on this Rivian account.")
    return 1
  for i, v in enumerate(vehicles, 1):
    print(f"  {i}. {v.name}")
  choice = 1
  if len(vehicles) > 1:
    while True:
      raw = input(f"Which vehicle (1-{len(vehicles)})? [1]: ").strip()
      if not raw:
        break
      if raw.isdigit() and 1 <= int(raw) <= len(vehicles):
        choice = int(raw)
        break
      print(f"Enter a number between 1 and {len(vehicles)}.")
  vehicle = vehicles[choice - 1]
  rivian_auth.save_session(token, vehicle, email)
  print(f"Saved. The comma will follow {vehicle.name}'s navigation on the next drive " +
        "(turn on Follow Rivian Navigation in Galaxy > Vehicle Settings; StarPilot navigation must be on).")
  return 0


def status(_: argparse.Namespace) -> int:
  try:
    with open(SESSION_FILE) as f:
      sess = json.load(f)
    if not sess.get("user_session_token") or not sess.get("vehicle_id"):
      raise ValueError("incomplete session")
    print(f"Signed in for {sess.get('vehicle_name', 'your Rivian')} " +
          (f"as {sess['account']} " if sess.get("account") else "") +
          f"since {time.strftime('%b %d %Y', time.localtime(sess.get('created_at', 0)))}.")
  except (OSError, ValueError, AttributeError):
    print(f"Not set up (no session). {SIGN_IN}")
    return 1
  try:
    with open(STATUS_FILE) as f:
      st = json.load(f)
  except (OSError, ValueError):
    print("The bridge hasn't run yet (it starts when the Rivian is onroad with Follow Rivian Navigation on).")
    return 0
  age = lambda t: f"{int(time.time() - t)} s ago" if t else "never"  # noqa: E731, TID251
  print(f"State: {st.get('state', '?')} (updated {age(st.get('updated_at'))})")
  print(f"Trip: {st.get('trip', '?')}; last Rivian message {age(st.get('last_frame_at'))}")
  if st.get("error"):
    print(f"Last problem handing a stop to StarPilot navigation: {st['error']}")
  if rivian_auth.summary().get("signed_out_by_rivian"):
    print(f"Rivian ended the session. {SIGN_IN}")
  return 0


def listen(args: argparse.Namespace) -> int:
  """Read-only: print what the bridge would hand over. Uses the same code as the process."""
  from openpilot.starpilot.car.rivian.nav_sync.bridge import Bridge, StatusFile, load_session
  from openpilot.starpilot.car.rivian.nav_sync.feed import place_name

  sess = load_session(SESSION_FILE)
  if sess is None:
    print(f"Not set up. {SIGN_IN}")
    return 1

  class NoHandoff:
    """Stands where the bridge's NavigationHandoff does. Navigation is never read or written."""
    error = None

    def ready(self) -> bool:
      return True

    def apply(self, target: Any) -> None:
      return None

    def no_trip(self) -> None:
      return None

  class PrintBridge(Bridge):
    def update(self) -> None:
      self.tracker.tick(self.wall())
      t = self.tracker.target()
      desc = f"{t.describe()}: \"{place_name(t)}\" ({t.latitude:.5f}, {t.longitude:.5f})" if t else "no trip"
      if desc != self.last_desc:
        self.last_desc = desc
        print(time.strftime("%H:%M:%S"), "StarPilot navigation would be sent to", desc)

    def wait(self, seconds: float) -> None:
      super().wait(min(seconds, 5.0))

  end = time.monotonic() + args.minutes * 60
  with tempfile.TemporaryDirectory() as tmpdir:
    b = PrintBridge(sess, NoHandoff(), lambda e, **kw: print(time.strftime("%H:%M:%S"), e, kw or ""),
                    StatusFile(os.path.join(tmpdir, "status.json")))
    print(f"Listening for {args.minutes:g} minutes. Set or change navigation on the Rivian's screen. Ctrl+C stops.")
    try:
      b.run(stop=lambda: time.monotonic() > end)
    except KeyboardInterrupt:
      pass
  return 0


def logout(_: argparse.Namespace) -> int:
  rivian_auth.sign_out()
  print("Deleted the Rivian session. The bridge is off until you log in again.")
  return 0


def main(argv: list[str] | None = None) -> int:
  p = argparse.ArgumentParser(description="Follow Rivian Navigation: sign in, status, dry run, sign out")
  sub = p.add_subparsers(dest="cmd", required=True)
  sub.add_parser("login")
  sub.add_parser("status")
  sub.add_parser("logout")
  lp = sub.add_parser("listen")
  lp.add_argument("--minutes", type=float, default=5)
  args = p.parse_args(argv)
  try:
    return {"login": login, "status": status, "listen": listen, "logout": logout}[args.cmd](args)
  except (rivian_auth.RivianError, requests.RequestException) as err:
    print(rivian_auth.friendly_error(err))
    return 1


if __name__ == "__main__":
  sys.exit(main())
