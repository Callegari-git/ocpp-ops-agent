"""The standard configuration sheet: what each charger model should hold, per OCPP key.

Like an operator's config sheet per model. It is built from the fleet's normal
configuration only (charger defaults, then `charger_config`, then the heartbeat interval
the CSMS imposes at boot), never from a scenario, so it carries no ground truth. Config
faults are verified against it, and the week-3 agent may read it: it is the only config
document the agent gets.
"""

from collections.abc import Mapping

from ocpp_ops.charger.config import standard_keys
from ocpp_ops.fleet.config import Fleet


def model_name(vendor: str, model: str) -> str:
    """How a sheet is named: as the charger reports itself in BootNotification."""
    return f"{vendor} {model}"


def standard_sheet(
    connectors: int, heartbeat_interval: int, charger_config: Mapping[str, str]
) -> dict[str, str]:
    """Every key with its expected value."""
    sheet = {key: entry.value for key, entry in standard_keys(connectors).items()}
    sheet.update(charger_config)
    # The CSMS sends it in BootNotification.conf (§4.2) and the charger adopts it.
    sheet["HeartbeatInterval"] = str(heartbeat_interval)
    return sheet


def standard_config(fleet: Fleet) -> dict[str, dict[str, str]]:
    """One sheet per model ("Vendor Model"), in fleet order."""
    sheets: dict[str, dict[str, str]] = {}
    for template in fleet.templates:
        name = model_name(template.vendor, template.model)
        sheet = standard_sheet(template.connectors, fleet.heartbeat_interval, fleet.charger_config)
        if sheets.setdefault(name, sheet) != sheet:
            raise ValueError(f"{name}: two templates of this model differ (connectors)")
    return sheets


def sheets_by_charger(fleet: Fleet) -> dict[str, dict[str, str]]:
    """Each charger's sheet, by charger id (for the evaluator)."""
    sheets = standard_config(fleet)
    return {spec.id: sheets[model_name(spec.vendor, spec.model)] for spec in fleet.chargers()}
