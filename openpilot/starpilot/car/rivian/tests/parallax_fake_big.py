"""Stand-ins for parallax_big.TappedBig in the Big process (tests only: no GPU, no tinygrad).

FakeBig answers with a row made from its inputs, so a test can see that every input crossed the shared memory unchanged:
  row[0] sum of the narrow buffer, row[1] sum of the wide buffer, row[2:20] the transforms, row[20:28] the desire pulse it
  made, row[28:30] traffic convention, row[30:32] action_t, row[32] frames run since the last reset.
The rest of the row is one a model could give: a straight plan at SPEED, Big's own action (ACTION) and zero taps, in the
tapped graph's real output layout (output_slices), so modeld can parse it and comma's head can run on it.

A control code makes a frame misbehave: the first desire value (the real graph ignores index 0), or, for tests that reach
the process through modeld's hooks, the second byte of a narrow camera buffer that starts with MARK:
  2 sleep 0.2 s    3 non-finite stock outputs    4 raise (the process ends)    5 never answer (hung)
  6 a slow answer (60 ms)    7 non-finite taps, finite stock outputs    8 the process dies at once
"""
import os
import time

import numpy as np

from openpilot.selfdrive.modeld.constants import ModelConstants, Plan
from openpilot.selfdrive.modeld.parallax.vision.taps import STOCK, WIDTH

# the tapped graph's output_slices (big_driving_parallax_tinygrad.pkl, metadata.output_slices)
LAYOUT = {'lane_lines': (0, 528), 'lane_lines_prob': (528, 536), 'road_edges': (536, 800), 'meta': (800, 855),
          'desire_pred': (855, 887), 'pose': (887, 899), 'wide_from_device_euler': (899, 905), 'road_transform': (905, 917),
          'plan': (917, 1907), 'lead': (1907, 2051), 'lead_prob': (2051, 2054), 'desire_state': (2054, 2062),
          'action': (2062, 2066), 'hidden_state': (2066, 18450), 'off_policy_action': (18450, 18454), 'pad': (18454, 18456)}
SPEED = 8.5
ACTION = (1.2, .35)   # action[0]: curvature * max(2.5, v)^2, action[1]: acceleration
SLOW, HUNG = .06, 30.
MARK = 255


def model_row(speed=SPEED, action=ACTION) -> np.ndarray:
  row = np.zeros(WIDTH, np.float32)
  start = LAYOUT['plan'][0]
  plan = row[start:start + ModelConstants.IDX_N * ModelConstants.PLAN_WIDTH].reshape(ModelConstants.IDX_N, -1)
  plan[:, Plan.POSITION.start] = np.array(ModelConstants.T_IDXS) * speed
  plan[:, Plan.VELOCITY.start] = speed
  row[LAYOUT['action'][0]:LAYOUT['action'][0] + 2] = action
  return row


class FakeBig:
  stock, width = STOCK, WIDTH
  output_slices = {name: slice(*bounds) for name, bounds in LAYOUT.items()}

  def __init__(self, path, cam_w, cam_h):
    self.runs = 0
    self.prev_desire = np.zeros(8, np.float32)

  def warmup(self):
    self.reset()

  def reset(self):
    self.runs = 0
    self.prev_desire[:] = 0

  def run(self, frames, tfm, desire, traffic_convention, action_t):
    control = int(desire[0]) or (int(frames[0][1]) if frames[0][0] == MARK else 0)
    if control == 2:
      time.sleep(.2)
    if control == 4:
      raise RuntimeError('chestnut failed with 1')
    if control == 5:
      time.sleep(HUNG)
    if control == 6:
      time.sleep(SLOW)
    if control == 8:
      os._exit(3)
    desire = np.array(desire, np.float32)
    desire[0] = 0
    pulse = np.where(desire - self.prev_desire > .99, desire, 0)
    self.prev_desire[:] = desire
    self.runs += 1
    row = model_row()
    row[0], row[1] = frames[0].sum(dtype=np.float64), frames[1].sum(dtype=np.float64)
    row[2:20] = np.asarray(tfm).ravel()
    row[20:28], row[28:30], row[30:32] = pulse, traffic_convention, action_t
    row[32] = self.runs
    if control == 3:
      row[100] = np.nan
    if control == 7:
      row[STOCK + 5] = np.nan
    return row


class SlowLoad(FakeBig):
  """Takes a moment to load, like the real graph (26-42 s on the truck)."""
  def __init__(self, path, cam_w, cam_h):
    time.sleep(.4)
    super().__init__(path, cam_w, cam_h)


class NoLayout(FakeBig):
  output_slices = None


class OtherLayout(FakeBig):
  """A graph whose stock outputs are laid out another way: modeld could not publish from it."""
  output_slices = {**FakeBig.output_slices, 'plan': slice(917, 1900)}


class NoModelFile:
  def __init__(self, path, cam_w, cam_h):
    raise ValueError(f'Parallax model file is missing: {path}')


class BrokenLoad:
  def __init__(self, path, cam_w, cam_h):
    raise RuntimeError('graph did not compile')
