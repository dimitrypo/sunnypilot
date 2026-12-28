import unittest
from unittest.mock import patch

from opendbc.can import CANPacker
from opendbc.car import Bus, gen_empty_fingerprint, structs
from opendbc.car.tesla.interface import CarInterface
from opendbc.car.tesla.values import CAR, CANBUS, DBC, TeslaFlags, TeslaSafetyFlags
from opendbc.sunnypilot.car.interfaces import _initialize_coop_steering, setup_interfaces
from opendbc.sunnypilot.car.tesla.values import MadsScreenButtonType, TeslaFlagsSP, TeslaSafetyFlagsSP


class TestPersonalCooperativeSteering(unittest.TestCase):
  @staticmethod
  def params(candidate=CAR.TESLA_MODEL_3, *, markers=((CANBUS.party, 0x054),), alpha_long=False):
    fingerprint = gen_empty_fingerprint()
    fingerprint[CANBUS.autopilot_party][0x293] = 8  # DAS_settings available
    for bus, address in markers:
      fingerprint[bus][address] = 8
    CP = CarInterface.get_params(candidate, fingerprint, [], alpha_long, False, False)
    CP_SP = CarInterface.get_params_sp(CP, candidate, fingerprint, [], alpha_long, False, False)
    return CP, CP_SP

  def test_model_3_ignores_saved_toggle_and_preserves_mads_screen_button(self):
    for saved in ({}, {"TeslaCoopSteering": "0"}, {"TeslaCoopSteering": "1"}, {"TeslaCoopSteering": None}):
      with self.subTest(saved=saved):
        CP, CP_SP = self.params(markers=((CANBUS.party, 0x054), (CANBUS.vehicle, 0x3DF)))
        setup_interfaces(CarInterface, CP, CP_SP, [saved, {"TeslaMadsScreenButton": str(MadsScreenButtonType.FIVE_FINGER)}])
        self.assertEqual(CP_SP.flags, TeslaFlagsSP.HAS_VEHICLE_BUS | TeslaFlagsSP.COOP_STEERING | TeslaFlagsSP.MADS_SCREEN_BUTTON_5_FINGER)
        self.assertEqual(CP_SP.safetyParam, TeslaSafetyFlagsSP.HAS_VEHICLE_BUS | TeslaSafetyFlagsSP.MADS_SCREEN_BUTTON_5_FINGER)
        self.assertEqual(CP.safetyConfigs[0].safetyParam, 0)

  def test_other_teslas_retain_saved_toggle(self):
    for platform in (CAR.TESLA_MODEL_Y, CAR.TESLA_MODEL_X):
      for enabled in (False, True):
        with self.subTest(platform=platform, enabled=enabled):
          CP, CP_SP = self.params(platform)
          _initialize_coop_steering(CP, CP_SP, {"TeslaCoopSteering": str(int(enabled))})
          self.assertEqual(bool(CP_SP.flags & TeslaFlagsSP.COOP_STEERING), enabled)

  def test_other_brands_unchanged(self):
    CP = structs.CarParams.new_message(brand="mock", carFingerprint="MOCK")
    CP_SP = structs.CarParamsSP(flags=16)
    _initialize_coop_steering(CP, CP_SP, {"TeslaCoopSteering": "1"})
    self.assertEqual(CP_SP.flags, 16)

  def test_startup_diagnostic_records_effective_mode(self):
    CP, CP_SP = self.params()
    with patch("opendbc.sunnypilot.car.interfaces.carlog.info") as log:
      _initialize_coop_steering(CP, CP_SP, {"TeslaCoopSteering": "0"})
    log.assert_called_once_with({
      "event": "tesla_cooperative_steering_config",
      "fingerprint": CAR.TESLA_MODEL_3,
      "stored_preference": "0",
      "forced_for_personal_model_3": True,
      "effective_cooperative": True,
      "dashcam_only": False,
      "active_can_control_type": 2,
    })

  def test_no_valid_marker_remains_dashcam_only(self):
    for markers in ((), ((CANBUS.party, 0x489), (CANBUS.autopilot_party, 0x054))):
      with self.subTest(markers=markers):
        CP, CP_SP = self.params(markers=markers)
        setup_interfaces(CarInterface, CP, CP_SP, [{"TeslaCoopSteering": "1"}])
        self.assertTrue(CP.dashcamOnly)

  def test_native_three_bit_steering_and_level_three_inhibit(self):
    for marker in ((CANBUS.autopilot_party, 0x489), (CANBUS.party, 0x054)):
      for alpha_long in (False, True):
        with self.subTest(marker=marker, alpha_long=alpha_long):
          CP, CP_SP = self.params(markers=(marker,), alpha_long=alpha_long)
          setup_interfaces(CarInterface, CP, CP_SP, [{"TeslaCoopSteering": "0"}])
          self.assertFalse(CP.dashcamOnly)
          self.assertFalse(CP.flags & TeslaFlags.FSD_14)
          self.assertEqual(CP.openpilotLongitudinalControl, alpha_long)
          self.assertEqual(CP.safetyConfigs[0].safetyParam, TeslaSafetyFlags.LONG_CONTROL if alpha_long else 0)
          self.assertEqual(CP_SP.safetyParam, 0)
          ci = CarInterface(CP, CP_SP)
          for active, level, expected_type in ((True, 1, 2), (False, 1, 0), (True, 2, 2), (True, 3, 0)):
            ci.CS.hands_on_level = level
            cc = structs.CarControl.new_message(enabled=True, latActive=active)
            _, frames = ci.apply(cc.as_reader(), structs.CarControlSP())
            steering = [data for addr, data, bus in frames if addr == 0x488 and bus == CANBUS.party]
            self.assertEqual([data[2] >> 5 for data in steering], [expected_type])
            ci.apply(cc.as_reader(), structs.CarControlSP())  # 50 Hz steering, 100 Hz controller

  def test_eps_level_three_and_high_angle_rate_fault_still_disengage(self):
    CP, CP_SP = self.params()
    setup_interfaces(CarInterface, CP, CP_SP)
    ci = CarInterface(CP, CP_SP)
    packer = CANPacker(DBC[CP.carFingerprint][Bus.party])
    ci.CS.update(ci.can_parsers)  # register lazy parser messages
    # EAC_AVAILABLE, then EAC_INHIBITED with a high-angle-rate safety fault (9).
    for i, (level, status, error) in enumerate(((0, 1, 0), (1, 1, 0), (2, 1, 0), (3, 1, 0), (0, 0, 9), (2, 0, 9)), 1):
      with self.subTest(level=level, status=status, error=error):
        frame = packer.make_can_msg("EPAS3S_sysStatus", CANBUS.party, {
          "EPAS3S_handsOnLevel": level,
          "EPAS3S_eacStatus": status,
          "EPAS3S_eacErrorCode": error,
        })
        self.assertIn(0x370, ci.can_parsers[Bus.party].update([(i * 10_000_000, [frame])]))
        state, _ = ci.CS.update(ci.can_parsers)
        self.assertEqual(ci.CS.hands_on_level, level)
        self.assertEqual(state.steeringDisengage, level == 3 or error == 9)
        self.assertEqual(state.steerFaultTemporary, status == 0)

  def test_stock_lkas_and_autosteer_lockout(self):
    CP, CP_SP = self.params()
    setup_interfaces(CarInterface, CP, CP_SP)
    ci = CarInterface(CP, CP_SP)
    ap = ci.can_parsers[Bus.ap_party]
    ap.vl["DAS_steeringControl"]["DAS_steeringControlType"] = 2
    for enabled in (0, 1):
      ap.vl["DAS_settings"]["DAS_autosteerEnabled"] = enabled
      state, _ = ci.CS.update(ci.can_parsers)
      self.assertTrue(state.stockLkas)
      self.assertEqual(state.invalidLkasSetting, bool(enabled))
