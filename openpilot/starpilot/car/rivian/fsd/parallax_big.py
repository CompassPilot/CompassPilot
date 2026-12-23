"""The tapped Big driving graph for Parallax Driving (Rivian-FSD), in a process of its own.

StarPilot's modeld runs its models on the legacy tinygrad runtime behind openpilot/starpilot/models/runtime_bridge, which
refuses stock comma driving artifacts, and one process cannot hold two tinygrad versions. comma's tapped Big graph
(big_driving_parallax_tinygrad.pkl) needs the main tinygrad_repo. So modeld never loads it: it starts this module as a
program of its own (BigClient -> `python -m ...parallax_big`), which is the only process that opens the Chestnut, loads the
graph with the main tinygrad_repo and runs it once per camera frame. modeld keeps running its normal StarPilot model on the
comma's own GPU the whole time; nothing about how a normal model loads or runs changes.

Three parts:
  TappedBig   the loader and the per-frame run (comma's parallax-v3 ModelState, reduced to the tapped graph). The process
              below and the desk loading test (rivian-fsd-train/device/loadtest_parallax.py) both use this class, so the
              test proves the path the truck drives.
  BigClient   modeld's side: shared memory for the two camera frames and the output row, a socket for frame ids. Modelled on
              comma's vision/n0worker.py (N0Worker).
  worker_main the process.

Per frame modeld copies both NV12 camera buffers and the small inputs into a free slot and sends (frame id, slot). The
process uploads them, warps and runs Big, writes the 22,040-value row into the slot and answers. modeld waits for that
answer only until its frame budget ends (parallax_drive.ANSWER_BUDGET); a late answer is dropped and costs only its own
frame, because the next frame goes into the other slot. A process that is dead, hung or answers for the wrong frame is
closed and never restarted: the head is off for the rest of the drive.

The warp is compiled in the process when it loads (tinygrad_repo/examples/openpilot/compile_warp.py, the function comma
builds big_driving_warp_*_tinygrad.pkl from): this fork's prebuilt big warp artifacts are legacy-runtime files and do not
unpickle with the main tinygrad_repo.
"""
import math
from collections import deque
import mmap
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time
from importlib import import_module
from pathlib import Path

import numpy as np

MODULE = 'openpilot.starpilot.car.rivian.fsd.parallax_big'
DEFAULT_BIG = f'{MODULE}:TappedBig'
DEVICE = 'USB+AMD:LLVM'
IMG_SHAPE = (2, 6, 128, 256)
# a big core where the process is not held off: comma measured core 6 for its own encoder process on a comma four
WORKER_CORE = 6
LOAD_TIMEOUT = 120.     # s: SHA check, the 767 MB upload, compile and warm-up
HUNG_TIMEOUT = .5       # s: a frame with no answer after this means the process is hung
PARENT_CHECK = 1.       # s: how often an idle process checks that modeld is still its parent
STATS_FRAMES = 1200     # the process logs its run times once per this many frames (a minute)
SLOTS = 2               # frames the process can hold: a late one and the next
MSG = struct.Struct('<qq')   # (frame id, slot)
READY = -1              # (READY, 0): loaded and warmed up
FAILED = -2             # (FAILED, reason): parallax_wire.Reason of a load failure
OK, NON_FINITE = 0, 1   # a row's status
SHM_DIR = '/dev/shm'
CHESTNUT_LOCKS = '/tmp/am_usb*.lock'   # tinygrad's lock of the Chestnut (runtime/support/system.py)
CHESTNUT_FREE_TIMEOUT = 30.   # s the process waits for an earlier holder of the Chestnut to let it go

# one slot of the input shared memory: a header of fixed offsets, then the two NV12 buffers (narrow, then wide)
TFM = (2, 3, 3)
DESIRE_LEN = 8
HEADER = 256
_OFF_TFM, _OFF_DESIRE, _OFF_TRAFFIC, _OFF_ACTION_T = 0, 72, 104, 112


class BigError(RuntimeError):
  """The Big process is dead, hung, wrong or did not load. reason: a parallax_wire.Reason value."""
  def __init__(self, message: str, reason: int | None = None):
    super().__init__(message)
    self.reason = reason


def frame_copy_size(cam_w: int, cam_h: int) -> int:
  """Bytes of one camera buffer that hold the image (modeld's frame_copy_size)."""
  from openpilot.system.camerad.cameras.nv12_info import get_nv12_info
  stride, y_height, uv_height, _ = get_nv12_info(cam_w, cam_h)
  return stride * (y_height + uv_height)


def _row_width() -> int:
  from openpilot.selfdrive.modeld.parallax.vision.taps import WIDTH
  return WIDTH


def _in_bytes(frame_size: int) -> int:
  return HEADER + 2 * frame_size


def _out_bytes(width: int) -> int:
  # frame id (int64), status (int64), run time in ms (float64), time the answer was ready (float64), then the row (float32)
  return 32 + 4 * width


def slot_views(in_map, out_map, frame_size: int, width: int):
  """Numpy views of each slot: inputs (tfm, desire, traffic_convention, action_t, frames [2, frame_size]) and outputs
  (frame id [1], status [1], ms [1], row [width])."""
  ins, outs = [], []
  for i in range(SLOTS):
    base = i * _in_bytes(frame_size)
    ins.append({
      'tfm': np.ndarray(TFM, np.float32, buffer=in_map, offset=base + _OFF_TFM),
      'desire': np.ndarray((DESIRE_LEN,), np.float32, buffer=in_map, offset=base + _OFF_DESIRE),
      'traffic_convention': np.ndarray((2,), np.float32, buffer=in_map, offset=base + _OFF_TRAFFIC),
      'action_t': np.ndarray((2,), np.float32, buffer=in_map, offset=base + _OFF_ACTION_T),
      'frames': np.ndarray((2, frame_size), np.uint8, buffer=in_map, offset=base + HEADER),
    })
    base = i * _out_bytes(width)
    outs.append({
      'frame_id': np.ndarray((1,), np.int64, buffer=out_map, offset=base),
      'status': np.ndarray((1,), np.int64, buffer=out_map, offset=base + 8),
      'ms': np.ndarray((1,), np.float64, buffer=out_map, offset=base + 16),
      'done': np.ndarray((1,), np.float64, buffer=out_map, offset=base + 24),   # time.monotonic() when the answer was ready
      'row': np.ndarray((width,), np.float32, buffer=out_map, offset=base + 32),
    })
  return ins, outs


def child_env() -> dict:
  """The environment of the Big process: this process's, without the legacy model runtime modeld selected for itself (its
  source paths, its compile cache and its bytecode settings), so the child imports the main tinygrad_repo."""
  env = dict(os.environ)
  for key in ('CACHEDB', 'XDG_CACHE_HOME', 'PYTHONDONTWRITEBYTECODE', 'PYTHONPYCACHEPREFIX'):
    if 'starpilot-model-runtime' in env.get(key, '') or key == 'PYTHONDONTWRITEBYTECODE':
      env.pop(key, None)
  env['PYTHONPATH'] = os.pathsep.join(p for p in sys.path if p and 'tinygrad_model_runtime' not in p)
  return env


def place(pid: int, placement) -> str:
  """Put the Big process on its core with its priority, before it starts any thread (threads inherit both). Returns what
  was done, for the log. A step the system refuses leaves that part as the process started."""
  done = []
  try:
    os.sched_setaffinity(pid, {placement.core})
    done.append(f'core {placement.core}')
  except (AttributeError, OSError) as e:   # macOS, or a PC with fewer cores
    done.append(f'core not set ({type(e).__name__})')
  try:
    if placement.realtime:
      os.sched_setscheduler(pid, os.SCHED_FIFO, os.sched_param(placement.realtime))
      done.append(f'realtime priority {placement.realtime}')
    elif placement.nice:
      os.setpriority(os.PRIO_PROCESS, pid, placement.nice)
      done.append(f'nice {placement.nice}')
    else:
      done.append('normal priority')
  except (AttributeError, OSError) as e:
    done.append(f'priority not set ({type(e).__name__})')
  return ', '.join(done) + f' [{placement.note}]'


class BigClient:
  """modeld's side of the Big process.

  poll_ready()                     True once the process has loaded and warmed up, False while it loads; BigError if it failed
  submit(frame_id, narrow, wide, tfm, desire, traffic_convention, action_t)   False when both slots still hold earlier frames
  collect(frame_id, timeout)       (row, run ms, status) of that frame, or None when its answer is not there in time
  Each raises BigError when the process is dead, hung or wrong; close() then ends it.
  """

  def __init__(self, model_path, cam_w: int, cam_h: int, *, big: str = DEFAULT_BIG, power_wait: bool = True,
               frame_size: int | None = None, load_timeout: float = LOAD_TIMEOUT):
    self.frame_size = frame_copy_size(cam_w, cam_h) if frame_size is None else int(frame_size)
    self.width = _row_width()
    self.load_timeout = load_timeout
    self.ready = False
    self.pid: int | None = None
    # unnamed shared memory: files with no name in /dev/shm, gone with the last process that has them open
    self.files = [tempfile.TemporaryFile(dir=SHM_DIR if os.path.isdir(SHM_DIR) else None) for _ in range(2)]
    self.in_fd, self.out_fd = (f.fileno() for f in self.files)
    os.ftruncate(self.in_fd, SLOTS * _in_bytes(self.frame_size))
    os.ftruncate(self.out_fd, SLOTS * _out_bytes(self.width))
    self.in_map = mmap.mmap(self.in_fd, SLOTS * _in_bytes(self.frame_size))
    self.out_map = mmap.mmap(self.out_fd, SLOTS * _out_bytes(self.width))
    self.ins, self.outs = slot_views(self.in_map, self.out_map, self.frame_size, self.width)
    self.sock, child = socket.socketpair()
    self.taken: deque[tuple[float, float]] = deque(maxlen=40)   # (run ms, ready ms after hand-over) of the last answers
    self.busy: list[tuple[int, int, float]] = []   # (frame id, slot, time sent) of frames sent and not answered, oldest first
    fds = (self.in_fd, self.out_fd, child.fileno())
    argv = [sys.executable, '-m', MODULE, *map(str, fds), str(model_path), big, str(cam_w), str(cam_h), str(self.frame_size),
            '1' if power_wait else '0']
    try:   # the process gets the scheduling of the calling thread: modeld starts it before it goes realtime
      self.proc = subprocess.Popen(argv, env=child_env(), pass_fds=fds)
    finally:
      child.close()
    self.pid = self.proc.pid
    self.started = time.monotonic()
    from openpilot.starpilot.car.rivian.fsd import parallax_gate
    self.placement = parallax_gate.placement(default_core=WORKER_CORE)
    self.placed = place(self.pid, self.placement)

  def _answer(self, timeout: float):
    """The next (a, b) message from the process, or None when none came within timeout."""
    if not select.select([self.sock], [], [], max(0., timeout))[0]:
      return None
    try:
      data = self.sock.recv(MSG.size, socket.MSG_WAITALL)
    except OSError:
      data = b''
    if len(data) < MSG.size:
      time.sleep(.05)   # its exit status, when it is already gone
      raise BigError(f'Parallax Big process died (exit status {self.proc.poll()})')
    return MSG.unpack(data)

  def poll_ready(self) -> bool:
    if self.ready:
      return True
    answer = self._answer(0.)
    if answer is None:
      if self.proc.poll() is not None:
        raise BigError(f'Parallax Big process exited while loading (status {self.proc.returncode})')
      if time.monotonic() - self.started > self.load_timeout:
        raise BigError(f'Parallax Big process did not load in {self.load_timeout:.0f} s')
      return False
    if answer[0] == FAILED:
      raise BigError('Parallax Big process could not load the graph', reason=int(answer[1]))
    if answer != (READY, 0):
      raise BigError(f'Parallax Big process sent {answer} while loading')
    self.ready = True
    return True

  def free(self) -> bool:
    if self.busy and time.monotonic() - self.busy[0][2] > HUNG_TIMEOUT:
      raise BigError(f'Parallax Big process hung on frame {self.busy[0][0]}')
    return len(self.busy) < SLOTS

  def _take(self, answer) -> tuple[int, int]:
    """Check an answer against the oldest frame sent and take that frame off the list. Returns (frame id, slot)."""
    want, slot, sent_at = self.busy.pop(0)
    got = int(self.outs[slot]['frame_id'][0])
    # every answer, in time or late: how long the graph ran in the process, and when the answer was ready after the frame
    # was handed over (both processes read the same monotonic clock)
    self.taken.append((float(self.outs[slot]['ms'][0]), (float(self.outs[slot]['done'][0]) - sent_at) * 1e3))
    if answer != (want, slot) or got != want:
      raise BigError(f'Parallax Big process answered frame {answer[0]} slot {answer[1]} (row of {got}) for frame {want} slot {slot}')
    return want, slot

  def submit(self, frame_id: int, narrow, wide, tfm, desire, traffic_convention, action_t) -> bool:
    if not self.ready:
      return False
    while self.busy and (answer := self._answer(0.)) is not None:
      self._take(answer)   # a late answer: its frame is over, its slot is free again
    if not self.free():
      return False
    slot = next(i for i in range(SLOTS) if i not in {b[1] for b in self.busy})
    views = self.ins[slot]
    np.copyto(views['frames'][0], np.frombuffer(narrow, dtype=np.uint8, count=self.frame_size))
    np.copyto(views['frames'][1], np.frombuffer(wide, dtype=np.uint8, count=self.frame_size))
    views['tfm'][:] = tfm
    views['desire'][:] = desire
    views['traffic_convention'][:] = traffic_convention
    views['action_t'][:] = action_t
    try:
      self.sock.sendall(MSG.pack(int(frame_id), slot))
    except OSError:
      raise BigError(f'Parallax Big process died (exit status {self.proc.poll()})') from None
    self.busy.append((int(frame_id), slot, time.monotonic()))
    return True

  def collect(self, frame_id: int, timeout: float):
    """(row copy, run ms, status) of frame_id, or None when its answer did not come within timeout (or the frame was never
    sent). Answers of older frames (late ones) are read and dropped on the way."""
    deadline = time.monotonic() + max(0., timeout)
    sent = any(b[0] == frame_id for b in self.busy)
    while self.busy and self.busy[0][0] <= frame_id:
      answer = self._answer(deadline - time.monotonic() if sent else 0.)
      if answer is None:
        self.free()   # raises when the oldest frame is past HUNG_TIMEOUT
        return None
      want, slot = self._take(answer)
      if want == frame_id:
        out = self.outs[slot]
        return out['row'].copy(), float(out['ms'][0]), int(out['status'][0])
    return None

  def timing(self) -> dict | None:
    """The last answers' timing for the log: run time in the process and time from hand-over to a ready answer, ms."""
    if not self.taken:
      return None
    runs, ready = sorted(t[0] for t in self.taken), sorted(t[1] for t in self.taken)
    return {'n': len(runs), 'run': runs[len(runs) // 2], 'run_max': runs[-1], 'ready': ready[len(ready) // 2], 'ready_max': ready[-1]}

  def close(self) -> None:
    if self.pid is not None:
      self.proc.terminate()
      try:
        self.proc.wait(2.)
      except subprocess.TimeoutExpired:
        self.proc.kill()
        self.proc.wait(2.)
      self.pid = None
    self.ready = False
    self.busy = []
    try:
      self.sock.close()
    except OSError:
      pass
    self.ins = self.outs = None
    for m in (self.in_map, self.out_map):
      try:
        m.close()
      except (BufferError, ValueError):
        pass
    for f in self.files:
      f.close()


class TappedBig:
  """comma's tapped Big graph on the Chestnut with the main tinygrad_repo: load, warp and run.

  run(frames [2, frame_size] uint8 (narrow, wide NV12 buffers), tfm [2, 3, 3], desire [8] (not edge-detected),
  traffic_convention [2], action_t [2]) -> the (22040,) float32 row: Big's 18,456 stock outputs, then the Parallax taps.

  As parallax-v3 ModelState: one packed host->device upload per frame, the float inputs as views of the packed device
  buffer, the graph's CapturedJit run with output_buffers, the AMD error-state check, the output copy back, the recurrent
  queue swap. The desire input is a one-frame pulse on its rising edge, as ModelState.run makes it."""

  def __init__(self, model_path, cam_w: int, cam_h: int, *, device: str = DEVICE, verify: bool = True):
    import base64
    import pickle
    root = Path(__file__).resolve().parents[5] / 'tinygrad_repo'
    if str(root) not in sys.path:
      sys.path.append(str(root))   # compile_warp.py imports `examples.openpilot.helpers`
    from tinygrad import Context, Tensor
    from tinygrad.codegen.compile import lower_and_compile
    from openpilot.selfdrive.modeld.parallax.vision.taps import CHECKPOINT, SCHEMA, STOCK, WIDTH
    from openpilot.starpilot.car.rivian.fsd.parallax_gate import verify_model

    self.device, self.cam_w, self.cam_h = device, cam_w, cam_h
    self.stock, self.width = STOCK, WIDTH
    self.hashed = verify_model(Path(model_path)) if verify else False
    # helpers.load_oob(path, chestnut=True) of parallax-v3: load_pickle(out_of_band) inside Context(DEV=USB+AMD:LLVM)
    with Context(DEV=device):
      from tinygrad_repo.examples.openpilot.helpers import load_pickle
      jits = load_pickle(Path(model_path), out_of_band=True)
    metadata = jits['metadata']['metadata']
    if (metadata.get('model_checkpoint') != CHECKPOINT or metadata.get('parallax_schema') != SCHEMA or
        tuple(jits['output_specs']['outputs'][0]) != (1, WIDTH)):
      raise ValueError('Incompatible Parallax Big graph')
    self.output_slices = pickle.loads(base64.b64decode(metadata['output_slices']))
    self.model_device = jits['input_specs']['new_img'][2]
    self.input_shapes = {name: (tuple(shape), np.dtype(dtype)) for name, (shape, dtype, _) in jits['input_specs'].items()}
    if self.input_shapes['new_img'] != (IMG_SHAPE, np.dtype(np.uint8)):
      raise ValueError(f'Unexpected Parallax Big image input {self.input_shapes["new_img"]}')
    self.state_pairs = {name: f'next_{name}' for name in self.input_shapes if f'next_{name}' in jits['metadata']['output_shapes']}
    self.frame_size = frame_copy_size(cam_w, cam_h)
    self.prev_desire = np.zeros(DESIRE_LEN, dtype=np.float32)
    self._pack_inputs()
    with Context(DEV=device):
      self.run_warp = self._compile_warp()
    self.run_model = jits['run']
    self.run_model.captured._linear = lower_and_compile(self.run_model.captured._linear)
    self.outputs = {name: Tensor(np.zeros(shape, dtype=dtype), device=dev).realize()
                    for name, (shape, dtype, dev) in jits['output_specs'].items()}
    self.copy_outputs = self._compile_copy(self.outputs['outputs'].to('CPU'))
    self.frames_run = 0

  def _compile_warp(self):
    """The 2-frame yuv420 warp of compile_warp.py (--layout yuv420 --frames 2), compiled here on the device."""
    from tinygrad import Tensor, TinyJit
    from examples.openpilot.compile_warp import NV12Frame, make_frame_prepare
    from openpilot.system.camerad.cameras.nv12_info import get_nv12_info
    stride, y_height, uv_height, size = get_nv12_info(self.cam_w, self.cam_h)
    prepare = make_frame_prepare(NV12Frame(self.cam_w, self.cam_h, stride, y_height, uv_height, size), 512, 256)

    @TinyJit
    def run(input_frame, M_inv):
      return Tensor.stack(*(prepare(input_frame[i], M_inv[i]) for i in range(2)))
    return run

  @staticmethod
  def _compile_copy(tensor):
    from tinygrad import Tensor
    from tinygrad.engine.jit import CapturedJit
    fn, externs = Tensor.export(tensor)
    jit = CapturedJit(tensor, Tensor.compile(fn), externs, [], [], {})
    return lambda: jit([], {})

  @staticmethod
  def _input_view(buffer, shape, dtype, offset):
    from tinygrad import Tensor
    from tinygrad.uop.ops import UOp
    view = buffer.view(math.prod(shape) * dtype.itemsize, offset).ensure_allocated()
    return Tensor(UOp.from_buffer(view, dtype)).reshape(shape)

  def _pack_inputs(self) -> None:
    # Pack host inputs into one upload to reduce USB transfer overhead for the eGPU.
    from tinygrad import Tensor, dtypes
    from tinygrad.helpers import round_up
    self.input_queues = {name: Tensor(np.zeros(shape, dtype=dtype), device=self.model_device).realize()
                         for name, (shape, dtype) in self.input_shapes.items() if name in self.state_pairs}
    shapes = {'tfm': TFM} | {name: shape for name, (shape, _) in self.input_shapes.items()
                             if name not in self.state_pairs and name != 'new_img'}
    npy_size = sum(round_up(math.prod(shape) * 4, 128) for shape in shapes.values())
    self.packed_input = np.zeros(npy_size + 2 * self.frame_size, dtype=np.uint8)
    self.input_host = Tensor(self.packed_input, device='NPY')
    self.input_device = self.input_host.to(self.model_device)
    self.copy_inputs = self._compile_copy(self.input_device)
    self.copy_inputs()
    buf = self.input_device._buffer()
    self.npy = {}
    offset = 0
    for name, shape in shapes.items():
      self.npy[name] = np.ndarray(shape, dtype=np.float32, buffer=self.packed_input, offset=offset)
      self.input_queues[name] = self._input_view(buf, shape, dtypes.float32, offset)
      offset += round_up(self.npy[name].nbytes, 128)
    self.frames = self.packed_input[npy_size:].reshape(2, self.frame_size)
    self.warp_inputs = {'input_frame': self._input_view(buf, self.frames.shape, dtypes.uint8, npy_size),
                        'M_inv': self.input_queues.pop('tfm')}

  def run(self, frames, tfm, desire, traffic_convention, action_t) -> np.ndarray:
    from tinygrad import Context, Device
    np.copyto(self.frames, frames)
    self.npy['tfm'][:] = tfm
    # Model decides when action is completed, so desire input is just a pulse triggered on rising edge
    desire = np.array(desire, dtype=np.float32).reshape(DESIRE_LEN)
    desire[0] = 0
    self.npy['desire'][:] = np.where(desire - self.prev_desire > .99, desire, 0).reshape(self.npy['desire'].shape)
    self.prev_desire[:] = desire
    self.npy['traffic_convention'][:] = np.asarray(traffic_convention, np.float32).reshape(self.npy['traffic_convention'].shape)
    self.npy['action_t'][:] = np.asarray(action_t, np.float32).reshape(self.npy['action_t'].shape)
    self.copy_inputs()
    with Context(DEV=self.device):
      self.input_queues['new_img'] = self.run_warp(**self.warp_inputs)
    self.run_model(output_buffers=self.outputs, **self.input_queues)
    dev = Device[str(self.outputs['outputs'].device)]
    if hasattr(dev, 'error_state') and (err := dev.error_state.host.view(fmt='q')[0]):
      raise RuntimeError(f'chestnut failed with {err}')
    row = self.copy_outputs().numpy()[0].copy()
    for name, next_name in self.state_pairs.items():
      self.input_queues[name], self.outputs[next_name] = self.outputs[next_name], self.input_queues[name]
    self.frames_run += 1
    return row

  def reset(self) -> None:
    for key in self.state_pairs:
      self.input_queues[key].assign(0).realize()
    self.prev_desire[:] = 0

  def warmup(self) -> None:
    # three runs: the warp's TinyJit captures on its second call and runs compiled from the third
    eye = np.stack([np.eye(3, dtype=np.float32)] * 2)
    for _ in range(3):
      self.run(np.zeros((2, self.frame_size), np.uint8), eye, np.zeros(DESIRE_LEN, np.float32), np.zeros(2, np.float32),
               np.zeros(2, np.float32))
    self.packed_input[:] = 0
    self.reset()


def wait_chestnut_free(timeout: float) -> tuple[float, list[str]]:
  """A process that is stopping (an earlier modeld) can hold the Chestnut for some seconds: wait until no process holds
  its lock (at most timeout). Returns the seconds waited and the locks still held. (comma's n0worker.wait_chestnut_free)"""
  import fcntl
  import glob
  start = time.monotonic()
  while True:
    held = []
    for path in glob.glob(CHESTNUT_LOCKS):
      fd = os.open(path, os.O_RDONLY)
      try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
      except OSError:
        held.append(path)
      finally:
        os.close(fd)
    if not held or time.monotonic() - start > timeout:
      return time.monotonic() - start, held
    time.sleep(.2)


def _device_waits(log) -> None:
  """Before opening the GPU on the truck: the Chestnut is on the bus, its supply has been stable (StarPilot's own rule for
  its Chestnut models) and no earlier process still holds it."""
  from opendbc.car.structs import car
  from openpilot.cereal import messaging
  from openpilot.common.params import Params
  from openpilot.selfdrive.modeld.helpers import wait_for_chestnut
  from openpilot.starpilot.models.startup import wait_for_chestnut_power
  wait_for_chestnut()
  CP = messaging.log_from_bytes(Params().get('CarParams', block=True), car.CarParams)
  wait_for_chestnut_power(CP, timeout=30.)
  waited, held = wait_chestnut_free(CHESTNUT_FREE_TIMEOUT)
  if waited > .1:
    log.warning(f'Parallax Big process: waited {waited:.1f} s for the Chestnut (still held: {held})')


def _send(sock: socket.socket, a: int, b: int) -> bool:
  try:
    sock.sendall(MSG.pack(a, b))
    return True
  except OSError:
    return False


def worker_main(argv: list[str]) -> int:
  """The Big process: argv = input fd, output fd, socket fd, model path, Big 'module:Class', camera width, camera height,
  frame size, '1' to wait for the Chestnut and its power first (the truck) or '0' (the desk test, unit tests)."""
  os.environ['GMMU'] = '0'   # for chestnut fast loading
  os.environ.setdefault('AM_POWER_LIMIT', '100')
  from openpilot.common.swaglog import cloudlog
  from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason
  parent = os.getppid()
  try:
    os.sched_setaffinity(0, {WORKER_CORE})
  except (AttributeError, OSError):
    pass
  in_fd, out_fd, sock_fd = map(int, argv[:3])
  cam_w, cam_h, frame_size = int(argv[5]), int(argv[6]), int(argv[7])
  width = _row_width()
  sock = socket.socket(fileno=sock_fd)
  ins, outs = slot_views(mmap.mmap(in_fd, SLOTS * _in_bytes(frame_size)), mmap.mmap(out_fd, SLOTS * _out_bytes(width)),
                         frame_size, width)
  module, name = argv[4].split(':')
  start = time.monotonic()
  try:
    if argv[8] == '1':
      _device_waits(cloudlog)
    cls = getattr(import_module(module), name)
    if argv[4] == DEFAULT_BIG:
      from tinygrad.runtime.ops_amd import AMDDevice
      AMDDevice.wait_timeout_ms = 3000   # a stalled GPU raises instead of blocking this process for good
    big = cls(Path(argv[3]), cam_w, cam_h)
    big.warmup()
  except Exception as e:
    cloudlog.exception('Parallax Big process: load failed')
    file_error = isinstance(e, ValueError) and 'model file' in str(e)
    _send(sock, FAILED, int(Reason.MODEL_FILE if file_error else Reason.LOAD_FAILED))
    return 1
  cloudlog.warning(f'Parallax Big process: loaded in {time.monotonic() - start:.1f} s')
  if not _send(sock, READY, 0):
    return 0
  stock = getattr(big, 'stock', width)
  times = []
  while True:
    try:
      if not select.select([sock], [], [], PARENT_CHECK)[0]:
        if os.getppid() != parent:
          cloudlog.warning('Parallax Big process: modeld is gone (not the parent)')
          return 0
        continue
      data = sock.recv(MSG.size, socket.MSG_WAITALL)
    except OSError:
      data = b''
    if len(data) < MSG.size:
      cloudlog.warning('Parallax Big process: modeld is gone (socket closed)')
      return 0
    frame_id, slot = MSG.unpack(data)
    if not 0 <= slot < SLOTS:
      cloudlog.error(f'Parallax Big process: frame {frame_id} in slot {slot}, there are {SLOTS}')
      return 1
    t = time.monotonic()
    views, out = ins[slot], outs[slot]
    try:
      row = big.run(views['frames'], views['tfm'], views['desire'], views['traffic_convention'], views['action_t'])
    except Exception:   # also an OSError of the Chestnut's USB: the process ends and modeld switches the head off
      cloudlog.exception(f'Parallax Big process: run failed on frame {frame_id}')
      return 1
    status = OK
    if row.shape != (width,) or not np.isfinite(row[:stock]).all():
      # as modeld's own "model output not finite": this row is not used, and Big starts again from an empty history
      status = NON_FINITE
      big.reset()
    else:
      out['row'][:] = row
    elapsed = time.monotonic() - t
    out['status'][0], out['ms'][0], out['frame_id'][0] = status, elapsed * 1e3, frame_id
    out['done'][0] = time.monotonic()
    if not _send(sock, frame_id, slot):
      cloudlog.warning('Parallax Big process: modeld is gone (send failed)')
      return 0
    times.append(elapsed)
    if len(times) == STATS_FRAMES:
      ms = np.percentile(np.array(times) * 1e3, [50, 95, 99, 100])
      cloudlog.warning(f'Parallax Big process: run ms p50 {ms[0]:.2f} p95 {ms[1]:.2f} p99 {ms[2]:.2f} max {ms[3]:.2f}')
      times = []


if __name__ == '__main__':
  # out at once, with no interpreter clean up: tinygrad's clean up of the Chestnut at exit can take seconds, and the
  # Chestnut must be free for the next process (the kernel lets the lock go at exit, as after a SIGKILL)
  status = worker_main(sys.argv[1:])
  sys.stdout.flush()
  sys.stderr.flush()
  os._exit(status)
