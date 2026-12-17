import copy
import math

from opendbc.can import CANParser
from opendbc.car import Bus, structs
from opendbc.car.dashboard_speed_limit import Status as DashboardStatus, Tracker as LimitTracker, parser_expiry, rivian_sign
from opendbc.car.interfaces import CarStateBase, V_CRUISE_MAX
from opendbc.car.rivian.carstate_ext import RivianLongitudinalState
from opendbc.car.rivian.faults import TOI_FAULT_ALERT_FRAMES, get_steering_faults
from opendbc.car.rivian.values import DBC, GEAR_MAP, RivianFlags, RivianSafetyFlags
from opendbc.car.common.conversions import Conversions as CV

GearShifter = structs.CarState.GearShifter

HARNESS_FLAGS = RivianFlags.ANGLE_HARNESS | RivianFlags.LONGITUDINAL_HARNESS
# A held camera sign covers about two miles of road (US highway signs repeat every 1-2 miles).
SIGN_HOLD_M = 3000.0


def get_cruise_available(flags: int, acm_feature_status: int) -> bool:
  # VDM stays unavailable until stock ACC activates, while ACM reports standby
  # before activation. The longitudinal harness does not depend on stock ACM.
  return bool(flags & RivianFlags.LONGITUDINAL_HARNESS) or acm_feature_status in (0, 1)


class CarState(CarStateBase):
  def __init__(self, CP):
    super().__init__(CP)
    self.last_speed = V_CRUISE_MAX
    self.cancel_request = False
    self.prev_cruise_enabled = False
    self.base_gen1 = CP.flags == 0
    self.harness = bool(CP.flags & HARNESS_FLAGS)
    self.longitudinal_state = RivianLongitudinalState(CP)
    # ACM traffic-sign recognition reaches the comma on the harness bus; SLC reads
    # it as its Dashboard source.
    self.dashboard_limit = LimitTracker() if CP.flags & RivianFlags.LONGITUDINAL_HARNESS else None
    self._sign_hold_mps = 0.0
    self._sign_hold_m = 0.0
    self._sign_hold_ns = 0
    # Selected at startup by the vehicle preferences owner: AOL and/or the
    # half-up stalk preference map the stalk detents to button events.
    self.stalk_controls_enabled = False

    self.acm_lka_hba_cmd: dict | None = None
    self.sccm_wheel_touch: dict | None = None
    self.vdm_adas_status: list[dict] = []
    self.hands_on_level = 0
    self.eac_status = 0
    self.eac_error_code = 0
    self.toi_fault = self.toi_active = self.toi_unavailable = False
    self.toi_fault_frames = 0
    self.toi_recovery_failed = False  # set by the controller's EPAS overlay handshake

  def update(self, can_parsers) -> structs.CarState:
    cp = can_parsers[Bus.pt]
    cp_cam = can_parsers[Bus.cam]
    cp_adas = can_parsers[Bus.adas]
    ret = structs.CarState()

    # Vehicle speed
    ret.vEgoRaw = cp.vl["ESP_Status"]["ESP_Vehicle_Speed"] * CV.KPH_TO_MS
    ret.vEgo, ret.aEgo = self.update_speed_kf(ret.vEgoRaw)
    ret.standstill = abs(ret.vEgoRaw) < 0.01
    conversion = CV.KPH_TO_MS if cp_adas.vl["Cluster"]["Cluster_Unit"] == 0 else CV.MPH_TO_MS
    ret.vEgoCluster = cp_adas.vl["Cluster"]["Cluster_VehicleSpeed"] * conversion

    # Gas pedal
    ret.gasPressed = cp.vl["VDM_PropStatus"]["VDM_AcceleratorPedalPosition"] > 0

    # Brake pedal
    ret.brakePressed = cp.vl["iBESP2"]["iBESP2_BrakePedalApplied"] == 1

    # Steering wheel
    ret.steeringAngleDeg = cp.vl["EPAS_AdasStatus"]["EPAS_InternalSas"]
    ret.steeringRateDeg = cp.vl["EPAS_AdasStatus"]["EPAS_SteeringAngleSpeed"]
    ret.steeringTorque = cp.vl["EPAS_SystemStatus"]["EPAS_TorsionBarTorque"]
    ret.steeringPressed = self.update_steering_pressed(abs(ret.steeringTorque) > 1.0, 5)

    self.eac_error_code = int(cp.vl["EPAS_AdasStatus"]["EPAS_EacErrorCode"])
    self.eac_status = int(cp.vl["EPAS_AdasStatus"]["EPAS_EacStatus"])
    self.hands_on_level = int(cp.vl["EPAS_SystemStatus"]["EPAS_HandsOnLevel"])
    ret.steerFaultTemporary = self.eac_error_code != 0 or cp.vl["EPAS_SystemStatus"]["H_CAN_EPSS_ToiFlt"] != 0

    if self.base_gen1 or self.harness:
      self.toi_fault = cp.vl["EPAS_SystemStatus"]["H_CAN_EPSS_ToiFlt"] != 0
      self.toi_active = cp.vl["EPAS_SystemStatus"]["H_CAN_EPSS_ToiActive"] != 0
      self.toi_unavailable = cp.vl["EPAS_SystemStatus"]["H_CAN_EPS_ToiUnavailable"] != 0

    if self.harness:
      toi_fault = self.toi_fault or self.toi_unavailable
      self.toi_fault_frames = self.toi_fault_frames + 1 if toi_fault else 0
      toi_fault_persistent = self.toi_fault_frames >= TOI_FAULT_ALERT_FRAMES
      ret.steerFaultPermanent, ret.steerFaultTemporary, ret.steeringDisengage = get_steering_faults(
        bool(self.CP.flags & RivianFlags.ANGLE_HARNESS), toi_fault, toi_fault_persistent,
        self.eac_status, self.eac_error_code,
      )

    ret.steerFaultTemporary |= self.toi_recovery_failed

    # Cruise state
    acm_feature_status = int(cp_cam.vl["ACM_Status"]["ACM_FeatureStatus"])
    ret.cruiseState.enabled = acm_feature_status == 1
    # TODO: find cruise set speed on CAN
    ret.cruiseState.speed = self.last_speed * CV.KPH_TO_MS
    if not self.CP.openpilotLongitudinalControl:
      ret.cruiseState.speed = -1
    ret.cruiseState.available = get_cruise_available(self.CP.flags, acm_feature_status) if self.harness else True
    ret.cruiseState.standstill = cp.vl["VDM_AdasSts"]["VDM_AdasVehicleHoldStatus"] == 1

    # ACM_Status->ACM_FaultSupervisorState normally 1, appears to go to 3 when either:
    # 1. car in park/not in drive (normal)
    # 2. something (message from another ECU) ACM relies on is faulty
    #  * ACM_FaultStatus will stay 0 since ACM itself isn't faulted
    # TODO: ACM_FaultStatus hasn't been seen high yet, but log anyway
    ret.accFaulted = (cp_cam.vl["ACM_Status"]["ACM_FaultStatus"] == 1 or
                      # VDM_AdasFaultStatus=Brk_Intv is the default for some reason
                      # VDM_AdasFaultStatus=Cntr_Fault isn't fully understood, but we've seen it in the wild
                      # VDM_AdasFaultStatus=Imps_Cmd was seen when sending it rapidly changing ACC enable commands, or when ACC command drops out
                      cp.vl["VDM_AdasSts"]["VDM_AdasFaultStatus"] in (2, 3))  # 2=Cntr_Fault, 3=Imps_Cmd

    # Gear
    ret.gearShifter = GEAR_MAP.get(int(cp.vl["VDM_PropStatus"]["VDM_Prndl_Status"]), GearShifter.unknown)

    # Doors and seatbelt
    # GEN2 has no CAN signal for these, but stock ACC already handles disengaging
    # door locks prevent opening while driving
    # on standstill, stock ACC disengages when a door is opened or seatbelt is unbuckled
    if not (self.CP.flags & RivianFlags.GEN2):
      ret.doorOpen = any(cp_adas.vl["IndicatorLights"][door] != 2 for door in ("RearDriverDoor", "FrontPassengerDoor", "DriverDoor", "RearPassengerDoor"))
      ret.seatbeltUnlatched = cp.vl["RCM_Status"]["RCM_Status_IND_WARN_BELT_DRIVER"] != 0

    # Blinkers
    ret.leftBlinker = cp_adas.vl["IndicatorLights"]["TurnLightLeft"] in (1, 2)
    ret.rightBlinker = cp_adas.vl["IndicatorLights"]["TurnLightRight"] in (1, 2)

    # AEB
    ret.stockAeb = cp_cam.vl["ACM_AebRequest"]["ACM_EnableRequest"] != 0

    # AE32 is finalized only for the exact GEN1 owner. Availability cannot
    # arm it; it records the actual ACM standby/ACC states, matching native.
    if self.base_gen1 and self.CP.alternativeExperience == 32:
      ret.cruiseState.available = acm_feature_status in (0, 1)
      ret.accFaulted |= acm_feature_status >= 4
      ret.steerFaultTemporary |= self.toi_fault or self.toi_unavailable
      ret.steerFaultPermanent = self.eac_status == 4
      # UP_1 is the same factual cancel request emitted by riviancan. Do not
      # invent MAIN/LKAS or SET/RES events from availability/cruise changes.
      stalk_toggle = bool(self.CP.safetyConfigs[0].safetyParam & RivianSafetyFlags.AOL_STALK_TOGGLE)
      cancel = cp.vl["VDM_AdasSts"]["VDM_UserAdasRequest"] == 1
      events = []
      if stalk_toggle:
        # Report the stalk exactly as the Extreme harness does (rivian_stock_aol.h mirrors its latch):
        # half-up as LKAS and full-up as altButton2 with ACC off, and half-up as cancel only while it is
        # cancelling ACC. A cancel press with ACC off read as a disengagement and dropped AOL
        # (R1S route 00000003--0c0e50023e).
        cancel = cancel and (self.cancel_request or ret.cruiseState.enabled or self.prev_cruise_enabled)
        events.extend(self.longitudinal_state.update_stalk_controls(ret, can_parsers, self.stalk_controls_enabled))
      self.prev_cruise_enabled = ret.cruiseState.enabled
      if cancel != self.cancel_request:
        events.append(structs.CarState.ButtonEvent(type=structs.CarState.ButtonEvent.Type.cancel, pressed=cancel))
      self.cancel_request = cancel
      if events:
        ret.buttonEvents = events

    # Extreme harness: park-assist bridge buttons, set speed and blind spot, plus
    # the stalk detents when AOL or the half-up stalk preference owns them.
    if self.harness:
      self.longitudinal_state.update(ret, can_parsers, self.stalk_controls_enabled)
    if self.dashboard_limit is not None:
      self.update_dashboard_limit(cp_adas, ret.vEgo)

    # Messages needed by carcontroller
    self.acm_lka_hba_cmd = copy.copy(cp_cam.vl["ACM_lkaHbaCmd"])
    if not (self.CP.flags & RivianFlags.GEN2):
      self.sccm_wheel_touch = copy.copy(cp.vl["SCCM_WheelTouch"])
    # This message can lag and send two messages at once, make sure we forward all of them
    adas_status_msgs = cp.vl_all["VDM_AdasSts"]
    self.vdm_adas_status = [dict(zip(adas_status_msgs, vals, strict=True)) for vals in zip(*adas_status_msgs.values(), strict=True)]

    return ret

  def update_dashboard_limit(self, cp_adas, v_ego: float = 0.0) -> None:
    tracker = self.dashboard_limit
    if tracker is None:
      return
    timestamp, expiry = parser_expiry(cp_adas, "ACM_tsrCmd", "ACM_tsrSpdDisClsMain")
    if timestamp > tracker.observation.observed_ns:
      tsr = cp_adas.vl["ACM_tsrCmd"]
      code = int(tsr["ACM_tsrSpdDisClsMain"])
      status, speed_mps = rivian_sign(code, int(tsr["ACM_tsrStatus"]), cp_adas.vl["Cluster"]["Cluster_Unit"] == 0)
      status, speed_mps = self._hold_sign(timestamp, code, status, speed_mps, v_ego)
      tracker.update(timestamp, status, speed_mps, valid_until_ns=expiry)

  def _hold_sign(self, timestamp: int, code: int, status, speed_mps: float, v_ego: float):
    """Keep the last recognized sign after the ACM stops reporting it.

    ACM_tsrCmd reports a sign for ~20 s, then 0 (no recognition), while other cars'
    dashboards keep showing the limit. SLC follows the source with the newest number
    and hands nothing over when it goes quiet, so on 2026-12-16 (route 00000082) the
    sign dropped out and SLC had no limit, or a later map number took over. Hold the
    sign (same number, so SLC never sees it as new) until another sign, an
    end-of-restriction (253), a TSR fault, or SIGN_HOLD_M of travel.
    """
    if self._sign_hold_ns and timestamp > self._sign_hold_ns and math.isfinite(v_ego) and v_ego > 0:
      self._sign_hold_m += v_ego * (timestamp - self._sign_hold_ns) * 1e-9
    self._sign_hold_ns = timestamp
    if status == DashboardStatus.VALID:
      self._sign_hold_mps, self._sign_hold_m = speed_mps, 0.0
      return status, speed_mps
    if status == DashboardStatus.ABSENT and code == 0 and self._sign_hold_mps > 0 and self._sign_hold_m < SIGN_HOLD_M:
      return DashboardStatus.VALID, self._sign_hold_mps
    if status != DashboardStatus.UNKNOWN or self._sign_hold_m >= SIGN_HOLD_M:
      self._sign_hold_mps = 0.0
    return status, speed_mps

  def set_cruise_speed(self, speed: float) -> float:
    return self.longitudinal_state.set_cruise_speed(speed)

  @staticmethod
  def get_can_parsers(CP):
    parsers = {
      Bus.pt: CANParser(DBC[CP.carFingerprint][Bus.pt], [], 0),
      # TSR is optional evidence: nan never lets a missing sign frame affect canValid.
      Bus.adas: CANParser(DBC[CP.carFingerprint][Bus.pt],
                          [("ACM_tsrCmd", math.nan)] if CP.flags & RivianFlags.LONGITUDINAL_HARNESS else [], 1),
      Bus.cam: CANParser(DBC[CP.carFingerprint][Bus.pt], [], 2),
    }
    if CP.flags & RivianFlags.LONGITUDINAL_HARNESS:
      parsers[Bus.alt] = CANParser(DBC[CP.carFingerprint][Bus.alt], [], 1)
    return parsers
