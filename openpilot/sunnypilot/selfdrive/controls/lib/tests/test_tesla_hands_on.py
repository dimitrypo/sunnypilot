import unittest
from unittest.mock import patch
from openpilot.common.parameterized import parameterized

from openpilot.cereal import log
from opendbc.can import CANPacker
from opendbc.car import Bus
from opendbc.car.tesla.values import CAR, CANBUS, DBC
from openpilot.sunnypilot.selfdrive.controls.lib.tesla_hands_on import TeslaHandsOnMonitor


class TestTeslaHandsOnMonitor(unittest.TestCase):
  def setUp(self):
    self.monitor = TeslaHandsOnMonitor()
    self.packer = CANPacker(DBC[CAR.TESLA_MODEL_3][Bus.party])
    self.now = 10_000_000_000

  def frame(self, level=0, *, bus=CANBUS.party, torque=0):
    return self.packer.make_can_msg("EPAS3S_sysStatus", bus, {"EPAS3S_handsOnLevel": level, "EPAS3S_torsionBarTorque": torque})

  def message(self, level=0, *, timestamp=None, valid=True, frames=None, bus=CANBUS.party):
    event = log.Event.new_message(valid=valid, logMonoTime=self.now if timestamp is None else timestamp)
    frames = [self.frame(level, bus=bus)] if frames is None else frames
    can = event.init("can", len(frames))
    for target, (address, data, src) in zip(can, frames, strict=True):
      target.address, target.dat, target.src = address, data, src
    return event.to_bytes()

  def step(self, level=0, *, elapsed=10_000_000, **kwargs):
    self.now += elapsed
    return self.monitor.update([self.message(level, **kwargs)], self.now)

  def test_startup_and_unrelated_messages_do_not_use_parser_default_zero(self):
    assert self.monitor.update([], self.now) is None
    assert self.step(frames=[(0x123, b"\x00" * 8, CANBUS.party)]) is None
    assert self.step(frames=[]) is None

  def test_valid_zero_level_tracks_the_first_sample_on_cereal_monotonic_clock(self):
    start = self.now + 10_000_000
    for _ in range(30):
      self.assertAlmostEqual(self.step(), start * 1e-9)

  @parameterized.expand([1, 2, 3])
  def test_every_nonzero_level_ends_the_interval(self, level):
    assert self.step() is not None
    assert self.step(level) is None
    self.assertAlmostEqual(self.step(), self.now * 1e-9)

  @parameterized.expand([-1.5, 1.5, 20.44, 20.45])
  def test_strong_or_missing_torque_interrupts_zero_in_same_batch(self, torque):
    prior = self.step()
    assert self.step(frames=[self.frame(torque=1.49), self.frame(torque=-1.49)]) == prior
    start = self.step(frames=[self.frame(torque=torque), self.frame()])
    self.assertAlmostEqual(start, self.now * 1e-9)

  @parameterized.expand([1, CANBUS.autopilot_party, 128])
  def test_other_buses_cannot_establish_release(self, bus):
    for _ in range(30):
      assert self.step(bus=bus) is None

  def test_wrong_bus_does_not_refresh_valid_signal(self):
    start = self.step()
    assert self.step(bus=CANBUS.autopilot_party, elapsed=90_000_000) == start
    assert self.step(bus=CANBUS.autopilot_party, elapsed=20_000_000) is None

  def test_zero_estimate_expires_without_new_matching_samples(self):
    start = self.step()
    assert self.monitor.update([], self.now + 100_000_000) == start
    assert self.monitor.update([], self.now + 100_000_001) is None

  def test_sample_gap_restarts_interval_instead_of_counting_missing_time(self):
    assert self.step() is not None
    self.assertAlmostEqual(self.step(elapsed=100_000_001), self.now * 1e-9)

  def test_exact_maximum_sample_gap_preserves_interval(self):
    start = self.step()
    assert self.step(elapsed=100_000_000) == start

  @parameterized.expand([-100_000_001, 1])
  def test_stale_or_future_sample_cannot_establish_or_preserve_release(self, timestamp_offset):
    assert self.step() is not None
    self.now += 10_000_000
    raw = self.message(timestamp=self.now + timestamp_offset)
    assert self.monitor.update([raw], self.now) is None
    self.assertAlmostEqual(self.step(), self.now * 1e-9)

  @parameterized.expand([0, 9_999_999_999])
  def test_duplicate_or_backwards_sample_restarts_evidence(self, timestamp):
    assert self.monitor.update([self.message()], self.now) is not None
    sample_time = self.now if timestamp == 0 else timestamp
    assert self.monitor.update([self.message(timestamp=sample_time)], self.now) is None
    self.assertAlmostEqual(self.step(), self.now * 1e-9)

  def test_zero_timestamp_is_not_a_valid_startup_sample(self):
    assert self.monitor.update([self.message(timestamp=0)], self.now) is None

  def test_backwards_current_clock_invalidates_interval(self):
    assert self.step() is not None
    assert self.monitor.update([], self.now - 1) is None
    self.assertAlmostEqual(self.step(), self.now * 1e-9)

  def test_drained_batch_preserves_intermediate_nonzero_level(self):
    assert self.step() is not None
    messages = []
    for level in (0, 1, 0, 0):
      self.now += 10_000_000
      messages.append(self.message(level))
    self.assertAlmostEqual(self.monitor.update(messages, self.now), (self.now - 10_000_000) * 1e-9)

  def test_intermediate_nonzero_in_same_event_also_restarts_interval(self):
    assert self.step() is not None
    frames = [self.frame(level) for level in (0, 1, 0)]
    self.assertAlmostEqual(self.step(frames=frames), self.now * 1e-9)

  @parameterized.expand([0, 7, 9])
  def test_wrong_payload_length_invalidates_release(self, length):
    assert self.step() is not None
    assert self.step(frames=[(0x370, b"\x00" * length, CANBUS.party)]) is None
    self.assertAlmostEqual(self.step(), self.now * 1e-9)

  def test_invalid_event_does_not_establish_or_preserve_release(self):
    assert self.step(valid=False) is None
    assert self.step() is not None
    assert self.step(valid=False) is None

  def test_corrupted_checksum_invalidates_release(self):
    assert self.step() is not None
    address, data, bus = self.frame()
    data = data[:-1] + bytes([data[-1] ^ 0xFF])
    assert self.step(frames=[(address, data, bus)]) is None
    self.assertAlmostEqual(self.step(), self.now * 1e-9)

  def test_invalid_counter_sequence_does_not_sustain_release(self):
    assert self.step() is not None
    frame = self.frame()
    for _ in range(10):
      result = self.step(frames=[frame])
    assert result is None

  def test_malformed_serialization_invalidates_release(self):
    assert self.step() is not None
    assert self.monitor.update([b"malformed"], self.now) is None

  def test_non_can_event_invalidates_release(self):
    assert self.step() is not None
    event = log.Event.new_message(valid=True, logMonoTime=self.now)
    event.init("carState")
    assert self.monitor.update([event.to_bytes()], self.now) is None

  @parameterized.expand([0, 1, 2, 3])
  def test_publishes_only_fresh_valid_level(self, level):
    assert self.monitor.hands_on_level is None
    self.step(level)
    assert self.monitor.hands_on_level == level
    self.monitor.update([], self.now + 100_000_001)
    assert self.monitor.hands_on_level is None

  def test_invalid_or_wrong_bus_cannot_clear_highest_level(self):
    self.step(3)
    assert self.monitor.hands_on_level == 3
    self.step(0, bus=CANBUS.autopilot_party)
    assert self.monitor.hands_on_level == 3
    self.step(0, valid=False)
    assert self.monitor.hands_on_level is None
    self.step(2)
    assert self.monitor.hands_on_level == 2

  def test_observes_intermediate_level_three_in_batch(self):
    self.step(frames=[self.frame(3), self.frame(2)])
    assert self.monitor.hands_on_level == 2
    assert self.monitor.saw_level_three
    assert not self.monitor.saw_angle_rate_fault
    assert self.monitor.last_level_two_nanos == self.monitor.last_level_three_nanos == self.now
    self.step(1)
    assert not self.monitor.saw_level_three
    self.now += 20_000_000
    self.monitor.update([self.message(3, timestamp=self.now - 10_000_000), self.message(0)], self.now)
    assert self.monitor.hands_on_level == 0
    assert self.monitor.saw_level_three
    assert self.monitor.last_level_three_nanos == self.now - 10_000_000
    assert self.monitor.post_override_hold and not self.monitor.snap_allowed

  def test_unvalidated_level_three_does_not_count_as_override(self):
    self.step(3, bus=CANBUS.autopilot_party)
    assert not self.monitor.saw_level_three
    self.step(3, valid=False)
    assert not self.monitor.saw_level_three
    address, data, bus = self.frame(3)
    self.step(frames=[(address, data[:-1] + bytes([data[-1] ^ 0xFF]), bus)])
    assert not self.monitor.saw_level_three
    assert self.monitor.last_level_three_nanos is None

  def test_inhibited_angle_rate_error_survives_a_clear_in_the_same_batch(self):
    for status, error, expected in ((0, 9, True), (1, 9, False), (0, 0, False)):
      frame = self.packer.make_can_msg("EPAS3S_sysStatus", CANBUS.party, {
        "EPAS3S_eacStatus": status,
        "EPAS3S_eacErrorCode": error,
      })
      self.step(frames=[frame, self.frame(0)])
      assert self.monitor.hands_on_level == 0
      assert self.monitor.saw_angle_rate_fault == expected

  @parameterized.expand([(2, 0), (2, 1), (3, 0), (3, 1)])
  def test_snap_deadlines_start_at_last_frame_of_each_level(self, high, low):
    assert not self.monitor.snap_allowed
    self.step(low)
    assert self.monitor.snap_allowed
    for _ in range(110):
      self.step(high)
      assert not self.monitor.snap_allowed
    for _ in range(49):
      self.step(low)
      assert not self.monitor.snap_allowed
      assert self.monitor.post_override_hold == (high == 3)
    self.step(low, elapsed=9_999_999)
    assert not self.monitor.snap_allowed
    self.step(low, elapsed=1)
    assert not self.monitor.post_override_hold
    assert self.monitor.snap_allowed == (high == 2)
    if high == 3:
      for _ in range(49):
        self.step(low)
        assert not self.monitor.snap_allowed
      self.step(low, elapsed=9_999_999)
      assert not self.monitor.snap_allowed
      self.step(low, elapsed=1)
      assert self.monitor.snap_allowed
    self.monitor.update([], self.now + 100_000_001)
    assert not self.monitor.snap_allowed

  def test_mixed_level_two_refreshes_its_deadline_without_erasing_level_three(self):
    self.step(3)
    first = self.now
    self.step(frames=[self.frame(2), self.frame(0)])
    assert self.monitor.last_level_three_nanos == first
    assert self.monitor.last_level_two_nanos == self.now
    for _ in range(60):
      self.step(1)
      assert not self.monitor.snap_allowed
    self.step(frames=[self.frame(2), self.frame(1)])
    for _ in range(49):
      self.step(1)
      assert not self.monitor.snap_allowed
    self.step(1)
    assert self.monitor.snap_allowed

  def test_stale_and_invalid_messages_cannot_erase_or_extend_cooldowns(self):
    self.step(3)
    first = self.now
    self.step(2)
    second = self.now
    self.step(3, valid=False)
    self.step(2, bus=CANBUS.autopilot_party)
    self.step(3, elapsed=120_000_000, timestamp=second + 1)
    assert self.monitor.last_level_three_nanos == first
    assert self.monitor.last_level_two_nanos == second
    self.step(1)
    assert self.monitor.post_override_hold and not self.monitor.snap_allowed

  def test_suspend_offset_does_not_make_fresh_can_look_like_future_data(self):
    with patch("time.clock_gettime_ns", return_value=self.now), patch("time.monotonic_ns", return_value=self.now - 4_000_000_000):
      self.assertAlmostEqual(self.monitor.read([self.message(0)]), 6.0)
    with patch("time.clock_gettime_ns", return_value=self.now + 110_000_000), patch("time.monotonic_ns", return_value=self.now - 4_000_000_000):
      assert self.monitor.read([]) is None
