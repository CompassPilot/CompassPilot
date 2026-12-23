"""Big's own driving outputs (Rivian-FSD): the first STOCK values of the tapped graph's row, parsed for modelV2.

While the tapped Big drives, modelV2 (lane lines, road edges, leads, pose, plan, meta and Big's action) is built from these
by the code modeld runs for a comma-format driving model. modeld's ModelState.run ends with

    outputs_dict = self.parser.parse_outputs(self.slice_outputs(model_output, self.output_slices))

where slice_outputs is {name: model_output[np.newaxis, part]}, output_slices is the graph's own metadata and the parser is
openpilot/selfdrive/modeld/parse_model_outputs.Parser. parse() is those two steps on the row's stock part, with the graph's
output_slices as the Big process sent them (parallax_big: with READY, so modeld never opens the 767 MB file). The result goes
through modeld's own get_action_from_model, fill_model_msg and fill_pose_msg like any model's.

The parser normalises some parts in place (the softmax of desire_state and desire_pred), so parse() works on a copy: the
head still reads the raw row.
"""
import os

import numpy as np

from openpilot.selfdrive.modeld.constants import ModelConstants as C
from openpilot.selfdrive.modeld.parallax.vision.taps import STOCK, WIDTH
from openpilot.selfdrive.modeld.parse_model_outputs import Parser

SEND_RAW_PRED = os.getenv('SEND_RAW_PRED')

# What modeld's fill_model_msg / fill_pose_msg / get_action_from_model index, as the parser must hand it over: a layout
# that parses to anything else is not one this modeld can publish
PARSED = {
  'plan': (1, C.IDX_N, C.PLAN_WIDTH), 'plan_stds': (1, C.IDX_N, C.PLAN_WIDTH),
  'lane_lines': (1, C.NUM_LANE_LINES, C.IDX_N, C.LANE_LINES_WIDTH), 'lane_lines_stds': (1, C.NUM_LANE_LINES, C.IDX_N, C.LANE_LINES_WIDTH),
  'lane_lines_prob': (1, 2 * C.NUM_LANE_LINES),
  'road_edges': (1, C.NUM_ROAD_EDGES, C.IDX_N, C.LANE_LINES_WIDTH), 'road_edges_stds': (1, C.NUM_ROAD_EDGES, C.IDX_N, C.LANE_LINES_WIDTH),
  'lead': (1, C.LEAD_MHP_SELECTION, C.LEAD_TRAJ_LEN, C.LEAD_WIDTH), 'lead_stds': (1, C.LEAD_MHP_SELECTION, C.LEAD_TRAJ_LEN, C.LEAD_WIDTH),
  'lead_prob': (1, C.LEAD_MHP_SELECTION),
  'desire_state': (1, C.DESIRE_PRED_WIDTH), 'desire_pred': (1, C.DESIRE_PRED_LEN, C.DESIRE_PRED_WIDTH),
  'meta': (1, 55),   # constants.Meta: engaged, 5 x 6 disengage predictions, 6 x 4 pedal and blinker predictions
  'pose': (1, C.POSE_WIDTH), 'pose_stds': (1, C.POSE_WIDTH),
  'wide_from_device_euler': (1, C.WIDE_FROM_DEVICE_WIDTH), 'wide_from_device_euler_stds': (1, C.WIDE_FROM_DEVICE_WIDTH),
  'road_transform': (1, C.POSE_WIDTH), 'road_transform_stds': (1, C.POSE_WIDTH),
}
_PARSER = Parser()
ACTION_MIN = 2   # action[0, 0] curvature * max(2.5, v)^2, action[0, 1] acceleration (modeld.get_action_from_model)


def parse(row: np.ndarray, slices: dict[str, slice]) -> dict[str, np.ndarray]:
  """Big's row -> the outputs dict modeld publishes from. row is not changed."""
  stock = np.array(row[:STOCK], dtype=np.float32)
  raw = stock.copy() if SEND_RAW_PRED else None
  outputs = _PARSER.parse_outputs({name: stock[np.newaxis, part] for name, part in slices.items()})
  if raw is not None:
    outputs['raw_pred'] = raw   # Big's stock outputs only, never the taps
  return outputs


def check_layout(layout) -> dict[str, slice]:
  """The slices of a layout {name: (start, stop)} modeld can drive from. Raises ValueError for any other."""
  if not isinstance(layout, dict) or not layout:
    raise ValueError('the Big process sent no output layout')
  slices = {}
  for name, bounds in layout.items():
    try:
      start, stop = (int(v) for v in bounds)
    except (TypeError, ValueError):
      raise ValueError(f'output {name} has no (start, stop)') from None
    if not 0 <= start < stop <= STOCK:
      raise ValueError(f'output {name} {start}:{stop} is outside Big\'s {STOCK} stock values')
    slices[str(name)] = slice(start, stop)
  try:
    outputs = parse(np.zeros(WIDTH, np.float32), slices)
  except Exception as e:
    raise ValueError(f'the output layout does not parse: {e}') from None
  for name, shape in PARSED.items():
    if name not in outputs or outputs[name].shape != shape:
      raise ValueError(f'output {name} parses to {outputs[name].shape if name in outputs else "nothing"}, modeld needs {shape}')
  action = outputs.get('action')
  if action is None or action.ndim != 2 or action.shape[0] != 1 or action.shape[1] < ACTION_MIN:
    raise ValueError('Big has no action output')
  return slices
