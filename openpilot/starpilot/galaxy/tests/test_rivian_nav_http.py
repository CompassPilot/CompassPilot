"""The Rivian navigation endpoints through the real Galaxy server: session, origin, local-only sign-in, no secret echo.

Rivian itself is a scripted reply list; the only sockets are Galaxy's own on 127.0.0.1.
"""

import base64
import hashlib
import http.client
import importlib
import json
import sys
import threading
from types import SimpleNamespace as NS
from unittest import mock

import pytest

from opendbc.car.rivian.values import CAR, RivianFlags
from openpilot.starpilot.car.rivian.nav_sync import auth
from openpilot.starpilot.car.rivian.tests.test_nav_sync import FakeHTTP, rivian_files
from openpilot.starpilot.galaxy.rivian_nav import RivianNav
from openpilot.starpilot.galaxy.tests.test_rivian_nav import (
  CODE_OK, CSRF, EMAIL, NEEDS_CODE, OTP, PASSWORD, SECRETS, TOKEN, TWO_VEHICLES, SavedParams, refused,
)

R1S = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1, flags=int(RivianFlags.GEN2), openpilotLongitudinalControl=False)


@pytest.fixture(scope='module')
def galaxy_server():
  """openpilot.starpilot.galaxy.server. It imports the comma's display library through the settings pages; on a
  computer without that library only that one wrapper is replaced, and every module loaded that way is unloaded
  again so no other test sees it."""
  before = set(sys.modules)
  try:
    module = importlib.import_module('openpilot.starpilot.galaxy.server')
  except ImportError:
    module = None
  if module is not None:
    yield module
    return
  try:
    for name in set(sys.modules) - before:
      del sys.modules[name]
    sys.modules['openpilot.starpilot.ui.raylib'] = mock.MagicMock(name='openpilot.starpilot.ui.raylib')
    yield importlib.import_module('openpilot.starpilot.galaxy.server')
  finally:
    for name in set(sys.modules) - before:
      del sys.modules[name]


class Galaxy:
  def __init__(self, galaxy_server, tmp_path, monkeypatch, replies):
    from openpilot.starpilot.galaxy.access import GalaxyAccessOwner
    from openpilot.starpilot.galaxy.remote import RemotePairing
    self.root = rivian_files(tmp_path, monkeypatch)
    self.car = NS(cp=R1S, cp_raw=b'', parked=True)
    self.http = FakeHTTP(list(replies))
    self.nav = RivianNav(SavedParams(tmp_path), NS(sample=lambda: self.car, close=lambda: None), routing=lambda: {'destination': None},
                         login_factory=lambda: auth.RivianLogin(self.http))
    self.access = GalaxyAccessOwner(tmp_path / 'access')
    self.pairing = RemotePairing(tmp_path / 'pairing')
    self.local = galaxy_server.make_server(port=0, owner=self.access, remote_pairing=self.pairing, parked=lambda: True, rivian_nav=self.nav)
    self.remote = galaxy_server.make_remote_server(self.local, port=0)
    self.threads = []
    for server in (self.local, self.remote):
      thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
      thread.start()
      self.threads.append((server, thread))
    self.seen = []
    self.cookie = self.request('/api/auth/session')[2]['Set-Cookie'].split(';', 1)[0]   # a browser on the local network
    self.access.configure('password123', lambda: True)
    self.slug = self.pairing.pair(hashlib.sha256(b'password123').hexdigest())
    record = self.pairing.read()
    self.remote_cookie = 'galaxy_session=' + base64.urlsafe_b64encode(json.dumps({self.slug: record['session']}).encode()).decode().rstrip('=')

  def close(self):
    for server, thread in reversed(self.threads):
      server.shutdown()
      thread.join(timeout=2)
      server.server_close()

  def request(self, path, payload=None, *, cookie=None, origin=None, remote=False, headers=None, body=None, content_type='application/json'):
    server = self.remote if remote else self.local
    host = f'{self.slug}.devices.local' if remote else f'127.0.0.1:{server.server_port}'
    send = {'Host': host, **(headers or {})}
    if cookie is not None:
      send['Cookie'] = cookie
    if payload is not None or body is not None:
      send.update({'Content-Type': content_type, 'Origin': origin or ('https://galaxy.firestar.link' if remote else f'http://{host}')})
      body = json.dumps(payload).encode() if body is None else body
    connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
    try:
      connection.request('POST' if body is not None else 'GET', path, body, send)
      response = connection.getresponse()
      raw = response.read()
      self.seen.append(raw + repr(response.getheaders()).encode())
      return response.status, json.loads(raw), dict(response.getheaders())
    finally:
      connection.close()

  def act(self, action, **fields):
    options = {key: fields.pop(key) for key in ('cookie', 'origin', 'remote', 'headers') if key in fields}
    options.setdefault('cookie', self.remote_cookie if options.get('remote') else self.cookie)
    return self.request('/api/rivian-nav/action', dict(action=action, **fields), **options)

  def everything_sent_back(self):
    return b'\n'.join(self.seen).decode(errors='replace')


@pytest.fixture
def galaxy(galaxy_server, tmp_path, monkeypatch):
  made = []

  def make(*replies):
    made.append(Galaxy(galaxy_server, tmp_path, monkeypatch, replies))
    return made[-1]

  yield make
  for item in made:
    item.close()


def test_status_and_actions_need_a_galaxy_session(galaxy):
  g = galaxy(CSRF, NEEDS_CODE)
  assert g.request('/api/rivian-nav')[0] == 401
  assert g.request('/api/rivian-nav', cookie='galaxy_session=made-up')[0] == 401
  for cookie in (None, 'galaxy_session=made-up'):
    assert g.act('signIn', email=EMAIL, password=PASSWORD, cookie=cookie)[0] == 401
    assert g.act('signOut', cookie=cookie)[0] == 401
  assert g.http.sent == [], 'nothing was sent to Rivian for someone without a session'
  status, page, _ = g.request('/api/rivian-nav', cookie=g.cookie)
  assert status == 200 and page['visible'] and page['local'] and page['parked'] and not page['signedIn'] and page['status'] == 'signedOut'


def test_a_request_from_another_site_is_refused(galaxy):
  g = galaxy(CSRF, NEEDS_CODE)
  auth.save_session(TOKEN, auth.Vehicle('V1', 'R1S'), EMAIL)
  for origin in ('https://external.invalid', 'http://127.0.0.1:1', 'null'):
    assert g.act('signIn', email=EMAIL, password=PASSWORD, origin=origin)[0] == 403
    assert g.act('signOut', origin=origin)[0] == 403
  assert g.http.sent == [] and (g.root / 'session.json').exists()


def test_sign_in_over_http_never_sends_a_secret_back(galaxy):
  g = galaxy(CSRF, NEEDS_CODE, refused('BAD_USER_INPUT', 'INVALID_OTP'), CODE_OK, TWO_VEHICLES)
  status, page, _ = g.act('signIn', email=EMAIL, password=PASSWORD)
  assert status == 200 and page['login'] == {'step': 'otp', 'sentTo': '***1234'}
  status, page, _ = g.act('code', code='000000')
  assert status == 409 and "didn't work" in page['error']
  status, page, _ = g.act('code', code=OTP)
  assert status == 200 and page['login'] == {'step': 'vehicle', 'vehicles': ['Family R1S', 'R1T']}
  status, page, headers = g.act('vehicle', index=0)
  assert status == 200 and page['signedIn'] and page['vehicleName'] == 'Family R1S' and page['account'] == 's***@e***.com'
  assert headers['Cache-Control'] == 'no-store'
  saved = json.loads((g.root / 'session.json').read_text())
  assert saved['user_session_token'] == TOKEN and saved['vehicle_id'] == 'V1'
  status, page, _ = g.request('/api/rivian-nav', cookie=g.cookie)
  assert status == 200 and page['signedIn'] and page['status'] == 'off'
  sent_back = g.everything_sent_back()
  for secret in SECRETS + (EMAIL, 'V1', 'V2'):
    assert secret not in sent_back
  status, page, _ = g.act('signOut')
  assert status == 200 and not page['signedIn'] and not (g.root / 'session.json').exists()


def test_a_refused_password_is_answered_with_fixed_text(galaxy):
  g = galaxy(CSRF, refused('BAD_CURRENT_PASSWORD', PASSWORD))
  status, page, _ = g.act('signIn', email=EMAIL, password=PASSWORD)
  assert status == 409 and page == {'error': "Rivian didn't accept that email and password."}
  assert PASSWORD not in g.everything_sent_back()


def test_an_unexpected_failure_is_answered_without_details(galaxy):
  g = galaxy()

  class Broken:
    def start(self, email, password):
      raise RuntimeError(f'unexpected {password}')

  g.nav.login_factory = Broken
  status, page, _ = g.act('signIn', email=EMAIL, password=PASSWORD)
  assert status == 503 and page == {'error': 'Rivian sign-in is unavailable. Try again shortly.'}
  assert PASSWORD not in g.everything_sent_back()
  assert g.request('/api/rivian-nav', cookie=g.cookie)[1]['login'] == {'step': 'idle'}, 'and the panel is usable again'


def test_sign_in_is_refused_through_remote_access_and_through_a_proxy(galaxy):
  g = galaxy(CSRF, NEEDS_CODE)
  status, page, _ = g.request('/api/rivian-nav', cookie=g.remote_cookie, remote=True)
  assert status == 200 and page['visible'] and not page['local'], 'status is shown, sign-in is not offered'
  status, page, _ = g.act('signIn', email=EMAIL, password=PASSWORD, remote=True)
  assert status == 403 and page['code'] == 'local_only'
  # a local address reached through something that forwards requests is not a direct connection either
  code, _, headers = g.request('/api/auth/login', {'password': 'password123'}, headers={'X-Forwarded-For': '203.0.113.9'})
  assert code == 200
  forwarded = headers['Set-Cookie'].split(';', 1)[0]
  status, page, _ = g.act('signIn', email=EMAIL, password=PASSWORD, cookie=forwarded, headers={'X-Forwarded-For': '203.0.113.9'})
  assert status == 403 and page['code'] == 'local_only'
  assert g.http.sent == []
  # signing out is allowed from there
  auth.save_session(TOKEN, auth.Vehicle('V1', 'R1S'), EMAIL)
  status, page, _ = g.act('signOut', remote=True)
  assert status == 200 and not page['signedIn'] and not (g.root / 'session.json').exists()
  assert TOKEN not in g.everything_sent_back()


def test_malformed_and_oversized_requests(galaxy):
  g = galaxy(CSRF, NEEDS_CODE)
  assert g.act('steal')[0] == 400
  assert g.act('signIn', email=EMAIL)[0] == 400
  assert g.act('signIn', email=EMAIL, password=PASSWORD, extra=1)[0] == 400
  assert g.request('/api/rivian-nav/action', body=b'action=signIn', content_type='application/x-www-form-urlencoded', cookie=g.cookie)[0] == 415
  assert g.request('/api/rivian-nav/action', body=b'{"action":', cookie=g.cookie)[0] == 400
  assert g.request('/api/rivian-nav/action', body=b'{"action":"signIn","action":"signOut"}', cookie=g.cookie)[0] == 400
  assert g.act('signIn', email=EMAIL, password='x' * 5000)[0] == 413
  assert g.request('/api/rivian-nav', {'action': 'signOut'}, cookie=g.cookie)[0] == 405, 'the status address takes no writes'
  assert g.http.sent == []
  assert PASSWORD not in g.everything_sent_back()


def test_signing_out_of_galaxy_ends_the_rivian_panel_too(galaxy):
  g = galaxy(CSRF, NEEDS_CODE)
  code, _, headers = g.request('/api/auth/login', {'password': 'password123'}, headers={'X-Forwarded-For': '203.0.113.9'})
  cookie = headers['Set-Cookie'].split(';', 1)[0]
  proxied = {'X-Forwarded-For': '203.0.113.9'}
  assert code == 200 and g.request('/api/rivian-nav', cookie=cookie, headers=proxied)[0] == 200
  assert g.request('/api/auth/logout', {}, cookie=cookie, headers=proxied)[0] == 200
  assert g.request('/api/rivian-nav', cookie=cookie, headers=proxied)[0] == 401
  assert g.act('signOut', cookie=cookie, headers=proxied)[0] == 401


def test_on_another_car_the_panel_is_hidden(galaxy):
  g = galaxy()
  g.car.cp = NS(brand='toyota', carFingerprint='TOYOTA_RAV4_PRIME', flags=0, openpilotLongitudinalControl=True)
  assert g.request('/api/rivian-nav', cookie=g.cookie)[1] == {'version': 1, 'visible': False, 'parked': True, 'local': True}
  status, page, _ = g.act('signIn', email=EMAIL, password=PASSWORD)
  assert status == 409 and page == {'error': 'This is only available on a Rivian.'} and g.http.sent == []
