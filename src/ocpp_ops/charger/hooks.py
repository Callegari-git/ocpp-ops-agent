"""Where something outside a virtual charger can follow it and act on it.

The fault engine (faults/engine.py) is the only user. The charger knows nothing about faults:
it calls these hooks at fixed points and goes on. Without hooks it behaves exactly the same.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:  # only for type hints; avoids a circular import at runtime
    from ocpp_ops.charger.charger import VirtualCharger
    from ocpp_ops.message_log import Direction, Frame


class ChargerHooks(Protocol):
    def status_changed(self, charger: VirtualCharger, connector_id: int) -> None:
        """A connector's status was just stored by set_status(), before it is reported.
        Synchronous: it must not change anything itself, only take note."""

    def boot_interval(self, charger: VirtualCharger, offered: int | None) -> int | None:
        """The heartbeat interval the firmware adopts from an accepted BootNotification.conf.
        `offered`: the CSMS's interval, None if it sent 0 (keep the current value). Return
        `offered` to behave as the spec says (§4.2); None keeps the current value."""

    def booted(self, charger: VirtualCharger) -> None:
        """The boot sequence is done: BootNotification accepted, every status reported.
        Synchronous: it must not change anything itself, only take note."""

    async def frame(self, charger: VirtualCharger, direction: Direction, frame: Frame) -> bool:
        """A frame about to leave ("out") or just received ("in"), see charger/frames.py.
        True lets it through, False drops it. Waiting delays it; never returning holds it
        until the session ends."""

    async def after_reboot(self, charger: VirtualCharger) -> None:
        """The charger has restarted (after a Reset), still offline: what the firmware
        finds at power-up. Anything set here is reported by the boot's StatusNotifications."""
