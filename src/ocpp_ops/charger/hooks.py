"""Where something outside a virtual charger can follow it and act on it.

The fault engine (faults/engine.py) is the only user. The charger knows nothing about faults:
it calls these hooks at two fixed points and goes on. Without hooks it behaves exactly the
same.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:  # only for type hints; avoids a circular import at runtime
    from ocpp_ops.charger.charger import VirtualCharger


class ChargerHooks(Protocol):
    def status_changed(self, charger: VirtualCharger, connector_id: int) -> None:
        """A connector's status was just stored by set_status(), before it is reported.
        Synchronous: it must not change anything itself, only take note."""

    async def after_reboot(self, charger: VirtualCharger) -> None:
        """The charger has restarted (after a Reset), still offline: what the firmware
        finds at power-up. Anything set here is reported by the boot's StatusNotifications."""
