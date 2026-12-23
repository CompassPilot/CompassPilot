# Follow Rivian Navigation

When you start a route on the Rivian's own screen, its next stop becomes the destination in StarPilot navigation.
No CAN is involved: the comma signs in to your Rivian account and listens to Rivian's cloud trip feed for your
vehicle. That feed is unofficial and can change or stop without notice.

Adapted from [evpilotgo/openpilot](https://github.com/evpilotgo/openpilot) (MIT), `openpilot/selfdrive/navigation/rivian_*.py`
at `d8578d7c5`. The feed schema comes from `rivian-python-client`.

| file | what |
| --- | --- |
| `gate.py` | when the bridge runs; the only file the manager imports |
| `feed.py` | protocol constants, protobuf decoder, `TripTracker` (which stop is next) |
| `bridge.py` | the onroad process: websocket to Rivian, reconnects, limits |
| `handoff.py` | gives the stop to StarPilot navigation, and decides who wins |
| `auth.py` | sign-in, the saved session |
| `cli.py` | `login`, `status`, `listen`, `logout` over SSH |

Galaxy's panel is `openpilot/starpilot/galaxy/rivian_nav.py` and `web/js/rivian-nav.js`.

## When it runs

The process `rivian_nav_sync` exists only while all of these hold. On any other car it reads nothing; on a Rivian with
the toggle off it reads one param.

1. the car is on;
2. the car is a Rivian (R1T or R1S, stock harness or Extreme harness);
3. `RivianNavSync` is on: Galaxy > Vehicle > Vehicle settings > **Follow Rivian Navigation** (off by default);
4. a Rivian session is saved (`/data/rivian/session.json`).

It then also needs StarPilot navigation turned on with its map key, and internet on the comma while driving. With
navigation off it waits without connecting to Rivian.

## Signing in

Use an account that can see the vehicle; a second-driver account is enough.

**Galaxy.** Park. Open Galaxy on the comma's own address over your Wi-Fi or its hotspot (not remote access), go to
Vehicle, and use **Rivian navigation**: email and password, then the code Rivian sends, then the vehicle if the account
has more than one. Galaxy on the local network is plain HTTP, so the password crosses that network unencrypted between
your browser and the comma. On a network you do not trust, use SSH instead.

**SSH.**

```sh
cd /data/openpilot
/usr/local/venv/bin/python3 -m openpilot.starpilot.car.rivian.nav_sync.cli login
/usr/local/venv/bin/python3 -m openpilot.starpilot.car.rivian.nav_sync.cli status
/usr/local/venv/bin/python3 -m openpilot.starpilot.car.rivian.nav_sync.cli logout
```

**First test, without touching navigation.** `listen` connects exactly as the bridge does and prints the stop it would
hand over, for a few minutes. It works parked and with the toggle off.

```sh
/usr/local/venv/bin/python3 -m openpilot.starpilot.car.rivian.nav_sync.cli listen --minutes 5
```

Start, change and cancel a route on the Rivian's screen and watch the lines. It prints the stop's name and position on
your terminal; nothing else ever does.

## What is stored

Everything is under `/data/rivian` (directory mode 700, files 600), outside the repo and outside Params.

| file | holds |
| --- | --- |
| `session.json` | Rivian's session token, the vehicle's id and name, the account email masked (`d***@e***.com`), the sign-in date |
| `status.json` | connection state, "stop 2 of 3", time of Rivian's last message, last problem; a 12-character hash of the token after Rivian ended the session |
| `followed.json` | a 16-character fingerprint of the stop last followed |

The password and the 2FA code are never stored. The token, names and positions are never logged: logs carry event
names, counts and error class names only.

## Who wins

- The destination is set when the Rivian's next stop **changes**: a new route, a changed route, or the Rivian moving
  on to its next stop, charging stops it added included. It carries the stop's name and shows "From the Rivian's
  navigation" in Galaxy. It is not added to recent places.
- A destination you pick in StarPilot after that stays until the Rivian's next stop changes again. So does "End
  navigation", and StarPilot ending the route when you arrive.
- A destination you picked in StarPilot before the Rivian's route started is replaced by it.
- Cancelling the route on the Rivian ends the StarPilot destination only if it is still the one that came from the
  Rivian. Yours is never ended.
- A restart (every drive) is not a change: the same stop of the same Rivian trip is not set again, so what you chose
  in between stays. This needs Rivian's trip id; without one the stop is set again at the start of each drive.
- A destination followed on an earlier drive is ended when Rivian reports that no route is running.

Every write names the navigation revision it was decided on. If Galaxy, the screen or navigationd changed navigation in
between, the write is refused and decided again from the new state.

## Limits kept from the original

A 5 s wait before a cancel counts (it may be a change of destination), frames older than 12 hours and out-of-order
frames ignored, stops without valid coordinates ignored, at most 20 connects an hour, reconnect backoff from 5 s to
10 minutes (30 s to 15 minutes when Rivian rate-limits), a new subscription after a quiet minute, a 20 s TCP user
timeout so a connection killed by a network change (home Wi-Fi to the car's) is replaced, and no reconnecting after
Rivian ends the session until you sign in again.

Changing the vehicle or the account takes a sign-out and a new sign-in.
