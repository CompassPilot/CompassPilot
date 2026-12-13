#pragma once

// A normal stock engagement grants one GEN1 torque session. Standby is
// availability only; host requests cannot manufacture a physical grant.
// With the stalk toggle configured the latch follows the Extreme harness
// (rivian_harness_aol.h), with no pedal condition so it works from a stop on
// the brake and on the move on the accelerator (one-pedal driving):
// - an ACC engagement in Drive arms it;
// - a half-up press and release (VDM_UserAdasRequest 0 -> 1 -> 0, never
//   full-up) made in Drive with ACC in standby arms it (the host turns AOL off
//   with the same gesture by withdrawing its request);
// - a full-up press with ACC not engaged disarms it once the host stops
//   requesting steering (at most RIVIAN_AOL_STALK_OFF_MAX_US), so in-flight
//   torque frames are not blocked;
// - leaving Drive disarms it.
// It only allows steering while rivian_aol_permission() sees Drive, ACC
// available and EPS/TOI healthy, and every existing disarm still clears it
// (EPS shutdown, ACC unavailable, RX/heartbeat loss).
#define RIVIAN_AOL_STALK_OFF_MAX_US 200000U
static bool rivian_aol_enabled = false;
static bool rivian_aol_stalk_toggle = false;
static bool rivian_aol_stalk_press = false;
static bool rivian_aol_stalk_off_pending = false;
static uint32_t rivian_aol_stalk_off_ts = 0U;
static uint8_t rivian_aol_prev_user_request = 0U;
static bool rivian_aol_longitudinal = false;
static bool rivian_aol_token = false;
static bool rivian_aol_session = false;
static bool rivian_aol_requested = false;
static bool rivian_aol_pending = false;
static bool rivian_aol_drive = false;
static bool rivian_aol_eps_ok = false;
static bool rivian_aol_toi_ok = false;
static uint8_t rivian_aol_feature = 0U;
static uint32_t rivian_aol_grant_ts = 0U;

static void rivian_aol_clear(void) {
  rivian_aol_stalk_off_pending = false;
  rivian_aol_token = false;
  rivian_aol_pending = false;
  rivian_aol_session = false;
}

static void rivian_aol_reset(void) {
  rivian_aol_clear();
  rivian_aol_enabled = false;
  rivian_aol_longitudinal = false;
  rivian_aol_requested = false;
  rivian_aol_drive = false;
  rivian_aol_eps_ok = false;
  rivian_aol_toi_ok = false;
  rivian_aol_feature = 0U;
  rivian_aol_grant_ts = 0U;
  rivian_aol_stalk_toggle = false;
  rivian_aol_stalk_press = false;
  rivian_aol_prev_user_request = 0U;
}

static bool rivian_aol_physical_gates(void) {
  return rivian_aol_drive && !brake_pressed && !gas_pressed && rivian_aol_eps_ok && rivian_aol_toi_ok;
}

static void rivian_aol_request(uint8_t mask) {
  rivian_aol_requested |= mask != 0U;
}

static uint8_t rivian_aol_request_mask(void) {
  const uint32_t now = microsecond_timer_get();
  const uint32_t grant_age = safety_get_ts_elapsed(now, rivian_aol_grant_ts);
  const bool request_expired = rivian_aol_requested &&
    (safety_get_ts_elapsed(now, aol_host_request_ts) > AOL_HOST_REQUEST_TIMEOUT_US);
  const bool pending_expired = rivian_aol_pending && (grant_age > AOL_HOST_REQUEST_TIMEOUT_US);
  uint8_t request = 0U;
  if (relay_malfunction || safety_rx_checks_invalid || !aol_rx_healthy() || request_expired || pending_expired ||
      (rivian_aol_session && !heartbeat_engaged)) {
    rivian_aol_clear();
  } else if (heartbeat_engaged) {
    // Pending activation needs a strictly later host request, inside the
    // original physical grant deadline. Neither observation renews that grant.
    const bool joined = !rivian_aol_pending || ((aol_host_axis_mask != 0U) &&
      (safety_get_ts_elapsed(now, aol_host_request_ts) < grant_age));
    if (joined) {
      rivian_aol_pending = false;
      rivian_aol_session = rivian_aol_token;
      request = aol_host_axis_mask;
    }
  } else {
  }
  return request;
}

static uint8_t rivian_aol_permission(void) {
  // A driver's full-up AOL-off completes once the host withdraws its steering
  // request, or after RIVIAN_AOL_STALK_OFF_MAX_US at most.
  if (rivian_aol_stalk_off_pending && (((aol_host_axis_mask & 1U) == 0U) ||
      (safety_get_ts_elapsed(microsecond_timer_get(), rivian_aol_stalk_off_ts) > RIVIAN_AOL_STALK_OFF_MAX_US))) {
    rivian_aol_clear();
  }
  const uint8_t request = rivian_aol_request_mask();
  uint8_t permission = 0U;
  if (acc_main_on && rivian_aol_drive && rivian_aol_eps_ok && rivian_aol_toi_ok) {
    if (rivian_aol_token && !rivian_aol_pending) {
      permission = request & 1U;
    }
    if (rivian_aol_longitudinal && controls_allowed && !brake_pressed && !gas_pressed) {
      permission |= request & 2U;
    }
  }
  return permission;
}

static void rivian_aol_observe(const CANPacket_t *msg) {
  if (rivian_aol_enabled) {
    if (msg_matches(msg, 0x150U, 0U)) {
      const uint8_t gear = msg->data[2] & 0xFU;
      rivian_aol_drive = gear == 4U;
      if ((gear == 0U) || (gear == 1U) || (rivian_aol_stalk_toggle && !rivian_aol_drive)) {
        rivian_aol_clear();
      }
    }
    if (msg_matches(msg, 0x380U, 0U)) {
      rivian_aol_toi_ok = (msg->data[4] & 0x28U) == 0U;
    }
    if (msg_matches(msg, 0x390U, 0U)) {
      const uint8_t state = (msg->data[4] >> 1U) & 7U;
      const uint8_t error = msg->data[4] >> 4U;
      rivian_aol_eps_ok = (error == 0U) && (state <= 3U);
      if (state == 4U) {
        rivian_aol_clear();
      }
    }
    if (msg_matches(msg, 0x100U, 2U)) {
      const uint8_t feature = msg->data[2] >> 5U;
      if ((feature == 1U) && (rivian_aol_feature != 1U)) {
        if (rivian_aol_stalk_toggle) {
          // Harness-like: any ACC engagement in Drive arms the latch, pedal held or not.
          if (rivian_aol_drive) {
            rivian_aol_stalk_off_pending = false;
            rivian_aol_token = true;
            rivian_aol_pending = false;
          }
        } else if (controls_allowed && rivian_aol_physical_gates()) {
          rivian_aol_token = true;
          rivian_aol_pending = true;
          rivian_aol_grant_ts = microsecond_timer_get();
        } else {
        }
      }
      rivian_aol_feature = feature;
      acc_main_on = (feature == 0U) || (feature == 1U);
      if (!acc_main_on) {
        rivian_aol_clear();
      }
    }
    if (rivian_aol_stalk_toggle && msg_matches(msg, 0x162U, 0U)) {
      const uint8_t user_request = msg->data[7] & 0x7U;
      if ((user_request == 1U) && (rivian_aol_prev_user_request == 0U)) {
        // Only a press made with ACC in standby: with ACC engaged UP_1 is the driver cancelling ACC.
        rivian_aol_stalk_press = rivian_aol_feature == 0U;
      } else if ((user_request == 0U) && (rivian_aol_prev_user_request == 1U)) {
        if (rivian_aol_stalk_press && !rivian_aol_token && (rivian_aol_feature == 0U) && rivian_aol_drive) {
          rivian_aol_token = true;
          rivian_aol_pending = false;
        }
        rivian_aol_stalk_press = false;
      } else if (user_request != 1U) {
        // Full-up (UP_2) or anything unexpected abandons the press.
        rivian_aol_stalk_press = false;
      } else {
      }
      // Full-up with ACC engaged is the driver cancelling ACC; with ACC off it turns AOL off.
      if ((user_request == 2U) && (rivian_aol_prev_user_request != 2U) && (rivian_aol_feature != 1U) &&
          rivian_aol_token && !rivian_aol_stalk_off_pending) {
        rivian_aol_stalk_off_pending = true;
        rivian_aol_stalk_off_ts = microsecond_timer_get();
      }
      rivian_aol_prev_user_request = user_request;
    }
  }
}
