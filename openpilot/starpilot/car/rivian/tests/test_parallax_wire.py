"""The per-frame Parallax status on modeld's laneChangeAssistWire payload (parallax_wire.py), and its readers."""
from types import SimpleNamespace as NS

import pytest

from openpilot.starpilot.car.rivian.fsd import parallax_wire as pw
from openpilot.starpilot.car.rivian.fsd.parallax_wire import Link, Reason, State, Status
from openpilot.starpilot.lateral import lane_change_status_wire as lane

T = (0., 2., 4., 6., 8., 10.)
ACTIVE = Status(State.ACTIVE, Reason.NONE, True, 'V4.2.10', True, .0125, -.5, False, .011, -.25, True, T, (.5,) * 6, (.25,) * 6, 16.5, 2)
FALLBACK = Status(State.FALLBACK, Reason.TIMING, False, 'V4.2.10', False, 0., 0., False, .0625, -.25, False, (), (), (), 0., 3)


def lane_status(frame_id=100, eof=5_000_000_000):
  return lane.LaneChangeStatus('a' * 32, 5, frame_id, eof, 10, 20, lane.Phase.MANUAL_REQUIRED, lane.Direction.NONE, False, True)


def test_a_status_survives_the_wire_beside_the_lane_change_status():
  raw = lane.encode(lane_status(), ACTIVE)
  assert len(raw) <= lane.MAX_BYTES
  assert lane.decode(raw) == lane_status()                  # the lane-change reader sees what it always saw
  frame_id, eof, status = pw.decode(raw)
  assert (frame_id, eof) == (100, 5_000_000_000)
  assert status.state == State.ACTIVE and status.drives and status.head_valid and status.head_name == 'V4.2.10'
  assert status.head_curvature == pytest.approx(.0125) and status.head_acceleration == -.5 and status.model_should_stop
  assert status.request_t == T and status.left_blinker_probs == (.5,) * 6 and status.right_blinker_probs == (.25,) * 6
  assert status.big_millis == 16.5 and status.incidents == 2
  assert pw.decode(lane.encode(lane_status(), FALLBACK))[2] == FALLBACK


def test_without_parallax_the_payload_carries_no_status():
  raw = lane.encode(lane_status())
  assert lane.decode(raw) == lane_status()
  assert pw.decode(raw) is None
  assert lane.encode_optional(lane_status(), None) == raw


@pytest.mark.parametrize('bad', [
  Status(State.WARMUP, Reason.NONE, True, 'x', True),                 # drives without being active
  Status(State.ACTIVE, Reason.NONE, True, 'x', False),                # drives without a command
  Status(State.ACTIVE, Reason.NONE, True, 'x', True, float('nan')),   # a non-finite command
  Status(State.ACTIVE, Reason.NONE, True, 'x' * 40, True),            # a name past the bound
  Status(State.ACTIVE, Reason.NONE, True, 'x', True, request_t=T, left_blinker_probs=(.1,) * 6, right_blinker_probs=(.1,) * 5),
  Status(State.ACTIVE, Reason.NONE, True, 'x', True, request_t=tuple(range(9)), left_blinker_probs=(.1,) * 9, right_blinker_probs=(.1,) * 9),
])
def test_a_status_that_must_not_be_published_is_refused(bad):
  with pytest.raises(ValueError):
    lane.encode(lane_status(), bad)
  assert lane.encode_optional(lane_status(), bad) is None      # modeld then publishes the StarPilot model's action


@pytest.mark.parametrize('raw', [b'', b'\x00' * 8, b'\x00' * 24, b'garbage!' * 3, None, 'text', b'\x00' * 520])
def test_garbage_is_no_status(raw):
  assert pw.decode(raw) is None


class SM(dict):
  def __init__(self):
    super().__init__()
    self.valid, self.alive, self.logMonoTime = {}, {}, {}

  def model(self, frame_id, eof=None, valid=True, alive=True):
    self['modelV2'] = NS(frameId=frame_id, timestampEof=frame_id * 50_000_000 if eof is None else eof)
    self.valid['modelV2'], self.alive['modelV2'] = valid, alive

  def wire(self, frame_id, status, *, valid=True, stamp=None):
    self[pw.SERVICE] = lane.encode(lane_status(frame_id, frame_id * 50_000_000), status)
    self.valid[pw.SERVICE] = valid
    self.logMonoTime[pw.SERVICE] = frame_id if stamp is None else stamp


def test_a_reader_asks_for_the_status_of_the_model_frame_it_holds():
  sm, link = SM(), Link()
  sm.model(10)
  assert link.status(sm) is None and not link.drives(sm)      # no status service yet
  sm.wire(10, ACTIVE)
  assert link.drives(sm)
  # modeld sends a frame's status before its modelV2: the reader still holds frame 10, and frame 11 is a fallback
  sm.wire(11, FALLBACK)
  assert link.drives(sm)                                       # frame 10 was the head's
  sm.model(11)
  assert not link.drives(sm) and link.status(sm).reason == Reason.TIMING
  sm.wire(12, ACTIVE)
  sm.model(12)
  assert link.drives(sm)


def test_no_status_for_the_frame_means_the_head_does_not_drive():
  sm, link = SM(), Link()
  sm.wire(20, ACTIVE)
  sm.model(21)                      # the status of frame 21 never arrived
  assert not link.drives(sm)
  sm.model(20, eof=123)             # the same frame id of another camera epoch
  assert not link.drives(sm)
  sm.model(20, valid=False)
  assert not link.drives(sm)
  sm.model(20, alive=False)
  assert not link.drives(sm)
  sm.model(20)
  assert link.drives(sm)


def test_an_invalid_or_plain_payload_changes_nothing():
  sm, link = SM(), Link()
  sm.model(30)
  sm.wire(30, ACTIVE, valid=False)
  assert not link.drives(sm)
  sm[pw.SERVICE], sm.valid[pw.SERVICE], sm.logMonoTime[pw.SERVICE] = lane.encode(lane_status(30, 30 * 50_000_000)), True, 31
  assert not link.drives(sm)        # a payload without a status (the toggle off)
  sm[pw.SERVICE], sm.logMonoTime[pw.SERVICE] = b'junk', 32
  assert not link.drives(sm)


def test_the_reader_keeps_only_the_last_few_frames():
  sm, link = SM(), Link()
  for frame in range(100, 100 + 3 * pw.RECORDS):
    sm.wire(frame, ACTIVE)
    sm.model(frame)
    assert link.drives(sm)
  assert len(link.records) == pw.RECORDS
  sm.model(100)
  assert not link.drives(sm)


def test_the_schema_only_appends():
  from openpilot.cereal import custom
  fields = custom.AolAxisState.LaneChangeStatusWire.schema.fields
  assert fields['parallax'].proto.ordinal.explicit == 12 and fields['engaged'].proto.ordinal.explicit == 11
  status = custom.AolAxisState.LaneChangeStatusWire.ParallaxStatus
  assert list(status.State.schema.enumerants) == [state.name.lower() for state in State]
  assert len(status.Reason.schema.enumerants) == len(Reason)
  for reason in Reason:
    assert status.Reason.schema.enumerants[''.join(w if i == 0 else w.title() for i, w in enumerate(reason.name.lower().split('_')))] == reason
