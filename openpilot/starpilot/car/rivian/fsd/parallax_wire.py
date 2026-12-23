"""Per-frame Parallax state (Rivian-FSD), from modeld to controlsd, plannerd, selfdrived and the logs.

modeld publishes modelV2.action as always: the head's command while the head drives, else the driving model's own action.
Which of the two a frame carries, and why, is this status. It rides on modeld's own per-frame payload (laneChangeAssistWire,
custom.AolAxisState.LaneChangeStatusWire.parallax) because the fork has no free reserved Event slot left; cars and drives
without the RivianParallaxDrive toggle never set it.

The driving model (modelV2.big says which):
  LOADING    the StarPilot small model: the tapped Big loads and fills its history
  WARMUP     the tapped Big, with its own action: the head has no command yet
  ACTIVE     the tapped Big, with the head's command (drives)
  FALLBACK   the tapped Big, with its own action: the head gave up a command it had (reason)
  DISABLED   the StarPilot small model for the rest of the drive (reason)
The model* fields are the driving model's own action of the frame, whichever model that is.

Readers use Link: it keeps the status of the last few model frames by frame id, so a process that holds modelV2 of frame N
asks for the status of exactly that frame. Without a status for the frame the answer is "the head does not drive", which
leaves every reader on today's behaviour. modeld sends a frame's status before its modelV2.
"""
from collections import OrderedDict
from dataclasses import dataclass
from enum import IntEnum
import math
import struct

SERVICE = 'laneChangeAssistWire'
VERSION = 1
MAX_BYTES = 512   # the carrier's own bound (lane_change_status_wire.MAX_BYTES)
MAX_WORDS = (MAX_BYTES - 8) // 8
NAME_MAX = 24
PROBS_MAX = 8
RECORDS = 8       # model frames a Link remembers (0.4 s)


class State(IntEnum):
  OFF = 0
  LOADING = 1
  WARMUP = 2
  ACTIVE = 3
  FALLBACK = 4
  DISABLED = 5


class Reason(IntEnum):
  NONE = 0
  MODEL_FILE = 1
  HEAD_WEIGHTS = 2
  LOAD_FAILED = 3
  WORKER_DIED = 4
  EXCEPTION = 5
  NON_FINITE = 6
  TIMING = 7
  INPUTS = 8
  PERSISTENT = 9
  UNPUBLISHED = 10


REASON_TEXT = {
  Reason.NONE: '',
  Reason.MODEL_FILE: 'model file missing or changed',
  Reason.HEAD_WEIGHTS: 'head weights invalid',
  Reason.LOAD_FAILED: 'model did not load',      # also: it loaded and could not be made the driving model
  Reason.WORKER_DIED: 'model process stopped',   # dead, hung or answering for the wrong frame
  Reason.EXCEPTION: 'head error',
  Reason.NON_FINITE: 'invalid model output',
  Reason.TIMING: 'model too slow',
  Reason.INPUTS: 'inputs missing',
  Reason.PERSISTENT: 'too many failures',
  Reason.UNPUBLISHED: 'status not published',
}


@dataclass(frozen=True)
class Status:
  state: State = State.OFF
  reason: Reason = Reason.NONE
  drives: bool = False
  head_name: str = ''
  head_valid: bool = False
  head_curvature: float = 0.
  head_acceleration: float = 0.
  head_should_stop: bool = False
  model_curvature: float = 0.
  model_acceleration: float = 0.
  model_should_stop: bool = False
  request_t: tuple = ()
  left_blinker_probs: tuple = ()
  right_blinker_probs: tuple = ()
  big_millis: float = 0.
  incidents: int = 0


def _finite(*values) -> bool:
  return all(isinstance(v, (int, float)) and math.isfinite(v) for v in values)


def _valid(status: Status) -> bool:
  lists = (status.request_t, status.left_blinker_probs, status.right_blinker_probs)
  return (type(status.state) is State and type(status.reason) is Reason and type(status.drives) is bool and
          type(status.head_valid) is bool and type(status.head_name) is str and len(status.head_name.encode('utf-8')) <= NAME_MAX and
          _finite(status.head_curvature, status.head_acceleration, status.model_curvature, status.model_acceleration,
                  status.big_millis) and
          all(len(row) <= PROBS_MAX and _finite(*row) for row in lists) and
          len(status.left_blinker_probs) == len(status.right_blinker_probs) and
          len(status.left_blinker_probs) in (0, len(status.request_t)) and
          0 <= status.incidents < 2**16 and
          # the head's command is published only as a finite one from an active head
          (not status.drives or (status.head_valid and status.state == State.ACTIVE)))


def fill(builder, status: Status) -> None:
  """Write a status into a LaneChangeStatusWire.parallax builder. Raises ValueError for one that must not be published."""
  if not isinstance(status, Status) or not _valid(status):
    raise ValueError('invalid Parallax status')
  builder.version = VERSION
  builder.state, builder.reason = int(status.state), int(status.reason)
  builder.drives, builder.headName = status.drives, status.head_name
  builder.headValid = status.head_valid
  builder.headCurvature, builder.headAcceleration = float(status.head_curvature), float(status.head_acceleration)
  builder.headShouldStop = bool(status.head_should_stop)
  builder.modelCurvature, builder.modelAcceleration = float(status.model_curvature), float(status.model_acceleration)
  builder.modelShouldStop = bool(status.model_should_stop)
  if status.request_t:
    builder.requestT = [float(v) for v in status.request_t]
    builder.leftBlinkerProbs = [float(v) for v in status.left_blinker_probs]
    builder.rightBlinkerProbs = [float(v) for v in status.right_blinker_probs]
  builder.bigMillis = float(status.big_millis)
  builder.incidents = int(status.incidents)


def decode(raw_value) -> tuple[int, int, Status] | None:
  """(model frame id, model timestampEof, status) of a laneChangeAssistWire payload, or None when it carries no valid status."""
  import capnp
  from openpilot.cereal import custom
  if not isinstance(raw_value, (bytes, bytearray, memoryview)):
    return None
  raw = bytes(raw_value)
  if not 16 <= len(raw) <= MAX_BYTES or len(raw) % 8:
    return None
  try:
    segments, words = struct.unpack_from('<II', raw)
    if segments != 0 or words > MAX_WORDS or len(raw) != 8 + 8 * words:
      return None
    with custom.AolAxisState.LaneChangeStatusWire.from_bytes(raw, traversal_limit_in_words=MAX_WORDS, nesting_limit=4) as msg:
      p = msg.parallax
      if p.version != VERSION:
        return None
      status = Status(State(int(p.state.raw)), Reason(int(p.reason.raw)), bool(p.drives), str(p.headName), bool(p.headValid),
                      float(p.headCurvature), float(p.headAcceleration), bool(p.headShouldStop),
                      float(p.modelCurvature), float(p.modelAcceleration), bool(p.modelShouldStop),
                      tuple(float(v) for v in p.requestT), tuple(float(v) for v in p.leftBlinkerProbs),
                      tuple(float(v) for v in p.rightBlinkerProbs), float(p.bigMillis), int(p.incidents))
      return (int(msg.modelFrameId), int(msg.modelTimestampEofNs), status) if _valid(status) else None
  except (ValueError, OverflowError, RuntimeError, UnicodeDecodeError, capnp.KjException):
    return None


class Link:
  """A reader's view: the Parallax status of the model frame this process holds."""

  def __init__(self):
    self.records: OrderedDict[tuple[int, int], Status] = OrderedDict()
    self.last_recv = None

  def update(self, sm) -> None:
    try:
      stamp = sm.logMonoTime[SERVICE]
      if stamp == self.last_recv or not sm.valid[SERVICE]:
        return
      self.last_recv = stamp
      decoded = decode(sm[SERVICE])
    except (KeyError, AttributeError, TypeError, ValueError):
      return
    if decoded is None:
      return
    frame_id, timestamp_eof, status = decoded
    self.records[(frame_id, timestamp_eof)] = status
    while len(self.records) > RECORDS:
      self.records.popitem(last=False)

  def status(self, sm) -> Status | None:
    """The status of the modelV2 frame in sm, or None (no status for it: the head does not drive it)."""
    self.update(sm)
    try:
      model = sm['modelV2']
      if not (sm.valid['modelV2'] and sm.alive['modelV2']):
        return None
      return self.records.get((int(model.frameId), int(model.timestampEof)))
    except (KeyError, AttributeError, TypeError, ValueError):
      return None

  def drives(self, sm) -> bool:
    status = self.status(sm)
    return status is not None and status.drives
