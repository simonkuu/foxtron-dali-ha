"""Constants for the Foxtron DALI integration."""

DOMAIN = "foxtron_dali"

CONF_BUSES = "buses"
CONF_SCAN_DEVICES = "scan_devices"
CONF_SWEEP_PERIOD = "sweep_period"
CONF_FORWARDING = "forwarding"  # rules, RuleSet.to_dict() format
CONF_FORWARDING_ENABLED = "forwarding_enabled"
CONF_BLINDS = "blinds"  # [{name, bus, address, up_time, down_time}], cover.py
CONF_SCENES = "scenes"  # {bus: {"3": name}}: DALI scenes made in the options flow, as scene entities
CONF_TOUCH_BINDINGS = "touch_bindings"  # [{id, bus, panel, address, entity_id, kind, name, min_value, max_value}]

BACKUP_DIR = "foxtron_dali"  # under HA's config directory, so HA's own backups carry the exports

DEFAULT_BUSES = {"b0": 23, "b1": 24}
SERIAL_BUSES = {"b0": 0}  # DALI232, DALIusb: one bus; CONF_DEVICE holds the port instead of CONF_HOST
DEFAULT_SWEEP_PERIOD = 300

DT_RELAY = 7
RELAY_UNIT = "DALIrel4"  # the relay whose mode, run time and safe delay HA sets (number.py, select.py)
MOTION_UNITS = ("DALImiw", "DALImiwe")  # Foxtron occupancy sensors with bank 4 motion control
DALIMIW_UNIT = "DALImiw"  # has radar sensitivity setting (DALImiwe does not)
TEMPERATURE_UNITS = ("DALI4sw", "DALI4swT")  # units whose generic (type 0) instance is a temperature probe

# Instance types (IEC 62386-103 / 3xx)
INSTANCE_GENERIC = 0  # DALI4sw temperature probe reports this
INSTANCE_BUTTON = 1
INSTANCE_ABSOLUTE = 2
INSTANCE_OCCUPANCY = 3
INSTANCE_LIGHT = 4

EVENT_COMMAND = f"{DOMAIN}_command"
EVENT_INPUT = f"{DOMAIN}_input"
