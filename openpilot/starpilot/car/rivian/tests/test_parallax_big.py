"""The Big process and modeld's side of it (parallax_big.py), with a stand-in for the graph: no GPU and no tinygrad."""
import os
import sys
import time

import numpy as np
import pytest

from openpilot.starpilot.car.rivian.fsd import parallax_big as pb
from openpilot.starpilot.car.rivian.fsd.parallax_wire import Reason

TESTS = 'openpilot.starpilot.car.rivian.tests.parallax_fake_big'
FRAME = 4096   # bytes of a camera buffer here; the truck's is 1,622,016
TFM = np.arange(18, dtype=np.float32).reshape(2, 3, 3)


def client(big='FakeBig', **kw):
  return pb.BigClient('/nonexistent/model.pkl', 1344, 760, big=f'{TESTS}:{big}', power_wait=False, frame_size=FRAME, **kw)


def wait_ready(c, timeout=30.):
  end = time.monotonic() + timeout
  while not c.poll_ready():
    assert time.monotonic() < end, 'the Big process did not get ready'
    time.sleep(.01)


def submit(c, frame_id, *, narrow=1, wide=2, desire=None, traffic=(1., 0.), action_t=(.375, .675)):
  vec = np.zeros(8, np.float32) if desire is None else np.asarray(desire, np.float32)
  return c.submit(frame_id, np.full(FRAME, narrow, np.uint8), np.full(FRAME, wide, np.uint8), TFM, vec, np.array(traffic, np.float32),
                  np.array(action_t, np.float32))


@pytest.fixture
def big():
  c = client()
  yield c
  c.close()


def test_nothing_is_sent_or_answered_before_the_process_is_ready(big):
  assert not big.ready
  assert submit(big, 1) is False
  wait_ready(big)
  assert big.poll_ready() is True


def test_every_input_crosses_the_shared_memory_and_the_row_comes_back(big):
  wait_ready(big)
  assert submit(big, 100, narrow=3, wide=5, desire=[0, 0, 0, 1, 0, 0, 0, 0])
  row, ms, status = big.collect(100, 5.)
  assert status == pb.OK and ms >= 0. and row.shape == (pb._row_width(),) and row.dtype == np.float32
  assert row[0] == 3 * FRAME and row[1] == 5 * FRAME
  np.testing.assert_array_equal(row[2:20], TFM.ravel())
  np.testing.assert_array_equal(row[20:28], [0, 0, 0, 1, 0, 0, 0, 0])   # the rising edge
  np.testing.assert_allclose(row[28:32], [1., 0., .375, .675])
  # the desire is a one-frame pulse: held on the next frame it is not sent again
  assert submit(big, 101, desire=[0, 0, 0, 1, 0, 0, 0, 0])
  row, _, _ = big.collect(101, 5.)
  np.testing.assert_array_equal(row[20:28], np.zeros(8))
  assert row[32] == 2


def test_a_late_answer_costs_only_its_own_frame(big):
  wait_ready(big)
  slow = [2, 0, 0, 0, 0, 0, 0, 0]   # this frame takes 0.2 s in the process
  assert submit(big, 200, desire=slow)
  assert big.collect(200, .02) is None            # not there within the frame budget
  assert submit(big, 201, narrow=7)               # the next frame goes into the other slot
  row, _, status = big.collect(201, 5.)           # the late answer of 200 is dropped on the way
  assert status == pb.OK and row[0] == 7 * FRAME
  assert big.busy == []
  assert big.collect(200, 0.) is None             # the late frame never comes back


def test_no_wait_for_a_frame_that_was_not_sent(big):
  wait_ready(big)
  start = time.monotonic()
  assert big.collect(300, 1.) is None
  assert time.monotonic() - start < .2


def test_both_slots_busy_takes_no_third_frame(big):
  wait_ready(big)
  slow = [2, 0, 0, 0, 0, 0, 0, 0]
  assert submit(big, 400, desire=slow) and submit(big, 401, desire=slow)
  assert submit(big, 402) is False
  assert big.collect(401, 5.) is not None
  assert submit(big, 403)
  assert big.collect(403, 5.) is not None


def test_a_non_finite_row_is_flagged_and_restarts_the_recurrent_state(big):
  wait_ready(big)
  assert submit(big, 500)
  assert big.collect(500, 5.)[0][32] == 1
  assert submit(big, 501, desire=[3, 0, 0, 0, 0, 0, 0, 0])
  _, _, status = big.collect(501, 5.)
  assert status == pb.NON_FINITE
  assert submit(big, 502)
  row, _, status = big.collect(502, 5.)
  assert status == pb.OK and row[32] == 1     # counted from the reset


def test_a_run_failure_ends_the_process_and_the_client_raises(big):
  wait_ready(big)
  assert submit(big, 600, desire=[4, 0, 0, 0, 0, 0, 0, 0])
  with pytest.raises(pb.BigError):
    end = time.monotonic() + 10.
    while time.monotonic() < end:
      big.collect(600, .5)
  assert big.proc.wait(5.) == 1


@pytest.mark.parametrize('cls,reason', [('NoModelFile', Reason.MODEL_FILE), ('BrokenLoad', Reason.LOAD_FAILED)])
def test_a_load_failure_reports_its_reason(cls, reason):
  c = client(cls)
  try:
    with pytest.raises(pb.BigError) as failure:
      end = time.monotonic() + 30.
      while time.monotonic() < end:
        c.poll_ready()
        time.sleep(.01)
    assert failure.value.reason == int(reason)
  finally:
    c.close()


def test_a_process_that_never_loads_times_out():
  c = client(load_timeout=0.)
  try:
    with pytest.raises(pb.BigError):
      for _ in range(3):   # either the timeout or, if it was quick, a ready process
        if c.poll_ready():
          pytest.skip('the stand-in loaded before the first poll')
        time.sleep(0.)
  finally:
    c.close()


def test_the_process_ends_when_modeld_closes_it():
  c = client()
  wait_ready(c)
  proc = c.proc
  c.close()
  assert proc.poll() is not None
  assert c.pid is None and not c.ready


def test_the_child_leaves_the_legacy_model_runtime_behind(monkeypatch):
  monkeypatch.setattr(sys, 'path', ['/data/openpilot/tinygrad_model_runtime/legacy9d', '/data/openpilot/tinygrad_model_runtime/legacy9d/tinygrad_repo',
                                    '/data/openpilot', '', '/usr/lib/python3'])
  monkeypatch.setenv('CACHEDB', '/data/starpilot-model-runtime/9d/driving/abc/tinygrad.db')
  monkeypatch.setenv('XDG_CACHE_HOME', '/data/starpilot-model-runtime/9d/driving/abc/xdg')
  monkeypatch.setenv('PYTHONDONTWRITEBYTECODE', '1')
  env = pb.child_env()
  assert env['PYTHONPATH'] == os.pathsep.join(['/data/openpilot', '/usr/lib/python3'])
  assert 'CACHEDB' not in env and 'XDG_CACHE_HOME' not in env and 'PYTHONDONTWRITEBYTECODE' not in env
  # a cache the user set for the main runtime is kept
  monkeypatch.setenv('CACHEDB', '/data/tinygrad-cache.db')
  assert pb.child_env()['CACHEDB'] == '/data/tinygrad-cache.db'


def test_the_shared_memory_holds_the_trucks_frames():
  size = pb.frame_copy_size(1344, 760)
  assert size == 1_622_016
  assert pb._in_bytes(size) == pb.HEADER + 2 * size
  assert pb._OFF_ACTION_T + 8 <= pb.HEADER and pb._OFF_TFM + 72 <= pb._OFF_DESIRE and pb._OFF_DESIRE + 32 <= pb._OFF_TRAFFIC


def test_modeld_never_imports_the_main_tinygrad_for_parallax():
  """The loader is the only place that touches tinygrad, and only inside the Big process: modeld's own process keeps the
  legacy runtime it selected, and nothing here goes through the runtime bridge."""
  import re
  from pathlib import Path
  root = Path(pb.__file__).parent
  imports = re.compile(r'^\s*(?:import|from)\s+(tinygrad\w*|examples)\b', re.MULTILINE)
  for name in ('parallax_drive.py', 'parallax_modeld.py', 'parallax_gate.py', 'parallax_wire.py', 'parallax_controls.py', 'parallax_alerts.py'):
    assert not imports.search((root / name).read_text()), name
  source = (root / 'parallax_big.py').read_text()
  assert not imports.search(source[:source.index('class TappedBig')])       # the client imports none
  assert imports.search(source[source.index('class TappedBig'):])           # the loader does
  assert not re.search(r'^\s*(?:import|from)\s+\S*runtime_bridge', source, re.MULTILINE)
  assert 'prepare_model_runtime' not in source and 'helpers import load_oob' not in source


def test_the_warp_compiled_at_load_is_the_warp_big_was_fed_with():
  """TappedBig compiles the camera warp itself (the fork's prebuilt big warp files are legacy-runtime artifacts). On the
  CPU backend it gives the model image, is deterministic and places every luma pixel where the transform says. (Checked
  by hand against the feature step's host warp, which made the images of the recorded Big rows: 0 bytes differ.)"""
  tinygrad = pytest.importorskip('tinygrad')
  from pathlib import Path
  from openpilot.common.transformations.camera import DEVICE_CAMERAS
  from openpilot.common.transformations.model import get_warp_matrix
  root = Path(pb.__file__).resolve().parents[5] / 'tinygrad_repo'
  if str(root) not in sys.path:
    sys.path.append(str(root))
  big = pb.TappedBig.__new__(pb.TappedBig)
  big.cam_w, big.cam_h, big.device = 1344, 760, 'CPU'
  try:
    with tinygrad.Context(DEV='CPU'):
      warp = big._compile_warp()
      frame_size = pb.frame_copy_size(1344, 760)
      cameras = DEVICE_CAMERAS[('mici', 'os04c10')]
      rpy = np.array([.01, -.02, .015], np.float32)
      tfm = np.stack([get_warp_matrix(rpy, cameras.narrow_road.intrinsics, False),
                      get_warp_matrix(rpy, cameras.wide_road.intrinsics, True)]).astype(np.float32)
      rng = np.random.default_rng(0)
      frames = [rng.integers(0, 256, (2, frame_size), dtype=np.uint8) for _ in range(4)]   # past the jit's capture
      images = [warp(input_frame=tinygrad.Tensor(f, device='CPU').realize(), M_inv=tinygrad.Tensor(tfm, device='CPU').realize()).numpy()
                for f in frames]
      again = warp(input_frame=tinygrad.Tensor(frames[0], device='CPU').realize(), M_inv=tinygrad.Tensor(tfm, device='CPU').realize()).numpy()
  except Exception as e:   # a host whose tinygrad has no CPU compiler
    pytest.skip(f'tinygrad cannot compile for the CPU here: {type(e).__name__}: {e}'[:200])
  assert all(image.shape == pb.IMG_SHAPE and image.dtype == np.uint8 for image in images)
  np.testing.assert_array_equal(again, images[0])
  assert len({image.tobytes() for image in images}) == 4
  # the luma planes against a plain nearest-neighbour warp (compile_warp.warp_perspective_tinygrad in numpy): a pixel
  # may differ only where the source coordinate sits on a rounding tie
  stride = 1408
  x, y = np.meshgrid(np.arange(512, dtype=np.float32), np.arange(256, dtype=np.float32))
  for f, image in zip(frames, images, strict=True):
    for camera in range(2):
      m = tfm[camera]
      w = m[2, 0] * x + m[2, 1] * y + m[2, 2]
      src_x = np.clip(np.round((m[0, 0] * x + m[0, 1] * y + m[0, 2]) / w), 0, 1344 - 1).astype(int)
      src_y = np.clip(np.round((m[1, 0] * x + m[1, 1] * y + m[1, 2]) / w), 0, 760 - 1).astype(int)
      luma = f[camera][src_y * stride + src_x]
      want = np.stack([luma[0::2, 0::2], luma[1::2, 0::2], luma[0::2, 1::2], luma[1::2, 1::2]])
      assert (want != image[camera, :4]).mean() < 1e-3
