"""modeld's hooks for Parallax Driving (Rivian-FSD). Everything modeld.py needs, so its own changes stay a few lines.

  arm(params, chestnut, demo)          at modeld's start, before it chooses its models. None unless every condition of
                                       parallax_gate holds and the head loads; then modeld leaves the Chestnut to Parallax
                                       and loads its normal small model.
  Armed.start(cam_w, cam_h)            after the cameras connect: starts the Big process (it loads beside modeld's own
                                       model; the StarPilot model drives until it is ready and the head has warmed up)
  ModeldParallax                       the per-frame calls: calibration, start_frame, wait_hook, publish / skip, unpublished

With the toggle off arm() returns after one param read and modeld runs unchanged.
"""
import math

import numpy as np

from openpilot.starpilot.car.rivian.fsd import parallax_gate
from openpilot.starpilot.car.rivian.fsd.parallax_drive import Frame, ParallaxDrive, cut_side, load_head
from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason

DT_MDL = 0.05
# parallax-v3 modeld: LAT_SMOOTH_SECONDS = 0, LONG_SMOOTH_SECONDS = 0.3, plus the frame delay and half a frame
BIG_LAT_SMOOTH, BIG_LONG_SMOOTH = 0.0, 0.3
LANE_CHANGE_DESIRES = (3, 4)   # log.Desire.laneChangeLeft, laneChangeRight
DESIRE_LEN = 8
CAMERA_SYNC_NS = 10_000_000


def sources_current(sm) -> bool:
  """carState and controlsState are arriving and valid.

  parallax-v3 asks sm.all_checks() for this, on a SubMaster it builds with frequency=MODEL_RUN_FREQ. StarPilot's modeld builds
  its SubMaster without one, so its frequency check expects these 100 Hz messages at 40 Hz or more while modeld samples them
  once per 20 Hz camera frame: all_checks() is then never true here and the head would never start (the first drive, route
  00000098, stayed in warm-up for that reason). Alive (a message within 0.1 s) and valid are the parts that apply."""
  services = ['carState', 'controlsState']
  return bool(sm.all_alive(services) and sm.all_valid(services))


class Armed:
  """Parallax may run this drive: the head is loaded. start() launches the Big process once the camera size is known."""

  def __init__(self, cp, runner, log):
    self.cp, self.runner, self.log = cp, runner, log

  def start(self, cam_w: int, cam_h: int, *, demo: bool = False, big=None, model_path=parallax_gate.MODEL_PATH):
    """A ModeldParallax, or None when the Big process cannot be started (modeld then drives its normal model)."""
    try:
      if big is None:
        from openpilot.starpilot.car.rivian.fsd.parallax_big import BigClient
        big = BigClient(model_path, cam_w, cam_h, power_wait=not demo)
    except Exception:
      self.log.exception('Parallax: the Big process did not start; the StarPilot model drives')
      return None
    self.log.warning(f"Parallax: armed with head {self.runner.heads.name}, Big process loading on {getattr(big, 'placed', 'its default core')}")
    return ModeldParallax(ParallaxDrive(big, self.runner, log=self.log), self.cp)


def arm(params, chestnut: bool, *, demo: bool = False, log=None, cp=None, head_dir=parallax_gate.HEAD_DIR,
        model_path=parallax_gate.MODEL_PATH):
  """None (modeld runs exactly as without Parallax) unless the toggle is on, the car is the R1T with the angle harness, a
  Chestnut is there, the tapped Big graph is on the device with its SHA-256 and the head weights load."""
  try:
    if not params.get_bool(parallax_gate.KEY):
      return None
  except Exception:
    return None
  if log is None:
    from openpilot.common.swaglog import cloudlog as log
  try:
    if cp is None:
      if demo:
        return None
      from opendbc.car.structs import car
      import openpilot.cereal.messaging as messaging
      cp = messaging.log_from_bytes(params.get('CarParams', block=True), car.CarParams)
    decision = parallax_gate.decide(cp, True, chestnut, model_path=model_path)
    if not decision.armed:
      if parallax_gate.applies(cp):
        log.warning(f'Parallax: not armed ({decision.note}); the StarPilot model drives')
      return None
    parallax_gate.verify_model(model_path)   # hashes the file only the first time, or after it changed
    return Armed(cp, load_head(head_dir), log)
  except Exception:
    log.exception('Parallax: not armed; the StarPilot model drives')
    return None


class ModeldParallax:
  """Nothing here raises into modeld: a hook that fails switches the head off for the rest of the drive, and modeld goes
  on publishing its own model's action. (A modeld that dies restarts with the toggle still on.)"""

  def __init__(self, drive: ParallaxDrive, cp):
    self.drive = drive
    self.long_delay = float(cp.longitudinalActuatorDelay)
    self.rpy = None
    self.strips = None
    self.cameras_match = False
    self.model_action = None

  def _failed(self, where: str) -> None:
    try:
      if self.drive.log is not None:
        self.drive.log.exception(f'Parallax: modeld hook {where} failed')
      self.drive.disable(Reason.EXCEPTION, where)
    except Exception:
      pass

  def calibration(self, rpy, wide_intrinsics) -> None:
    """modeld's calibration update: the side strips are cut for this calibration from the wide camera."""
    try:
      self.rpy = rpy
      if wide_intrinsics is not None and self.strips is None:
        from openpilot.selfdrive.modeld.parallax.vision.side import SideStrips
        self.strips = SideStrips(wide_intrinsics)
    except Exception:
      self.strips = None   # the head runs without its side view

  def start_frame(self, sm, meta_main, meta_extra, buf_main, buf_extra, tfm_main, tfm_extra, *, paired: bool, calibrated: bool,
                  received: float, lane_desire: int, traffic_convention, dropped_frames: int = 0) -> None:
    """Before modeld's own model runs. lane_desire: DesireHelper.desire (Big gets lane changes only, never a turn desire or
    its re-sent pulse: the head reads the blinkers itself)."""
    try:
      self._start_frame(sm, meta_main, meta_extra, buf_main, buf_extra, tfm_main, tfm_extra, paired, calibrated, received,
                        lane_desire, traffic_convention, dropped_frames)
    except Exception:
      self._failed('start_frame')

  def _start_frame(self, sm, meta_main, meta_extra, buf_main, buf_extra, tfm_main, tfm_extra, paired, calibrated, received,
                   lane_desire, traffic_convention, dropped_frames) -> None:
    car_state, controls = sm['carState'], sm['controlsState']
    self.cameras_match = bool(paired and abs(meta_main.timestamp_sof - meta_extra.timestamp_sof) <= CAMERA_SYNC_NS)
    valid = bool(self.cameras_match and calibrated and sources_current(sm) and
                 math.isfinite(controls.curvature) and math.isfinite(car_state.vEgo))
    frame = Frame(int(meta_main.frame_id), int(meta_main.timestamp_eof), float(car_state.vEgo), float(controls.curvature),
                  bool(car_state.leftBlinker), bool(car_state.rightBlinker), bool(car_state.leftBlindspot),
                  bool(car_state.rightBlindspot), bool(sm['driverMonitoringState'].isRHD), valid)
    desire = np.zeros(DESIRE_LEN, dtype=np.float32)
    if int(lane_desire) in LANE_CHANGE_DESIRES:
      desire[int(lane_desire)] = 1
    delay = DT_MDL + DT_MDL / 2
    action_t = np.array([sm['lateralDelay'].lateralDelay + BIG_LAT_SMOOTH + delay, self.long_delay + BIG_LONG_SMOOTH + delay],
                        dtype=np.float32)
    self.drive.start_frame(frame, received, buf_main.data, buf_extra.data, np.stack([tfm_main, tfm_extra]), desire,
                           np.asarray(traffic_convention, dtype=np.float32), action_t, dropped_frames)

  def wait_hook(self, after_enqueue, buf_extra):
    """modeld's after_enqueue callback with the head's work added: it runs while modeld's own model is on the GPU."""
    side = None
    if self.strips is not None and self.rpy is not None and self.cameras_match:
      strips, rpy = self.strips, self.rpy
      side = lambda: cut_side(strips, rpy, buf_extra)  # noqa: E731

    def hook():
      if after_enqueue is not None:
        after_enqueue()
      try:
        self.drive.in_wait(side)
      except Exception:
        self._failed('in_wait')
    return hook

  def publish(self, model_v2):
    """A frame modeld publishes: finish the head's frame and, when the head drives, put its command in modelV2.action.
    Returns the parallax_wire.Status for this frame's laneChangeAssistWire payload."""
    action = model_v2.action
    self.model_action = (float(action.desiredCurvature), float(action.desiredAcceleration), bool(action.shouldStop))
    try:
      self.drive.finish()
      status = self.drive.status(action)
      command = self.drive.command()
      if command is not None:
        action.desiredCurvature = float(command['desiredCurvature'])
        action.desiredAcceleration = float(command['desiredAcceleration'])
        action.shouldStop = bool(command['shouldStop'])
      return status
    except Exception:
      self._failed('publish')
      self._restore(action)
      try:
        return self.drive.status(action)   # disabled: the StarPilot model's action, and why
      except Exception:
        return None

  def _restore(self, action) -> None:
    if self.model_action is not None:
      action.desiredCurvature, action.desiredAcceleration, action.shouldStop = self.model_action

  def unpublished(self, model_v2) -> None:
    """The status could not be encoded: this frame carries the StarPilot model's action again."""
    self._restore(model_v2.action)
    try:
      self.drive.unpublished()
    except Exception:
      self._failed('unpublished')

  def skip(self) -> None:
    """A frame modeld does not publish: the head still finishes it, so its context stays in step."""
    try:
      self.drive.finish()
    except Exception:
      self._failed('skip')
