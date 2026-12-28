from opendbc.car.tesla.values import CAR


def model_3_coop_forced(ui_state) -> bool:
  # Match VehicleLayout's manual selection, falling back to auto-fingerprinting.
  bundle = ui_state.params.get("CarPlatformBundle")
  if bundle and bundle.get("platform"):
    return bundle["platform"] == CAR.TESLA_MODEL_3
  CP = ui_state.CP
  return CP is not None and CP.carFingerprint == CAR.TESLA_MODEL_3


def tesla_steering_paused(ui_state) -> bool:
  CP = ui_state.CP
  if CP is None or CP.carFingerprint != CAR.TESLA_MODEL_3:
    return False

  # The UI samples these 100 Hz streams at the display frame rate. Check
  # validity and freshness for this drive, independent of the UI frame rate.
  sm = ui_state.sm
  for service in ("carState", "carControl"):
    if not (ui_state.received_since_started(service) and sm.alive[service] and sm.valid[service]):
      return False

  CS = sm["carState"]
  return CS.canValid and not (CS.steerFaultTemporary or CS.steerFaultPermanent or CS.steeringDisengage) and not sm["carControl"].latActive


def tesla_steering_pause_status(ui_state, status: str) -> str:
  if status in ("engaged", "lat_only") and tesla_steering_paused(ui_state):
    # CC.longActive can be false while Tesla's stock ACC is controlling speed.
    if status == "engaged" and ui_state.sm["carControl"].enabled:
      return "long_only"
    if status == "lat_only":
      return "override"
  return status
