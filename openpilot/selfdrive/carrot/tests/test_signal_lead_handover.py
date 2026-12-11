"""Normal active ACC follows the upstream lead-relative stop handover policy.

The user explicitly chose lead priority over possibly misassigned signal reds.
Transient vision leads can consequently open this exception; these host tests
record that known limitation, not a lane-association or vehicle-safety claim.
"""
import ast
from types import SimpleNamespace as NS

import pytest

from openpilot.selfdrive.carrot.signal_assist import SignalAssist
from openpilot.selfdrive.carrot.signal_start_guard import SignalStartGuard
from openpilot.selfdrive.carrot.tests.test_signal_start_guard import observation
from tools.signal_analysis.replay_signal_assist import REPO, planner_class
from tools.signal_analysis.test_signal_assist_planner import inputs


def setup():
  cls, _ = planner_class((REPO/'openpilot/selfdrive/carrot/carrot_functions.py').read_text(encoding='utf8'))
  p = cls(start_guard=SignalStartGuard(), signal_assist=SignalAssist())
  sm = inputs(distance=320./31.)
  for i in range(15):
    update(p, sm, i*.05)
  assert p.start_decision.hold and p.signal_decision.hold
  return p, sm


def update(p, sm, t, color='red', mode='acc'):
  ctx = dict(now=t, enabled=True, valid=True, drive=True)
  old = dict(timestamp=t, frame_id=round(t*1000), session='camera', tracks=[dict(
    id=1, box=[640,250,680,270], state=color, age=0., observations=10, evidence={'raw':color})])
  p.update(sm, 80., mode, start_observation=observation(t, color), start_context=ctx,
           signal_observation=old, signal_context=ctx)


def final_output(p):
  path = REPO/'openpilot/selfdrive/controls/lib/longitudinal_planner.py'
  cls = next(n for n in ast.parse(path.read_text(encoding='utf8')).body if isinstance(n, ast.ClassDef) and n.name=='LongitudinalPlanner')
  method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name=='apply_signal_start_guard')
  ns = {}; exec(compile(ast.Module([method], type_ignores=[]), str(path), 'exec'), ns)
  output = NS(output_should_stop=False, output_v_target_now=1., output_a_target=.2)
  ns['apply_signal_start_guard'](output, p, 0.)
  return output


def assert_red_veto(p):
  assert p.start_decision.hold and p.signal_decision.hold
  assert p.xState.name == 'e2eStopped' and p.v_cruise == 0 and p.stop_dist == 0
  assert not p.start_decision.green_confirmed and not p.start_decision.released
  output = final_output(p)
  assert output.output_should_stop and output.output_v_target_now == 0 and output.output_a_target <= 0


def active_acc(sm):
  # Supply the actual production fields; missing fields never prove permission.
  sm['selfdriveState'].enabled = True
  sm['carControl'] = NS(enabled=True, longActive=True, cruiseControl=NS(override=False, cancel=True))
  cs = sm['carState']
  cs.canValid = True
  cs.gearShifter = 'drive'
  cs.cruiseState = NS(available=True)
  cs.activateCruise = 0
  cs.buttonEvents = []
  cs.brakeHoldActive = cs.parkingBrake = False
  return sm


def assert_lead_priority(p):
  assert not p.start_decision.hold and not p.signal_decision.hold
  assert p.start_decision.reason == p.signal_decision.reason == 'lead_follow'
  assert not p.start_decision.green_confirmed and not p.start_decision.released
  assert not p.signal_decision.red_sign and not p.signal_decision.released
  assert p.start_guard.hold and p.signal_assist.hold  # effective output, not red-memory deletion
  assert p.xState.name == 'lead' and p.stop_dist == 1000.
  assert not final_output(p).output_should_stop


@pytest.mark.parametrize('distance', [4., 11.99, 12., 12.01, 100., 0., -1., float('nan'), float('inf')])
@pytest.mark.parametrize('mode', ['acc', 'blended'])
def test_qualified_lead_range_and_finite_boundary(distance, mode):
  p, sm = setup()
  active_acc(sm)
  sm['radarState'].leadOne = NS(status=True, dRel=distance, vLead=1.)
  update(p, sm, 1., mode=mode)
  if 0 < distance < 12.:
    assert_lead_priority(p)
  else:
    assert_red_veto(p)
  assert 'audioRefuse' not in p.events.events  # notice muting has no control permission
  assert p.signal_observation_color == 1


@pytest.mark.parametrize('loss', ['missing', 'outside'])
def test_lead_priority_keeps_red_memory_for_immediate_loss(loss):
  p, sm = setup()
  active_acc(sm)
  sm['radarState'].leadOne = NS(status=True, dRel=4., vLead=0.)
  for i in range(20, 40):
    update(p, sm, i*.05, 'unknown')
    assert_lead_priority(p)
  if loss == 'missing':
    sm['radarState'].leadOne.status = False
  else:
    sm['radarState'].leadOne.dRel = 12.
  update(p, sm, 2., 'unknown')
  assert_red_veto(p)


@pytest.mark.parametrize('inhibit', ['soft_hold', 'user_stop'])
def test_driver_holds_survive_qualifying_lead(inhibit):
  p, sm = setup()
  active_acc(sm)
  sm['radarState'].leadOne = NS(status=True, dRel=4.)
  if inhibit == 'soft_hold':
    sm['carState'].softHoldActive = 1
  else:
    p.user_stop_distance = 0.
  update(p, sm, 1.)
  assert_red_veto(p)


def set_model_stop(sm, distance):
  sm['modelV2'].position.x = [distance*i/31. for i in range(33)]


def test_known_transient_lead_can_open_user_selected_exception_for_450ms():
  p, sm = setup()
  active_acc(sm)
  set_model_stop(sm, 32.216)
  for i in range(20, 45):
    update(p, sm, i*.05, 'unknown')
  assert p.xStop == pytest.approx(32.216)
  sm['radarState'].leadOne = NS(status=True, dRel=32.605, vLead=1.)
  for i in range(45, 54):
    update(p, sm, i*.05, 'unknown')
    assert sm['radarState'].leadOne.dRel - p.xStop < 2.
    assert_lead_priority(p)
  sm['radarState'].leadOne.status = False
  for i in range(54, 65):
    update(p, sm, i*.05, 'unknown')
    assert_red_veto(p)


def test_known_model_relative_boundary_can_toggle_effective_red_veto():
  p, sm = setup()
  active_acc(sm)
  sm['radarState'].leadOne = NS(status=True, dRel=4.15, vLead=0.)
  sides = set()
  frame = 20
  for stop in (2.152, 2.146)*4:
    set_model_stop(sm, stop)
    for _ in range(25):
      update(p, sm, frame*.05, 'unknown')
      frame += 1
      eligible = sm['radarState'].leadOne.dRel - p.xStop < 2.
      sides.add(eligible)
      assert_lead_priority(p) if eligible else assert_red_veto(p)
  assert sides == {True, False}  # actual production filters crossed the old exception


@pytest.mark.parametrize('condition', ['mode_off', 'no_red', 'confirmed_green'])
def test_native_stop_to_lead_handover_remains_when_auxiliary_red_does_not_hold(condition):
  p, sm = setup()
  if condition == 'mode_off':
    p.start_guard.reset(); p.signal_assist.reset()
  elif condition == 'no_red':
    cls, _ = planner_class((REPO/'openpilot/selfdrive/carrot/carrot_functions.py').read_text(encoding='utf8'))
    p = cls(start_guard=SignalStartGuard(), signal_assist=SignalAssist())
  else:
    for i in range(20, 45):
      update(p, sm, i*.05, 'green')
    assert not p.start_decision.hold and not p.signal_decision.hold
  p.xState = type(p.xState).e2eStopped
  sm['radarState'].leadOne = NS(status=True, dRel=4., vLead=1.)
  if condition == 'mode_off':
    ctx = dict(now=3., enabled=False, valid=True, drive=True)
    p.update(sm, 80., 'acc', start_context=ctx, signal_context=ctx)
  else:
    update(p, sm, 3., 'green' if condition == 'confirmed_green' else 'unknown')
  assert p.xState.name == 'lead' and not p.start_decision.hold and not p.signal_decision.hold
  assert not final_output(p).output_should_stop


@pytest.mark.parametrize('fault', ['no_control', 'no_enabled', 'disabled', 'long_inactive', 'override',
    'sd_off', 'can_invalid', 'park', 'unavailable', 'negative_request', 'cancel_press', 'cancel_release',
    'soft_one', 'soft_two', 'brake_hold', 'parking_brake', 'explicit_stop', 'invalid_context'])
def test_qualifying_range_never_opens_driver_or_control_inhibits(fault):
  p, sm = setup()
  active_acc(sm)
  sm['radarState'].leadOne = NS(status=True, dRel=4.)
  cs, cc = sm['carState'], sm['carControl']
  if fault == 'no_control': del sm['carControl']
  elif fault == 'no_enabled': del cc.enabled
  elif fault == 'disabled': cc.enabled = False
  elif fault == 'long_inactive': cc.longActive = False
  elif fault == 'override': cc.cruiseControl.override = True
  elif fault == 'sd_off': sm['selfdriveState'].enabled = False
  elif fault == 'can_invalid': cs.canValid = False
  elif fault == 'park': cs.gearShifter = 'park'
  elif fault == 'unavailable': cs.cruiseState.available = False
  elif fault == 'negative_request': cs.activateCruise = -1
  elif fault in ('cancel_press', 'cancel_release'):
    cs.buttonEvents = [NS(type='cancel', pressed=fault == 'cancel_press')]
  elif fault == 'soft_one': cs.softHoldActive = 1
  elif fault == 'soft_two': cs.softHoldActive = 2
  elif fault == 'brake_hold': cs.brakeHoldActive = True
  elif fault == 'parking_brake': cs.parkingBrake = True
  elif fault == 'explicit_stop': p.user_stop_distance = 0.
  ctx = dict(now=1., enabled=True, valid=fault != 'invalid_context', drive=True)
  p.update(sm, 80., 'acc', start_observation=observation(1., 'unknown'), start_context=ctx,
           signal_context=ctx)
  assert p.start_decision.reason != 'lead_follow'
  assert p.start_decision.hold and p.start_guard.hold
  assert final_output(p).output_should_stop


@pytest.mark.parametrize('pedal', ['gasPressed', 'brakePressed'])
def test_pedal_override_is_not_lead_permission(pedal):
  p, sm = setup(); active_acc(sm)
  sm['radarState'].leadOne = NS(status=True, dRel=4.)
  setattr(sm['carState'], pedal, True)
  update(p, sm, 1., 'unknown')
  assert p.start_decision.reason != 'lead_follow'
  assert p.signal_decision.reason != 'lead_follow'


@pytest.mark.parametrize('model_stop', [float('nan'), float('inf'), -float('inf')])
def test_nonfinite_filtered_model_cannot_qualify_a_lead(model_stop):
  p, sm = setup(); active_acc(sm)
  sm['radarState'].leadOne = NS(status=True, dRel=4.)
  p.update_stop_dist = lambda value: model_stop
  update(p, sm, 1., 'unknown')
  assert p.start_decision.reason != 'lead_follow'
  assert p.start_guard.hold and final_output(p).output_should_stop


def restore_saved_readers(run, monkeypatch):
  """Exercise the production mode poll and 10/20/30/40-cycle parameter reader."""
  from openpilot.selfdrive.carrot import signal_mode
  source = (REPO/'openpilot/selfdrive/carrot/carrot_functions.py').read_text(encoding='utf8')
  node = next(n for n in ast.parse(source).body if isinstance(n, ast.ClassDef) and n.name == 'CarrotPlanner')
  method = next(n for n in node.body if isinstance(n, ast.FunctionDef) and n.name == '_params_update')
  namespace = run.p.update.__func__.__globals__
  exec(compile(ast.Module([method], type_ignores=[]), 'actual_params_reader', 'exec'), namespace)
  type(run.p)._params_update = namespace['_params_update']
  values = dict(MyDrivingMode=3, MyDrivingModeAuto=0, TrafficLightDetectMode=2,
                SignalAssistMode=2, StopDistanceCarrot=520, TrafficStopDistanceAdjust=0,
                TFollowGap1=50, TFollowGap2=100, TFollowGap3=150, TFollowGap4=200,
                LeadAccelResponse=3, LeadAccelResponseTF1=4, LeadAccelResponseTF2=3,
                LeadAccelResponseTF3=2, LeadAccelResponseTF4=1, DynamicTFollowLC=80,
                SpeedTFFactor=10, TFollowDecelBoost=0, AutoNaviSpeedDecelRate=120,
                AChangeCostStarting=10, VEgoStopping=1)
  class SavedParams:
    def get_bool(self, name): return bool(values.get(name, False))
    def get_int(self, name): return int(values.get(name, 0))
    def get_float(self, name): return float(values.get(name, 0))
  run.p.params = SavedParams()
  for _ in range(40):
    run.p._params_update()
  assert run.p.myDrivingMode.value == 3 and run.p.trafficLightDetectMode == 2
  assert run.p.stop_distance == 5.2 and run.p.trafficStopDistanceAdjust == 0
  assert run.p.tFollowGap1 == .5 and run.p.leadAccelResponseTF[0] == 4
  # RunningPlanner normally replaces the mode lookup for withdrawal scenarios;
  # restore its real function and fake only the native Params storage boundary.
  import importlib
  namespace_mode = {}
  exec(compile((REPO/'openpilot/selfdrive/carrot/signal_mode.py').read_text(encoding='utf8'),
               'actual_signal_mode_reader', 'exec'), namespace_mode)
  namespace_mode['_params'] = run.p.params
  monkeypatch.setattr(signal_mode, 'signal_mode', namespace_mode['signal_mode'])
  return values


@pytest.mark.parametrize('color', ['red', 'unknown', 'green'])
@pytest.mark.parametrize('stay', [False, True])
def test_real_mode_saved_settings_transport_to_mpc_and_final_guard(monkeypatch, tmp_path, color, stay):
  from openpilot.selfdrive.carrot.tests.test_signal_off_release import RunningPlanner
  from openpilot.selfdrive.carrot.tests.test_signal_departure import current_mpc
  run = RunningPlanner(monkeypatch, tmp_path, mode=2, stay=stay, lead=False,
                       speed=0., planner_mode='acc', acquire=False)
  active_acc(run.sm)
  saved = restore_saved_readers(run, monkeypatch)
  run.sm['selfdriveState'].personality = 0
  for _ in range(15):
    run.tick(color='red', elapsed=.05)
  assert run.runtime.guard.hold and run.p.start_decision.hold
  run.sm['radarState'].leadOne = NS(status=True, dRel=4., vLead=2., radar=False)
  for cycle in range(20):
    mpc = run.tick(color=color, elapsed=.05)
    assert not run.p.start_decision.hold and run.p.start_decision.reason == 'lead_follow'
    assert not run.p.start_decision.green_confirmed and not run.p.start_decision.released
    assert not final_output(run.p).output_should_stop
    assert run.p.xState.name == 'lead' and run.p.stop_dist == 1000.
    assert mpc.source != 'e2e' and mpc.params[0, 2] > 0.
    assert mpc.params[0, 7] == pytest.approx(5.2)
    assert run.p.carrot_stay_stop is stay  # no deletion of the real navigation state
    if cycle > 0:
      assert run.p.v_cruise > 0
  assert saved['VEgoStopping'] * .01 == .01 and saved['StopDistanceCarrot'] == 520
  # Current red reacquires during a bypass; unknown retains existing red. A
  # real confirmed green may legitimately retire the guard's internal latch.
  if color != 'green':
    run.sm['radarState'].leadOne.status = False
    run.tick(color='unknown', elapsed=.05)
    assert run.p.start_decision.hold and final_output(run.p).output_should_stop
    assert current_mpc(run.p, run.sm).source == 'e2e'


@pytest.mark.parametrize('fault', ['stale_control', 'stale_radar', 'stale_model', 'invalid_can'])
def test_actual_runtime_health_withdraws_lead_exception(monkeypatch, tmp_path, fault):
  from openpilot.selfdrive.carrot.tests.test_signal_off_release import RunningPlanner
  run = RunningPlanner(monkeypatch, tmp_path, stay=False, lead=False, speed=0.)
  active_acc(run.sm)
  run.sm['radarState'].leadOne = NS(status=True, dRel=4., vLead=2.)
  run.tick()
  assert not run.p.start_decision.hold and run.runtime.guard.hold
  if fault == 'invalid_can':
    run.sm['carState'].canValid = False
  else:
    run.sm.valid[{'stale_control': 'carControl', 'stale_radar': 'radarState',
                  'stale_model': 'modelV2'}[fault]] = False
  run.tick()
  assert run.p.start_decision.hold and final_output(run.p).output_should_stop


def test_same_batch_cancel_negative_request_reaches_planner_then_existing_controls_off():
  from openpilot.cereal import car, log
  from openpilot.selfdrive.car.tests.test_carrot_cruise_buttons import make_remote_helper
  from openpilot.selfdrive.car.car_specific import CarSpecificEvents
  from openpilot.selfdrive.selfdrived.state import StateMachine
  helper, cs, cc = make_remote_helper(None, enabled=True)
  # The parser's same-batch press/release evidence survives even when the
  # public final transition list is empty. Exercise its real VCruise consumer.
  cs.buttonEvents = []
  helper._update_cruise_buttons(cs, cc, 80., paddle_cancel_seen=True)
  assert helper._cruise_cancel_state and helper._activate_cruise == -1
  cs.activateCruise = helper._activate_cruise  # actual card publication field
  p, sm = setup(); active_acc(sm)
  sm['carState'].activateCruise = cs.activateCruise
  sm['radarState'].leadOne = NS(status=True, dRel=4.)
  update(p, sm, 1., 'unknown')
  assert p.start_decision.hold and p.start_decision.reason != 'lead_follow'
  # CarControl still reflects the previous enabled frame here. The existing
  # common-events path consumes that negative request and disables controls.
  events = CarSpecificEvents(NS(pcmCruise=False, openpilotLongitudinalControl=True))
  state = StateMachine(); state.state = log.SelfdriveState.OpenpilotState.enabled
  enabled, _ = state.update(events.create_common_events(cs, car.CarState(), pcm_enable=False))
  assert not enabled
  # The next card cycle resets the request to zero; it is not a planner latch.
  # Current enabled/longActive context now removes permission independently.
  sm['carState'].activateCruise = 0
  sm['selfdriveState'].enabled = sm['carControl'].enabled = sm['carControl'].longActive = enabled
  ctx = dict(now=1.05, enabled=enabled, valid=True, drive=True)
  p.update(sm, 80., 'acc', start_context=ctx, signal_context=ctx)
  assert p.start_decision.reason != 'lead_follow'
  assert not sm['carControl'].enabled and not sm['carControl'].longActive


def test_suppressed_lead_warning_does_not_consume_later_red_refusal():
  p, sm = setup(); active_acc(sm)
  p.start_guard.warned = False
  sm['radarState'].leadOne = NS(status=True, dRel=4.)
  update(p, sm, 1., 'unknown')
  assert p.start_decision.reason == 'lead_follow' and not p.start_decision.warn
  assert not p.start_guard.warned
  sm['radarState'].leadOne.status = False
  update(p, sm, 1.05, 'unknown')
  assert p.start_decision.hold and p.start_decision.warn
  assert p.start_guard.warned


@pytest.mark.parametrize('order', ['native_first', 'auxiliary_first'])
@pytest.mark.parametrize('planner_mode', ['acc', 'blended'])
def test_native_episode_lead_handover_then_same_cycle_loss_and_off(monkeypatch, tmp_path, order, planner_mode):
  from openpilot.selfdrive.carrot.tests.test_signal_off_release import native_episode, published_source, stop_output
  # Once normal ACC follows the lead, both native/aux provenance belongs to
  # the old stop episode. After lead loss+OFF, the real native FSM must match
  # the same ordinary lead-to-model transition with the auxiliary mode OFF.
  traces = []
  for source in (published_source(), None):
    with monkeypatch.context() as patch:
      run = native_episode(patch, tmp_path, order, planner_mode, source)
      active_acc(run.sm)
      run.sm['radarState'].leadOne = NS(status=True, dRel=4., vLead=2.)
      if source is not None:
        run.selection[0] = 0  # baseline normal native lead handover, no auxiliary veto
      run.tick(elapsed=.6)
      assert run.p.xState.name == 'lead' and run.p.stop_dist == 1000.
      if source is None:
        assert run.runtime.guard.hold and not run.p.start_decision.hold
        assert not run.p._signal_stop_owned and not run.p._signal_stop_native
      run.sm['radarState'].leadOne.status = False
      run.selection[0] = 0
      trace = []
      for _ in range(3):
        trace.append(stop_output(run, run.tick(elapsed=.6)))
        assert not run.runtime.guard.hold
      traces.append(trace)
  assert traces[0] == traces[1]
