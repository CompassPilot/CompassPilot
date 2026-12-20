"""Stock-harness Rivian: AOL stays shown on through the standstill steering pause (R1S, 2026-12-20)."""
from types import SimpleNamespace

import pytest

from openpilot.starpilot.ui.runtime_snapshot import rivian_stopped_aol_shown


def cp(brand='rivian', standstill_steer=False):
  return SimpleNamespace(brand=brand, steerAtStandstill=standstill_steer)


def car(v=0.0, gear='drive', temp=False, perm=False):
  return SimpleNamespace(vEgo=v, gearShifter=gear, steerFaultTemporary=temp, steerFaultPermanent=perm)


def axis(lat=True, desired=True):
  return SimpleNamespace(lateralActive=lat, desiredLateral=desired)


def test_stopped_with_aol_armed_shows_aol():
  assert rivian_stopped_aol_shown(cp(), car(0.0), axis())
  assert rivian_stopped_aol_shown(cp(), car(0.3), axis())   # 0.7 mph, where latActive drops


@pytest.mark.parametrize('kwargs', [
  dict(c=cp(standstill_steer=True)),   # XNR harness steers at a stop: latActive is real
  dict(c=cp(brand='toyota')),
  dict(s=car(5.0)),                    # moving: only the real latActive counts
  dict(s=car(0.0, gear='park')),
  dict(s=car(0.0, temp=True)),
  dict(a=axis(lat=False)),             # AOL off or withdrawn
  dict(a=axis(desired=False)),
  dict(a=None),
])
def test_everything_else_is_unchanged(kwargs):
  assert not rivian_stopped_aol_shown(kwargs.get('c', cp()), kwargs.get('s', car()), kwargs.get('a', axis()) if 'a' not in kwargs else kwargs['a'])
