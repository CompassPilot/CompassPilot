"""Parallax Driving is off by default and a strict no-op unless everything it needs is there (parallax_gate.py, the
toggle's registration, and where modeld / controlsd / plannerd / selfdrived decide)."""
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from opendbc.car.rivian.values import CAR, RivianFlags
from openpilot.starpilot.car.rivian.fsd import parallax_gate as gate
from openpilot.starpilot.car.rivian.fsd import parallax_modeld as pm
from openpilot.starpilot.car.rivian.fsd.parallax_wire import SERVICE, Link, Reason

ROOT = Path(__file__).resolve().parents[5]
KEY = gate.KEY
BOTH = int(RivianFlags.ANGLE_HARNESS | RivianFlags.LONGITUDINAL_HARNESS)
R1T_XNR = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=BOTH, openpilotLongitudinalControl=True, longitudinalActuatorDelay=.3)
R1T_ANGLE = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=int(RivianFlags.ANGLE_HARNESS), openpilotLongitudinalControl=False)
R1T_STOCK = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=0, openpilotLongitudinalControl=False)
R1T_LONG_ONLY = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1T, flags=int(RivianFlags.LONGITUDINAL_HARNESS), openpilotLongitudinalControl=True)
R1S_STOCK = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1, flags=0, openpilotLongitudinalControl=False)
R1S_GEN2 = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1, flags=int(RivianFlags.GEN2), openpilotLongitudinalControl=False)
R1S_ANGLE = NS(brand='rivian', carFingerprint=CAR.RIVIAN_R1, flags=BOTH, openpilotLongitudinalControl=True)   # no such truck today
TESLA = NS(brand='tesla', carFingerprint='TESLA_MODEL_Y', flags=BOTH, openpilotLongitudinalControl=True)
OTHERS = [R1T_STOCK, R1T_LONG_ONLY, R1S_STOCK, R1S_GEN2, R1S_ANGLE, TESLA, NS(brand='rivian'), None]


class Params:
  def __init__(self, on, *, fail=False):
    self.on, self.fail, self.read = on, fail, []

  def get_bool(self, key):
    self.read.append(key)
    if self.fail:
      raise RuntimeError('params unavailable')
    return self.on if key == KEY else False

  def get(self, key, **kwargs):
    raise AssertionError(f'{key} must not be read')


class Log:
  def __init__(self):
    self.lines = []

  def warning(self, message):
    self.lines.append(message)

  exception = warning


@pytest.fixture
def model(tmp_path, monkeypatch):
  """A stand-in for the 767 MB graph with its own size and hash."""
  path = tmp_path / gate.MODEL_NAME
  path.write_bytes(b'tapped big graph' * 64)
  monkeypatch.setattr(gate, 'MODEL_SIZE', path.stat().st_size)
  monkeypatch.setattr(gate, 'MODEL_SHA256', hashlib.sha256(path.read_bytes()).hexdigest())
  return path


@pytest.fixture
def packaged_again():
  yield
  from openpilot.selfdrive.modeld.parallax.heads import v4
  v4.use_package(v4.PACKAGE_WEIGHTS, v4.PACKAGE_MANIFEST)


def arm(cp, on=True, chestnut=True, *, model_path, head_dir, log=None):
  return pm.arm(Params(on), chestnut, cp=cp, log=log or Log(), head_dir=head_dir, model_path=model_path)


# ---- the car ------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('cp', [R1T_XNR, R1T_ANGLE])
def test_it_applies_to_the_r1t_with_the_angle_harness(cp):
  assert gate.applies(cp)


@pytest.mark.parametrize('cp', OTHERS)
def test_it_applies_to_no_other_car_or_harness(cp):
  assert not gate.applies(cp)


# ---- the toggle ---------------------------------------------------------------------------------------------------------------

def test_the_toggle_is_registered_off_by_default():
  header = (ROOT / 'openpilot/common/params_keys.h').read_text()
  assert re.search(r'\{"' + KEY + r'", \{PERSISTENT, BOOL, "0"\}\}', header)
  from openpilot.starpilot.galaxy.setting_descriptions import DESCRIPTIONS
  assert KEY in DESCRIPTIONS
  assert KEY in json.loads((ROOT / 'openpilot/starpilot/galaxy/tests/description-key-inventory.json').read_text())
  from openpilot.starpilot.galaxy.restart_needs import CAR as NEXT_DRIVE, NEEDS
  assert NEEDS[KEY][0] == NEXT_DRIVE        # the processes read it when they start


class SavedParams:
  def __init__(self, root):
    self.root = root

  def get_param_path(self, key=''):
    return str(self.root / key)


def feature(tmp_path, cp):
  from openpilot.starpilot.ui.rivian_feature import RivianFeature
  owner = NS(params=SavedParams(tmp_path), authority=lambda _: True, vehicle_params=lambda: cp, vehicle_fingerprint=lambda: 'fp')
  return RivianFeature(owner)


def test_the_galaxy_row_is_for_the_r1t_angle_harness_only_and_off_by_default(tmp_path):
  from openpilot.starpilot.ui.rivian_feature import KEYS, PARALLAX_DRIVE
  assert PARALLAX_DRIVE == KEY and KEY in KEYS
  row = {row.key: row for row in feature(tmp_path, R1T_XNR).rows(parked=True)}[KEY]
  assert row.label == 'Parallax Driving (experimental)'
  assert row.value == 'Off' and row.default_value == 'Off' and row.choices == ('Off', 'On') and row.available
  (tmp_path / KEY).write_bytes(b'1')
  assert {row.key: row for row in feature(tmp_path, R1T_XNR).rows(parked=True)}[KEY].value == 'On'
  assert not {row.key: row for row in feature(tmp_path, R1T_XNR).rows(parked=False)}[KEY].available
  for other in (R1T_LONG_ONLY, R1S_STOCK, R1S_ANGLE):
    assert KEY not in {row.key for row in feature(tmp_path, other).rows(parked=True)}
  rivian = feature(tmp_path, R1T_XNR)
  assert rivian._encode(KEY, 'On') == b'1' and rivian._encode(KEY, 'Off') == b'0' and rivian._encode(KEY, 'x') is None


# ---- modeld's start -----------------------------------------------------------------------------------------------------------

def test_with_the_toggle_off_modeld_reads_one_param_and_nothing_else(model, tmp_path):
  params = Params(False)
  assert pm.arm(params, True, model_path=model, head_dir=tmp_path) is None   # cp=None: CarParams would be read through .get()
  assert params.read == [KEY]


def test_a_params_failure_is_the_toggle_off():
  assert pm.arm(Params(True, fail=True), True) is None


@pytest.mark.parametrize('cp', [cp for cp in OTHERS if cp is not None])
def test_the_toggle_on_another_car_does_nothing(cp, model, tmp_path):
  log = Log()
  assert arm(cp, model_path=model, head_dir=tmp_path, log=log) is None
  assert log.lines == []      # not even a log line: it is simply not this car's feature


def test_the_demo_car_does_nothing(model, tmp_path):
  assert pm.arm(Params(True), True, demo=True, log=Log(), model_path=model, head_dir=tmp_path) is None


def test_the_r1t_with_everything_there_arms(model, tmp_path, packaged_again):
  armed = arm(R1T_XNR, model_path=model, head_dir=tmp_path)
  assert isinstance(armed, pm.Armed) and armed.runner.heads.name == 'V4.2.10'
  assert Path(str(model) + '.verified').is_file()


def test_the_r1t_without_a_chestnut_does_not_arm(model, tmp_path):
  log = Log()
  assert arm(R1T_XNR, chestnut=False, model_path=model, head_dir=tmp_path, log=log) is None
  assert any('no Chestnut' in line for line in log.lines)


def test_the_r1t_without_the_model_file_does_not_arm(model, tmp_path):
  log = Log()
  assert arm(R1T_XNR, model_path=tmp_path / 'absent.pkl', head_dir=tmp_path, log=log) is None
  assert any('missing' in line for line in log.lines)


def test_a_model_file_of_another_size_does_not_arm(model, tmp_path):
  model.write_bytes(model.read_bytes() + b'x')
  assert arm(R1T_XNR, model_path=model, head_dir=tmp_path) is None


def test_a_model_file_with_another_hash_does_not_arm(model, tmp_path):
  data = bytearray(model.read_bytes())
  data[0] ^= 1
  model.write_bytes(bytes(data))            # the same size, other bytes
  assert arm(R1T_XNR, model_path=model, head_dir=tmp_path) is None
  assert not Path(str(model) + '.verified').exists()


def test_a_symlinked_model_file_does_not_arm(model, tmp_path):
  link = tmp_path / 'link.pkl'
  link.symlink_to(model)
  assert not gate.model_present(link)
  assert arm(R1T_XNR, model_path=link, head_dir=tmp_path) is None


def test_an_invalid_override_head_does_not_arm(model, tmp_path, packaged_again):
  (tmp_path / gate.HEAD_WEIGHTS).write_bytes(b'not an npz')
  (tmp_path / gate.HEAD_MANIFEST).write_text(json.dumps({'sha256': hashlib.sha256(b'not an npz').hexdigest()}))
  log = Log()
  assert arm(R1T_XNR, model_path=model, head_dir=tmp_path, log=log) is None
  assert any('not armed' in line for line in log.lines)
  from openpilot.selfdrive.modeld.parallax.heads import v4
  assert v4.WEIGHTS == v4.PACKAGE_WEIGHTS


def test_a_big_process_that_does_not_start_leaves_the_normal_model(model, tmp_path, packaged_again, monkeypatch):
  from openpilot.starpilot.car.rivian.fsd import parallax_big
  armed = arm(R1T_XNR, model_path=model, head_dir=tmp_path)
  monkeypatch.setattr(parallax_big, 'BigClient', lambda *a, **k: (_ for _ in ()).throw(OSError('no /dev/shm')))
  assert armed.start(1344, 760) is None


def test_decide_names_why_not():
  on = {'toggle_on': True, 'chestnut': True, 'model_path': Path('/nonexistent/model.pkl')}
  assert gate.decide(R1T_XNR, **on).reason == Reason.MODEL_FILE
  assert gate.decide(R1T_XNR, **{**on, 'chestnut': False}).reason == Reason.LOAD_FAILED
  assert gate.decide(R1S_STOCK, **on) == gate.Decision(False, Reason.NONE, 'not an R1T with the angle harness')
  assert gate.decide(R1T_XNR, **{**on, 'toggle_on': False}) == gate.Decision(False, Reason.NONE, 'toggle off')


# ---- the model file -----------------------------------------------------------------------------------------------------------

def test_the_device_paths():
  assert gate.MODEL_PATH == Path('/data/media/0/rivian-fsd/big_driving_parallax_tinygrad.pkl')
  assert gate.HEAD_DIR == Path('/data/media/0/rivian-fsd/head')
  assert gate.MODEL_SHA256 == '878e30aee913f0a35290feb86d0073cb3fd31aee6df7f92b7d68837baeec82cb' and gate.MODEL_SIZE == 766_865_004
  tracked = ROOT / 'openpilot/selfdrive/modeld/models' / gate.MODEL_NAME
  assert not tracked.exists()               # never in the repo


def test_the_hash_is_checked_once_and_again_only_when_the_file_changes(model, monkeypatch):
  calls = []
  real = hashlib.file_digest
  monkeypatch.setattr(hashlib, 'file_digest', lambda f, name: calls.append(name) or real(f, name))
  assert gate.verify_model(model) is True and len(calls) == 1
  assert gate.verify_model(model) is False and len(calls) == 1          # remembered
  assert gate.verify_model(model) is False and len(calls) == 1
  data = model.read_bytes()
  model.write_bytes(data)                                                  # rewritten: a new mtime
  import os
  os.utime(model, ns=(1, 1))
  assert gate.verify_model(model) is True and len(calls) == 2
  model.write_bytes(bytes(reversed(data)))
  with pytest.raises(ValueError, match='SHA-256'):
    gate.verify_model(model)
  assert not Path(str(model) + '.verified').exists()
  with pytest.raises(ValueError, match='missing'):
    gate.verify_model(model.with_name('absent.pkl'))


def test_a_forged_stamp_for_another_hash_is_not_trusted(model):
  stamp = Path(str(model) + '.verified')
  stat = model.stat()
  stamp.write_text(json.dumps({'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns, 'inode': stat.st_ino, 'sha256': '0' * 64}))
  assert gate.verify_model(model) is True       # hashed again


def test_the_override_head_needs_both_files(tmp_path):
  assert gate.head_package(tmp_path) is None
  (tmp_path / gate.HEAD_WEIGHTS).write_bytes(b'x')
  assert gate.head_package(tmp_path) is None
  (tmp_path / gate.HEAD_MANIFEST).write_text('{}')
  assert gate.head_package(tmp_path) == (tmp_path / gate.HEAD_WEIGHTS, tmp_path / gate.HEAD_MANIFEST)
  assert gate.head_package(tmp_path / 'absent') is None


# ---- the readers ----------------------------------------------------------------------------------------------------------------

def test_controls_planner_and_selfdrive_get_a_link_only_on_the_r1t_with_the_toggle_on():
  assert isinstance(gate.link_for(R1T_XNR, Params(True)), Link) and gate.link_services(R1T_XNR, Params(True)) == [SERVICE]
  assert gate.link_for(R1T_XNR, Params(False)) is None and gate.link_services(R1T_XNR, Params(False)) == []
  assert gate.link_for(R1T_XNR, Params(True, fail=True)) is None
  for cp in OTHERS:
    assert gate.link_for(cp, Params(True)) is None and gate.link_services(cp, Params(True)) == []


def source(path):
  return (ROOT / path).read_text()


def test_modeld_arms_before_it_chooses_its_models_and_every_hook_is_behind_the_armed_object():
  modeld = source('openpilot/selfdrive/modeld/modeld.py')
  arm_at = modeld.index('parallax_armed = arm_parallax(')
  assert arm_at < modeld.index('selection = resolve_runtime(')
  # armed, the Chestnut is Parallax's: modeld chooses its models as if there were none
  assert re.search(r'if parallax_armed is not None:\n    chestnut_available = False\n', modeld)
  # not in recovery, and not with a Jetlink on the port
  assert 'chestnut_available and not recovery_small_only and not jetlink_adapter.link_on()' in modeld[arm_at:arm_at + 200]
  # whatever goes wrong while arming, modeld starts as it always did
  assert ('  parallax = parallax_armed = None\n  try:\n    from openpilot.starpilot.car.rivian.fsd.parallax_modeld import arm as arm_parallax\n'
          '    parallax_armed = arm_parallax(') in modeld
  assert modeld[arm_at:].split('\n')[1] == '  except Exception:'
  uses = sorted(re.findall(r'\bparallax\.(\w+)\(', modeld))
  assert uses == ['calibration', 'driving', 'publish', 'skip', 'standby', 'start_frame', 'unpublished', 'wait_hook']
  lines = modeld.splitlines()
  for number, line in enumerate(lines):
    if not re.search(r'\bparallax\.\w+\(', line):
      continue
    # the call's own line says so, or one of the blocks it is in does
    indent, guarded = len(line) - len(line.lstrip()), 'parallax is not None' in line
    for above in reversed(lines[:number]):
      if not above.strip() or above.lstrip().startswith('#') or len(above) - len(above.lstrip()) >= indent:
        continue
      indent = len(above) - len(above.lstrip())
      guarded |= 'parallax is not None' in above or 'parallax_armed is not None' in above
    assert guarded, line
  # Big gets the frame first thing, straight after the frame's receipt and sm.update: every millisecond before that is
  # one its row comes later, out of the 50 ms frame Big needs 39 of
  receipt = modeld.index('    received = time.perf_counter()\n    sm.update(0)\n')
  assert receipt < modeld.index('parallax.start_frame(') < modeld.index('desire = navigation_turn.select(')
  assert modeld.count('parallax.start_frame(') == 1
  # armed, nothing of StarPilot's Chestnut big-model path is switched on: no load screen (ChestnutLoading blocks engaging),
  # no ChestnutActive, no GPU state from a GPU this process does not hold. Only modeld's own fallback writes ChestnutActive
  assert modeld.count('params.put_bool("ChestnutLoading", CHESTNUT)') == 1 and 'if CHESTNUT else []' in modeld
  assert [line.strip() for line in modeld.splitlines() if 'ChestnutActive' in line] == [
    'params.remove("ChestnutActive")', 'params.put_bool("ChestnutActive", model is not None)', 'params.put_bool("ChestnutActive", False)']
  # the load path of every normal model is untouched: Parallax never goes through load_oob or the runtime bridge here
  assert modeld.count('load_oob(') == 1 and 'parallax_big' not in modeld and 'TappedBig' not in modeld


def test_the_other_processes_decide_once_at_start_from_the_same_gate():
  controlsd = source('openpilot/selfdrive/controls/controlsd.py')
  assert 'self.parallax_link = parallax_gate.link_for(self.CP, self.params)' in controlsd
  assert "parallax_gate.link_services(self.CP, self.params)" in controlsd
  plannerd = source('openpilot/selfdrive/controls/plannerd.py')
  assert 'longitudinal_planner.parallax_link = parallax_gate.link_for(CP, params)' in plannerd
  assert "optional_conditional = ['starpilotNavigation'] + optional_slc + parallax_services" in plannerd
  upstream = source('openpilot/starpilot/longitudinal/upstream/plannerd.py')
  assert 'longitudinal_planner.parallax_link = parallax_gate.link_for(CP, params)' in upstream
  selfdrived = source('openpilot/selfdrive/selfdrived/selfdrived.py')
  assert 'self.parallax_link = parallax_gate.link_for(self.CP, self.params)' in selfdrived
  for planner in ('openpilot/selfdrive/controls/lib/longitudinal_planner.py', 'openpilot/starpilot/longitudinal/upstream/planner.py'):
    assert 'self.parallax_link = None' in source(planner)


# ---- where the Big process runs (placement.json, for trials on the truck) -------------------------------------------------

def test_without_a_placement_file_big_loads_on_core_6_and_drives_realtime_on_modelds_core(tmp_path):
  load, drive = gate.placement(tmp_path / 'placement.json')
  assert load == gate.Placement(core=6, realtime=0, nice=0, note='default') == gate.LOAD
  assert drive == gate.Placement(core=7, realtime=55, nice=0, note='default') == gate.DRIVE
  assert gate.PLACEMENT_PATH.parent == gate.ROOT
  # one above modeld, on modeld's core
  modeld = source('openpilot/selfdrive/modeld/modeld.py')
  assert f'config_realtime_process({gate.REALTIME_CORE}, {gate.MODELD_REALTIME})' in modeld
  assert gate.DRIVE_REALTIME == gate.MODELD_REALTIME + 1 == gate.REALTIME_MAX


@pytest.mark.parametrize('text,load,drive', [
  ('{}', (6, 0, 0), (7, 55, 0)),
  ('{"realtime": 54}', (6, 0, 0), (7, 54, 0)),                      # level with modeld
  ('{"core": 7, "realtime": 53}', (6, 0, 0), (7, 53, 0)),
  ('{"core": 2, "realtime": 0}', (6, 0, 0), (2, 0, 0)),             # an ordinary process on another core while it drives
  ('{"core": 2, "realtime": 0, "nice": 5}', (6, 0, 0), (2, 0, 5)),
  ('{"load_core": 2}', (2, 0, 0), (7, 55, 0)),
  ('{"load_core": 5, "load_nice": 10, "realtime": 55}', (5, 0, 10), (7, 55, 0)),
])
def test_a_valid_placement_file_is_used(tmp_path, text, load, drive):
  path = tmp_path / 'placement.json'
  path.write_text(text)
  got = gate.placement(path)
  assert [(p.core, p.realtime, p.nice) for p in got] == [load, drive] and all(p.note == 'from placement.json' for p in got)


@pytest.mark.parametrize('text', [
  '{"core": 6, "realtime": 50}',      # realtime on controlsd's core stalled the control loop for seconds
  '{"core": 4, "realtime": 10}', '{"core": 5, "realtime": 10}',     # card's and selfdrived's cores
  '{"core": 3, "realtime": 1}', '{"core": 2, "realtime": 1}', '{"core": 1, "realtime": 1}', '{"core": 0, "realtime": 1}',
  '{"core": 2}',                      # the default priority is realtime: another core must say "realtime": 0
  '{"core": 7, "realtime": 56}',      # further above modeld than Big needs
  '{"core": 7, "realtime": -1}',
  '{"core": 7, "realtime": 53, "nice": 1}',
  '{"core": 2, "realtime": 0, "nice": -5}',          # never ahead of another process
  '{"load_nice": -1}', '{"load_core": 8}', '{"load_realtime": 10}', '{"load_core": 6, "load_nice": 20}',
  '{"core": 8}', '{"core": -1}', '{"core": "2"}', '{"core": 2.0}', '{"core": true}', '{"cores": 2}',
  '[2]', 'not json', '',
])
def test_an_unsafe_or_broken_placement_file_gives_the_default(tmp_path, text):
  path = tmp_path / 'placement.json'
  path.write_text(text)
  load, drive = gate.placement(path)
  assert (load.core, load.realtime, load.nice) == (6, 0, 0) and (drive.core, drive.realtime, drive.nice) == (7, 55, 0)
  assert load.note.startswith('default: placement.json refused') and drive.note == load.note


def test_no_placement_is_ever_realtime_off_modelds_core_or_while_loading(tmp_path):
  path = tmp_path / 'placement.json'
  for core in gate.CORES:
    for realtime in (0, 1, 53, 54, 55, 56, 99):
      for load_core in (2, 6, 7):
        path.write_text(json.dumps({'core': core, 'realtime': realtime, 'load_core': load_core}))
        load, drive = gate.placement(path)
        assert load.realtime == 0
        assert drive.realtime == 0 or (drive.core == 7 and 1 <= drive.realtime <= 55)


def test_only_the_big_client_reads_the_placement():
  root = Path(__file__).resolve().parents[5]
  readers = [str(f.relative_to(root)) for f in (root / 'openpilot').rglob('*.py')
             if '/tests/' not in str(f) and ('placement.json' in (text := f.read_text(errors='ignore')) or 'parallax_gate.placement(' in text
                                              or 'PLACEMENT_PATH' in text)]
  assert sorted(readers) == ['openpilot/starpilot/car/rivian/fsd/parallax_big.py', 'openpilot/starpilot/car/rivian/fsd/parallax_gate.py']
