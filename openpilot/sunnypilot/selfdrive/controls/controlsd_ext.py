"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math
import time

import openpilot.cereal.messaging as messaging
from openpilot.cereal import log, custom

from opendbc.car import structs
from opendbc.car.lateral import get_max_angle_vm
from opendbc.car.tesla.carcontroller import get_safety_CP
from opendbc.car.tesla.values import CAR as TESLA, CarControllerParams, TeslaFlags
from opendbc.car.vehicle_model import VehicleModel
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.sunnypilot import PARAMS_UPDATE_PERIOD
from openpilot.sunnypilot.livedelay.helpers import get_lat_delay
from openpilot.sunnypilot.modeld_v2.modeld_base import ModelStateBase
from openpilot.sunnypilot.selfdrive.controls.lib.blinker_pause_lateral import BlinkerPauseLateral
from openpilot.sunnypilot.selfdrive.controls.lib.latcontrol_torque_v0 import LatControlTorque as LatControlTorqueV0
from openpilot.sunnypilot.selfdrive.controls.lib.tesla_hands_on import TeslaHandsOnMonitor
from openpilot.sunnypilot.selfdrive.controls.lib.tesla_steering_pause import TeslaSteeringPause


class ControlsExt(ModelStateBase):
  def __init__(self, CP: structs.CarParams, params: Params):
    ModelStateBase.__init__(self)
    self.CP = CP
    self.params = params
    self._param_update_time: float = 0.0
    self.blinker_pause_lateral = BlinkerPauseLateral()
    self.tesla_steering_pause = TeslaSteeringPause() if CP.carFingerprint == TESLA.TESLA_MODEL_3 else None
    self.tesla_safety_vm = VehicleModel(get_safety_CP()) if self.tesla_steering_pause is not None else None
    self.tesla_hands_on = TeslaHandsOnMonitor() if self.tesla_steering_pause is not None else None
    self.tesla_can_sock = messaging.sub_sock('can') if self.tesla_hands_on is not None else None
    self.tesla_pause_log_time = None
    self.lat_active = False
    self._lead_frame = -1
    self._leads: tuple[dict, dict] = ({}, {})

    cloudlog.info("controlsd_ext is waiting for CarParamsSP")
    self.CP_SP = messaging.log_from_bytes(params.get("CarParamsSP", block=True), custom.CarParamsSP)
    cloudlog.info("controlsd_ext got CarParamsSP")

    self.sm_services_ext = ['radarState', 'selfdriveStateSP']
    self.pm_services_ext = ['carControlSP']

  def initialize_lateral_control(self, lac, CI, dt):
    if self.CP.lateralTuning.which() == 'torque' and self.params.get("TorqueControlTune") == 0.0:
      return LatControlTorqueV0(self.CP, self.CP_SP, CI, dt)
    return lac

  def get_params_sp(self, sm: messaging.SubMaster) -> None:
    if time.monotonic() - self._param_update_time > PARAMS_UPDATE_PERIOD:
      self.blinker_pause_lateral.get_params()

      if self.CP.lateralTuning.which() == 'torque':
        self.lat_delay = get_lat_delay(self.params, sm["lateralDelay"].lateralDelay)

      self._param_update_time = time.monotonic()

  def get_lat_active(self, sm: messaging.SubMaster) -> bool:
    self.lat_active = self._get_lat_active(sm)
    return self.lat_active

  def _get_lat_active(self, sm: messaging.SubMaster) -> bool:
    if self.blinker_pause_lateral.update(sm['carState']):
      return False

    return self.get_lat_requested(sm)

  @staticmethod
  def get_lat_requested(sm: messaging.SubMaster) -> bool:
    ss_sp = sm['selfdriveStateSP']
    if ss_sp.mads.available:
      return bool(ss_sp.mads.active)

    # MADS not available, use stock state to engage
    return bool(sm['selfdriveState'].active)

  def apply_tesla_steering_pause(self, sm: messaging.SubMaster, lat_active: bool, planned_curvature: float) -> bool:
    if self.tesla_steering_pause is None:
      return lat_active

    CS = sm['carState']
    lp = sm['vehicleParameters']
    hands_on_zero_since = self.tesla_hands_on.read(messaging.drain_sock_raw(self.tesla_can_sock))
    hands_on_level = self.tesla_hands_on.hands_on_level
    pause_enabled = bool(self.CP.flags & TeslaFlags.STEERING_PAUSE)
    level_three = hands_on_level == 3 or self.tesla_hands_on.saw_level_three
    hard_override = self.tesla_hands_on.saw_angle_rate_fault or (level_three and not pause_enabled)
    post_override_hold = pause_enabled and self.tesla_hands_on.post_override_hold
    # Use the live planner target, NOT the actuator output/current curvature that
    # deliberately tracks the measured wheel angle while lateral control is off.
    target_angle = math.degrees(self.VM.get_steer_from_curvature(-planned_curvature, CS.vEgo, lp.roll)) + lp.angleOffsetDeg
    plan_service = 'lateralManeuverPlan' if sm.valid['lateralManeuverPlan'] else 'modelV2'
    # At a crawl modeld reuses the measured curvature when lateral control is
    # inactive. That echo is not evidence that the driver's angle matches a plan.
    snap_allowed = (plan_service == 'lateralManeuverPlan' or CS.vEgo > 0.3) and (not pause_enabled or self.tesla_hands_on.snap_allowed)
    valid = sm.all_checks(['carState', 'vehicleParameters', plan_service]) and math.isfinite(CS.vEgoRaw)
    # Missing CAN evidence cannot clear an EPS override or establish re-entry.
    valid = valid and hands_on_level is not None
    paused_before = self.tesla_steering_pause.paused
    hard_disengaged_before = self.tesla_steering_pause.hard_disengaged
    reason_before = self.tesla_steering_pause.reason
    resume_allowed = False
    if valid and math.isfinite(CS.steeringAngleDeg) and sm.all_checks(['carOutput']):
      # CarController clips the absolute angle AFTER its rate limiter. Outside
      # that envelope, automatic re-entry could request a large angle step that
      # Panda rejects. Wait for the wheel to enter the existing envelope instead.
      max_angle = min(get_max_angle_vm(max(CS.vEgoRaw, 1), self.tesla_safety_vm, CarControllerParams),
                      CarControllerParams.ANGLE_LIMITS.STEER_ANGLE_MAX)
      # The 50 Hz command can trail the 100 Hz measured angle by one frame.
      # Ensure the last applied inactive angle has entered the envelope too.
      applied_angle = sm['carOutput'].actuatorsOutput.steeringAngleDeg
      resume_allowed = (math.isfinite(max_angle) and math.isfinite(applied_angle) and
                        max(abs(CS.steeringAngleDeg), abs(applied_angle)) <= max_angle)
    sample_time = sm.logMonoTime['carState'] * 1e-9
    active = self.tesla_steering_pause.update(
      # Fault/standstill/blinker gates must not erase an existing handover or hard
      # override latch. Only the upstream engagement state can reset it.
      CS, requested_active=self.get_lat_requested(sm), target_angle=target_angle,
      sample_time=sample_time, valid=valid, resume_allowed=resume_allowed,
      hands_on_zero_since=hands_on_zero_since,
      hard_override=hard_override, level_three=level_three, post_override_hold=post_override_hold, snap_allowed=snap_allowed,
    )
    log_paused = self.tesla_steering_pause.paused and (self.tesla_pause_log_time is None or sample_time - self.tesla_pause_log_time >= 1.0)
    if (self.tesla_steering_pause.paused != paused_before or
        self.tesla_steering_pause.hard_disengaged != hard_disengaged_before or
        log_paused or
        (self.tesla_steering_pause.reason != reason_before and "angle_limit" in (reason_before, self.tesla_steering_pause.reason))):
      self.tesla_pause_log_time = sample_time
      cloudlog.event("tesla_steering_pause", paused=self.tesla_steering_pause.paused,
                     reason=self.tesla_steering_pause.reason,
                     eps_reports_released=hands_on_zero_since is not None,
                     eps_hands_on_level=hands_on_level,
                     post_override_hold=post_override_hold,
                     snap_allowed=snap_allowed,
                     resume_allowed=resume_allowed,
                     wheel_rate_deg_s=CS.steeringRateDeg if math.isfinite(CS.steeringRateDeg) else None,
                     torque_nm=CS.steeringTorque if math.isfinite(CS.steeringTorque) else None,
                     angle_error_deg=CS.steeringAngleDeg - target_angle if math.isfinite(CS.steeringAngleDeg - target_angle) else None)
    return lat_active and active

  @staticmethod
  def get_lead_data(src: log.RadarState.LeadData) -> dict:
    return {
      'dRel': src.dRel,
      'yRel': src.yRel,
      'vRel': src.vRel,
      'aRel': src.deprecated.aRel,
      'vLead': src.vLead,
      'dPath': src.deprecated.dPath,
      'vLat': src.deprecated.vLat,
      'vLeadK': src.vLeadK,
      'aLeadK': src.aLeadK,
      'fcw': src.deprecated.fcw,
      'status': src.present,
      'aLeadTau': src.aLeadTau,
      'modelProb': src.modelProb,
      'radar': src.radar,
      'radarTrackId': src.radarTrackId,
    }

  def state_control_ext(self, sm: messaging.SubMaster) -> custom.CarControlSP:
    if sm.recv_frame['radarState'] != self._lead_frame:
      self._lead_frame = sm.recv_frame['radarState']
      self._leads = (self.get_lead_data(sm['radarState'].leadOne), self.get_lead_data(sm['radarState'].leadTwo))

    # MADS state
    mads_src = sm['selfdriveStateSP'].mads
    mads = {
      'state': mads_src.state,
      'enabled': mads_src.enabled,
      'active': mads_src.active,
      'available': mads_src.available,
    }

    # ICBM state
    icbm_src = sm['selfdriveStateSP'].intelligentCruiseButtonManagement
    icbm = {
      'state': icbm_src.state,
      'sendButton': icbm_src.sendButton,
      'vTarget': icbm_src.vTarget,
    }

    return custom.CarControlSP.new_message(leadOne=self._leads[0], leadTwo=self._leads[1], mads=mads,
                                           intelligentCruiseButtonManagement=icbm)

  @staticmethod
  def publish_ext(CC_SP: custom.CarControlSP, sm: messaging.SubMaster, pm: messaging.PubMaster) -> None:
    cc_sp_send = messaging.new_message('carControlSP')
    cc_sp_send.valid = sm['carState'].canValid
    cc_sp_send.carControlSP = CC_SP

    pm.send('carControlSP', cc_sp_send)

  def run_ext(self, sm: messaging.SubMaster, pm: messaging.PubMaster) -> None:
    CC_SP = self.state_control_ext(sm)
    self.publish_ext(CC_SP, sm, pm)
