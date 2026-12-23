"""Where Parallax Driving (Rivian-FSD) may run, and the files it needs on the device.

comma's Parallax head (openpilot/selfdrive/modeld/parallax) reads internal features of a specially built Big driving model
and gives the desired acceleration and curvature. It runs only when every one of these holds; otherwise modeld, controlsd,
plannerd and selfdrived run exactly as without it:

  the car      a Rivian R1T with the Extreme (XNR) angle harness: brand rivian, fingerprint RIVIAN_R1T, RivianFlags.ANGLE_HARNESS
  the toggle   RivianParallaxDrive (default off; read once when a process starts, so it applies at the next drive)
  the GPU      a Chestnut on the USB port
  the model    MODEL_PATH on the device, the tapped Big graph with MODEL_SHA256. It is 767 MB and never in git
  the head     the packaged V4 weights, or HEAD_DIR/parallax_v4.npz + parallax_v4.json when both exist and validate

Hashing the 767 MB graph takes 0.25 s on a Mac (M5, file cached); on the comma it is a cold read of the whole file, a
second or more, on every drive. So the hash is checked once and remembered beside the file (MODEL_PATH + '.verified': the
file's size, mtime, inode and hash); a file that changes in any of them is hashed again. modeld itself only checks that
the file is there with the right size; the hash runs in the Big process (parallax_big.py), off modeld's start.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path

from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason

KEY = 'RivianParallaxDrive'
ROOT = Path('/data/media/0/rivian-fsd')
MODEL_NAME = 'big_driving_parallax_tinygrad.pkl'
MODEL_PATH = ROOT / MODEL_NAME
MODEL_SHA256 = '878e30aee913f0a35290feb86d0073cb3fd31aee6df7f92b7d68837baeec82cb'
MODEL_SIZE = 766_865_004
# an R1T-trained head dropped on the device without a rebuild: both files, the json holding the npz's SHA-256
HEAD_DIR = ROOT / 'head'
HEAD_WEIGHTS = 'parallax_v4.npz'
HEAD_MANIFEST = 'parallax_v4.json'
# Where the Big process runs. While it loads and gets its first frames it is an ordinary process on LOAD_CORE: the load is
# tens of seconds of solid CPU, and controlsd (normal priority, nice -5) shares that core and was measured to keep its
# 100 Hz there. Once Big drives it is realtime on modeld's core, one priority above modeld (see parallax_big.place):
#   R1T measurements with Big beside a running small model: core 6 normal 51-52 ms a frame, core 2 normal 55-57 ms, core 7
#   realtime 53 (below modeld's 54) a steady 50.0 ms, against a 50 ms frame. Alone, Big takes 39 ms, 22 ms of it CPU on its
#   own core, the rest blocked on the USB and the GPU. Below or level with modeld, modeld's own work in the frame runs
#   before Big's USB steps and the two add up; one above, Big's steps come first and modeld works in the gaps.
# PLACEMENT_PATH replaces these for trials on the truck without a rebuild: {"core", "realtime", "nice"} for the time Big
# drives, {"load_core", "load_nice"} for the load. Read only when Parallax is armed.
PLACEMENT_PATH = ROOT / 'placement.json'
CORES = range(8)
LOAD_CORE = 6
# The only core a realtime Big process may be on is modeld's: a realtime process on core 6 stalled controlsd for 2-4 s
# (controlsd runs there at normal priority), card and selfdrived are realtime on cores 4 and 5, plannerd and pandad on
# core 3, and the little cores (0-3) are too slow for it.
REALTIME_CORE = 7
MODELD_REALTIME = 54                    # config_realtime_process(7, 54) in modeld
DRIVE_REALTIME = MODELD_REALTIME + 1
REALTIME_MAX = DRIVE_REALTIME           # never further above modeld than it needs


def applies(cp) -> bool:
  """The R1T with the Extreme (XNR) angle harness. Never the R1S, a stock-harness R1T or any other car."""
  try:
    from opendbc.car.rivian.values import CAR, RivianFlags
    return bool(cp.brand == 'rivian' and cp.carFingerprint == CAR.RIVIAN_R1T and int(cp.flags) & RivianFlags.ANGLE_HARNESS)
  except (AttributeError, TypeError, ValueError):
    return False


def enabled(cp, params) -> bool:
  """The toggle is on for a truck it applies to. controlsd, plannerd and selfdrived read this once at start."""
  try:
    return applies(cp) and bool(params.get_bool(KEY))
  except Exception:
    return False


def link_for(cp, params):
  """The reader side for controlsd / plannerd / selfdrived: a parallax_wire.Link, or None where Parallax cannot run."""
  if not enabled(cp, params):
    return None
  from openpilot.starpilot.car.rivian.fsd.parallax_wire import Link
  return Link()


def link_services(cp, params) -> list[str]:
  from openpilot.starpilot.car.rivian.fsd.parallax_wire import SERVICE
  return [SERVICE] if enabled(cp, params) else []


def model_present(path: Path = MODEL_PATH) -> bool:
  """Cheap check for modeld's start: a regular file of the tapped graph's exact size. The hash is verify_model()."""
  try:
    return path.is_file() and not path.is_symlink() and path.stat().st_size == MODEL_SIZE
  except OSError:
    return False


def _identity(path: Path) -> dict:
  stat = path.stat()
  return {'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns, 'inode': stat.st_ino}


def verify_model(path: Path = MODEL_PATH, *, sha256: str | None = None, stamp: Path | None = None) -> bool:
  """Raise ValueError unless path is the tapped Big graph. Returns True when the file had to be hashed (first use, or the
  file changed), False when the remembered verification still matches the file."""
  path = Path(path)
  sha256 = MODEL_SHA256 if sha256 is None else sha256
  stamp = Path(str(path) + '.verified') if stamp is None else stamp
  if path.is_symlink() or not path.is_file():
    raise ValueError(f'Parallax model file is missing: {path}')
  identity = _identity(path)
  try:
    remembered = json.loads(stamp.read_text())
    if remembered == {**identity, 'sha256': sha256}:
      return False
  except (OSError, ValueError):
    pass
  with path.open('rb') as f:
    digest = hashlib.file_digest(f, 'sha256').hexdigest()
  if digest != sha256 or _identity(path) != identity:
    try:
      stamp.unlink()
    except OSError:
      pass
    raise ValueError(f'Parallax model file failed SHA-256 verification: {path}')
  try:
    tmp = stamp.with_name(stamp.name + '.tmp')
    tmp.write_text(json.dumps({**identity, 'sha256': sha256}))
    os.replace(tmp, stamp)
  except OSError:
    pass   # read-only storage: the file is hashed again next time
  return True


@dataclass(frozen=True)
class Placement:
  core: int
  realtime: int = 0      # SCHED_FIFO priority, 0 = normal scheduling
  nice: int = 0          # only for normal scheduling; never below 0, so it never outranks another process
  note: str = 'default'

  def describe(self) -> str:
    how = f'realtime priority {self.realtime}' if self.realtime else f'normal priority, nice {self.nice}'
    return f'core {self.core}, {how} ({self.note})'


LOAD = Placement(LOAD_CORE)
DRIVE = Placement(REALTIME_CORE, DRIVE_REALTIME)
PLACEMENT_KEYS = {'core', 'realtime', 'nice', 'load_core', 'load_nice'}


def placement(path: Path = PLACEMENT_PATH) -> tuple[Placement, Placement]:
  """(while it loads, while it drives): the Big process's core and priority. The file's keys replace the defaults' values;
  a file that is unreadable, or whose result is outside the safe set, is refused as a whole."""
  try:
    if not path.is_file():
      return LOAD, DRIVE
    raw = json.loads(path.read_text())
    if type(raw) is not dict or set(raw) - PLACEMENT_KEYS:
      raise ValueError('unknown keys')
    values = {'core': DRIVE.core, 'realtime': DRIVE.realtime, 'nice': DRIVE.nice, 'load_core': LOAD.core, 'load_nice': LOAD.nice} | raw
    if any(type(v) is not int for v in values.values()) or values['core'] not in CORES or values['load_core'] not in CORES:
      raise ValueError('every value must be a whole number, the cores 0-7')
    if values['realtime'] and (values['core'] != REALTIME_CORE or not 1 <= values['realtime'] <= REALTIME_MAX or values['nice']):
      raise ValueError(f'realtime is only allowed on core {REALTIME_CORE}, priority 1-{REALTIME_MAX}, without nice')
    if not (0 <= values['nice'] <= 19 and 0 <= values['load_nice'] <= 19):
      raise ValueError('nice must be 0-19')
    note = f'from {path.name}'
    return (Placement(values['load_core'], 0, values['load_nice'], note),
            Placement(values['core'], values['realtime'], values['nice'], note))
  except (OSError, ValueError) as e:
    note = f'default: {path.name} refused, {e}'
    return Placement(LOAD.core, note=note), Placement(DRIVE.core, DRIVE.realtime, note=note)


def head_package(head_dir: Path = HEAD_DIR) -> tuple[Path, Path] | None:
  """(npz, json) of the override head when both files are there, else None (the packaged head)."""
  try:
    npz, manifest = head_dir / HEAD_WEIGHTS, head_dir / HEAD_MANIFEST
    return (npz, manifest) if npz.is_file() and manifest.is_file() else None
  except OSError:
    return None


@dataclass(frozen=True)
class Decision:
  armed: bool
  reason: Reason = Reason.NONE   # why not, for a truck with the toggle on (NONE when the toggle is off or the car is another)
  note: str = ''


def decide(cp, toggle_on: bool, chestnut: bool, *, model_path: Path = MODEL_PATH) -> Decision:
  """modeld's start: may Parallax load? Every 'no' leaves modeld on its normal path."""
  if not toggle_on:
    return Decision(False, note='toggle off')
  if not applies(cp):
    return Decision(False, note='not an R1T with the angle harness')
  if not chestnut:
    return Decision(False, Reason.LOAD_FAILED, 'no Chestnut')
  if not model_present(model_path):
    return Decision(False, Reason.MODEL_FILE, f'{model_path} missing or not {MODEL_SIZE} bytes')
  return Decision(True)
