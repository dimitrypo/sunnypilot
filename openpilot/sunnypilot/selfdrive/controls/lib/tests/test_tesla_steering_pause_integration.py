import math
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

import numpy as np
from openpilot.common.parameterized import parameterized

from opendbc.car.structs import car
from openpilot.cereal import log
from opendbc.can import CANPacker
from opendbc.car import Bus
from opendbc.car.lateral import apply_steer_angle_limits_vm, get_max_angle_delta_vm, get_max_angle_vm
from opendbc.car.tesla.carcontroller import get_safety_CP
from opendbc.car.tesla.interface import CarInterface
from opendbc.car.tesla.values import CAR, CANBUS, DBC, CarControllerParams, TeslaFlags
from opendbc.car.vehicle_model import VehicleModel
from openpilot.selfdrive.car.car_events import CarEvents
from openpilot.selfdrive.controls.controlsd import Controls
from openpilot.selfdrive.modeld.modeld import get_action_from_model
from openpilot.selfdrive.selfdrived.state import StateMachine, State
from openpilot.selfdrive.controls.lib.latcontrol_angle import LatControlAngle
from openpilot.selfdrive.controls.lib.longcontrol import LongControl
from openpilot.sunnypilot.selfdrive.controls.controlsd_ext import ControlsExt
from openpilot.sunnypilot.selfdrive.controls.lib.tesla_hands_on import TeslaHandsOnMonitor
from openpilot.sunnypilot.selfdrive.controls.lib.tesla_steering_pause import TeslaSteeringPause


class SubMasterStub(dict):
  def __init__(self, messages):
    super().__init__(messages)
    self.valid = dict.fromkeys(messages, True)
    self.valid["lateralManeuverPlan"] = False
    self.alive = dict.fromkeys(messages, True)
    self.logMonoTime = {"carState": 10_000_000_000}
    self.checked_services = []

  def all_checks(self, services):
    self.checked_services = services
    return all(self.valid[service] and self.alive[service] for service in services)


class TestTeslaSteeringPauseIntegration(unittest.TestCase):
  def setUp(self):
    self.controls = ControlsExt.__new__(ControlsExt)
    self.controls.CP = SimpleNamespace(flags=TeslaFlags.STEERING_PAUSE.value)
    self.controls.tesla_steering_pause = TeslaSteeringPause()
    self.controls.tesla_safety_vm = VehicleModel(get_safety_CP())
    self.controls.tesla_pause_log_time = None
    self.controls.VM = SimpleNamespace(get_steer_from_curvature=Mock(side_effect=lambda curvature, speed, roll: curvature))
    self.controls.blinker_pause_lateral = SimpleNamespace(update=Mock(return_value=False))
    self.CS = SimpleNamespace(steeringTorque=0.0, steeringRateDeg=0.0, steeringAngleDeg=2.0, vEgo=20.0, vEgoRaw=20.0,
                              steeringDisengage=False, steerFaultTemporary=False, steerFaultPermanent=False, canValid=True)
    self.ss = SimpleNamespace(active=True, enabled=True)
    self.mads = SimpleNamespace(available=False, active=False)
    self.sm = SubMasterStub({
      "carState": self.CS,
      "carOutput": SimpleNamespace(actuatorsOutput=SimpleNamespace(steeringAngleDeg=0.0)),
      "selfdriveState": self.ss,
      "selfdriveStateSP": SimpleNamespace(mads=self.mads),
      "vehicleParameters": SimpleNamespace(roll=0.0, angleOffsetDeg=0.0),
      "modelV2": SimpleNamespace(),
      "lateralManeuverPlan": SimpleNamespace(),
    })
    self.enterContext(patch("openpilot.sunnypilot.selfdrive.controls.controlsd_ext.cloudlog"))
    self.enable_can_hands_monitor()

  def step(self, lat_active=True, curvature=0.0):
    self.sm.logMonoTime["carState"] += 10_000_000
    return self.controls.apply_tesla_steering_pause(self.sm, lat_active, curvature)

  def assert_release_delay(self):
    for _ in range(20):
      assert not self.step()
    assert self.step()

  def test_hard_override_and_fault_latch_until_upstream_disengages(self):
    self.CS.steeringDisengage = self.CS.steerFaultTemporary = True
    assert not self.step(lat_active=False)
    self.CS.steeringDisengage = self.CS.steerFaultTemporary = False
    for _ in range(400):
      assert not self.step()
    self.ss.active = False
    assert not self.step(lat_active=False)
    self.ss.active = True
    assert self.step()

  def test_temporary_fault_preserves_pause_and_restarts_release_delay(self):
    self.CS.steeringTorque = 1.5
    assert not self.step()
    self.CS.steeringTorque = 0.0
    for _ in range(10):
      assert not self.step()
    self.CS.steerFaultTemporary = True
    assert not self.step(lat_active=False)
    self.CS.steerFaultTemporary = False
    self.assert_release_delay()

  def test_blinker_suppression_cannot_clear_hard_override(self):
    self.CS.steeringDisengage = True
    assert not self.step()
    self.CS.steeringDisengage = False
    self.controls.blinker_pause_lateral.update.return_value = True
    for _ in range(400):
      assert not self.step(lat_active=self.controls.get_lat_active(self.sm))
    self.controls.blinker_pause_lateral.update.return_value = False
    assert not self.step(lat_active=self.controls.get_lat_active(self.sm))

  def test_actuator_suppression_remains_authoritative_after_recovery(self):
    self.CS.steeringTorque = 1.5
    assert not self.step()
    self.CS.steeringTorque = 0.0
    for _ in range(100):
      assert not self.step(lat_active=False)
    assert not self.controls.tesla_steering_pause.paused
    assert self.step(lat_active=True)

  def test_mads_uses_its_own_upstream_engagement_state(self):
    self.mads.available = True
    self.mads.active = True
    self.ss.active = self.ss.enabled = False
    self.CS.steeringDisengage = True
    assert not self.step()
    self.CS.steeringDisengage = False
    for _ in range(100):
      assert not self.step()
    self.mads.active = False
    assert not self.step(lat_active=False)
    self.mads.active = True
    assert self.step()

  def test_live_planner_angle_keeps_offset_hold_until_release(self):
    self.CS.steeringTorque = 1.5
    self.CS.steeringAngleDeg = 10.0
    assert not self.step()
    self.CS.steeringTorque = 0.5
    # These normally follow measured steering during the pause. Neither should
    # replace the independent planned target used to detect a held correction.
    self.controls.curvature = self.controls.desired_curvature = -math.radians(10)
    for _ in range(400):
      assert not self.step(curvature=0.0)
    self.controls.VM.get_steer_from_curvature.assert_called_with(-0.0, 20.0, 0.0)
    self.CS.steeringTorque = 0.0
    self.assert_release_delay()

  def test_stale_selected_plan_resets_recovery(self):
    for use_maneuver_plan in (False, True):
      self.controls.tesla_steering_pause.reset()
      self.sm.valid["lateralManeuverPlan"] = use_maneuver_plan
      selected_plan = "lateralManeuverPlan" if use_maneuver_plan else "modelV2"
      self.CS.steeringTorque = 1.5
      assert not self.step()
      self.CS.steeringTorque = 0.0
      for _ in range(10):
        assert not self.step()
      self.sm.alive[selected_plan] = False
      assert not self.step()
      assert selected_plan in self.sm.checked_services
      self.sm.alive[selected_plan] = True
      self.assert_release_delay()

  def test_absent_personal_helper_preserves_other_vehicle_permissions(self):
    self.controls.tesla_steering_pause = None
    for permission in (True, False):
      assert self.controls.apply_tesla_steering_pause({}, permission, 0.0) == permission

  def actual_controls(self):
    controls = Controls.__new__(Controls)
    controls.__dict__.update(self.controls.__dict__)
    controls.CP = CarInterface.get_non_essential_params("TESLA_MODEL_3")
    controls.CP.flags |= TeslaFlags.STEERING_PAUSE.value
    controls.CP.openpilotLongitudinalControl = True
    controls.CP_SP = SimpleNamespace(pcmCruiseSpeed=True, enableGasInterceptor=False)
    controls.CI = CarInterface
    controls.VM = VehicleModel(controls.CP)
    controls.LaC = LatControlAngle(controls.CP, controls.CP_SP, controls.CI, 0.01)
    controls.LoC = LongControl(controls.CP, controls.CP_SP)
    controls.LaC.reset = Mock(wraps=controls.LaC.reset)
    controls.LoC.reset = Mock(wraps=controls.LoC.reset)
    controls.curvature = controls.desired_curvature = 0.0
    controls.steer_limited_by_safety = False
    controls.calibrated_pose = None
    controls.sm = self.sm

    self.CS = car.CarState.new_message()
    self.CS.vEgo = 20.0
    self.CS.vEgoRaw = 20.0
    self.CS.vCruise = 90.0
    self.CS.steeringAngleDeg = 12.0
    self.CS.steeringTorque = 1.5
    self.CS.steeringPressed = True
    self.CS.canValid = True
    self.sm.update({
      "carState": self.CS,
      "vehicleParameters": SimpleNamespace(stiffnessFactor=1.0, steerRatio=controls.CP.steerRatio, roll=0.0, angleOffsetDeg=0.0),
      "modelV2": SimpleNamespace(action=SimpleNamespace(desiredCurvature=0.0),
                                  meta=SimpleNamespace(laneChangeState=log.LaneChangeState.off)),
      "longitudinalPlan": SimpleNamespace(aTarget=0.3, shouldStop=False),
      "onroadEvents": [],
      "lateralDelay": SimpleNamespace(lateralDelay=0.2),
    })
    self.controls = controls
    return controls

  def state_control_step(self):
    self.sm.logMonoTime["carState"] += 10_000_000
    return self.controls.state_control()

  def enable_can_hands_monitor(self):
    self.controls.tesla_hands_on = TeslaHandsOnMonitor()
    self.controls.tesla_can_sock = object()
    self.hands_levels = [1]
    self.angle_rate_fault = False
    packer = CANPacker(DBC[CAR.TESLA_MODEL_3][Bus.party])

    def receive_can(sock):
      assert sock is self.controls.tesla_can_sock
      event = log.Event.new_message(valid=True, logMonoTime=self.sm.logMonoTime["carState"])
      for i, (msg, level) in enumerate(zip(event.init("can", len(self.hands_levels)), self.hands_levels, strict=True)):
        values = {"EPAS3S_handsOnLevel": level, "EPAS3S_torsionBarTorque": -self.CS.steeringTorque}
        if self.angle_rate_fault and i == 0:
          values.update(EPAS3S_eacStatus=0, EPAS3S_eacErrorCode=9)
        msg.address, msg.dat, msg.src = packer.make_can_msg("EPAS3S_sysStatus", CANBUS.party, values)
      return [event.to_bytes()]

    self.drain_can = self.enterContext(patch("openpilot.sunnypilot.selfdrive.controls.controlsd_ext.messaging.drain_sock_raw", side_effect=receive_can))
    self.enterContext(patch("time.monotonic_ns", side_effect=lambda: self.sm.logMonoTime["carState"]))
    self.enterContext(patch("time.clock_gettime_ns", side_effect=lambda clock: self.sm.logMonoTime["carState"]))

  def test_actual_controller_uses_fresh_eps_release_without_settling_or_repause(self):
    controls = self.actual_controls()
    CC, _ = self.state_control_step()
    assert CC.longActive and not CC.latActive
    self.CS.steeringTorque = 1.0
    self.CS.steeringRateDeg = 20.0
    for _ in range(200):
      CC, _ = self.state_control_step()
      assert CC.longActive and not CC.latActive  # Held input has no 1.5s fallback.
    self.hands_levels = [0]
    for _ in range(20):
      CC, _ = self.state_control_step()
      assert CC.longActive and not CC.latActive
    for _ in range(200):
      CC, _ = self.state_control_step()
      assert CC.longActive and CC.latActive
      assert self.CS.steeringPressed  # Read-only EPS observer does not rewrite DM.
    assert controls.tesla_steering_pause.reason == "released_eps"
    self.CS.steeringTorque = 1.5
    CC, _ = self.state_control_step()
    assert CC.longActive and not CC.latActive

  @parameterized.expand([([3],), ([3, 2],), ([3, 0],)])
  def test_unflagged_raw_eps_level_three_latches_even_before_car_state_catches_up(self, levels):
    controls = self.actual_controls()
    controls.CP.flags &= ~TeslaFlags.STEERING_PAUSE.value
    self.CS.steeringAngleDeg = 0.0
    assert self.state_control_step()[0].latActive
    self.hands_levels = levels
    CC, lateral_log = self.state_control_step()
    assert not CC.latActive and not lateral_log.active
    assert controls.tesla_steering_pause.hard_disengaged
    self.hands_levels = [0]
    self.CS.steeringTorque = 0.0
    for _ in range(200):
      assert not self.state_control_step()[0].latActive
    self.ss.active = self.ss.enabled = False
    CC, _ = self.state_control_step()
    assert not (CC.enabled or CC.latActive or CC.longActive)
    self.ss.active = self.ss.enabled = True
    assert self.state_control_step()[0].latActive

  @parameterized.expand([([3],), ([3, 2],), ([3, 0],)])
  def test_level_three_pauses_only_steering_and_early_release_returns_it(self, levels):
    controls = self.actual_controls()
    self.CS.steeringAngleDeg = self.CS.steeringTorque = 0.0
    assert self.state_control_step()[0].latActive
    self.hands_levels = levels
    for _ in range(120):
      CC, lateral_log = self.state_control_step()
      assert CC.enabled and CC.longActive and not CC.latActive and not lateral_log.active
      assert not controls.tesla_steering_pause.hard_disengaged
    self.hands_levels = [0]
    self.CS.steeringTorque = 1.0
    self.CS.steeringRateDeg = 15.0
    for _ in range(20):
      assert not self.state_control_step()[0].latActive
    CC, _ = self.state_control_step()
    assert CC.enabled and CC.longActive and CC.latActive
    assert controls.tesla_steering_pause.reason == "released_eps"

  @parameterized.expand([1, 2])
  def test_low_torque_alone_must_wait_for_half_second_but_timers_run_concurrently(self, level):
    self.CS.steeringAngleDeg = self.CS.steeringTorque = 0.0
    self.hands_levels = [3]
    assert not self.step()
    self.hands_levels = [level]
    for _ in range(49):
      assert not self.step()
    assert self.controls.tesla_steering_pause.reason == "post_override_hold"
    assert self.step()
    assert self.controls.tesla_steering_pause.reason == "released"

  def test_settled_light_recovery_runs_during_hold(self):
    self.CS.steeringAngleDeg = 0.0
    self.CS.steeringTorque = 0.5
    self.hands_levels = [3]
    assert not self.step()
    self.hands_levels = [1]
    for _ in range(50):
      assert not self.step()
    assert self.step()
    assert self.controls.tesla_steering_pause.reason == "light"

  def test_level_two_disables_snap_without_forcing_a_pause_or_blocking_release(self):
    self.CS.steeringAngleDeg = 0.0
    self.CS.steeringTorque = 0.5
    self.hands_levels = [2]
    assert self.step()
    self.CS.steeringTorque = 2.0
    for _ in range(120):
      assert not self.step()
    self.CS.steeringTorque = 0.1
    self.assert_release_delay()
    assert self.controls.tesla_steering_pause.reason == "released"

  @parameterized.expand([(2, 0, 50), (3, 0, 100), (3, 10, 90), (3, 80, 50)])
  def test_aligned_strong_input_obeys_both_snap_deadlines(self, initial, extra_twos, ticks_to_snap):
    self.CS.steeringAngleDeg = 0.0
    self.CS.steeringTorque = 2.0
    self.CS.steeringRateDeg = 30.0
    assert self.step()
    self.hands_levels = [initial]
    assert not self.step()
    self.hands_levels = [2]
    for _ in range(extra_twos):
      assert not self.step()
    self.hands_levels = [1]
    for _ in range(ticks_to_snap - 1):
      assert not self.step()
    assert self.step()
    assert self.controls.tesla_steering_pause.reason == "aligned"

  def test_level_three_after_early_release_restarts_minimum_pause(self):
    self.hands_levels = [3]
    assert not self.step()
    self.hands_levels = [0]
    self.assert_release_delay()
    self.hands_levels = [3, 1]
    assert not self.step()
    self.hands_levels = [1]
    for _ in range(49):
      assert not self.step()
    assert self.step()

  def test_mads_only_requires_fresh_uninterrupted_early_release(self):
    self.mads.available = self.mads.active = True
    self.ss.enabled = self.ss.active = False
    self.CS.steeringAngleDeg = 0.0
    self.hands_levels = [3]
    assert not self.step()
    self.hands_levels = [0]
    for _ in range(18):
      assert not self.step()
    self.hands_levels = [0, 1, 0]
    assert not self.step()
    self.hands_levels = [0]
    for _ in range(19):
      assert not self.step()
    assert self.step()
    assert not self.ss.active and not self.ss.enabled
    self.hands_levels = [1]
    assert not self.step()  # restored input still within the 0.5 s hold

  def test_mixed_angle_rate_fault_and_level_three_requires_full_disengagement(self):
    self.CS.steeringAngleDeg = 0.0
    self.hands_levels = [3, 0]
    self.angle_rate_fault = True
    assert not self.step()
    assert self.controls.tesla_steering_pause.hard_disengaged
    self.hands_levels = [0]
    self.angle_rate_fault = False
    for _ in range(150):
      assert not self.step()

  def test_missing_epas_prevents_aligned_steering(self):
    self.actual_controls()
    self.CS.steeringAngleDeg = 0.0
    assert self.state_control_step()[0].latActive
    self.drain_can.side_effect = None
    self.drain_can.return_value = []
    for _ in range(10):
      self.state_control_step()
    CC, _ = self.state_control_step()
    assert not CC.latActive
    assert self.controls.tesla_steering_pause.reason == "unavailable"

  @parameterized.expand([0., 0.2, 20.])
  def test_default_model_measured_curvature_does_not_fake_alignment(self, speed):
    controls = self.actual_controls()
    self.CS.vEgo = self.CS.vEgoRaw = speed
    CC, _ = self.state_control_step()
    assert not CC.latActive
    # Match modeld's previous-action seed while inactive, then supply a straight plan.
    previous = log.ModelDataV2.Action(desiredCurvature=controls.curvature)
    self.sm["modelV2"].action = get_action_from_model({"action": np.zeros((1, 2))}, previous, 0.2, 0.3, speed)
    for _ in range(100):
      assert not self.state_control_step()[0].latActive
    self.CS.steeringTorque = 0.0
    for _ in range(20):
      assert not self.state_control_step()[0].latActive
    assert self.state_control_step()[0].latActive

  @parameterized.expand([False, True])
  def test_stock_disengagement_event_drops_both_controls_and_cancels_cruise(self, software_long):
    controls = self.actual_controls()
    controls.CP.openpilotLongitudinalControl = software_long
    controls.CP.pcmCruise = True
    self.CS.cruiseState.enabled = self.CS.cruiseState.available = True
    self.CS.gearShifter = car.CarState.GearShifter.drive
    self.ss.state = State.enabled
    self.ss.personality = SimpleNamespace(raw=0)
    self.ss.alertHudVisual = 0
    self.sm["longitudinalPlan"].hasLead = False
    self.sm["driverMonitoringState"] = SimpleNamespace(noResponseForceDecel=False)
    self.sm.valid["driverAssistance"] = False
    self.sm.logMonoTime.update(modelV2=1, longitudinalPlan=1)
    controls.pm = Mock()
    controls.steer_limited_by_safety = True
    CC, lateral_log = self.state_control_step()
    controls.publish(CC, lateral_log)
    assert CC.enabled and not CC.latActive and CC.longActive == software_long
    assert not controls.lat_active and not controls.steer_limited_by_safety
    assert not CC.cruiseControl.cancel
    previous = self.CS.copy()
    self.CS.steeringDisengage = True
    events = CarEvents(controls.CP).update(self.CS, previous, CC)
    assert log.OnroadEvent.EventName.steerDisengage in events.names
    state_machine = StateMachine()
    state_machine.state = State.enabled
    self.ss.enabled, self.ss.active = state_machine.update(events)
    CC, lateral_log = self.state_control_step()
    controls.publish(CC, lateral_log)
    assert not (CC.latActive or CC.longActive or CC.enabled)
    assert CC.cruiseControl.cancel

  def test_aligned_recovery_still_requires_fresh_actuator_output(self):
    self.CS.steeringTorque = 2.0
    assert not self.step()
    self.CS.steeringAngleDeg = 0.0
    self.CS.steeringRateDeg = 20.0
    self.sm.alive["carOutput"] = False
    assert not self.step()
    self.sm.alive["carOutput"] = True
    assert self.step()
    self.sm.alive["carOutput"] = False
    assert self.step()  # A recovery gate does not newly disable active steering.

  def test_actual_controller_preserves_speed_and_resumes_from_measured_angle(self):
    controls = self.actual_controls()
    CC, lateral_log = self.state_control_step()
    assert CC.enabled and CC.longActive and not CC.latActive
    assert CC.actuators.accel > 0
    assert CC.actuators.steeringAngleDeg == self.CS.steeringAngleDeg
    assert not lateral_log.active
    assert controls.LaC.reset.call_count == 1
    assert controls.LoC.reset.call_count == 0
    assert self.CS.steeringPressed  # No synthetic hands-off signal was substituted.

    self.CS.steeringTorque = 0.0
    for _ in range(20):
      CC, _ = self.state_control_step()
      assert CC.enabled and CC.longActive and not CC.latActive
      assert CC.actuators.accel > 0
      assert CC.actuators.steeringAngleDeg == self.CS.steeringAngleDeg
    CC, lateral_log = self.state_control_step()
    assert CC.enabled and CC.longActive and CC.latActive and lateral_log.active
    # With the faster handback, the intermediate curvature request can still
    # lag measured steering. Check the command after the real Tesla limiter,
    # which enforces continuity against the last inactive (measured) angle.
    applied_angle = apply_steer_angle_limits_vm(CC.actuators.steeringAngleDeg, self.CS.steeringAngleDeg,
                                               self.CS.vEgoRaw, self.CS.steeringAngleDeg, CC.latActive,
                                               CarControllerParams, controls.tesla_safety_vm)
    max_step = min(get_max_angle_delta_vm(self.CS.vEgoRaw, controls.tesla_safety_vm, CarControllerParams),
                   CarControllerParams.ANGLE_LIMITS.MAX_ANGLE_RATE)
    assert 0 < self.CS.steeringAngleDeg - applied_angle <= max_step + 1e-9
    assert abs(applied_angle) <= get_max_angle_vm(self.CS.vEgoRaw, controls.tesla_safety_vm, CarControllerParams)
    assert controls.LoC.reset.call_count == 0

  @parameterized.expand([-1, 1])
  def test_actual_controller_resumes_aligned_with_hands_still_detected(self, direction):
    controls = self.actual_controls()
    CC, _ = self.state_control_step()
    assert CC.enabled and CC.longActive and not CC.latActive
    self.CS.steeringAngleDeg = direction * 0.5
    self.CS.steeringTorque = direction * 2.0
    self.CS.steeringRateDeg = direction * 20.0
    self.CS.steeringPressed = True
    CC, lateral_log = self.state_control_step()
    assert CC.enabled and CC.longActive and CC.latActive and lateral_log.active
    assert self.CS.steeringPressed
    assert abs(CC.actuators.steeringAngleDeg - self.CS.steeringAngleDeg) < 1.0
    for _ in range(100):
      CC, _ = self.state_control_step()
      assert CC.enabled and CC.longActive and CC.latActive
    assert controls.LoC.reset.call_count == 0

  def test_alignment_uses_independent_live_plan_including_angle_offset(self):
    self.CS.steeringTorque = 1.5
    self.CS.steeringAngleDeg = 10.0
    assert not self.step()
    self.CS.steeringTorque = 1.0
    self.controls.curvature = self.controls.desired_curvature = -math.radians(10)
    self.sm["carOutput"].actuatorsOutput.steeringAngleDeg = 10.0
    for _ in range(100):
      assert not self.step(curvature=0.0)
    self.sm["vehicleParameters"].angleOffsetDeg = 1.0
    assert self.step(curvature=-math.radians(9))
    assert self.controls.tesla_steering_pause.reason == "aligned"

  def test_alignment_cannot_bypass_angle_envelope_or_hard_override(self):
    self.CS.steeringTorque = 1.5
    self.CS.steeringAngleDeg = 30.0
    assert not self.step()
    self.CS.steeringTorque = 1.0
    for _ in range(100):
      assert not self.step(curvature=-math.radians(30))
    assert self.controls.tesla_steering_pause.reason == "angle_limit"
    self.CS.steeringDisengage = True
    assert not self.step(curvature=-math.radians(30))
    self.CS.steeringDisengage = False
    self.CS.steeringAngleDeg = 0.0
    for _ in range(100):
      assert not self.step()
    assert self.controls.tesla_steering_pause.hard_disengaged

  def test_actual_controller_hard_override_survives_temporary_fault_clearance(self):
    controls = self.actual_controls()
    self.CS.steeringDisengage = self.CS.steerFaultTemporary = True
    CC, _ = self.state_control_step()
    assert not CC.latActive
    self.CS.steeringDisengage = self.CS.steerFaultTemporary = False
    self.CS.steeringTorque = 0.0
    for _ in range(100):
      CC, _ = self.state_control_step()
      assert not CC.latActive
    assert controls.tesla_steering_pause.hard_disengaged
    # Full disengagement still belongs to selfdrived/Panda; the helper neither
    # defeats that upstream state nor re-arms itself before a new engagement.
    self.ss.active = self.ss.enabled = False
    CC, _ = self.state_control_step()
    assert not (CC.latActive or CC.longActive or CC.enabled)

  @parameterized.expand([-1, 1])
  def test_recovery_waits_for_supported_angle_without_an_abrupt_clamp(self, direction):
    controls = self.actual_controls()
    self.CS.steeringAngleDeg = 30.0 * direction
    CC, _ = self.state_control_step()
    assert not CC.latActive
    self.CS.steeringTorque = 0.0
    for _ in range(100):
      CC, _ = self.state_control_step()
      assert CC.enabled and CC.longActive and not CC.latActive
      assert CC.actuators.steeringAngleDeg == self.CS.steeringAngleDeg
    assert controls.tesla_steering_pause.reason == "angle_limit"

    max_angle = get_max_angle_vm(self.CS.vEgoRaw, controls.tesla_safety_vm, CarControllerParams)
    # Model a wheel returning within the existing envelope after release.
    self.CS.steeringAngleDeg = direction * (max_angle - 1.0)
    CC, _ = self.state_control_step()
    assert CC.latActive  # The completed release timer was not restarted.
    actual_command = apply_steer_angle_limits_vm(CC.actuators.steeringAngleDeg, self.CS.steeringAngleDeg,
                                                self.CS.vEgoRaw, self.CS.steeringAngleDeg, CC.latActive,
                                                CarControllerParams, controls.tesla_safety_vm)
    max_step = min(get_max_angle_delta_vm(self.CS.vEgoRaw, controls.tesla_safety_vm, CarControllerParams),
                   CarControllerParams.ANGLE_LIMITS.MAX_ANGLE_RATE)
    assert abs(actual_command - self.CS.steeringAngleDeg) <= max_step + 1e-9
    assert abs(actual_command) <= max_angle

  @parameterized.expand([float('nan'), float('inf'), -float('inf')])
  def test_nonfinite_raw_speed_cannot_resume(self, invalid_speed):
    self.CS.steeringTorque = 1.5
    assert not self.step()
    self.CS.steeringTorque = 0.0
    self.CS.vEgoRaw = invalid_speed
    for _ in range(100):
      assert not self.step()
    self.CS.vEgoRaw = 20.0
    self.assert_release_delay()

  def test_recovery_waits_for_last_applied_angle_to_catch_up(self):
    self.CS.steeringTorque = 1.5
    self.CS.steeringAngleDeg = 30.0
    self.sm["carOutput"].actuatorsOutput.steeringAngleDeg = 30.0
    assert not self.step()
    self.CS.steeringTorque = 0.0
    for _ in range(100):
      assert not self.step()
    self.CS.steeringAngleDeg = 10.0
    # The measured angle entered the envelope, but the last CAN command did not.
    assert not self.step()
    assert self.controls.tesla_steering_pause.reason == "angle_limit"
    self.sm["carOutput"].actuatorsOutput.steeringAngleDeg = 10.0
    assert self.step()

  def test_stale_car_output_blocks_recovery_without_restarting_quiet_time(self):
    self.CS.steeringTorque = 1.5
    assert not self.step()
    self.CS.steeringTorque = 0.0
    self.sm.alive["carOutput"] = False
    for _ in range(100):
      assert not self.step()
    self.sm.alive["carOutput"] = True
    assert self.step()

  @parameterized.expand([float('nan'), float('inf')])
  def test_nonfinite_applied_angle_blocks_recovery(self, invalid_angle):
    self.CS.steeringTorque = 1.5
    assert not self.step()
    self.CS.steeringTorque = 0.0
    self.sm["carOutput"].actuatorsOutput.steeringAngleDeg = invalid_angle
    for _ in range(100):
      assert not self.step()
    self.sm["carOutput"].actuatorsOutput.steeringAngleDeg = 0.0
    assert self.step()

  def test_stale_car_output_does_not_itself_pause_active_steering(self):
    self.sm.alive["carOutput"] = False
    assert self.step()
