"""modeld's hooks for Parallax Driving (Rivian-FSD). Everything modeld.py needs, so its own changes stay a few lines.

  arm(params, chestnut, demo)          at modeld's start, before it chooses its models. None unless every condition of
                                       parallax_gate holds and the head loads; then modeld leaves the Chestnut to Parallax
                                       and loads its normal small model.
  Armed.start(cam_w, cam_h)            after the cameras connect: starts the Big process (it loads while modeld's small
                                       model drives)
  ModeldParallax                       standby (once, before modeld goes realtime), then per frame: start_frame, driving,
                                       calibration, wait_hook, publish / skip, unpublished
  BigModel                             what modeld holds as its `model` while the tapped Big drives

With the toggle off arm() returns after one param read and modeld runs unchanged.

How Big becomes modeld's driving model is the way a Chestnut model is one: `model` is an object with run(), chestnut = True
(so modelV2.big is set and a run() that raises takes modeld's own "big model failed, fall back to small" path) and modeld's
get_action_from_model. driving() swaps it in on the frame Big takes over; nothing swaps it out but modeld's fallback.
"""
import math

import numpy as np

from openpilot.starpilot.car.rivian.fsd import parallax_gate
from openpilot.starpilot.car.rivian.fsd.parallax_drive import DRIVE, Frame, ParallaxDrive, cut_side, load_head
from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason
from openpilot.starpilot.car.rivian.smoothing import maximum as crawl_smooth_maximum, seconds as crawl_smooth_seconds

DT_MDL = 0.05
# parallax-v3 modeld: LAT_SMOOTH_SECONDS = 0, LONG_SMOOTH_SECONDS = 0.3, plus the frame delay and half a frame
BIG_LAT_SMOOTH, BIG_LONG_SMOOTH = 0.0, 0.3
LANE_CHANGE_DESIRES = (3, 4)   # log.Desire.laneChangeLeft, laneChangeRight
DESIRE_LEN = 8
CAMERA_SYNC_NS = 10_000_000


def crawl_smoothed(curvature: float, previous: float | None, speed: float, maximum: float) -> float:
  """The head's curvature through the R1T's crawl-speed filter, as modeld's filter_action gives any model's action.

  starpilot/car/rivian/smoothing.py: a first-order filter from the curvature the frame before published, 0.4 s at 2 m/s
  and below, fading to none at 8 m/s; not applied at a standstill (0.3 m/s and below). parallax-v3 sends the head's command
  with no smoother, which its Model Y takes. On the R1T's angle steering the first drive the head steered (route 000000a2)
  showed why StarPilot filters here: below 11 mph the head's command stepped 6 to 9 degrees of steering wheel from one
  frame to the next and changed direction 4 to 6 times a second, the wheel followed 0.15 s behind and the head answered the
  wheel's own motion (Big's own action on the same frames: under 2 degrees, under one change a second). Above 8 m/s the
  head's command is published as it is."""
  tau = crawl_smooth_seconds(speed, maximum)
  if previous is None or not math.isfinite(previous) or not (tau > 0. and speed > .3):
    return curvature
  alpha = 1. - math.exp(-DT_MDL / tau)
  return alpha * curvature + (1. - alpha) * previous


def sources_current(sm) -> bool:
  """carState and controlsState are arriving and valid.

  parallax-v3 asks sm.all_checks() for this, on a SubMaster it builds with frequency=MODEL_RUN_FREQ. StarPilot's modeld builds
  its SubMaster without one, so its frequency check expects these 100 Hz messages at 40 Hz or more while modeld samples them
  once per 20 Hz camera frame: all_checks() is then never true here and the head would never start (the first drive, route
  00000098, stayed in warm-up for that reason). Alive (a message within 0.1 s) and valid are the parts that apply."""
  services = ['carState', 'controlsState']
  return bool(sm.all_alive(services) and sm.all_valid(services))


def small_history_reset(small):
  """Empties the small model's history in place, prepared now for the frame Big takes over: StarPilot's own reset of its
  catalog small model (the one Jetlink hands back to the small model with). None for a model it does not know."""
  from openpilot.starpilot.models import jetlink_adapter
  return jetlink_adapter.adapter().small_reset(small)


class BigModel:
  """modeld's `model` while the tapped Big drives: what modeld reads of a ModelState.

  chestnut            modelV2.big, and modeld's own fallback to the small model when run() raises
  stock_action        its outputs hold comma's 'action' (curvature * v^2, acceleration), as modeld's own ModelState's: the
                      creep-speed turn correction applies to it
  npy                 no 'desire' input modeld may fill: Big gets lane changes only (start_frame), so modeld's navigation
                      turn and the Rivian turn pulse see a model without turn desires
  run()               the frame is already with Big (start_frame): modeld's work for the wait, then the wait for the row
  """
  chestnut = True
  stock_action = True
  vision_input_names = ('img', 'big_img')
  lat_delay = 0.
  frame_drop_ratio = 0.

  def __init__(self, drive: ParallaxDrive, action_from_model):
    self.drive = drive
    self.npy: dict = {}
    self.get_action_from_model = action_from_model   # modeld.get_action_from_model: Big's own action, smoothed as any model's

  def run(self, bufs, transforms, inputs, after_enqueue=None):
    return self.drive.run_big(after_enqueue)


class Armed:
  """Parallax may run this drive: the head is loaded. start() launches the Big process once the camera size is known."""

  def __init__(self, cp, runner, log):
    self.cp, self.runner, self.log = cp, runner, log

  def start(self, cam_w: int, cam_h: int, *, demo: bool = False, big=None, model_path=parallax_gate.MODEL_PATH, prewarm=None):
    """A ModeldParallax, or None when the Big process cannot be started (modeld then drives its normal model)."""
    try:
      if big is None:
        from openpilot.starpilot.car.rivian.fsd.parallax_big import BigClient
        big = BigClient(model_path, cam_w, cam_h, power_wait=not demo)
    except Exception:
      self.log.exception('Parallax: the Big process did not start; the StarPilot model drives')
      return None
    self.log.warning(f"Parallax: armed with head {self.runner.heads.name}, Big process loading on {getattr(big, 'placed', 'its default core')}")
    return ModeldParallax(ParallaxDrive(big, self.runner, log=self.log, **({} if prewarm is None else {'prewarm': prewarm})), self.cp)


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
  """Nothing here raises into modeld: a hook that fails ends Parallax for the rest of the drive. (A modeld that dies
  restarts with the toggle still on.) The one thing that raises is BigModel.run(), which is how modeld learns that its
  big model failed."""

  def __init__(self, drive: ParallaxDrive, cp):
    self.drive = drive
    self.long_delay = float(cp.longitudinalActuatorDelay)
    self.rpy = None
    self.strips = None
    self.cameras_match = False
    self.model_action = None
    self.crawl_maximum = crawl_smooth_maximum(cp)   # 0.4 s on the R1T's angle harness: the car Parallax arms on
    self.published_curvature: float | None = None   # modelV2.action.desiredCurvature of the frame before, whoever drove it
    self.big_model: BigModel | None = None
    self.receipt = None
    self.variant = None

  def standby(self, model, small_model, action_from_model, receipt=None, *, reset=None) -> None:
    """Once, when modeld has loaded its models and before it goes realtime. model: what modeld drives with (its small
    model); action_from_model: modeld.get_action_from_model; receipt: modeld's ModelReceiptOwner. Prepares the small model
    to stand by with an empty history. If that cannot be done Parallax ends here and modeld drives as without it."""
    try:
      if small_model is None or model is not small_model:
        raise ValueError('modeld does not drive its small model')
      prepared = small_history_reset(small_model) if reset is None else reset
      if prepared is None:
        raise ValueError(f'no in-place history reset for a {type(small_model).__name__}')
      from openpilot.starpilot.models.status import ModelVariant
      self.variant = ModelVariant.CHESTNUT
      self.receipt = receipt
      self.big_model = BigModel(self.drive, action_from_model)
      self.drive.reset_small = prepared
    except Exception as e:
      self._failed('standby', Reason.LOAD_FAILED, f'the small model cannot stand by: {type(e).__name__}: {e}')

  def driving(self, model):
    """Per frame, straight after start_frame: the model modeld runs this frame. On the frame Big takes over that is the
    BigModel; modeld's load receipt is retired then, as at a Jetlink hand-over: what drives is not a catalog model, so
    no catalog identity is claimed for it (modeld's own fallback writes the small model's again)."""
    try:
      if self.big_model is not None and model is not self.big_model and self.drive.phase == DRIVE:
        if self.receipt is not None:
          self.receipt.loaded(None, self.variant)
        return self.big_model
    except Exception:
      self._failed('driving')
    return model

  def _failed(self, where: str, reason: Reason = Reason.EXCEPTION, note: str = '') -> None:
    try:
      if self.drive.log is not None:
        self.drive.log.exception(f'Parallax: modeld hook {where} failed')
      self.drive.disable(reason, note or where)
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
    """First thing in modeld's frame. lane_desire: DesireHelper.desire (Big gets lane changes only, never a turn desire or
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
    """modeld's after_enqueue callback with the head's work added: it runs while Big works on the frame (and does
    nothing more than after_enqueue while the small model drives)."""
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
    """A frame modeld publishes: finish the head's frame and, when the head drives, put its command in modelV2.action
    (which holds the driving model's own action: the small model's, or Big's while Big drives), its curvature through the
    R1T's crawl-speed filter (crawl_smoothed) from the curvature the frame before published. Returns the
    parallax_wire.Status for this frame's laneChangeAssistWire payload."""
    action = model_v2.action
    self.model_action = (float(action.desiredCurvature), float(action.desiredAcceleration), bool(action.shouldStop))
    previous, self.published_curvature = self.published_curvature, self.model_action[0]
    try:
      self.drive.finish()
      status = self.drive.status(action)   # the head's own command, unfiltered, is what the status records
      command = self.drive.command()
      if command is not None:
        frame = self.drive.frame
        speed = max(0., float(frame.v_ego)) if frame is not None else 0.   # modeld's v_ego of this frame
        curvature = crawl_smoothed(float(command['desiredCurvature']), previous, speed, self.crawl_maximum)
        action.desiredCurvature = curvature
        action.desiredAcceleration = float(command['desiredAcceleration'])
        action.shouldStop = bool(command['shouldStop'])
        self.published_curvature = curvature
      return status
    except Exception:
      self._failed('publish')
      self._restore(action)
      try:
        return self.drive.status(action)   # off: the model's own action, and why
      except Exception:
        return None

  def _restore(self, action) -> None:
    if self.model_action is not None:
      action.desiredCurvature, action.desiredAcceleration, action.shouldStop = self.model_action
      self.published_curvature = self.model_action[0]

  def unpublished(self, model_v2) -> None:
    """The status could not be encoded: this frame carries the model's own action again."""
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
