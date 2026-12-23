"""Galaxy's Rivian navigation panel: sign-in steps, who may take them, what it shows, and that no secret comes back.

Rivian is a scripted reply list (FakeHTTP); nothing here opens a connection.
"""

import json
import stat
from types import SimpleNamespace as NS

import pytest
import requests

from opendbc.car.rivian.values import CAR, RivianFlags
from openpilot.starpilot.car.rivian.nav_sync import auth
from openpilot.starpilot.car.rivian.nav_sync import bridge as rb
from openpilot.starpilot.car.rivian.tests.test_nav_sync import FakeHTTP, rivian_files
from openpilot.starpilot.galaxy.rivian_nav import LOGIN_TTL, RivianNav, RivianNavRefused

TOKEN = 'SESSION-TOKEN-0123456789abcdef'
PASSWORD = 'correct horse battery staple'
OTP = '915204'
EMAIL = 'second.driver@example.com'
SECRETS = (TOKEN, PASSWORD, OTP, 'one-time-token', 'csrf-value', 'app-session-value')
R1T = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=int(RivianFlags.ANGLE_HARNESS), openpilotLongitudinalControl=False)
R1S = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1, flags=0, openpilotLongitudinalControl=False)
TOYOTA = NS(brand='toyota', carFingerprint='TOYOTA_RAV4_PRIME', flags=0, openpilotLongitudinalControl=True)
ME = ('galaxy-session-one', b'generation')
SOMEONE_ELSE = ('galaxy-session-two', b'generation')

CSRF = {'data': {'createCsrfToken': {'csrfToken': 'csrf-value', 'appSessionToken': 'app-session-value'}}}
NEEDS_CODE = {'data': {'login': {'otpToken': 'one-time-token', 'targetChannel': {'phone': '***1234'}}}}
CODE_OK = {'data': {'loginWithOTP': {'userSessionToken': TOKEN}}}
ONE_VEHICLE = {'data': {'currentUser': {'vehicles': [{'id': 'V1', 'name': 'R1T'}]}}}
TWO_VEHICLES = {'data': {'currentUser': {'vehicles': [{'id': 'V1', 'name': 'Family R1S'}, {'id': 'V2', 'name': 'R1T'}]}}}


def refused(code, reason=''):
  return {'errors': [{'message': f'server said {PASSWORD} {OTP}', 'extensions': {'code': code, 'reason': reason}}]}


class SavedParams:
  def __init__(self, root):
    self.root = root / 'd'
    self.root.mkdir(exist_ok=True)

  def get_param_path(self, key=''):
    return str(self.root / key)

  def put(self, key, raw):
    (self.root / key).write_bytes(raw)


class Panel:
  """A RivianNav with a temporary /data/rivian, a scripted Rivian, and switches for the car and the clock."""

  def __init__(self, tmp_path, monkeypatch, replies=(), cp=R1T):
    self.root = rivian_files(tmp_path, monkeypatch)
    self.params = SavedParams(tmp_path)
    self.car = NS(cp=cp, cp_raw=b'', parked=True)
    self.clock, self.wall = [100.0], [1_800_000_000.0]
    self.destination = None
    self.http = FakeHTTP(list(replies))
    self.responses = []
    self.nav = RivianNav(self.params, NS(sample=lambda: self.car, close=lambda: None),
                         routing=lambda: {'destination': self.destination}, login_factory=lambda: auth.RivianLogin(self.http),
                         clock=lambda: self.clock[0], wall=lambda: self.wall[0])

  def page(self, who=ME, local=True):
    self.responses.append(self.nav.page(*who, direct_local=local))
    return self.responses[-1]

  def act(self, action, who=ME, local=True, session_valid=lambda: True, **fields):
    self.responses.append(self.nav.action(dict(action=action, **fields), *who, direct_local=local, session_valid=session_valid))
    return self.responses[-1]

  def sign_in(self, **kwargs):
    return self.act('signIn', email=EMAIL, password=PASSWORD, **kwargs)

  def session(self):
    return json.loads((self.root / 'session.json').read_text())

  def signed_in(self):
    return (self.root / 'session.json').exists()

  def said(self):
    return json.dumps(self.responses)


@pytest.fixture
def panel(tmp_path, monkeypatch):
  return lambda *replies, **kwargs: Panel(tmp_path, monkeypatch, replies, **kwargs)


# ---- the whole sign-in ----

def test_sign_in_with_a_code_and_a_vehicle_choice_saves_only_the_session(panel):
  p = panel(CSRF, NEEDS_CODE, CODE_OK, TWO_VEHICLES)
  assert p.page()['login'] == {'step': 'idle'} and not p.page()['signedIn'] and p.page()['status'] == 'signedOut'
  step = p.sign_in()
  assert step['login'] == {'step': 'otp', 'sentTo': '***1234'} and not p.signed_in()
  step = p.act('code', code=OTP)
  assert step['login'] == {'step': 'vehicle', 'vehicles': ['Family R1S', 'R1T']} and not p.signed_in(), 'nothing is saved before the vehicle is chosen'
  done = p.act('vehicle', index=1)
  assert done['signedIn'] and done['vehicleName'] == 'R1T' and done['account'] == 's***@e***.com' and done['login'] == {'step': 'idle'}
  assert done['message'] == "Signed in. The comma follows R1T's navigation."
  saved = p.session()
  assert set(saved) == {'user_session_token', 'vehicle_id', 'vehicle_name', 'account', 'created_at'}
  assert (saved['user_session_token'], saved['vehicle_id'], saved['vehicle_name'], saved['account']) == (TOKEN, 'V2', 'R1T', 's***@e***.com')
  assert stat.S_IMODE((p.root / 'session.json').stat().st_mode) == 0o600
  # what went to Rivian, and nowhere else
  assert [name for name, _, _ in p.http.sent] == ['CreateCSRFToken', 'Login', 'LoginWithOTP', 'getUserInfo']
  assert p.http.sent[1][1] == {'email': EMAIL, 'password': PASSWORD} and p.http.sent[2][1]['otpCode'] == OTP
  for secret in SECRETS + (EMAIL,):
    assert secret not in p.said(), 'no response repeats what was typed or what Rivian returned'
  on_disk = ''.join(path.read_text() for path in p.root.iterdir())
  assert PASSWORD not in on_disk and OTP not in on_disk and EMAIL not in on_disk
  assert p.nav.pending is None, 'nothing of the sign-in is kept in memory once it is saved'


def test_an_account_with_one_vehicle_and_no_code_is_signed_in_at_once(panel):
  p = panel(CSRF, {'data': {'login': {'userSessionToken': TOKEN}}}, ONE_VEHICLE)
  done = p.sign_in()
  assert done['signedIn'] and done['vehicleName'] == 'R1T' and p.session()['vehicle_id'] == 'V1'
  assert TOKEN not in p.said()


def test_the_page_never_holds_the_session_token(panel):
  p = panel()
  auth.save_session(TOKEN, auth.Vehicle('V1', 'R1T'), EMAIL)
  rb.StatusFile(str(p.root / 'status.json')).update(state='signed_out', signed_out_token=rb.token_id(TOKEN), trip='no trip')
  page = p.page()
  assert page['signedIn'] and page['status'] == 'sessionEnded'
  assert TOKEN not in p.said() and rb.token_id(TOKEN) not in p.said() and 'V1' not in p.said()
  assert set(page) == {'version', 'visible', 'parked', 'local', 'enabled', 'signedIn', 'status', 'summary', 'account', 'vehicleName',
                       'lastFeedSeconds', 'lastError', 'login'}


# ---- who may sign in ----

def test_sign_in_is_refused_unless_the_request_is_direct_and_local(panel):
  p = panel(CSRF, NEEDS_CODE)
  for action, fields in (('signIn', {'email': EMAIL, 'password': PASSWORD}), ('code', {'code': OTP}), ('vehicle', {'index': 0})):
    with pytest.raises(PermissionError):
      p.act(action, local=False, **fields)
  assert p.http.sent == [], 'the password never left for Rivian'
  assert not p.page(local=False)['local'] and p.page(local=True)['local']


def test_sign_in_is_refused_while_driving_and_on_other_cars(panel):
  p = panel(CSRF, NEEDS_CODE)
  p.car.parked = False
  with pytest.raises(RivianNavRefused, match='Park'):
    p.sign_in()
  p.car.parked = True
  p.car.cp = TOYOTA
  assert p.page() == {'version': 1, 'visible': False, 'parked': True, 'local': True}
  for action, fields in (('signIn', {'email': EMAIL, 'password': PASSWORD}), ('code', {'code': OTP}), ('vehicle', {'index': 0})):
    with pytest.raises(RivianNavRefused, match='only available on a Rivian'):
      p.act(action, **fields)
  p.car.cp = None
  assert not p.page()['visible']
  assert p.http.sent == []
  # a session left on a comma that moved to another car can still be removed
  auth.save_session(TOKEN, auth.Vehicle('V1', 'R1T'), EMAIL)
  assert p.act('signOut') == {'version': 1, 'visible': False, 'parked': True, 'local': True} and not p.signed_in()


def test_on_another_car_the_page_reads_nothing_about_rivian(panel, monkeypatch):
  p = panel(cp=TOYOTA)
  monkeypatch.setattr(auth, 'summary', lambda: pytest.fail('read the Rivian session on another car'))
  assert p.page() == {'version': 1, 'visible': False, 'parked': True, 'local': True}


def test_a_sign_in_belongs_to_the_galaxy_session_that_started_it(panel):
  p = panel(CSRF, NEEDS_CODE, CODE_OK, ONE_VEHICLE)
  p.sign_in()
  assert p.page(SOMEONE_ELSE)['login'] == {'step': 'idle'}, 'another browser does not even see that a code is awaited'
  with pytest.raises(RivianNavRefused, match='no longer open'):
    p.act('code', who=SOMEONE_ELSE, code=OTP)
  p.act('cancel', who=SOMEONE_ELSE)
  assert p.page()['login']['step'] == 'otp', 'and cannot cancel it'
  assert p.act('code', code=OTP)['signedIn']


def test_a_galaxy_session_that_ended_meanwhile_saves_nothing(panel):
  p = panel(CSRF, NEEDS_CODE, CODE_OK, ONE_VEHICLE)
  p.sign_in()
  with pytest.raises(RivianNavRefused):
    p.act('code', code=OTP, session_valid=lambda: False)
  assert not p.signed_in() and p.nav.pending is None
  # and the car driving off between the steps
  p2 = panel(CSRF, NEEDS_CODE, CODE_OK, TWO_VEHICLES)
  p2.sign_in()
  p2.act('code', code=OTP)
  p2.car.parked = False
  with pytest.raises(RivianNavRefused, match='Park'):
    p2.act('vehicle', index=0)
  assert not p2.signed_in()
  p2.car.parked = True   # parked again within the ten minutes: the choice can still be made
  assert p2.act('vehicle', index=0)['signedIn']


def test_an_unfinished_sign_in_is_forgotten(panel):
  p = panel(CSRF, NEEDS_CODE)
  p.sign_in()
  p.clock[0] += LOGIN_TTL - 1
  assert p.page()['login']['step'] == 'otp'
  p.clock[0] += 2
  assert p.page()['login'] == {'step': 'idle'} and p.nav.pending is None
  with pytest.raises(RivianNavRefused, match='no longer open'):
    p.act('code', code=OTP)


def test_steps_out_of_order_and_a_second_sign_in_at_the_same_time_are_refused(panel):
  p = panel(CSRF, NEEDS_CODE)
  for action, fields in (('code', {'code': OTP}), ('vehicle', {'index': 0})):
    with pytest.raises(RivianNavRefused, match='no longer open'):
      p.act(action, **fields)
  p.sign_in()
  with pytest.raises(RivianNavRefused, match='no longer open'):
    p.act('vehicle', index=0)
  inner = []

  class Slow:
    def start(self, email, password):
      for attempt in (lambda: p.sign_in(), lambda: p.act('signOut')):
        with pytest.raises(RivianNavRefused, match='in progress'):
          attempt()
      inner.append(p.page()['login'])
      raise requests.ConnectTimeout()

  p.nav.login_factory = Slow
  with pytest.raises(RivianNavRefused, match="didn't answer in time"):
    p.sign_in()
  assert inner == [{'step': 'busy'}] and p.page()['login'] == {'step': 'idle'}


@pytest.mark.parametrize('payload', [
  None, [], 'signIn', {}, {'action': 7}, {'action': 'steal'}, {'action': 'signIn'}, {'action': 'signIn', 'email': EMAIL},
  {'action': 'signIn', 'email': EMAIL, 'password': PASSWORD, 'remember': True}, {'action': 'signIn', 'email': 'not-an-email', 'password': PASSWORD},
  {'action': 'signIn', 'email': EMAIL, 'password': ''}, {'action': 'signIn', 'email': EMAIL, 'password': 'x' * 257},
  {'action': 'signIn', 'email': 'a@' + 'b' * 254, 'password': PASSWORD}, {'action': 'signIn', 'email': [EMAIL], 'password': PASSWORD},
  {'action': 'signIn', 'email': EMAIL, 'password': 'new\nline'}, {'action': 'code'}, {'action': 'code', 'code': 915204},
  {'action': 'code', 'code': '12 34;drop'}, {'action': 'code', 'code': '1' * 17}, {'action': 'vehicle', 'index': '0'},
  {'action': 'vehicle', 'index': True}, {'action': 'vehicle', 'index': -1}, {'action': 'vehicle', 'index': 99},
  {'action': 'signOut', 'everything': True}, {'action': 'cancel', 'code': OTP},
])
def test_malformed_requests_are_rejected_before_anything_happens(panel, payload):
  p = panel(CSRF, NEEDS_CODE)
  auth.save_session(TOKEN, auth.Vehicle('V1', 'R1T'), EMAIL)
  with pytest.raises(ValueError) as error:
    p.nav.action(payload, *ME, direct_local=True)
  assert str(error.value) == 'Invalid Rivian request'
  assert p.http.sent == [] and p.signed_in()


# ---- what Rivian refuses ----

@pytest.mark.parametrize('reply, expected', [
  (refused('BAD_CURRENT_PASSWORD', PASSWORD), "Rivian didn't accept that email and password."),
  (refused('UNAUTHENTICATED'), "Rivian didn't accept that email and password."),
  (refused('RATE_LIMIT'), 'Rivian is limiting sign-ins right now. Wait a few minutes and try again.'),
  (refused('SESSION_MANAGER_ERROR'), 'Rivian has paused sign-ins for this account. Try again later, or sign in once in the Rivian app.'),
  (refused('SOMETHING_NEW', f'{PASSWORD}'), 'Rivian refused the sign-in. Try again in a few minutes.'),
  ({'data': {'login': {}}}, 'Rivian refused the sign-in. Try again in a few minutes.'),
])
def test_a_refused_sign_in_gets_a_fixed_sentence(panel, reply, expected):
  p = panel(CSRF, reply)
  with pytest.raises(RivianNavRefused) as error:
    p.sign_in()
  assert str(error.value) == expected
  assert error.value.__cause__ is None and error.value.__suppress_context__, 'the original error is not carried along'
  assert p.page()['login'] == {'step': 'idle'} and not p.signed_in()
  for secret in SECRETS:
    assert secret not in str(error.value) + p.said()


def test_a_wrong_code_can_be_tried_again_and_an_expired_one_starts_over(panel):
  p = panel(CSRF, NEEDS_CODE, refused('BAD_USER_INPUT', 'INVALID_OTP'), CODE_OK, ONE_VEHICLE)
  p.sign_in()
  with pytest.raises(RivianNavRefused, match="didn't work"):
    p.act('code', code='000000')
  assert p.page()['login']['step'] == 'otp'
  assert p.act('code', code=OTP)['signedIn']
  p = panel(CSRF, NEEDS_CODE, refused('BAD_USER_INPUT', 'OTP_TOKEN_EXPIRED'))
  p.sign_in()
  with pytest.raises(RivianNavRefused, match='expired'):
    p.act('code', code=OTP)
  assert p.page()['login'] == {'step': 'idle'}


def test_no_internet_and_an_account_without_vehicles(panel):
  p = panel()

  class Offline:
    def start(self, email, password):
      raise requests.ConnectionError(f'HTTPSConnectionPool(host=rivian.com): {password}')

  p.nav.login_factory = Offline
  with pytest.raises(RivianNavRefused) as error:
    p.sign_in()
  assert str(error.value) == "Couldn't reach Rivian. Check the comma's internet and try again."
  p = panel(CSRF, {'data': {'login': {'userSessionToken': TOKEN}}}, {'data': {'currentUser': {'vehicles': []}}})
  with pytest.raises(RivianNavRefused, match='no vehicles'):
    p.sign_in()
  assert not p.signed_in() and p.nav.pending is None and TOKEN not in p.said()


def test_vehicle_names_from_rivian_are_made_safe_to_show(panel):
  odd = {'data': {'currentUser': {'vehicles': [{'id': 'V1', 'name': 'R1T\n<script>' + 'x' * 100}, {'id': 'V2', 'name': None}, {'id': 'V3', 'name': 7}]}}}
  p = panel(CSRF, {'data': {'login': {'userSessionToken': TOKEN}}}, odd)
  names = p.sign_in()['login']['vehicles']
  assert names == [('R1T <script>' + 'x' * 100)[:64], 'Rivian', '7'] and all(name.isprintable() for name in names)


# ---- signing out ----

def test_sign_out_deletes_the_session_from_anywhere(panel):
  p = panel(CSRF, NEEDS_CODE)
  auth.save_session(TOKEN, auth.Vehicle('V1', 'R1T'), EMAIL)
  (p.root / 'status.json').write_text('{"state": "listening"}')
  (p.root / 'followed.json').write_text('{"stop": "0123456789abcdef"}')
  p.car.parked = False   # while driving, and through remote access: getting rid of a session is always allowed
  done = p.act('signOut', local=False)
  assert not done['signedIn'] and done['status'] == 'signedOut' and list(p.root.iterdir()) == []
  p.car.parked = True
  p.sign_in()
  assert p.act('signOut')['login'] == {'step': 'idle'} and p.nav.pending is None, 'also drops a sign-in that was under way'


# ---- what the driver is told ----

def state(p, **fields):
  (p.root / 'status.json').write_text(json.dumps(fields))


def test_the_status_line_for_the_driver(panel):
  p = panel()
  assert p.page()['status'] == 'signedOut'
  auth.save_session(TOKEN, auth.Vehicle('V1', 'R1T'), EMAIL)
  assert p.page()['status'] == 'off' and not p.page()['enabled']
  p.params.put('RivianNavSync', b'1')
  p.params.put('IsOffroad', b'1')
  assert (p.page()['status'], p.page()['enabled']) == ('parked', True) and 'when you start driving' in p.page()['summary']
  p.params.put('IsOffroad', b'0')
  assert p.page()['status'] == 'starting'
  state(p, state='connecting')
  assert p.page()['status'] == 'connecting'
  state(p, state='reconnecting (error)')
  assert p.page()['status'] == 'connecting'
  state(p, state='waiting (connect limit)')
  assert p.page()['status'] == 'connectLimit'
  state(p, state='waiting (StarPilot navigation is off)')
  assert p.page()['status'] == 'navigationOff'
  state(p, state='listening', trip='no trip')
  assert p.page()['status'] == 'waitingForTrip' and "Rivian's screen" in p.page()['summary']
  state(p, state='listening', trip='stop 1 of 2')
  assert p.page()['status'] == 'tripNotFollowed'
  p.destination = {'name': 'Chosen by hand', 'latitude': 1.0, 'longitude': 1.0}
  assert p.page()['status'] == 'tripNotFollowed'
  p.destination = {'name': 'Timberline Lodge', 'latitude': 1.0, 'longitude': 1.0, 'source': 'rivian'}
  assert p.page()['status'] == 'following' and p.page()['summary'] == 'Following "Timberline Lodge" from the Rivian\'s navigation.'
  state(p, state='stopped (error)', error='ValueError')
  assert p.page()['status'] == 'error' and p.page()['lastError'] == 'The bridge stopped after an internal error.'
  state(p, state='signed_out')
  assert p.page()['status'] == 'sessionEnded'
  p.nav.routing = lambda: (_ for _ in ()).throw(OSError('navigation settings unreadable'))
  state(p, state='listening', trip='stop 1 of 2')
  assert p.page()['status'] == 'tripNotFollowed', 'unreadable navigation is not shown as following'


def test_last_heard_and_last_problem(panel):
  p = panel()
  auth.save_session(TOKEN, auth.Vehicle('V1', 'R1T'), EMAIL)
  assert p.page()['lastFeedSeconds'] is None and p.page()['lastError'] is None
  state(p, state='listening', last_frame_at=p.wall[0] - 75.4, error='navigation_off')
  assert p.page()['lastFeedSeconds'] == 75 and 'StarPilot navigation is off' in p.page()['lastError']
  state(p, state='listening', last_frame_at=p.wall[0] + 500, error=None)   # the comma's clock moved
  assert p.page()['lastFeedSeconds'] == 0 and p.page()['lastError'] is None
  state(p, state='listening', last_frame_at='soon', error=['x'])
  assert p.page()['lastFeedSeconds'] is None and p.page()['lastError'] is None
  (p.root / 'status.json').write_text('[1, 2, 3]')
  assert p.page()['signedIn'] and p.page()['lastFeedSeconds'] is None


def test_the_pending_sign_in_never_prints_its_secrets(panel):
  p = panel(CSRF, NEEDS_CODE, CODE_OK, TWO_VEHICLES)
  p.sign_in()
  p.act('code', code=OTP)
  shown = repr(p.nav.pending)
  for secret in SECRETS + (EMAIL,):
    assert secret not in shown
