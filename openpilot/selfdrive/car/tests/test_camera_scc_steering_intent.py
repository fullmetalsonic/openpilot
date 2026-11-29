import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from openpilot.cereal import car
from openpilot.selfdrive.car import cruise
from opendbc.car.hyundai.carstate import CarState
from opendbc.car.hyundai.values import Buttons, HyundaiFlags


@pytest.fixture
def setup_driver(monkeypatch):
  def setup(auto_engage=0, auto_cruise=0):
    class Settings:
      def __init__(self, *args):
        pass

      def get_int(self, key):
        return {"AutoEngage": auto_engage, "AutoCruiseControl": auto_cruise, "CruiseButtonLongDelay": 40,
                "CruiseSpeedUnit": 10, "CruiseSpeedUnitBasic": 1, "CancelButtonMode": 1}.get(key, 0)

      def get_float(self, key):
        return float(self.get_int(key))

      def get_bool(self, key):
        return False

    monkeypatch.setattr(cruise, "Params", Settings)
    monkeypatch.setattr(cruise, "CommandReader", lambda *args: SimpleNamespace(read=lambda **kwargs: None))
    cp = car.CarParams(brand="hyundai", flags=int(HyundaiFlags.CANFD | HyundaiFlags.CAMERA_SCC),
                       openpilotLongitudinalControl=True, pcmCruise=False)
    state = CarState.__new__(CarState)
    state.CP = cp
    state.main_enabled = auto_engage == 2
    state.manual_main_off_latched = False
    state.MainMode_ACC = False
    helper = cruise.VCruiseCarrot(cp)
    cs = car.CarState(canValid=True, gearShifter="drive", vEgo=20., vEgoCluster=20.)
    sm = type("Messages", (dict,), {"alive": {"longitudinalPlan": False, "radarState": False,
                                             "drivingModelData": False}, "seen": {"carrotMan": False},
                                             "all_checks": lambda self, services: True})(
      carControl=car.CarControl(enabled=False, latActive=False, longActive=False))

    def tick(stock_main, *, main_release=False, button=Buttons.NONE, event=None):
      state.MainMode_ACC = stock_main
      state._update_canfd_main_enabled(button, main_release)
      cs.cruiseState.available = state.main_enabled  # Initialized/ready card path.
      cs.buttonEvents = [] if event is None else [car.CarState.ButtonEvent(type=event[0], pressed=event[1])]
      helper.update_v_cruise(cs, sm, True)
      cs.latEnabled = helper._lat_enabled  # Same publication as card.update.
      return cs

    return state, helper, tick
  return setup


@pytest.mark.parametrize("frame", (50, 51))
@pytest.mark.parametrize("command, off_request", ((None, 0), ("paddleDecel", -2), ("cancel", -3)))
def test_stock_cruise_handover_yields_to_same_frame_bluetooth_off(setup_driver, frame, command, off_request):
  state, helper, tick = setup_driver(auto_cruise=1)
  tick(False)
  state.stock_adopt_pending, state.stock_adopt_frames = True, 0
  state.MainMode_ACC, state.ACCMode = True, 1
  state._update_stock_adopt(True, 87 / 3.6)
  helper.stock_adopt_kph = state.stock_adopt_kph
  helper.frame = frame - 1
  helper.bluetooth_commands = SimpleNamespace(read=lambda allowed, **kwargs: command if allowed else None)

  tick(True)

  assert helper._activate_cruise == (off_request or int(frame == 50))
  assert helper.v_cruise_kph == pytest.approx(72 if off_request else 87)
  assert helper._cruise_ready == (command == "paddleDecel")
  if off_request:
    state._update_stock_adopt(True, 87 / 3.6, off_requested=helper._activate_cruise < 0)
    assert not state.stock_adopt_pending and state.stock_adopt_kph == 0.0


@pytest.mark.parametrize("auto_engage", (0, 1, 2))
def test_stock_main_feedback_does_not_create_a_driver_enable(setup_driver, auto_engage):
  state, helper, tick = setup_driver(auto_engage)
  for stock_main in [False] * 5 + [True] * 20 + [False] * 5 + [True] * 20:
    cs = tick(stock_main)
    assert state.main_enabled == (auto_engage == 2)
    assert cs.latEnabled == (auto_engage > 0)
    assert helper._activate_cruise == 0


def test_driver_lfa_toggle_remains_off_through_stock_main_changes(setup_driver):
  _, _, tick = setup_driver()
  assert not tick(True).latEnabled
  for expected in (True, False, True, False):
    tick(True, event=("lfaButton", True))
    assert tick(True, event=("lfaButton", False)).latEnabled == expected
    for main in (False, True, True):
      assert tick(main).latEnabled == expected


def test_driver_main_button_can_arm_then_disable_while_oem_main_stays_on(setup_driver):
  state, _, tick = setup_driver()
  assert not tick(True).latEnabled
  assert tick(True, main_release=True).latEnabled
  tick(True, main_release=True)
  assert not state.main_enabled
  # Explicit LFA off must survive subsequent OEM MAIN feedback as well.
  tick(True, event=("lfaButton", True))
  assert not tick(True, event=("lfaButton", False)).latEnabled
  for main in (True, False, True):
    assert not tick(main).latEnabled


@pytest.mark.parametrize("button,event", [(Buttons.RES_ACCEL, "accelCruise"), (Buttons.SET_DECEL, "decelCruise")])
def test_driver_set_resume_can_enable_after_automatic_stock_main(setup_driver, button, event):
  state, _, tick = setup_driver()
  assert not tick(True).latEnabled
  tick(True, button=button, event=(event, True))
  assert tick(True, event=(event, False)).latEnabled
  assert state.main_enabled


@pytest.mark.parametrize("always_lateral", (False, True))
def test_production_lateral_gate_remains_closed_without_driver_intent(setup_driver, always_lateral):
  _, _, tick = setup_driver()
  source = Path(__file__).resolve().parents[2] / "controls/controlsd.py"
  node = next(node for node in ast.parse(source.read_text(encoding="utf-8")).body
              if isinstance(node, ast.FunctionDef) and node.name == "lateral_control_allowed")
  scope = {}
  exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), scope)
  for main in (False, True, True, False, True):
    cs = tick(main)
    assert not scope["lateral_control_allowed"](False, always_lateral, cs.latEnabled,
                                                False, False, False, False, False)


@pytest.fixture
def sorento_chain(setup_driver):
  """Real DBC parsers and production receive/publication blocks, without IPC.

  The selected blocks execute unchanged; the complete card/controlsd processes
  and actual Panda forwarding still require Linux/device verification.
  """
  from collections import deque

  from opendbc.can import CANPacker
  from opendbc.car import Bus, create_button_events, structs
  from opendbc.car.common.conversions import Conversions as CV
  from opendbc.car.hyundai.carstate import BUTTONS_DICT, READY_COUNT_OK
  from opendbc.car.hyundai.values import CAR
  from openpilot.selfdrive.car.tests.test_paddle_gap import MemoryParams
  from openpilot.selfdrive.carrot.paddle_gap import PaddleGapWriter

  root = Path(__file__).resolve().parents[4]

  def method(path, cls, name):
    tree = ast.parse((root / path).read_text(encoding="utf-8"))
    owner = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls)
    return next(n for n in owner.body if isinstance(n, ast.FunctionDef) and n.name == name)

  def assignment(node, target):
    return isinstance(node, ast.Assign) and any(ast.unparse(t) == target for t in node.targets)

  body = method("opendbc_repo/opendbc/car/hyundai/carstate.py", "CarState", "update_canfd").body
  main_start = next(i for i, n in enumerate(body) if assignment(n, "prev_main_buttons"))
  main_end = next(i for i, n in enumerate(body) if assignment(n, "ret.cruiseState.available"))
  buttons_start = next(i for i, n in enumerate(body) if assignment(n, "prev_cruise_buttons"))
  buttons_end = next(i for i, n in enumerate(body) if isinstance(n, ast.Expr) and
                     isinstance(n.value, ast.Call) and ast.unparse(n.value.func) == "self.cruise_buttons.extend")
  tail_start = next(i for i, n in enumerate(body) if assignment(n, "paddle_button"))
  receive = compile(ast.Module(body=body[main_start:main_end + 1] + body[buttons_start:buttons_end + 1] +
                               body[tail_start:-1], type_ignores=[]), "<CarState MAIN/buttons>", "exec")
  card_body = method("openpilot/selfdrive/car/card.py", "Car", "state_update").body
  publication = compile(ast.Module(body=[n for n in card_body if any(assignment(n, target) for target in
    ("CS.softHoldActive", "CS.activateCruise", "CS.latEnabled", "self.CI.CS.softHoldActive"))], type_ignores=[]),
    "<card cruise publication>", "exec")
  assert len([n for n in card_body if assignment(n, "CS.latEnabled")]) == 1
  control = ast.parse((root / "openpilot/selfdrive/controls/controlsd.py").read_text(encoding="utf-8"))
  gate = next(n for n in control.body if isinstance(n, ast.FunctionDef) and n.name == "lateral_control_allowed")
  scope = {}
  exec(compile(ast.Module(body=[gate], type_ignores=[]), "<controlsd lateral gate>", "exec"), scope)
  writers = []

  def make(message):
    state, helper, initial_tick = setup_driver()
    cs = initial_tick(False)
    state.CP.carFingerprint = CAR.KIA_SORENTO_HEV_4TH_GEN
    state.CP.safetyConfigs = [{"safetyModel": "hyundaiCanfd"}]
    if message == "CRUISE_BUTTONS_ALT":
      state.CP.flags |= int(HyundaiFlags.CANFD_ALT_BUTTONS)
    parsers = state.get_can_parsers(state.CP)
    cp, cp_cam = parsers[Bus.pt], parsers[Bus.cam]
    for name in (message, "GEAR"):
      if name not in cp.vl:
        cp._add_message(name, 50)
    for name in ("SCC_CONTROL", "LFAHDA_CLUSTER"):
      cp_cam._add_message(name, 50)
    state.__dict__.update(main_buttons=deque([0], maxlen=8), cruise_buttons=deque([0], maxlen=8),
      cruise_buttons_alt2=None, cruise_btns_msg_canfd=message, gear_msg_canfd="GEAR", controls_ready_count=READY_COUNT_OK,
      paddle_button_prev=0, paddle_hold_frames=0, stock_adopt_pending=False,
      speedcam_accel_swallow=False, speedcam_decel_hold=False, section_average=SimpleNamespace(unlocked=False),
      canfdSccHoldActive=False, out=cs)
    params = MemoryParams(current=1)
    params.values.update(PaddleMode=4, AutoCruiseControl=1, SoftHoldOnCancel=True, CancelButtonMode=1,
                         CruiseButtonLongDelay=40, CruiseSpeedUnit=10, CruiseSpeedUnitBasic=1)
    helper.params = params
    helper._paddle_mode = 4
    writer = helper._paddle_gap_writer = PaddleGapWriter(lambda: params)
    writers.append(writer)
    cc = car.CarControl(enabled=False, longActive=False, latActive=False)
    class Messages(dict):
      alive = dict.fromkeys(("longitudinalPlan", "radarState", "drivingModelData"), False)
      seen = {"carrotMan": False}

      def all_checks(self, services):
        assert services == ["carControl"]
        return True

    sm = Messages(carControl=cc)
    packer = CANPacker("hyundai_canfd_generated")
    card = SimpleNamespace(v_cruise_helper=helper, CI=SimpleNamespace(CS=state))
    frame = 0

    def tick(stock_main, *, buttons=None, source_bus=0, paddle=0, **values):
      nonlocal frame
      frame += 1
      for name, value in values.items():
        setattr(cs, name, value)
      button_values = dict(buttons or {})
      paddle_values = {"RIGHT_PADDLE": int(paddle == 2), "LEFT_PADDLE": int(paddle == 1)}
      if message == "CRUISE_BUTTONS":
        button_values.update(paddle_values)
      frames = [packer.make_can_msg(message, source_bus, button_values),
                packer.make_can_msg("GEAR", 0, paddle_values),
                packer.make_can_msg("SCC_CONTROL", 2, {"MainMode_ACC": int(stock_main)}),
                packer.make_can_msg("LFAHDA_CLUSTER", 2, {"HDA_LFA_SymSta": 1})]
      for parser in (cp, cp_cam):
        parser.update([1_000_000_000 + frame * 10_000_000, frames])
      exec(receive, {"self": state, "cp": cp, "cp_cam": cp_cam, "ret": cs,
                     "HyundaiFlags": HyundaiFlags, "Buttons": Buttons, "speed_factor": CV.KPH_TO_MS, "READY_COUNT_OK": READY_COUNT_OK,
                     "BUTTONS_DICT": BUTTONS_DICT, "ButtonType": structs.CarState.ButtonEvent.Type,
                     "create_button_events": create_button_events, "speedcam_decel_long_press": False})
      helper.update_v_cruise(cs, sm, True, paddle_cancel_seen=state.paddle_input.cancel_seen)
      exec(publication, {"self": card, "CS": cs})
      state.scc_control = dict(cp_cam.vl["SCC_CONTROL"])
      cc.latActive = scope["lateral_control_allowed"](False, True, cs.latEnabled, False, False, False, False, False)
      writer._queue.join()
      return cs

    return SimpleNamespace(state=state, helper=helper, cs=cs, cc=cc, params=params, tick=tick, cp=cp)

  yield make
  for writer in writers:
    writer.close()


@pytest.mark.parametrize("message", ("CRUISE_BUTTONS", "CRUISE_BUTTONS_ALT"))
@pytest.mark.parametrize("source_bus", (2, 130))
def test_camera_main_requests_and_tx_echo_cannot_become_physical_main(sorento_chain, message, source_bus):
  chain = sorento_chain(message)
  for main, pressed in ((False, 0), (True, 1), (True, 1), (True, 0), (False, 0), (True, 0)):
    cs = chain.tick(main, buttons={"ADAPTIVE_CRUISE_MAIN_BTN": pressed}, source_bus=source_bus)
    assert not cs.cruiseState.available and not cs.latEnabled and not chain.cc.latActive
    assert cs.activateCruise == 0 and not chain.state.manual_main_off_latched
    assert chain.cp.vl[message]["ADAPTIVE_CRUISE_MAIN_BTN"] == 0
    assert not any(b.type == "mainCruise" for b in cs.buttonEvents)

  chain.tick(True, buttons={"ADAPTIVE_CRUISE_MAIN_BTN": 1})
  cs = chain.tick(True)
  assert cs.cruiseState.available and cs.latEnabled and chain.cc.latActive
  assert any(b.type == "mainCruise" and not b.pressed for b in cs.buttonEvents)
  chain.tick(True, buttons={"ADAPTIVE_CRUISE_MAIN_BTN": 1})
  assert not chain.tick(True).cruiseState.available
  for main in (True, False, True):
    assert not chain.tick(main).cruiseState.available


@pytest.mark.parametrize("message", ("CRUISE_BUTTONS", "CRUISE_BUTTONS_ALT"))
def test_sorento_main_feedback_preserves_paddle_cancel_and_independent_hold(sorento_chain, message):
  from opendbc.car.hyundai.stopping import CanfdStopping
  from opendbc.car.hyundai.tests.test_stopping import send

  chain = sorento_chain(message)
  # OEM MAIN before/during/after an OFF paddle gesture never changes the gap.
  for main, paddle in ((False, 0), (True, 2), (False, 2), (True, 0)):
    cs = chain.tick(main, paddle=paddle)
    assert not cs.cruiseState.available and not cs.latEnabled and cs.activateCruise == 0
  assert chain.params.writes == []

  # A real SET arms driver intent; the separately supplied active control state
  # then permits mode 4 to change only the stored gap.
  chain.tick(True, buttons={"CRUISE_BUTTONS": Buttons.SET_DECEL})
  cs = chain.tick(True)
  assert cs.cruiseState.available and cs.latEnabled and cs.activateCruise == 0
  chain.cc.enabled = chain.cc.longActive = True
  chain.tick(False, paddle=2)
  chain.tick(True, paddle=0)
  assert chain.params.writes == [0]
  assert chain.cs.activateCruise == 0 and not chain.helper._paddle_decel_active

  # Same-batch CANCEL wins over the next gap request and latches through MAIN feedback.
  cs = chain.tick(False, paddle=1, buttons={"CRUISE_BUTTONS": Buttons.CANCEL})
  assert cs.activateCruise < 0 and chain.helper._cruise_cancel_state
  chain.cc.enabled = chain.cc.longActive = False
  for main, paddle in ((True, 1), (False, 0), (True, 1), (True, 0)):
    cs = chain.tick(main, paddle=paddle)
    assert cs.activateCruise <= 0 and chain.helper._cruise_cancel_state
    assert not cs.latEnabled and not chain.cc.latActive
  assert chain.params.writes == [0]

  # A separate short CANCEL retains the configured lateral-off release policy.
  chain.tick(True, buttons={"CRUISE_BUTTONS": Buttons.CANCEL})
  assert not chain.tick(False).latEnabled
  for main in (True, False, True):
    cs = chain.tick(main)
    assert cs.activateCruise <= 0 and not cs.latEnabled and not chain.cc.latActive

  # With CANCEL retained, the approved brake hold remains independent of MAIN.
  chain.tick(True, buttons={"ADAPTIVE_CRUISE_MAIN_BTN": 1})
  assert not chain.tick(True).cruiseState.available
  for frame in range(65):
    cs = chain.tick(bool(frame % 2), brakePressed=True, vEgo=0., vEgoRaw=0.)
    assert not cs.cruiseState.available and not cs.latEnabled and cs.activateCruise <= 0
  assert cs.softHoldActive == chain.state.softHoldActive == 1
  controllers = {camera: CanfdStopping() for camera in (False, True)}
  previous = {camera: 0. for camera in controllers}
  for frame in range(40):
    cs = chain.tick(bool(frame % 2))
    for camera, controller in controllers.items():
      values = send(camera, controller, chain.state, enabled=False, stopping=False, accel=0., previous_value=previous[camera])
      previous[camera] = values["aReqValue"]
      assert values["ACCMode"] == 1 and values["aReqRaw"] < 0 and values["aReqValue"] < 0
  assert all(controller.phase.name == "held" for controller in controllers.values())
  assert values["StopReq"] == 1
  assert chain.params.writes == [0]

  cs = chain.tick(True, gasPressed=True, gas=.2, brakePressed=False)
  assert cs.softHoldActive == 0 and cs.activateCruise <= 0 and chain.helper._cruise_cancel_state
  for camera, controller in controllers.items():
    values = send(camera, controller, chain.state, enabled=False, stopping=False, accel=0., previous_value=previous[camera])
    assert values["ACCMode"] == 0 and values["StopReq"] == 0
    assert values["aReqRaw"] == values["aReqValue"] == 0
