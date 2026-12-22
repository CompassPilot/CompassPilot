"""Stand-ins for parallax_big.TappedBig in the Big process (tests only: no GPU, no tinygrad).

FakeBig answers with a row made from its inputs, so a test can see that every input crossed the shared memory unchanged:
  row[0] sum of the narrow buffer, row[1] sum of the wide buffer, row[2:20] the transforms, row[20:28] the desire pulse it
  made, row[28:30] traffic convention, row[30:32] action_t, row[32] frames run since the last reset.
The first desire index is a control channel for the tests (the real graph ignores index 0): 2 = sleep 0.2 s on this frame,
3 = a non-finite row, 4 = raise.
"""
import time

import numpy as np

from openpilot.selfdrive.modeld.parallax.vision.taps import STOCK, WIDTH


class FakeBig:
  stock, width = STOCK, WIDTH

  def __init__(self, path, cam_w, cam_h):
    self.runs = 0
    self.prev_desire = np.zeros(8, np.float32)

  def warmup(self):
    self.reset()

  def reset(self):
    self.runs = 0
    self.prev_desire[:] = 0

  def run(self, frames, tfm, desire, traffic_convention, action_t):
    control = int(desire[0])
    if control == 2:
      time.sleep(.2)
    if control == 4:
      raise RuntimeError('chestnut failed with 1')
    desire = np.array(desire, np.float32)
    desire[0] = 0
    pulse = np.where(desire - self.prev_desire > .99, desire, 0)
    self.prev_desire[:] = desire
    self.runs += 1
    row = np.zeros(WIDTH, np.float32)
    row[0], row[1] = frames[0].sum(dtype=np.float64), frames[1].sum(dtype=np.float64)
    row[2:20] = np.asarray(tfm).ravel()
    row[20:28], row[28:30], row[30:32] = pulse, traffic_convention, action_t
    row[32] = self.runs
    if control == 3:
      row[100] = np.nan
    return row


class NoModelFile:
  def __init__(self, path, cam_w, cam_h):
    raise ValueError(f'Parallax model file is missing: {path}')


class BrokenLoad:
  def __init__(self, path, cam_w, cam_h):
    raise RuntimeError('graph did not compile')
