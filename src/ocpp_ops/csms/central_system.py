"""The Central System: serves charger connections and sends commands to chargers."""

import hashlib
import random
import uuid
from datetime import timedelta
from typing import Any

from ocpp.exceptions import OCPPError
from ocpp.v16 import call
from ocpp.v16.enums import (
    AvailabilityStatus,
    AvailabilityType,
    ConfigurationStatus,
    ResetStatus,
    ResetType,
    UnlockStatus,
)
from websockets.exceptions import ConnectionClosed

from ocpp_ops.cancellation import raise_if_cancelling
from ocpp_ops.clock import Clock, Sleep
from ocpp_ops.csms.authorization import AuthorizationList
from ocpp_ops.csms.commands import (
    ChangeAvailabilityResult,
    ChangeConfigurationResult,
    ChargerCallError,
    ChargerNotConnectedError,
    CommandTimeoutError,
    GetConfigurationResult,
    ResetResult,
    UnlockConnectorResult,
)
from ocpp_ops.csms.escalation import Escalation, EscalationFamily, escalation_record
from ocpp_ops.csms.handlers import CsmsChargePoint
from ocpp_ops.csms.maintenance import MaintenanceSchedule
from ocpp_ops.csms.reconciliation import reconciliation_record
from ocpp_ops.csms.registration import Registrations
from ocpp_ops.csms.registry import ConfigurationKey, FinishedTransaction, Registry
from ocpp_ops.message_log import Connection, LoggingConnection, MessageLog, describe_close
from ocpp_ops.timed_calls import seeded_message_id


def command_id_seed(seed: int, charger_id: str) -> int:
    """The seed of the ids of the commands sent to one charger, like charger_seed()
    (fleet/launcher.py). One stream per charger, not one for the CSMS: with a shared
    stream, a command to one charger would shift the ids of every later command to the
    others."""
    digest = hashlib.sha256(f"{seed}/csms/{charger_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


class CentralSystem:
    """Serves charger connections and sends commands to connected chargers.

    Commands are mechanism only: safety checks (guardrails) belong to the agent layer, week 3.

    One command at a time per charger, in the order they were asked: our command lock is
    held while waiting for the answer (OCPP-J 1.6 §4.1.1, one outstanding CALL per side).
    A charger that never answers therefore blocks every command *to that charger* until
    `call_timeout` expires. Commands to other chargers are not affected.
    """

    def __init__(
        self,
        registry: Registry,
        log: MessageLog,
        heartbeat_interval: int,
        now: Clock,
        sleep: Sleep,
        authorization: AuthorizationList,
        call_timeout: float = 30.0,
        command_id_seed: int | None = None,
    ) -> None:
        """`now` and `sleep`: the clock, injected like the charger's. A command's wait for
        its answer is a sleep of `call_timeout` on it (timed_calls.py).

        `command_id_seed`: with a seed (a simulated fleet's), the message ids of our
        commands are drawn from it, so the same seed gives the same log. None: random ids
        (uuid4), for a CSMS that serves real chargers and may be restarted."""
        self.registry = registry
        self._authorization = authorization
        self._log = log
        self._heartbeat_interval = heartbeat_interval
        self._now = now
        self._sleep = sleep
        self._call_timeout = call_timeout
        self._command_id_seed = command_id_seed
        # One id stream per charger, kept for the life of the CSMS (not of a connection:
        # a charger that reconnects must not get the same ids again).
        self._command_ids: dict[str, random.Random] = {}
        # The live session for each charger id: where commands are sent.
        self._charge_points: dict[str, CsmsChargePoint] = {}
        # Planned maintenance, readable by operators (and the week-3 agent).
        self.maintenance = MaintenanceSchedule()
        # Chargers the back office has not accepted yet: their boot is answered Pending.
        self.registrations = Registrations(now)
        # Commands sent (or waiting for their turn) and not answered yet. For virtual-time
        # tests: such a command has an answer timer asleep on the injected clock, and time
        # must not move as if everybody were at rest.
        self.commands_in_flight = 0
        # The message id of the command each charger has not answered yet (one at a time
        # per charger). For runs on virtual time, which must tell an answer that is on its
        # way from one that will never come (a fault dropped the command).
        self.pending_commands: dict[str, str] = {}

    async def handle_connection(self, connection: Connection, charger_id: str) -> None:
        """Serve one charger from connect to disconnect."""
        token = self.registry.connect(charger_id)
        # Twice the call timeout, so a late answer is still logged with its action.
        pending_ttl = timedelta(seconds=2 * self._call_timeout)
        logging_connection = LoggingConnection(
            connection, charger_id, self._log, self._now, pending_ttl
        )
        charge_point = CsmsChargePoint(
            charger_id,
            logging_connection,
            self.registry,
            self._authorization,
            self.registrations,
            self._heartbeat_interval,
            self._now,
            self._sleep,
            self._call_timeout,
        )
        # A newer connection for the same id replaces the old one as the command target.
        self._charge_points[charger_id] = charge_point
        logging_connection.record_event("CONNECTED", {})
        close_info: dict[str, Any] = {"reason": "error", "close_code": None, "detail": None}
        try:
            await charge_point.start()
        except ConnectionClosed as closed:
            close_info = describe_close(closed)
        except BaseException as error:
            # Includes cancellation. Re-raised so websockets logs it.
            close_info = {"reason": "error", "close_code": None, "detail": repr(error)}
            raise
        finally:
            # Runs on every exit path, so a dead charger is never shown as connected.
            if self._charge_points.get(charger_id) is charge_point:
                del self._charge_points[charger_id]
            # Its receive loop is over: a command still waiting fails now (not connected).
            charge_point.close_calls()
            self.registry.disconnect(charger_id, token)
            logging_connection.record_event("DISCONNECTED", close_info)

    async def get_configuration(
        self, charger_id: str, keys: list[str] | None = None
    ) -> GetConfigurationResult:
        """Read configuration keys (all of them if `keys` is None). Updates the registry."""
        response = await self._call(charger_id, call.GetConfiguration(key=keys))
        configuration = [
            ConfigurationKey.model_validate(item) for item in response.configuration_key or []
        ]
        unknown_keys = list(response.unknown_key or [])
        self.registry.record_configuration(charger_id, configuration, unknown_keys)
        return GetConfigurationResult(configuration=configuration, unknown_keys=unknown_keys)

    async def change_configuration(
        self, charger_id: str, key: str, value: str
    ) -> ChangeConfigurationResult:
        """Ask the charger to change one key. Records its answer in the registry."""
        response = await self._call(charger_id, call.ChangeConfiguration(key=key, value=value))
        status = ConfigurationStatus(response.status)
        self.registry.record_config_change(charger_id, key, value, status)
        return ChangeConfigurationResult(key=key, value=value, status=status)

    async def reset(self, charger_id: str, type: ResetType) -> ResetResult:
        """Ask the charger to reboot (Soft or Hard)."""
        response = await self._call(charger_id, call.Reset(type=type))
        return ResetResult(type=type, status=ResetStatus(response.status))

    async def change_availability(
        self, charger_id: str, connector_id: int, type: AvailabilityType
    ) -> ChangeAvailabilityResult:
        """Ask the charger to make a connector (0: the whole charger) Operative or
        Inoperative. The new status itself arrives later, as a StatusNotification."""
        response = await self._call(
            charger_id, call.ChangeAvailability(connector_id=connector_id, type=type)
        )
        return ChangeAvailabilityResult(
            connector_id=connector_id, type=type, status=AvailabilityStatus(response.status)
        )

    async def unlock_connector(self, charger_id: str, connector_id: int) -> UnlockConnectorResult:
        """Ask the charger to unlock a connector's cable (§5.18). A transaction on it is
        stopped by the charger (reason UnlockCommand)."""
        response = await self._call(charger_id, call.UnlockConnector(connector_id=connector_id))
        return UnlockConnectorResult(
            connector_id=connector_id, status=UnlockStatus(response.status)
        )

    def reconcile_transaction(
        self, charger_id: str, transaction_id: int, reason: str
    ) -> FinishedTransaction:
        """Close an orphan transaction in our records, with an estimated end (last known
        meter reading). Data only: nothing is sent to the charger. Recorded in the JSONL
        log. Raises UnknownTransactionError if it is not active."""
        if not reason.strip():
            raise ValueError("a reconciliation needs a reason")
        finished = self.registry.reconcile_transaction(charger_id, transaction_id, reason)
        self._log.write(reconciliation_record(charger_id, finished))
        return finished

    def escalate(
        self,
        charger_id: str,
        family: EscalationFamily,
        diagnosis: str,
        connector_id: int | None = None,
    ) -> Escalation:
        """Hand the charger (or one connector, 0 being the whole charger) over to a human,
        with a diagnosis. Nothing is sent to the charger: it works even when the charger is
        offline or silent. Recorded in the JSONL log, the audit trail."""
        if not diagnosis.strip():
            raise ValueError("an escalation needs a diagnosis")
        if connector_id is not None and connector_id < 0:
            raise ValueError(f"no connector {connector_id}")
        escalation = Escalation(self._now(), charger_id, connector_id, family, diagnosis)
        self._log.write(escalation_record(escalation))
        return escalation

    def _new_command_id(self, charger_id: str) -> str:
        if self._command_id_seed is None:
            return str(uuid.uuid4())
        rng = self._command_ids.get(charger_id)
        if rng is None:
            rng = random.Random(command_id_seed(self._command_id_seed, charger_id))
            self._command_ids[charger_id] = rng
        return seeded_message_id(rng)

    async def _call(self, charger_id: str, request: Any) -> Any:
        """Send one CALL and return the charger's response payload, or raise a CommandError."""
        charge_point = self._charge_points.get(charger_id)
        if charge_point is None:
            raise ChargerNotConnectedError(charger_id)
        action = request.__class__.__name__
        self.commands_in_flight += 1
        try:
            # Our lock, not only ocpp's: commands go out in the order they were asked, even
            # when one payload takes longer to validate (see CsmsChargePoint.command_lock).
            async with charge_point.command_lock:
                # A CALLERROR raises; the wait for the answer runs on our clock.
                # The id is drawn once the lock is ours: ids follow the sending order.
                command_id = self.pending_commands[charger_id] = self._new_command_id(charger_id)
                try:
                    response = await charge_point.timed_call(request, unique_id=command_id)
                finally:
                    del self.pending_commands[charger_id]
        except TimeoutError as error:
            raise CommandTimeoutError(charger_id, action, self._call_timeout) from error
        except ConnectionClosed as error:
            raise ChargerNotConnectedError(charger_id) from error
        except OCPPError as error:
            error_code = getattr(error, "code", error.__class__.__name__)
            raise ChargerCallError(charger_id, action, error_code, error.description) from error
        finally:
            self.commands_in_flight -= 1
        # A cancelled command must not return a result, even on Python 3.11 where call() can
        # swallow the cancellation (see raise_if_cancelling).
        raise_if_cancelling()
        return response
