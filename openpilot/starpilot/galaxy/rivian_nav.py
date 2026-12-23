"""Galaxy's Rivian navigation panel: sign-in for Follow Rivian Navigation, its status, and sign-out.

The bridge itself is openpilot/starpilot/car/rivian/nav_sync. This is only the part Galaxy shows on the Vehicle
page of a Rivian.

Secrets. The Rivian password and the 2FA code arrive in one POST each, are passed to Rivian over HTTPS and are
dropped; they are never stored, logged or sent back. The session token Rivian returns stays in this process
until the vehicle is chosen and is then written to /data/rivian/session.json (mode 600) by nav_sync.auth; no
response ever carries it. Sign-in steps are refused unless the request comes straight from the local network
(not through the remote Galaxy gateway) and the car is parked, and a sign-in in progress belongs to the Galaxy
session that started it.

Galaxy is plain HTTP on the local network, so the password crosses that network unencrypted at the HTTP layer,
as Galaxy's own password and the map keys do. `cli.py login` over SSH avoids that.
"""

from dataclasses import dataclass, field
import hashlib
import threading
import time

import requests

from openpilot.starpilot.car.rivian.nav_sync import auth, gate
from openpilot.starpilot.car.rivian.nav_sync.handoff import SOURCE
from openpilot.starpilot.saved_source import read_saved

LOGIN_TTL = 600.0     # an unfinished sign-in (waiting for the code or the vehicle choice) is dropped after this
MAX_VEHICLES = 16
ERRORS = {
  'navigation_off': 'StarPilot navigation is off or has no map key, so there is nowhere to send the stop.',
  'not_allowed': 'Follow Rivian Navigation was turned off or signed out while a stop was being set.',
  'navigation_unavailable': 'StarPilot navigation settings could not be read or changed.',
  'navigation_busy': 'StarPilot navigation kept changing while the stop was being set; it is tried again.',
}


class RivianNavRefused(Exception):
  """The request was understood and refused. The text is safe to show; it never holds what the user typed."""


@dataclass
class _Pending:
  identity: tuple
  step: str                                               # 'otp' or 'vehicle'
  expires: float
  email: str = field(repr=False)
  login: object = field(repr=False)                       # nav_sync.auth.RivianLogin, holds Rivian's one-time token
  otp_sent_to: str = ''
  token: str = field(default='', repr=False)              # Rivian's session token, between the code and the vehicle choice
  vehicles: tuple = field(default=(), repr=False)


def _text(value, limit):
  return isinstance(value, str) and 0 < len(value) <= limit and all(ch.isprintable() for ch in value)


def _name(value):
  text = ' '.join(''.join(ch if ch.isprintable() else ' ' for ch in str(value)).split())[:64]
  return text or 'Rivian'


class RivianNav:
  def __init__(self, params, context, *, routing=None, login_factory=auth.RivianLogin, clock=time.monotonic,
               wall=time.time):  # noqa: TID251 - compared with the wall-clock stamp of Rivian's last message
    self.params, self.context, self.routing = params, context, routing
    self.login_factory, self.clock, self.wall = login_factory, clock, wall
    self.lock = threading.Lock()
    self.pending: _Pending | None = None
    self.busy = False

  def close(self):
    with self.lock:
      self._drop()
    self.context.close()

  @staticmethod
  def identity(token, generation):
    return hashlib.sha256(token.encode('ascii')).digest(), generation

  @staticmethod
  def _close(pending):
    http = getattr(getattr(pending, 'login', None), '_http', None)
    if hasattr(http, 'close'):
      try:
        http.close()
      except Exception:
        pass

  def _drop(self):
    pending, self.pending = self.pending, None
    self._close(pending)

  # -- status ------------------------------------------------------------------

  def _destination(self):
    """The StarPilot destination when it is the one followed from the Rivian, else None."""
    try:
      current = self.routing()['destination'] if self.routing is not None else None
    except (OSError, ValueError, KeyError, TypeError):
      return None
    return current if isinstance(current, dict) and current.get('source') == SOURCE else None

  def _summary(self, info, enabled, offroad):
    """One line for the driver, and a code Galaxy styles it by."""
    if not info.get('signed_in'):
      return 'signedOut', 'Not signed in to Rivian.'
    if info.get('signed_out_by_rivian'):
      return 'sessionEnded', 'Rivian ended this session. Sign out, then sign in again.'
    followed = self._destination()
    following = f'Following "{followed["name"]}" from the Rivian\'s navigation.' if followed else ''
    if not enabled:
      return 'off', 'Signed in. Turn on Follow Rivian Navigation in Vehicle settings to use it.'
    if offroad:
      return 'parked', following or 'Ready. Connects to Rivian when you start driving.'
    state, trip = info.get('state'), info.get('trip')
    if not isinstance(state, str):
      return 'starting', 'Starting.'
    if state == 'listening':
      if followed:
        return 'following', following
      if not isinstance(trip, str) or trip == 'no trip':
        return 'waitingForTrip', "Connected. Waiting for a route on the Rivian's screen."
      return 'tripNotFollowed', ('Connected. The Rivian has a route, but StarPilot navigation is not on its stop: ' +
                                 'you chose another destination or ended navigation in StarPilot. ' +
                                 "It follows again when the Rivian's next stop changes.")
    if state.startswith('waiting (StarPilot'):
      return 'navigationOff', 'Waiting: StarPilot navigation is off or has no map key.'
    if state.startswith('waiting'):
      return 'connectLimit', 'Waiting: too many reconnects in the last hour.'
    if state == 'connecting' or state.startswith('reconnecting'):
      return 'connecting', following or "Connecting to Rivian. Needs internet on the comma."
    if state == 'signed_out':
      return 'sessionEnded', 'Rivian ended this session. Sign out, then sign in again.'
    return 'error', 'Stopped after an error. It starts again on the next drive.'

  def page(self, token, generation, *, direct_local=False):
    ctx = self.context.sample()
    result = {'version': 1, 'visible': gate.applies(ctx.cp), 'parked': bool(ctx.parked), 'local': bool(direct_local)}
    if not result['visible']:
      return result
    info = auth.summary()
    enabled = read_saved(self.params, gate.KEY, 8)[0] == b'1'
    offroad = read_saved(self.params, 'IsOffroad', 8)[0] == b'1'
    code, text = self._summary(info, enabled, offroad)
    stamp = info.get('last_frame_at')
    error = info.get('error')
    result.update(enabled=enabled, signedIn=bool(info.get('signed_in')), status=code, summary=text,
                  account=str(info.get('account') or ''), vehicleName=str(info.get('vehicle_name') or ''),
                  lastFeedSeconds=(max(0, int(self.wall() - stamp)) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
                                   and stamp > 0 else None),
                  lastError=(ERRORS.get(error, 'The bridge stopped after an internal error.') if isinstance(error, str) and error else None),
                  login={'step': 'idle'})
    with self.lock:
      pending = self.pending
      if pending is not None and self.clock() >= pending.expires:
        self._drop()
        pending = None
      if self.busy:
        result['login'] = {'step': 'busy'}
      elif pending is not None and pending.identity == self.identity(token, generation):
        result['login'] = ({'step': 'otp', 'sentTo': pending.otp_sent_to} if pending.step == 'otp' else
                           {'step': 'vehicle', 'vehicles': [vehicle.name for vehicle in pending.vehicles]})
    return result

  # -- actions -----------------------------------------------------------------

  def action(self, payload, token, generation, *, direct_local=False, session_valid=lambda: True):
    if type(payload) is not dict or type(payload.get('action')) is not str:
      raise ValueError('Invalid Rivian request')
    action = payload['action']
    fields = {'signIn': {'email', 'password'}, 'code': {'code'}, 'vehicle': {'index'}, 'cancel': set(), 'signOut': set()}
    if action not in fields or set(payload) != {'action'} | fields[action]:
      raise ValueError('Invalid Rivian request')
    identity = self.identity(token, generation)
    if action == 'signOut':   # allowed from anywhere, while driving and on any car: it only removes
      with self.lock:
        if self.busy:
          raise RivianNavRefused('A sign-in is in progress. Try again in a moment.')
        self._drop()
        auth.sign_out()
      return self.page(token, generation, direct_local=direct_local)
    if action == 'cancel':
      with self.lock:
        if self.pending is not None and self.pending.identity == identity and not self.busy:
          self._drop()
      return self.page(token, generation, direct_local=direct_local)
    # Everything below carries, or leads to, a Rivian credential.
    ctx = self.context.sample()
    if not gate.applies(ctx.cp):
      raise RivianNavRefused('This is only available on a Rivian.')
    if not direct_local:
      raise PermissionError('Rivian sign-in needs a direct connection to the comma on your local network.')
    if not ctx.parked:
      raise RivianNavRefused('Park the car before signing in to Rivian.')
    if action == 'signIn':
      if not _text(payload['email'], 254) or '@' not in payload['email'] or not _text(payload['password'], 256):
        raise ValueError('Invalid Rivian request')
    elif action == 'code':
      if not _text(payload['code'], 16) or not payload['code'].replace(' ', '').isalnum():
        raise ValueError('Invalid Rivian request')
    elif type(payload['index']) is not int or not 0 <= payload['index'] < MAX_VEHICLES:
      raise ValueError('Invalid Rivian request')
    with self.lock:
      if self.busy:
        raise RivianNavRefused('A sign-in is already in progress.')
      pending = self.pending
      if pending is not None and self.clock() >= pending.expires:
        self._drop()
        pending = None
      if action == 'signIn':
        self._drop()
        pending = None
      elif pending is None or pending.identity != identity or pending.step != ('otp' if action == 'code' else 'vehicle'):
        raise RivianNavRefused('This sign-in is no longer open. Start again.')
      self.busy = True
    message = ''
    try:
      message = self._step(action, payload, pending, identity, session_valid)
    finally:
      with self.lock:
        self.busy = False
    return {**self.page(token, generation, direct_local=direct_local), **({'message': message} if message else {})}

  def _step(self, action, payload, pending, identity, session_valid):
    """One sign-in step. Talks to Rivian, so it runs outside the lock; `busy` keeps it the only one."""
    try:
      if action == 'signIn':
        login = self.login_factory()
        email = payload['email'].strip()
        step = login.start(email, payload['password'])
        pending = _Pending(identity, 'otp', self.clock() + LOGIN_TTL, email, login, otp_sent_to=str(step.otp_sent_to or '')[:128])
        if step.otp_needed:
          return self._keep(pending, session_valid)
        token = step.token
      elif action == 'code':
        try:
          token = pending.login.verify(payload['code'])
        except (auth.RivianError, requests.RequestException) as error:
          if not auth.can_retry_otp(error):
            with self.lock:
              self._drop()
          raise
      else:
        if payload['index'] >= len(pending.vehicles):
          raise RivianNavRefused('Choose one of the listed vehicles.')
        return self._save(pending, pending.vehicles[payload['index']], session_valid)
      if not isinstance(token, str) or not token:
        raise RivianNavRefused('Rivian did not complete the sign-in. Try again.')
      vehicles = tuple(auth.Vehicle(str(vehicle.id), _name(vehicle.name)) for vehicle in pending.login.vehicles(token))[:MAX_VEHICLES]
      if not vehicles:
        with self.lock:
          self._drop()
        self._close(pending)
        raise RivianNavRefused('There are no vehicles on this Rivian account.')
      chosen = _Pending(identity, 'vehicle', self.clock() + LOGIN_TTL, pending.email, pending.login, token=token, vehicles=vehicles)
      if len(vehicles) == 1:
        return self._save(chosen, vehicles[0], session_valid)
      return self._keep(chosen, session_valid)
    except (auth.RivianError, requests.RequestException) as error:
      # friendly_error() picks one of its own fixed sentences; nothing of the error's text is passed on
      raise RivianNavRefused(auth.friendly_error(error)) from None

  def _keep(self, pending, session_valid):
    """Holds the sign-in for its next step, replacing the step before it."""
    with self.lock:
      previous, self.pending = self.pending, None
      if previous is not None and previous.login is not pending.login:
        self._close(previous)
      if not session_valid():
        self._close(pending)
        raise RivianNavRefused('Sign in to Galaxy again, then start over.')
      self.pending = pending
    return ''

  def _save(self, pending, vehicle, session_valid):
    """The last step. Whether it saves or is refused, nothing of the sign-in stays in memory."""
    with self.lock:
      try:
        if not session_valid():
          raise RivianNavRefused('Sign in to Galaxy again, then start over.')
        if not self.context.sample().parked:
          raise RivianNavRefused('Park the car, then sign in to Rivian again.')
        auth.save_session(pending.token, vehicle, pending.email)
      except OSError:
        raise RivianNavRefused('The Rivian session could not be saved on the comma.') from None
      finally:
        self._drop()
        self._close(pending)
        pending.token = ''
    return f"Signed in. The comma follows {vehicle.name}'s navigation."
