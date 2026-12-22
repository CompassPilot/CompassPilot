import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.common.hardware import usb


@pytest.mark.parametrize('states,expected', (
  ([], False), (['not attached'], False), (['configured'], True),
  (['suspended'], True), (['not attached', 'addressed'], True),
))
def test_usb_host_detection_uses_actual_controller_state(tmp_path, monkeypatch, states, expected):
  for number, state in enumerate(states):
    controller = tmp_path / str(number)
    controller.mkdir()
    (controller / 'state').write_text(state + '\n')
  monkeypatch.setattr(usb, 'UDC_PATH', tmp_path)
  assert usb.usb_host_connected() is expected


def test_missing_controller_state_is_not_a_host(tmp_path, monkeypatch):
  monkeypatch.setattr(usb, 'UDC_PATH', tmp_path / 'absent')
  assert not usb.usb_host_connected()


@pytest.mark.parametrize('present,cable,link,host,available', (
  (False, False, False, False, False),
  (False, True, False, False, True),
  (False, True, False, True, False),
  (False, True, True, False, False),
  (False, True, True, True, False),
  (True, True, False, True, True),
  (True, False, True, False, True),
))
def test_actual_modeld_startup_rejects_host_cable(monkeypatch, present, cable, link, host, available):
  from openpilot.starpilot.models import manager

  class SelectionReached(Exception):
    pass

  selection = Mock(side_effect=SelectionReached)
  monkeypatch.setattr(manager, 'resolve_runtime', selection)
  monkeypatch.delenv('STARPILOT_MODELD_RECOVERY_SMALL_ONLY', raising=False)
  source = Path(__file__).resolve().parents[2] / 'selfdrive/modeld/modeld.py'
  main = next(n for n in ast.parse(source.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == 'main')
  prefix = []
  for node in main.body:
    prefix.append(node)
    if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'selection' for t in node.targets):
      break
  # Rivian-FSD Parallax Driving reads its toggle here; off (every car by default), the selection is what it was
  toggles = []
  namespace = {'cloudlog': Mock(), 'ModelReceiptOwner': Mock(), 'chestnut_present': lambda: present,
               'cable_connected': lambda: cable, 'usb_host_connected': lambda: host,
               'jetlink_adapter': SimpleNamespace(link_on=lambda: link), 'os': __import__('os'), 'demo': False,
               'Params': lambda: SimpleNamespace(get_bool=lambda key: toggles.append(key) or False)}
  with pytest.raises(SelectionReached):
    exec(compile(ast.Module(body=prefix, type_ignores=[]), str(source), 'exec'), namespace)
  selection.assert_called_once_with(chestnut_available=available, randomize=True)
  assert toggles == ['RivianParallaxDrive'] and namespace['parallax_armed'] is None and namespace['parallax'] is None


@pytest.mark.parametrize('armed', (False, True))
def test_actual_modeld_startup_leaves_the_chestnut_to_an_armed_parallax(monkeypatch, armed):
  from openpilot.starpilot.car.rivian.fsd import parallax_modeld
  from openpilot.starpilot.models import manager

  class SelectionReached(Exception):
    pass

  selection = Mock(side_effect=SelectionReached)
  monkeypatch.setattr(manager, 'resolve_runtime', selection)
  monkeypatch.delenv('STARPILOT_MODELD_RECOVERY_SMALL_ONLY', raising=False)
  offered = []
  monkeypatch.setattr(parallax_modeld, 'arm', lambda params, chestnut, demo=False: offered.append(chestnut) or (object() if armed else None))
  source = Path(__file__).resolve().parents[2] / 'selfdrive/modeld/modeld.py'
  main = next(n for n in ast.parse(source.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == 'main')
  prefix = []
  for node in main.body:
    prefix.append(node)
    if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'selection' for t in node.targets):
      break
  namespace = {'cloudlog': Mock(), 'ModelReceiptOwner': Mock(), 'chestnut_present': lambda: True,
               'cable_connected': lambda: True, 'usb_host_connected': lambda: False,
               'jetlink_adapter': SimpleNamespace(link_on=lambda: False), 'os': __import__('os'), 'demo': False, 'Params': Mock()}
  with pytest.raises(SelectionReached):
    exec(compile(ast.Module(body=prefix, type_ignores=[]), str(source), 'exec'), namespace)
  assert offered == [True]      # Parallax is offered the Chestnut that is there
  # armed, modeld chooses its models as on a drive without a Chestnut; not armed, exactly as before
  selection.assert_called_once_with(chestnut_available=not armed, randomize=True)


def test_actual_modeld_startup_survives_a_parallax_that_cannot_arm(monkeypatch):
  from openpilot.starpilot.car.rivian.fsd import parallax_modeld
  from openpilot.starpilot.models import manager

  class SelectionReached(Exception):
    pass

  selection = Mock(side_effect=SelectionReached)
  monkeypatch.setattr(manager, 'resolve_runtime', selection)
  monkeypatch.delenv('STARPILOT_MODELD_RECOVERY_SMALL_ONLY', raising=False)
  monkeypatch.setattr(parallax_modeld, 'arm', Mock(side_effect=RuntimeError('broken')))
  source = Path(__file__).resolve().parents[2] / 'selfdrive/modeld/modeld.py'
  main = next(n for n in ast.parse(source.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == 'main')
  prefix = []
  for node in main.body:
    prefix.append(node)
    if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'selection' for t in node.targets):
      break
  log = Mock()
  namespace = {'cloudlog': log, 'ModelReceiptOwner': Mock(), 'chestnut_present': lambda: True,
               'cable_connected': lambda: True, 'usb_host_connected': lambda: False,
               'jetlink_adapter': SimpleNamespace(link_on=lambda: False), 'os': __import__('os'), 'demo': False, 'Params': Mock()}
  with pytest.raises(SelectionReached):
    exec(compile(ast.Module(body=prefix, type_ignores=[]), str(source), 'exec'), namespace)
  selection.assert_called_once_with(chestnut_available=True, randomize=True)
  assert namespace['parallax_armed'] is None and log.exception.call_count == 1
