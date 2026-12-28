import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from openpilot.selfdrive.ui.sunnypilot.tesla_status import model_3_coop_forced, tesla_steering_pause_status, tesla_steering_paused


class Messages(dict):
  def __init__(self):
    super().__init__(carState=SimpleNamespace(canValid=True, steerFaultTemporary=False, steerFaultPermanent=False, steeringDisengage=False),
                     carControl=SimpleNamespace(enabled=True, latActive=False, longActive=True))
    self.valid = dict.fromkeys(self, True)
    self.alive = dict.fromkeys(self, True)


class TestTeslaSteeringPauseStatus(unittest.TestCase):
  def setUp(self):
    self.sm = Messages()
    self.received = set(self.sm)
    self.ui = SimpleNamespace(CP=SimpleNamespace(carFingerprint="TESLA_MODEL_3"), params=Mock(),
                              sm=self.sm, received_since_started=self.received.__contains__)

  def test_coop_lock_follows_manual_platform_then_fingerprint(self):
    for platform, forced in (("TESLA_MODEL_3", True), ("TESLA_MODEL_Y", False)):
      self.ui.params.get.return_value = {"platform": platform}
      self.assertEqual(model_3_coop_forced(self.ui), forced)
    self.ui.params.get.return_value = None
    self.assertTrue(model_3_coop_forced(self.ui))
    self.ui.CP = None
    self.assertFalse(model_3_coop_forced(self.ui))

  def test_paused_steering_with_either_speed_controller(self):
    for long_active in (True, False):
      self.sm["carControl"].longActive = long_active
      self.assertEqual(tesla_steering_pause_status(self.ui, "engaged"), "long_only")

  def test_steering_recovery_restores_existing_status(self):
    self.sm["carControl"].latActive = True
    self.assertEqual(tesla_steering_pause_status(self.ui, "engaged"), "engaged")

  def test_mads_steering_alone_never_implies_active_cruise(self):
    self.sm["carControl"].enabled = False
    self.assertEqual(tesla_steering_pause_status(self.ui, "lat_only"), "override")
    self.sm["carControl"].latActive = True
    self.assertEqual(tesla_steering_pause_status(self.ui, "lat_only"), "lat_only")

  def test_preserves_override_and_disabled_statuses(self):
    for status in ("override", "disengaged", "long_only"):
      self.assertEqual(tesla_steering_pause_status(self.ui, status), status)
    self.sm["carControl"].enabled = False
    self.assertEqual(tesla_steering_pause_status(self.ui, "engaged"), "engaged")

  def test_invalid_stale_or_previous_drive_messages_do_not_change_status(self):
    for service in self.sm:
      self.received.remove(service)
      self.assertFalse(tesla_steering_paused(self.ui))
      self.received.add(service)
      for check in (self.sm.valid, self.sm.alive):
        check[service] = False
        self.assertFalse(tesla_steering_paused(self.ui))
        check[service] = True
    self.sm["carState"].canValid = False
    self.assertFalse(tesla_steering_paused(self.ui))

  def test_faults_and_hard_override_do_not_change_status(self):
    for fault in ("steerFaultTemporary", "steerFaultPermanent", "steeringDisengage"):
      setattr(self.sm["carState"], fault, True)
      self.assertEqual(tesla_steering_pause_status(self.ui, "engaged"), "engaged")
      setattr(self.sm["carState"], fault, False)

  def test_other_vehicles_unchanged(self):
    for fingerprint in ("TESLA_MODEL_Y", "TESLA_MODEL_X", "HONDA_CIVIC"):
      self.ui.CP.carFingerprint = fingerprint
      self.assertEqual(tesla_steering_pause_status(self.ui, "engaged"), "engaged")
    self.ui.CP = None
    self.assertEqual(tesla_steering_pause_status(self.ui, "engaged"), "engaged")
