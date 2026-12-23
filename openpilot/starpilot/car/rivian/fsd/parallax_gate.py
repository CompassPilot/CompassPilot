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
# Where the Big process runs, for trying placements on the truck without a rebuild. Without this file (the normal case)
# the process is placed exactly as before: core 6, normal scheduling. Read only when Parallax is armed.
PLACEMENT_PATH = ROOT / 'placement.json'
DEFAULT_CORE = 6
CORES = range(8)
# The only core a realtime Big process may share is modeld's: on the R1T a realtime process on core 6 stalled controlsd for
# 2-4 s (controlsd runs there at normal priority), and card and selfdrived are realtime on cores 4 and 5.
REALTIME_CORE = 7
REALTIME_MAX = 54   # modeld's own priority: never above the process that feeds it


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
  core: int = DEFAULT_CORE
  realtime: int = 0      # SCHED_FIFO priority, 0 = normal scheduling
  nice: int = 0          # only for normal scheduling; never below 0, so it never outranks another process
  note: str = 'default'

  def describe(self) -> str:
    how = f'realtime priority {self.realtime}' if self.realtime else f'normal priority, nice {self.nice}'
    return f'core {self.core}, {how} ({self.note})'


def placement(path: Path = PLACEMENT_PATH, default_core: int = DEFAULT_CORE) -> Placement:
  """The Big process's core and priority. Anything missing, unreadable or outside the safe set gives the default."""
  default = Placement(core=default_core)
  try:
    if not path.is_file():
      return default
    raw = json.loads(path.read_text())
    if type(raw) is not dict or set(raw) - {'core', 'realtime', 'nice'}:
      raise ValueError('unknown keys')
    core, realtime, nice = raw.get('core', default_core), raw.get('realtime', 0), raw.get('nice', 0)
    if any(type(v) is not int for v in (core, realtime, nice)) or core not in CORES:
      raise ValueError('core, realtime and nice must be whole numbers, core 0-7')
    if realtime and (core != REALTIME_CORE or not 1 <= realtime <= REALTIME_MAX or nice):
      raise ValueError(f'realtime is only allowed on core {REALTIME_CORE}, priority 1-{REALTIME_MAX}, without nice')
    if not 0 <= nice <= 19:
      raise ValueError('nice must be 0-19')
    return Placement(core, realtime, nice, f'from {path.name}')
  except (OSError, ValueError) as e:
    return Placement(core=default_core, note=f'default: {path.name} refused, {e}')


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
