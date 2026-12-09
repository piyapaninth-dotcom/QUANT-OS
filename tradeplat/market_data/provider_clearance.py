"""Audited manual clearance of a provider block (D-020 S7). PostgreSQL only. Never performs a network request.

Lifts `manual_block` and nothing else: ban, cooldown, strikes, the in-flight marker and its epoch stay as they are, so a
restriction that is still active keeps blocking. It never runs by itself and has no force option: an operator names the
provider and themselves, gives a written reason and types the confirmation phrase. The provider_state change and its
audit row are one transaction: if the audit row cannot be written, nothing changes.

PRIVATE-HELPER EXCEPTION (reviewed, D-020 S7): this is the ONLY module outside provider_gate.py that may import
its private transaction helpers (`_short_txn`, `_load`, `_store`, `_db_now`), so the clearance has exactly the gate's
locking, timeouts, database clock and unknown-COMMIT handling. tests/test_provider_gate_postgres.py enforces the
allowlist. Do not turn them into a shared API without a new review. The audit table is written only here, by one
INSERT; nothing updates or deletes audit rows. It is application-enforced, not tamper-proof (no database trigger).
"""
from sqlalchemy import Engine

from tradeplat.db import ProviderStateAuditRow
from tradeplat.market_data.provider_gate import CommitUnknown, _db_now, _load, _short_txn, _store
from tradeplat.market_data.provider_state import clear_manual_block, validate_provider
from tradeplat.market_data.providers.base import ProviderGateUnavailable

ACTION = "CLEAR_MANUAL_BLOCK"
MAX_OPERATOR, MAX_REASON = 64, 500


class ClearanceRefused(RuntimeError):
    """The request was invalid or there was nothing to clear. Nothing was changed."""


class ClearanceOutcomeUnknown(RuntimeError):
    """The connection failed during COMMIT: the clearance may or may not be stored. NEVER retried automatically;
    read provider_state and provider_state_audit before doing anything else."""


def confirmation_phrase(provider: str) -> str:
    return f"CLEAR {provider}"


def _clean(name: str, value: object, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ClearanceRefused(f"{name} must be a non-empty text")
    value = value.strip()
    if len(value) > limit or not value.isprintable():
        raise ClearanceRefused(f"{name} must be printable text of at most {limit} characters")
    return value


def clear_manual_block_audited(engine: Engine, provider: str, operator: str, reason: str, confirm: str) -> int:
    """Clear the manual block of `provider`; returns the audit row id. Raises ClearanceRefused (nothing changed),
    ProviderGateUnavailable (database failure, nothing changed) or ClearanceOutcomeUnknown (commit outcome unknown)."""
    try:
        name = validate_provider(provider)
    except ProviderGateUnavailable as exc:
        raise ClearanceRefused("unsupported provider") from exc
    who = _clean("operator", operator, MAX_OPERATOR)
    why = _clean("reason", reason, MAX_REASON)
    if confirm != confirmation_phrase(name):
        raise ClearanceRefused(f"confirmation must be exactly: {confirmation_phrase(name)}")
    if engine.dialect.name != "postgresql":
        raise ClearanceRefused(f"clearance needs PostgreSQL (row locks, database clock), not {engine.dialect.name}")
    try:
        with _short_txn(engine) as s:
            row, state = _load(s, name)  # locks the row; a missing row refuses (fails closed)
            if not state.manual_block:
                raise ClearanceRefused("there is no active manual block to clear")
            now = _db_now(s)
            _store(row, clear_manual_block(state), now)
            audit = ProviderStateAuditRow(
                provider=name, action=ACTION, operator=who, reason=why, created_at=now,
                previous_manual_block=True, new_manual_block=False)
            s.add(audit)
            s.flush()  # an audit failure raises here, inside the transaction: the clearance rolls back with it
            audit_id = audit.id
    except ClearanceRefused:
        raise
    except CommitUnknown as exc:
        raise ClearanceOutcomeUnknown("the database failed during COMMIT: outcome unknown, not retried") from exc
    except ProviderGateUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001  (every other database failure fails closed, nothing was committed)
        raise ProviderGateUnavailable(f"the clearance failed ({type(exc).__name__}); nothing was changed",
                                      request_sent=False) from exc
    return audit_id
