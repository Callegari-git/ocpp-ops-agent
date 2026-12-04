"""Which chargers the back office has not accepted yet.

OCPP 1.6 §4.2: the Central System answers a BootNotification with Accepted, Pending or
Rejected. Pending is for a charger it knows but does not let operate yet (its registration
waits for a back-office step). The connection stays open; the charger sends nothing but
its next BootNotification, no sooner than the `interval` of the answer, and still answers
our requests (GetConfiguration, ChangeConfiguration...).

Back-office state, like the authorization list: it is not an action on a charger, so
holding a registration is not in the JSONL log. What the log shows is each answer.
"""

from datetime import datetime

from ocpp.v16.enums import RegistrationStatus

from ocpp_ops.clock import Clock


class Registrations:
    def __init__(self, now: Clock) -> None:
        self._now = now
        self._held: dict[str, datetime] = {}  # charger id -> held from when

    def hold(self, charger_id: str, since: datetime) -> None:
        """From `since` on, this charger's BootNotifications are answered Pending."""
        self._held[charger_id] = since

    def accept(self, charger_id: str) -> None:
        """The back-office step is done: its next BootNotification is accepted."""
        self._held.pop(charger_id, None)

    def status(self, charger_id: str) -> RegistrationStatus:
        since = self._held.get(charger_id)
        if since is not None and self._now() >= since:
            return RegistrationStatus.pending
        return RegistrationStatus.accepted
