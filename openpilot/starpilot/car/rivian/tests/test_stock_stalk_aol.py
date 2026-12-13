"""Stock comma harness Rivian: the half-up stalk (reported as the cancel button) toggles AOL.

With Cancel Button set to toggle AOL, startup selects the panda's stalk grant (RivianSafetyFlags.AOL_STALK_TOGGLE,
see rivian_stock_aol.h); the host side accepts that profile everywhere the stock profile is checked; and a press made
while ACC is engaged only cancels ACC, keeping AOL, as the Extreme harness does on the R1T.
"""
import pytest

from opendbc.car import gen_empty_fingerprint, structs
from opendbc.car.car_helpers import interfaces
from opendbc.car.rivian.stock_aol import prepare, qualified
from opendbc.car.rivian.values import CAR, RivianSafetyFlags
from openpilot.starpilot.aol.intent import AOL_TOGGLE, AolSettings, ButtonType
from openpilot.starpilot.car.rivian.aol import RivianStockCardIntent, native_profile_supported
from openpilot.starpilot.car.rivian.preferences import read_startup

STALK = int(RivianSafetyFlags.AOL_STALK_TOGGLE)
RIVIAN = int(structs.CarParams.SafetyModel.rivian)


def stock_cp(car=CAR.RIVIAN_R1, alpha=False):
  fp = gen_empty_fingerprint()
  fp[0][0x321] = 7
  return interfaces[car].get_params(car, fp, [], alpha, False, False)


@pytest.mark.parametrize('car', [CAR.RIVIAN_R1, CAR.RIVIAN_R1T])
@pytest.mark.parametrize('alpha', [False, True])
def test_prepare_adds_and_removes_only_the_stalk_bit(car, alpha):
  cp = stock_cp(car, alpha)
  base = int(cp.safetyConfigs[0].safetyParam)
  prepare(cp, stalk_toggle=True)
  assert cp.safetyConfigs[0].safetyParam == base | STALK and qualified(cp)
  prepare(cp, stalk_toggle=False)
  assert cp.safetyConfigs[0].safetyParam == base and qualified(cp)


def test_prepare_ignores_harness_and_unqualified_cars():
  cp = stock_cp()
  cp.flags = 2  # Extreme angle harness: its own profile owns the stalk bit
  prepare(cp, stalk_toggle=True)
  assert not cp.safetyConfigs[0].safetyParam & STALK


def test_qualification_still_rejects_other_bits():
  cp = stock_cp()
  for bit in (RivianSafetyFlags.AOL_LATERAL, RivianSafetyFlags.ANGLE_CONTROL, RivianSafetyFlags.AOL_START_ENABLED):
    cp.safetyConfigs[0].safetyParam = STALK | int(bit)
    assert not qualified(cp)


@pytest.mark.parametrize('param,expected', [(0, True), (1, True), (STALK, True), (STALK | 1, True), (STALK | 64, True),
                                            (STALK | 2, False), (8, False), (4 | 2 | STALK, True)])
def test_native_profile(param, expected):
  assert native_profile_supported(RIVIAN, param) == expected


class FakeParams:
  def __init__(self, values):
    self.values = values

  def get(self, key, *args, **kwargs):
    return self.values.get(key)

  def get_bool(self, key, *args, **kwargs):
    return self.values.get(key) == b'1'


@pytest.mark.parametrize('lkas,cancel,aol,expected', [(b'9', b'0', b'1', True), (b'0', b'9', b'1', True),
                                                      (b'0', b'0', b'1', False), (b'9', b'9', b'0', False)])
def test_startup_preference_follows_the_lkas_or_cancel_button(monkeypatch, lkas, cancel, aol, expected):
  from openpilot.starpilot.car.rivian import preferences
  values = {'LKASButtonControl': lkas, 'CancelButtonControl': cancel, 'AlwaysOnLateral': aol, 'SafeMode': b'0'}
  monkeypatch.setattr(preferences, 'read_saved', lambda params, key, limit=16: (values.get(key), True))
  assert read_startup(FakeParams(values), enabled=True)['rivian_stock_stalk_toggle'] == expected


def settings():
  return AolSettings(enabled=True, pause_brake_mps=0.0, lkas_action=0, main_action=0, distance_actions=(0, 0, 0),
                     cancel_actions=(AOL_TOGGLE, 0, 0))


def state(cruise=False, cancel=None, full_up=None, gear=structs.CarState.GearShifter.drive):
  cs = structs.CarState(canValid=True, gearShifter=gear)
  cs.cruiseState.available = True
  cs.cruiseState.enabled = cruise
  if cancel is not None:
    cs.buttonEvents = [structs.CarState.ButtonEvent(type=ButtonType.cancel, pressed=cancel)]
  if full_up is not None:
    cs.buttonEvents = [structs.CarState.ButtonEvent(type=ButtonType.altButton2, pressed=full_up)]
  return cs.as_reader()


def press(intent, cruise_at_press, cruise_after=None, ticks=5):
  cruise_after = cruise_at_press if cruise_after is None else cruise_after
  intent.update(state(cruise_at_press, cancel=True))
  for _ in range(ticks):
    intent.update(state(cruise_after))
  intent.update(state(cruise_after, cancel=False))


def test_standby_press_toggles_aol_both_ways():
  intent = RivianStockCardIntent(settings())
  assert not intent.allowed_latch
  press(intent, False)
  assert intent.allowed_latch
  press(intent, False)
  assert not intent.allowed_latch


def test_press_with_acc_engaged_only_cancels_acc():
  intent = RivianStockCardIntent(settings())
  press(intent, False)
  assert intent.allowed_latch
  press(intent, True, cruise_after=False)   # the truck ends ACC on this press
  assert intent.allowed_latch
  press(intent, False)                      # the next standby press is a toggle again
  assert not intent.allowed_latch


@pytest.mark.parametrize('ticks', [5, 60, 300])
def test_any_press_length_toggles_without_long_press_actions(ticks):
  # Like the half-up LKAS press on the Extreme harness, holding the stalk longer still toggles AOL.
  intent = RivianStockCardIntent(settings())
  press(intent, False, ticks=ticks)
  assert intent.allowed_latch
  press(intent, False, ticks=ticks)
  assert not intent.allowed_latch


def test_configured_long_press_keeps_its_own_action():
  from openpilot.starpilot.aol.intent import PAUSE_LATERAL
  s = settings()
  intent = RivianStockCardIntent(AolSettings(enabled=True, pause_brake_mps=0.0, lkas_action=0, main_action=0,
                                             distance_actions=(0, 0, 0), cancel_actions=(AOL_TOGGLE, PAUSE_LATERAL, 0)))
  assert s.cancel_actions[1] == 0
  press(intent, False, ticks=60)   # a long press runs the long action, not the short toggle
  assert not intent.allowed_latch


def stalk_settings():
  return AolSettings(enabled=True, pause_brake_mps=0.0, lkas_action=AOL_TOGGLE, main_action=0, distance_actions=(0, 0, 0),
                     cancel_actions=(AOL_TOGGLE, 0, 0), default_physical_buttons=False, lkas_unassigned=False)


def stalk_intent():
  intent = RivianStockCardIntent(stalk_settings(), stalk_toggle=True)
  intent.update(state())  # the stalk is seen at rest before the first toggle, as on a real drive
  return intent


def lkas(intent, cruise=False, now=1):
  cs = structs.CarState(canValid=True, gearShifter=structs.CarState.GearShifter.drive)
  cs.cruiseState.available = True
  cs.cruiseState.enabled = cruise
  cs.buttonEvents = [structs.CarState.ButtonEvent(type=ButtonType.lkas, pressed=True)]
  intent.update(cs.as_reader(), now_ns=now)
  cs.buttonEvents = [structs.CarState.ButtonEvent(type=ButtonType.lkas, pressed=False)]
  intent.update(cs.as_reader(), now_ns=now + 10)


def test_stalk_mode_half_up_toggles_aol_both_ways_like_the_harness():
  # R1S route 00000003--0c0e50023e: the half-up press with AOL on must turn it off.
  intent = stalk_intent()
  lkas(intent, now=1)
  assert intent.allowed_latch
  lkas(intent, now=100)
  assert not intent.allowed_latch
  lkas(intent, now=200)
  assert intent.allowed_latch


def test_stalk_mode_ignores_the_acc_cancel_press():
  intent = stalk_intent()
  lkas(intent)
  press(intent, True, cruise_after=False)   # cancel is only reported while it is cancelling ACC
  assert intent.allowed_latch


def test_full_up_with_acc_off_turns_aol_off_like_the_harness():
  intent = stalk_intent()
  lkas(intent)
  assert intent.allowed_latch
  intent.update(state(full_up=True))
  intent.update(state(full_up=False))
  assert not intent.allowed_latch


def test_full_up_with_acc_engaged_keeps_aol():
  intent = stalk_intent()
  lkas(intent)
  intent.update(state(cruise=True, full_up=True))
  intent.update(state(cruise=False, full_up=False))
  assert intent.allowed_latch


def test_leaving_drive_turns_aol_off_like_the_harness():
  intent = stalk_intent()
  lkas(intent)
  intent.update(state(gear=structs.CarState.GearShifter.reverse))
  assert not intent.allowed_latch


def test_without_the_toggle_full_up_and_reverse_keep_the_old_behaviour():
  intent = RivianStockCardIntent(settings())
  press(intent, False)
  intent.update(state(full_up=True))
  intent.update(state(gear=structs.CarState.GearShifter.reverse))
  assert intent.allowed_latch


def test_create_intent_follows_the_safety_param():
  from openpilot.starpilot.car.rivian.aol import create_intent
  cp = stock_cp()
  assert not create_intent(cp, settings()).stalk_toggle
  prepare(cp, stalk_toggle=True)
  assert create_intent(cp, settings()).stalk_toggle
