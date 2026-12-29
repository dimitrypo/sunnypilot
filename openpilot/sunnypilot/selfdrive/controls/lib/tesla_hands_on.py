"""Read Tesla's existing EPS hands-on estimate without changing published CarState."""
import time

import capnp

from openpilot.cereal import log
from opendbc.can import CANParser
from opendbc.car import Bus
from opendbc.car.tesla.values import CAR, CANBUS, DBC
from openpilot.sunnypilot.selfdrive.controls.lib.tesla_steering_pause import TeslaSteeringPause


class TeslaHandsOnMonitor:
  MESSAGE = "EPAS3S_sysStatus"
  ADDRESS = 0x370
  SIGNAL = "EPAS3S_handsOnLevel"
  MAX_GAP_NANOS = 100_000_000
  LEVEL_TWO_SNAP_DELAY_NS = 500_000_000
  LEVEL_THREE_SNAP_DELAY_NS = 1_000_000_000
  LEVEL_THREE_HOLD_NS = 500_000_000

  def __init__(self):
    self.parser = CANParser(DBC[CAR.TESLA_MODEL_3][Bus.party], [(self.MESSAGE, 100)], CANBUS.party)
    self.last_sample_nanos = None
    self.last_now_nanos = None
    self.zero_since_nanos = None
    self.hands_on_level = None
    self.last_level_two_nanos: int | None = None
    self.last_level_three_nanos: int | None = None
    self.saw_level_three = False
    self.saw_angle_rate_fault = False

  @property
  def snap_allowed(self) -> bool:
    # Both deadlines apply. Dropping from 3 to 2 must never shorten the delay.
    return (self.hands_on_level in (0, 1) and self.last_now_nanos is not None and
            (self.last_level_two_nanos is None or self.last_now_nanos - self.last_level_two_nanos >= self.LEVEL_TWO_SNAP_DELAY_NS) and
            (self.last_level_three_nanos is None or self.last_now_nanos - self.last_level_three_nanos >= self.LEVEL_THREE_SNAP_DELAY_NS))

  @property
  def post_override_hold(self) -> bool:
    return (self.last_level_three_nanos is not None and self.last_now_nanos is not None and
            self.last_now_nanos - self.last_level_three_nanos < self.LEVEL_THREE_HOLD_NS)

  def invalidate(self):
    self.zero_since_nanos = None
    self.hands_on_level = None

  def read(self, can_messages: list[bytes]) -> float | None:
    # C++ pandad uses CLOCK_BOOTTIME, which includes suspend time. Python card
    # stamps carState with CLOCK_MONOTONIC. Check CAN age on its own clock,
    # then put the release interval on the same timeline as carState.
    now = time.clock_gettime_ns(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))
    offset = time.monotonic_ns() - now
    zero_since = self.update(can_messages, now)
    return zero_since + offset * 1e-9 if zero_since is not None else None

  def update(self, can_messages: list[bytes], now_nanos: int) -> float | None:
    """Return the current zero-level interval's start in pandad clock seconds.

    The caller drains its CAN socket without conflation; this helper owns no socket.
    A missing/stale/invalid estimate returns None, never an assumed hands-off.
    The EPS signal estimates driver input; it does not prove physical contact.
    """
    # Preserve both events independently, even if the final frame is clear.
    self.saw_level_three = False
    self.saw_angle_rate_fault = False
    if now_nanos <= 0 or (self.last_now_nanos is not None and now_nanos < self.last_now_nanos):
      self.invalidate()
      return None
    self.last_now_nanos = now_nanos

    for raw in can_messages:
      try:
        with log.Event.from_bytes(raw) as event:
          if not event.valid or event.which() != "can":
            self.invalidate()
            continue

          frames = [(frame.address, frame.dat, frame.src) for frame in event.can
                    if frame.address == self.ADDRESS and frame.src == CANBUS.party]
          if not frames:
            continue

          timestamp = event.logMonoTime
          if (timestamp <= 0 or timestamp > now_nanos or now_nanos - timestamp > self.MAX_GAP_NANOS or
              (self.last_sample_nanos is not None and timestamp <= self.last_sample_nanos)):
            self.invalidate()
            continue
          if self.last_sample_nanos is None or timestamp - self.last_sample_nanos > self.MAX_GAP_NANOS:
            self.zero_since_nanos = None
          self.last_sample_nanos = timestamp

          # Several frames can share one event timestamp. Process their order so
          # a nonzero level between two zero readings still starts a new interval.
          for frame in frames:
            if len(frame[1]) != 8:
              self.invalidate()
              continue
            updated = self.parser.update([(timestamp, [frame])])
            if self.ADDRESS not in updated or not self.parser.can_valid:
              self.invalidate()
            else:
              epas = self.parser.vl[self.MESSAGE]
              self.hands_on_level = int(epas[self.SIGNAL])
              if self.hands_on_level == 3:
                self.saw_level_three = True
                self.last_level_three_nanos = timestamp
              elif self.hands_on_level == 2:
                self.last_level_two_nanos = timestamp
              # Match stock CarState and Panda even if a later frame clears
              # EAC_INHIBITED / EAC_ERROR_HIGH_ANGLE_RATE_SAFETY in this batch.
              if epas["EPAS3S_eacStatus"] == 0 and epas["EPAS3S_eacErrorCode"] == 9:
                self.saw_angle_rate_fault = True
              # A brief strong input can be followed by a low-torque frame
              # in this same batch. Do not count it toward early release.
              if self.hands_on_level != 0 or abs(epas["EPAS3S_torsionBarTorque"]) >= TeslaSteeringPause.STRONG_TORQUE:
                self.zero_since_nanos = None
              elif self.zero_since_nanos is None:
                self.zero_since_nanos = timestamp
      except (capnp.KjException, ValueError):
        self.invalidate()

    if self.last_sample_nanos is None or now_nanos - self.last_sample_nanos > self.MAX_GAP_NANOS:
      self.invalidate()
    return self.zero_since_nanos * 1e-9 if self.zero_since_nanos is not None else None
