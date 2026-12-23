"""Follow Rivian Navigation is off by default and a strict no-op unless the car is a Rivian, its toggle is on and
a Rivian session is saved (gate.py, the manager's process list, driving health and the toggle's registration)."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from opendbc.car.rivian.values import CAR, RivianFlags
from openpilot.starpilot.car.rivian.nav_sync import gate

ROOT = Path(__file__).resolve().parents[5]
KEY = gate.KEY
BOTH = int(RivianFlags.ANGLE_HARNESS | RivianFlags.LONGITUDINAL_HARNESS)
RIVIANS = {
  'R1T, angle and longitudinal harness': NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=BOTH, openpilotLongitudinalControl=True),
  'R1T, angle harness': NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=int(RivianFlags.ANGLE_HARNESS), openpilotLongitudinalControl=False),
  'R1T, longitudinal harness': NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=int(RivianFlags.LONGITUDINAL_HARNESS),
                                  openpilotLongitudinalControl=True),
  'R1T, stock harness': NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=0, openpilotLongitudinalControl=False),
  'R1S, stock harness': NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1, flags=0, openpilotLongitudinalControl=False),
  'R1S gen 2, stock harness': NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1, flags=int(RivianFlags.GEN2), openpilotLongitudinalControl=False),
  'R1S, angle harness': NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1, flags=BOTH, openpilotLongitudinalControl=True),
}
OTHERS = {
  'Tesla': NS(brand='tesla', carFingerprint='TESLA_MODEL_Y', flags=BOTH, openpilotLongitudinalControl=True),
  'Toyota': NS(brand='toyota', carFingerprint='TOYOTA_RAV4_PRIME', flags=0, openpilotLongitudinalControl=True),
  'no car yet': NS(brand='', carFingerprint='', flags=0, openpilotLongitudinalControl=False),
  'nothing': None,
  'not a CarParams': object(),
}


class Params:
  """Counts what the gate reads."""

  def __init__(self, on):
    self.on, self.read = on, []

  def get_bool(self, key):
    self.read.append(key)
    return self.on if key == KEY else False

  def __getattr__(self, name):
    raise AssertionError(f'the gate used Params.{name}')


@pytest.fixture
def files(tmp_path, monkeypatch):
  """A temporary /data/rivian, and a record of every file the gate looks at."""
  monkeypatch.setenv('RIVIAN_DIR', str(tmp_path))
  looked, real = [], os.path.isfile
  monkeypatch.setattr(gate.os.path, 'isfile', lambda path: looked.append(str(path)) or real(path))
  return NS(session=tmp_path / 'session.json', looked=looked)


def sign_in(files):
  files.session.write_text(json.dumps({'user_session_token': 'TOKEN', 'vehicle_id': 'V1'}))


# ---- the gate ----

@pytest.mark.parametrize('cp', OTHERS.values(), ids=OTHERS.keys())
def test_on_every_other_car_nothing_is_read_at_all(cp, files):
  sign_in(files)
  params = Params(True)
  assert not gate.applies(cp)
  assert gate.should_run(True, params, cp) is False
  assert params.read == [] and files.looked == [], 'not even the toggle: it is not this car\'s feature'


@pytest.mark.parametrize('cp', RIVIANS.values(), ids=RIVIANS.keys())
def test_on_a_rivian_with_the_toggle_off_one_param_is_read_and_nothing_else(cp, files):
  sign_in(files)
  params = Params(False)
  assert gate.applies(cp)
  assert gate.should_run(True, params, cp) is False
  assert params.read == [KEY] and files.looked == []


@pytest.mark.parametrize('cp', RIVIANS.values(), ids=RIVIANS.keys())
def test_without_a_saved_session_it_does_not_run(cp, files):
  params = Params(True)
  assert gate.should_run(True, params, cp) is False
  assert params.read == [KEY] and files.looked == [str(files.session)]


@pytest.mark.parametrize('cp', RIVIANS.values(), ids=RIVIANS.keys())
def test_it_runs_on_every_rivian_with_the_toggle_on_and_a_session(cp, files):
  sign_in(files)
  assert gate.should_run(True, Params(True), cp) is True


def test_it_never_runs_while_the_car_is_off(files):
  sign_in(files)
  params = Params(True)
  assert gate.should_run(False, params, RIVIANS['R1T, angle harness']) is False
  assert params.read == [] and files.looked == []


def test_signing_out_or_turning_the_toggle_off_closes_the_gate(files):
  cp = RIVIANS['R1S, stock harness']
  sign_in(files)
  assert gate.should_run(True, Params(True), cp)
  assert not gate.should_run(True, Params(False), cp)
  files.session.unlink()
  assert not gate.should_run(True, Params(True), cp)


def test_a_params_failure_is_the_toggle_off_not_a_manager_crash(files):
  # a device whose params library was built before the key existed raises on it
  class Unknown:
    def get_bool(self, key):
      raise KeyError(key)

  sign_in(files)
  assert gate.should_run(True, Unknown(), RIVIANS['R1T, angle harness']) is False
  assert not gate.toggle_on(Unknown()) and files.looked == []


def test_the_gate_reads_the_same_session_file_the_sign_in_writes(monkeypatch):
  monkeypatch.delenv('RIVIAN_DIR', raising=False)
  assert gate.session_path() == '/data/rivian/session.json'
  from openpilot.starpilot.car.rivian.nav_sync import feed
  assert os.path.basename(feed.SESSION_FILE) == os.path.basename(gate.session_path())


def test_the_manager_imports_the_gate_and_nothing_else():
  # the gate is imported by the manager on every car: no bridge, no websocket, no requests, no navigation
  code = ('import sys; import openpilot.starpilot.car.rivian.nav_sync.gate; ' +
          'bad = [m for m in sys.modules if m.split(".")[0] in ("websocket", "requests", "urllib3") or ' +
          'm.startswith(("openpilot.starpilot.navigation", "openpilot.starpilot.car.rivian.nav_sync.bridge", ' +
          '"openpilot.starpilot.car.rivian.nav_sync.auth", "openpilot.starpilot.car.rivian.nav_sync.feed", ' +
          '"openpilot.starpilot.car.rivian.nav_sync.handoff"))]; print(bad); sys.exit(1 if bad else 0)')
  env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE='1')
  done = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=60)
  assert done.returncode == 0, done.stdout + done.stderr


# ---- the manager ----

def test_the_bridge_is_a_managed_process_behind_the_gate(files):
  from openpilot.system.manager.process import PythonProcess
  from openpilot.system.manager.process_config import managed_processes
  process = managed_processes[gate.PROCESS]
  assert isinstance(process, PythonProcess) and process.module == gate.MODULE == 'openpilot.starpilot.car.rivian.nav_sync.bridge'
  assert process.should_run is gate.should_run and process.enabled
  assert not process.restart_on_exit, 'a restart would reset the connects-per-hour limit'
  assert (ROOT / (gate.MODULE.replace('.', '/') + '.py')).is_file()
  sign_in(files)
  assert process.should_run(True, Params(True), RIVIANS['R1T, stock harness'])
  assert not process.should_run(True, Params(True), OTHERS['Tesla'])


def test_the_manager_starts_and_stops_it_with_the_gate(files, monkeypatch):
  from openpilot.system.manager.process import PythonProcess, ensure_running
  process = PythonProcess(gate.PROCESS, gate.MODULE, gate.should_run)
  calls = []
  monkeypatch.setattr(process, 'start', lambda: calls.append('start'))
  monkeypatch.setattr(process, 'stop', lambda **kwargs: calls.append('stop'))
  rivian, on, off = RIVIANS['R1T, angle harness'], Params(True), Params(False)

  def tick(started, params, cp):
    calls.clear()
    ensure_running([process], started, params, cp)
    return calls

  assert tick(True, on, rivian) == ['stop'], 'toggle on but nobody signed in'
  sign_in(files)
  assert tick(True, on, rivian) == ['start']
  assert tick(False, on, rivian) == ['stop'], 'the drive ended'
  assert tick(True, off, rivian) == ['stop'], 'toggle off'
  assert tick(True, on, OTHERS['Toyota']) == ['stop'], 'another car'
  files.session.unlink()
  assert tick(True, on, rivian) == ['stop'], 'signed out'


def test_a_dead_bridge_never_blocks_driving():
  from openpilot.system.manager.process_health import ANCILLARY_PROCESSES, driving_process_failures
  assert gate.PROCESS in ANCILLARY_PROCESSES
  dead = NS(name=gate.PROCESS, shouldBeRunning=True, running=False)
  assert driving_process_failures([dead]) == set()
  assert driving_process_failures([dead, NS(name='card', shouldBeRunning=True, running=False)]) == {'card'}


# ---- the Galaxy toggle and its registration ----

class SavedParams:
  def __init__(self, root):
    self.root = root

  def get_param_path(self, key=''):
    return str(self.root / key)


def feature(tmp_path, cp, authority=lambda _: True):
  from openpilot.starpilot.ui.rivian_feature import RivianFeature
  owner = NS(params=SavedParams(tmp_path), authority=authority, vehicle_params=lambda: cp, vehicle_fingerprint=lambda: 'fp')
  return RivianFeature(owner)


@pytest.mark.parametrize('cp', RIVIANS.values(), ids=RIVIANS.keys())
def test_the_toggle_is_offered_on_every_rivian_and_is_off_by_default(tmp_path, cp):
  from openpilot.starpilot.ui.rivian_feature import KEYS, NAV_SYNC
  assert NAV_SYNC == KEY and KEY in KEYS
  rows = [row for row in feature(tmp_path, cp).rows(parked=True) if row.key == KEY]
  assert len(rows) == 1
  row = rows[0]
  assert row.label == 'Follow Rivian Navigation'
  assert row.value == 'Off' and row.default_value == 'Off' and row.choices == ('Off', 'On') and row.available
  assert row.capability == feature(tmp_path, cp).brand_capability() is not None
  (tmp_path / KEY).write_bytes(b'1')
  assert [row.value for row in feature(tmp_path, cp).rows(parked=True) if row.key == KEY] == ['On']
  assert not [row for row in feature(tmp_path, cp).rows(parked=False) if row.key == KEY][0].available
  (tmp_path / KEY).write_bytes(b'yes')
  bad = [row for row in feature(tmp_path, cp).rows(parked=True) if row.key == KEY][0]
  assert bad.value == 'Invalid saved choice' and not bad.available


@pytest.mark.parametrize('cp', [cp for cp in OTHERS.values() if isinstance(cp, NS)])
def test_the_toggle_is_not_offered_on_other_cars(tmp_path, cp):
  rivian = feature(tmp_path, cp)
  assert rivian.rows(parked=True) == () and rivian.brand_capability() is None


def test_the_stock_harness_rivian_gets_only_this_row_and_the_harness_rows_are_unchanged(tmp_path):
  stock = feature(tmp_path, RIVIANS['R1S, stock harness']).rows(parked=True)
  assert [row.key for row in stock] == [KEY]
  angle = [row.key for row in feature(tmp_path, RIVIANS['R1T, angle and longitudinal harness']).rows(parked=True)]
  assert angle == ['RivianAngleControl', 'RivianAngleSpeedControl', 'RivianAngleMinimumSpeed', 'RivianLaneGuard', 'RivianEnhancedTurns',
                   'RivianNavTurnPrompts', 'RivianParallaxDrive', KEY, 'AOLBrakeBehavior', 'AOLStartupBehavior']
  assert feature(tmp_path, RIVIANS['R1S, stock harness']).capability() is None, 'the harness capability still means the harness'


@pytest.mark.parametrize('name', ['R1S, stock harness', 'R1T, angle and longitudinal harness'])
def test_saving_the_toggle_from_galaxy(tmp_path, name):
  from openpilot.starpilot.ui.feature_settings_state import FeatureSettingsRequest
  root = tmp_path / 'd'
  root.mkdir()
  cp = RIVIANS[name]
  rivian = feature(root, cp)
  row = next(row for row in rivian.rows(parked=True) if row.key == KEY)
  request = FeatureSettingsRequest(KEY, row.source, 'On', vehicle_fingerprint='fp', capability=row.capability)
  assert rivian.apply(request) and (root / KEY).read_bytes() == b'1'
  assert rivian._encode(KEY, 'On') == b'1' and rivian._encode(KEY, 'Off') == b'0' and rivian._encode(KEY, 'x') is None
  # another car's capability, a stale value, or not parked: refused, nothing written
  assert not rivian.apply(FeatureSettingsRequest(KEY, b'1', 'Off', vehicle_fingerprint='fp', capability=('TESLA', 'tesla', 0, True)))
  assert not rivian.apply(FeatureSettingsRequest(KEY, b'0', 'Off', vehicle_fingerprint='fp', capability=row.capability))
  assert not feature(root, cp, authority=lambda _: False).apply(
    FeatureSettingsRequest(KEY, b'1', 'Off', vehicle_fingerprint='fp', capability=row.capability))
  assert (root / KEY).read_bytes() == b'1'


def test_the_vehicle_settings_page_opens_for_any_rivian():
  source = (ROOT / 'openpilot/starpilot/ui/feature_settings_owner.py').read_text()
  assert 'self.rivian.brand_capability() is not None or' in source


def test_param_and_description_are_registered():
  header = (ROOT / 'openpilot/common/params_keys.h').read_text()
  assert re.search(r'\{"' + KEY + r'", \{PERSISTENT, BOOL, "0"\}\}', header), 'saved across reboots, off by default'
  from openpilot.starpilot.galaxy.setting_descriptions import DESCRIPTIONS
  assert KEY in DESCRIPTIONS
  inventory = json.loads((ROOT / 'openpilot/starpilot/galaxy/tests/description-key-inventory.json').read_text())
  assert KEY in inventory
  from openpilot.starpilot.ui.vehicle_bool import VEHICLE_BOOL_KEYS
  assert KEY not in VEHICLE_BOOL_KEYS   # applies right away, no startup confirmation
  from openpilot.starpilot.galaxy.restart_needs import NEEDS
  assert KEY not in NEEDS               # the manager starts and stops the bridge as the toggle changes
