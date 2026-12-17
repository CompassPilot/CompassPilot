"""Rivian 2026-10-31 route 508271ef35: one late pandad CAN tick must not take over AOL.

At 112.3 s and 372.7 s, lateral-only AOL (ACC off) was active when pandad's CAN
publication arrived 26-27 ms after the previous one. Card's source therefore
crossed INTENT_MAX_AGE_NS before the next sample and selfdrived raised a critical
controlsMismatch. Like the Ford/Toyota/HKG owners, the original unexpired proof
is kept for that one tick only; a fresh source must still re-qualify.
"""
from contextlib import ExitStack
from unittest import mock

import pytest
from opendbc.car.rivian.interface import CarInterface
from opendbc.car.rivian.values import CAR
from openpilot.cereal import log
from openpilot.common.prefix import OpenpilotPrefix
from openpilot.starpilot.aol.tests import test_ioniq_availability as fixture
from openpilot.starpilot.aol.tests.test_ordinary_source_availability import settings

SOURCE = 10_020_000_000
PUBLISHED_OFFSET = 5_920_000
SOURCE_AGE = 33_452_000


def profile():
  fingerprint = {bus: {} for bus in range(8)}
  fingerprint[0][0x321] = 8
  fingerprint[1] = {0x1310: 8, 0x131A: 8}
  cp = CarInterface.get_params(CAR.RIVIAN_R1T, fingerprint, [], True, False, False)
  cp.alternativeExperience = 32
  return cp


def callers(case):
  sd, controls, drive = case._authority_callers(False, cp=profile(), genuine_events=True)

  def cruise_off(tick, **kwargs):
    state = kwargs.get('observed_state') or fixture.car_state()
    state.cruiseState.available = True
    state.cruiseState.enabled = False
    kwargs['observed_state'] = state
    return drive(tick, **kwargs)
  return sd, controls, cruise_off


@pytest.mark.parametrize('socket_timeout', [False, True])
def test_late_can_tick_keeps_only_the_unexpired_lateral_proof(socket_timeout):
  case = fixture.IoniqAvailabilityTests(methodName='runTest')
  with ExitStack() as cleanup:
    cleanup.callback(case.doCleanups)
    cleanup.enter_context(OpenpilotPrefix())
    sd, controls, drive = callers(case)
    assert sd.rivian_source_deadline_supported() and sd.source_deadline_deferral_supported()
    for tick in (0, 1):
      stamp = 10_000_000_000 + tick * 10_000_000
      drive(tick, long_allowed=False, **settings('lateral_only', stamp, tick + 1))
    old, state, command = drive(2, state_stamp=SOURCE, offset_ns=PUBLISHED_OFFSET, long_allowed=False,
                                **settings('lateral_only', SOURCE, 3))
    assert old.lateralActive and command.latActive and not old.longitudinalActive and not command.longActive
    assert not state.enabled
    deadline = old.validUntilMonoTime
    old_data = old.to_dict()
    sd.car_state_poller = mock.Mock()
    sd.car_state_poller.poll.return_value = []
    axis, state, command = drive(5, timeout=socket_timeout, state_stamp=SOURCE, offset_ns=SOURCE_AGE - 30_000_000,
                                 long_allowed=False, **settings('lateral_only', SOURCE, 3))
    assert sd.aol_axis_publication_deferred, 'RIVIAN_LATE_CAN_TICK_NOT_DEFERRED'
    assert axis.to_dict() == old_data and axis.validUntilMonoTime == deadline
    assert log.OnroadEvent.EventName.controlsMismatch not in sd.events.names
    assert not sd.aol_authority_lost
    # The retained proof grants nothing past its original deadline.
    with mock.patch('openpilot.selfdrive.controls.controlsd.time.monotonic_ns', return_value=deadline + 1):
      expired, _ = controls.state_control()
    assert not expired.latActive and not expired.longActive
    fresh = SOURCE + 40_000_000
    axis, state, command = drive(6, state_stamp=fresh, long_allowed=False, **settings('lateral_only', fresh, 4))
    assert axis.lateralActive and command.latActive and not state.enabled and not command.longActive, \
      (axis.to_dict(), sd.events.names, sd.aol_fault_reason, sd.aol_authority_lost, sd.aol_axis_decision)


@pytest.mark.parametrize('fault', ['lateral_denied', 'steer_fault'])
def test_late_tick_deferral_does_not_preserve_a_new_fault(fault):
  case = fixture.IoniqAvailabilityTests(methodName='runTest')
  with ExitStack() as cleanup:
    cleanup.callback(case.doCleanups)
    cleanup.enter_context(OpenpilotPrefix())
    sd, _, drive = callers(case)
    for tick in (0, 1, 2):
      stamp = 10_000_000_000 + tick * 10_000_000
      drive(tick, state_stamp=stamp, offset_ns=PUBLISHED_OFFSET if tick == 2 else 0,
            long_allowed=False, **settings('lateral_only', stamp, tick + 1))
    sd.car_state_poller = mock.Mock()
    sd.car_state_poller.poll.return_value = []
    options = settings('lateral_only', SOURCE, 3)
    state = fixture.car_state()
    if fault == 'lateral_denied':
      options['allowed'] = False
    else:
      state.steerFaultPermanent = True
    axis, _, command = drive(5, state_stamp=SOURCE, offset_ns=SOURCE_AGE - 30_000_000,
                             long_allowed=False, observed_state=state, **options)
    assert not getattr(sd, 'aol_axis_publication_deferred', False)
    assert not axis.lateralActive and not command.latActive


# Route 0000004f--c8bc2602b8, 1873.9 s: ACC + AOL (combined), the driver on the
# gas (gasPressedOverride). Card's carState arrived 29 ms after the previous one
# (a 28.6 ms Card cycle, 20 ms of it in can_receive). The Rivian harness keeps
# LONG active through gas, so the one-tick deferral saw a gas sample on an active
# LONG axis; held_axis_override_wait did not recognize the Rivian, held_gas was
# False and selfdrived published availabilityPause + commIssue: TAKE CONTROL
# IMMEDIATELY, ACC dropped. Like Ford/HKG/GM, the already-held override keeps
# only the original unexpired proof for that one tick.
@pytest.mark.parametrize('socket_timeout,fault', [(timeout, fault)
  for fault in ('none', 'lat_denied', 'brake', 'button', 'expired')
  for timeout in ((False,) if fault in ('brake', 'button') else (False, True))])
def test_combined_gas_override_late_tick_keeps_only_its_original_proof(socket_timeout, fault):
  case = fixture.IoniqAvailabilityTests(methodName='runTest')
  with ExitStack() as cleanup:
    cleanup.callback(case.doCleanups)
    cleanup.enter_context(OpenpilotPrefix())
    sd, controls, drive = case._authority_callers(True, cp=profile(), genuine_events=True)
    assert sd.rivian_source_deadline_supported() and sd.source_deadline_deferral_supported()
    # On the car controlsd reads selfdrived's onroadEvents, so gasPressedOverride
    # (overrideLongitudinal) clears carControl.longActive. The shared fixture does
    # not route them to controls; deliver selfdrived's published events here.
    feed_controls = controls.sm.update_msgs

    def with_selfdrived_events(timestamp, messages):
      events = sd.pm.messages.get('onroadEvents')
      messages = list(messages)
      if events is not None:
        messages = [m for m in messages if m.which() != 'onroadEvents'] + [events]
      return feed_controls(timestamp, messages)
    controls.sm.update_msgs = with_selfdrived_events
    cs = fixture.car_state()
    cs.cruiseState.available = cs.cruiseState.enabled = True
    for tick in range(3):
      stamp = 10_000_000_000 + tick * 10_000_000
      old, state, command = drive(tick, observed_state=cs, gas=True, state_stamp=stamp,
                                  offset_ns=PUBLISHED_OFFSET if tick == 2 else 0, **settings('combined', stamp, tick + 1))
    # Recorded: combined axis with LONG still active, carControl longActive False (gas override).
    assert state.enabled and old.lateralActive and old.longitudinalActive
    assert command.latActive and not command.longActive
    assert log.OnroadEvent.EventName.gasPressedOverride in sd.events.names
    previous = old.to_dict()
    sd.car_state_poller = mock.Mock()
    sd.car_state_poller.poll.return_value = []
    changes = settings('combined', SOURCE, 3)
    if fault == 'lat_denied':
      changes['allowed'] = False
    elif fault == 'brake':
      cs.brakePressed = True
    elif fault == 'button':
      cs.buttonEvents = [{'type': 'cancel', 'pressed': True}]
    held, state, command = drive(6 if fault == 'expired' else 5, timeout=socket_timeout, observed_state=cs, gas=True,
                                 state_stamp=SOURCE, offset_ns=SOURCE_AGE - 30_000_000, **changes)
    if fault != 'none':
      assert not sd.aol_axis_publication_deferred
      assert not command.latActive and not command.longActive
      return
    assert sd.aol_axis_publication_deferred, 'RIVIAN_GAS_OVERRIDE_LATE_TICK_NOT_DEFERRED'
    assert held.to_dict() == previous and state.enabled
    assert log.OnroadEvent.EventName.commIssue not in sd.events.names
    assert log.OnroadEvent.EventName.controlsMismatch not in sd.events.names
    assert not sd.aol_authority_lost
    # The retained proof grants nothing past its original deadline.
    with mock.patch('openpilot.selfdrive.controls.controlsd.time.monotonic_ns', return_value=old.validUntilMonoTime + 1):
      expired, _ = controls.state_control()
    assert not expired.latActive and not expired.longActive
    # The next on-time source re-qualifies on its own; ACC and AOL stay engaged.
    fresh = SOURCE + 40_000_000
    axis, state, command = drive(6, observed_state=cs, gas=True, state_stamp=fresh, **settings('combined', fresh, 4))
    assert state.enabled and axis.lateralActive and axis.longitudinalActive and command.latActive, \
      (axis.to_dict(), sd.events.names, sd.aol_fault_reason, sd.aol_authority_lost)



# Route 0000006e--1d1c3e6011, 195.7 s (2026-12-11): ACC off, lateral-only AOL, the
# driver on the gas and touching the wheel. Card's carState came 37.9 ms after the
# previous source, 0.56 ms past the published proof's deadline, so no one-tick
# deferral could apply and the expired output had to withdraw. The Rivian always
# carries pcmDisable while ACC is off; the expiry treated that already-off PCM as a
# user disable, so instead of an availability pause it raised controlsMismatch:
# TAKE CONTROL IMMEDIATELY, AOL off. Only the already-off PCM is ignored: output
# still stops at the deadline, and the next on-time source must re-qualify.
EXPIRED_OFFSET = 7_860_000  # decision 37.86 ms after the source; deadline at 35.92 ms


@pytest.mark.parametrize('gas,steering', [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize('socket_timeout', [False, True])
def test_expired_lateral_only_source_pauses_instead_of_taking_over(gas, steering, socket_timeout):
  case = fixture.IoniqAvailabilityTests(methodName='runTest')
  with ExitStack() as cleanup:
    cleanup.callback(case.doCleanups)
    cleanup.enter_context(OpenpilotPrefix())
    sd, controls, drive = callers(case)
    cs = fixture.car_state()
    cs.steeringPressed = steering
    for tick in range(3):
      stamp = 10_000_000_000 + tick * 10_000_000
      old, state, command = drive(tick, observed_state=cs, gas=gas, state_stamp=stamp,
                                  offset_ns=PUBLISHED_OFFSET if tick == 2 else 0, long_allowed=False,
                                  **settings('lateral_only', stamp, tick + 1))
    assert old.lateralActive and command.latActive and not state.enabled
    assert log.OnroadEvent.EventName.pcmDisable in sd.events.names
    deadline = old.validUntilMonoTime
    sd.car_state_poller = mock.Mock()
    sd.car_state_poller.poll.return_value = []
    axis, state, command = drive(5, timeout=socket_timeout, observed_state=cs, gas=gas, state_stamp=SOURCE,
                                 offset_ns=EXPIRED_OFFSET, long_allowed=False, **settings('lateral_only', SOURCE, 3))
    assert not getattr(sd, 'aol_axis_publication_deferred', False)
    # The expired output withdraws...
    assert not axis.lateralActive and not command.latActive
    with mock.patch('openpilot.selfdrive.controls.controlsd.time.monotonic_ns', return_value=deadline + 1):
      expired, _ = controls.state_control()
    assert not expired.latActive
    # ...as an availability pause, not a take-over.
    assert log.OnroadEvent.EventName.controlsMismatch not in sd.events.names, 'RIVIAN_EXPIRED_SOURCE_TOOK_OVER'
    assert not sd.aol_authority_lost and sd.aol_fault_reason == 'availabilityPause', sd.aol_fault_reason
    fresh = SOURCE + 40_000_000
    axis, state, command = drive(6, observed_state=cs, gas=gas, state_stamp=fresh, long_allowed=False,
                                 **settings('lateral_only', fresh, 4))
    assert axis.lateralActive and command.latActive and not state.enabled and not command.longActive, \
      (axis.to_dict(), sd.events.names, sd.aol_fault_reason, sd.aol_authority_lost)


@pytest.mark.parametrize('fault', ['brake', 'button', 'lat_denied'])
def test_expired_lateral_only_source_still_ends_on_a_real_disable(fault):
  case = fixture.IoniqAvailabilityTests(methodName='runTest')
  with ExitStack() as cleanup:
    cleanup.callback(case.doCleanups)
    cleanup.enter_context(OpenpilotPrefix())
    sd, controls, drive = callers(case)
    cs = fixture.car_state()
    for tick in range(3):
      stamp = 10_000_000_000 + tick * 10_000_000
      old, state, command = drive(tick, observed_state=cs, state_stamp=stamp,
                                  offset_ns=PUBLISHED_OFFSET if tick == 2 else 0, long_allowed=False,
                                  **settings('lateral_only', stamp, tick + 1))
    assert old.lateralActive and command.latActive
    sd.car_state_poller = mock.Mock()
    sd.car_state_poller.poll.return_value = []
    changes = settings('lateral_only', SOURCE, 3)
    if fault == 'lat_denied':
      changes['allowed'] = False
    elif fault == 'brake':
      cs.brakePressed = True
    else:
      cs.buttonEvents = [{'type': 'cancel', 'pressed': True}]
    axis, state, command = drive(5, observed_state=cs, state_stamp=SOURCE, offset_ns=EXPIRED_OFFSET,
                                 long_allowed=False, **changes)
    assert not axis.lateralActive and not command.latActive
    assert sd.aol_fault_reason != 'availabilityPause'


# Route 00000082--748a4faf11 at 4050.2 s (2026-12-16): ACC + AOL engaged at 55 mph,
# the driver pressed the brake. The panda withdrew LONG (requested, not allowed)
# with LAT still granted and its health still reporting controlsAllowed; Card's
# carState showed the brake 7 ms later. The Rivian was not among the vehicle
# policies whose native LONG mask may precede the parsed pedal edge, so the LONG
# drop counted as lost permission: TAKE CONTROL IMMEDIATELY. As for Toyota/GM,
# LONG is withdrawn at once and the still-granted LAT continues; the brake then
# ends ACC as usual. Applies to every AOL-marked Rivian (harness and stock).
@pytest.mark.parametrize('then', ['brake', 'cruise_off'])
def test_native_long_withdrawal_ahead_of_the_brake_keeps_lateral(then):
  case = fixture.IoniqAvailabilityTests(methodName='runTest')
  with ExitStack() as cleanup:
    cleanup.callback(case.doCleanups)
    cleanup.enter_context(OpenpilotPrefix())
    sd, controls, drive = case._authority_callers(True, cp=profile(), genuine_events=True)
    cs = fixture.car_state()
    cs.cruiseState.available = cs.cruiseState.enabled = True
    for tick in range(3):
      stamp = 10_000_000_000 + tick * 10_000_000
      axis, state, command = drive(tick, observed_state=cs, state_stamp=stamp, **settings('combined', stamp, tick + 1))
    assert state.enabled and axis.lateralActive and axis.longitudinalActive and command.latActive and command.longActive
    # The panda withdraws LONG first; its health snapshot still says controls allowed, carState has no brake yet.
    stamp = 10_030_000_000
    axis, state, command = drive(3, observed_state=cs, state_stamp=stamp, long_allowed=False,
                                 panda_controls_allowed=True, **settings('combined', stamp, 4))
    assert log.OnroadEvent.EventName.controlsMismatch not in sd.events.names, 'RIVIAN_LONG_DROP_AHEAD_OF_BRAKE_TOOK_OVER'
    assert not sd.aol_authority_lost, sd.aol_fault_reason
    assert not axis.longitudinalActive and not command.longActive
    assert axis.lateralActive and command.latActive
    # The cause arrives in the next carState.
    cs2 = fixture.car_state()
    cs2.cruiseState.available = True
    cs2.cruiseState.enabled = then != 'cruise_off'
    cs2.brakePressed = then == 'brake'
    stamp = 10_040_000_000
    axis, state, command = drive(4, observed_state=cs2, state_stamp=stamp, long_allowed=False,
                                 panda_controls_allowed=False, **settings('combined', stamp, 5))
    assert log.OnroadEvent.EventName.controlsMismatch not in sd.events.names
    assert not sd.aol_authority_lost
    assert not command.longActive
