"""
Transactional PostgreSQL Idempotency Ledger
===========================================
Deduplicates external mutating tools across retries, duplicate HTTP requests and worker
crashes. What a SIGKILL actually does (measured by evals/load_chaos_bench.py, docs/EVAL_BENCHMARKS.md):

* Killed AFTER the ledger row is COMPLETED (before the stream XACK): the reclaimed job replays the
  stored result. Exactly one side effect, and the run completes.
* Killed AFTER the external call but BEFORE COMPLETED: the row stays IN_PROGRESS. A retry inside
  the lease gets 409 ConflictError, so there is no duplicate, but the worker's three immediate
  retries run out and the job is dead-lettered. That fails safe, not at-most-once-and-done. Once
  the lease expires, a later reclaim WOULD run the call again, because the ledger cannot know
  whether the call landed. Exactly-once there needs the downstream API to take the idempotency key.

Concurrency invariants:
1. Initial acquisition uses atomic `INSERT ... ON CONFLICT (tenant_id, idempotency_key) DO NOTHING`.
2. Reclamation of `FAILED`, expired (`expires_at <= NOW()`), or stale `IN_PROGRESS`
   (worker died mid-call past `IDEMPOTENCY_LEASE_SECONDS`) uses a SINGLE atomic SQL
   `UPDATE ... WHERE ... RETURNING` statement — zero SELECT-then-UPDATE races.
3. Reusing an active key with different arguments (`request_hash` mismatch) ALWAYS
   fails closed with `409 ConflictError`.
4. Concurrent `IN_PROGRESS` within active lease raises `409 ConflictError(retryable=True)`.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Dict, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from config import settings
from exceptions import ConflictError


def canonical_request_hash(tool_name: str, args: Dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint over tool name and canonical sorted JSON args."""
    canonical = json.dumps(
        {"tool_name": tool_name, "args": args},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AcquireOutcome:
    acquired: bool
    request_hash: str
    cached_response: Optional[Dict[str, Any]] = None


class IdempotencyLedger:
    """PostgreSQL transactional idempotency ledger with atomic stale-lease reclamation."""

    def __init__(
        self,
        *,
        ttl_seconds: Optional[int] = None,
        lease_seconds: Optional[int] = None,
    ) -> None:
        self.ttl_seconds = ttl_seconds or settings.IDEMPOTENCY_TTL_SECONDS
        self.lease_seconds = lease_seconds or settings.IDEMPOTENCY_LEASE_SECONDS

    def acquire(
        self,
        db: Session,
        *,
        tenant_id: str,
        idempotency_key: str,
        tool_name: str,
        args: Dict[str, Any],
    ) -> AcquireOutcome:
        """Atomically acquire execution ownership or return cached COMPLETED result."""
        req_hash = canonical_request_hash(tool_name, args)

        # 1) Atomic first-writer-wins INSERT
        inserted = db.execute(
            text(
                """
                INSERT INTO idempotency_keys (
                    tenant_id, idempotency_key, tool_name, request_hash,
                    status, response_payload, created_at, updated_at, expires_at
                )
                VALUES (
                    :tenant_id, :idempotency_key, :tool_name, :request_hash,
                    'IN_PROGRESS', NULL, NOW(), NOW(),
                    NOW() + make_interval(secs => :ttl_seconds)
                )
                ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                RETURNING id
                """
            ),
            {
                "tenant_id": tenant_id,
                "idempotency_key": idempotency_key,
                "tool_name": tool_name,
                "request_hash": req_hash,
                "ttl_seconds": int(self.ttl_seconds),
            },
        ).fetchone()

        if inserted is not None:
            db.commit()
            return AcquireOutcome(acquired=True, request_hash=req_hash, cached_response=None)

        # 2) Single atomic SQL reclamation for expired, FAILED, or stale crashed IN_PROGRESS rows.
        #    Note: For non-expired rows, only reclaim if request_hash matches so mutated args
        #    with the same key still fail closed with 409 Conflict!
        reclaimed = db.execute(
            text(
                """
                UPDATE idempotency_keys
                SET status = 'IN_PROGRESS',
                    tool_name = :tool_name,
                    request_hash = :request_hash,
                    response_payload = NULL,
                    updated_at = NOW(),
                    expires_at = NOW() + make_interval(secs => :ttl_seconds)
                WHERE tenant_id = :tenant_id
                  AND idempotency_key = :idempotency_key
                  AND (
                      expires_at <= NOW()
                      OR (
                          request_hash = :request_hash
                          AND (
                              status = 'FAILED'
                              OR (
                                  status = 'IN_PROGRESS'
                                  AND updated_at <= NOW() - make_interval(secs => :lease_seconds)
                              )
                          )
                      )
                  )
                RETURNING id
                """
            ),
            {
                "tenant_id": tenant_id,
                "idempotency_key": idempotency_key,
                "tool_name": tool_name,
                "request_hash": req_hash,
                "ttl_seconds": int(self.ttl_seconds),
                "lease_seconds": int(self.lease_seconds),
            },
        ).fetchone()

        if reclaimed is not None:
            db.commit()
            return AcquireOutcome(acquired=True, request_hash=req_hash, cached_response=None)

        # 3) Existing unexpired key was NOT reclaimable — classify deterministically
        existing = db.execute(
            text(
                """
                SELECT tool_name, request_hash, status, response_payload
                FROM idempotency_keys
                WHERE tenant_id = :tenant_id AND idempotency_key = :idempotency_key
                """
            ),
            {"tenant_id": tenant_id, "idempotency_key": idempotency_key},
        ).mappings().fetchone()

        if existing is None:
            # Rare race where row vanished concurrently; advise retry
            raise ConflictError(
                message="Idempotency key state changed concurrently; retry safely",
                details={"retryable": True, "idempotency_key": idempotency_key},
            )

        if existing["request_hash"] != req_hash:
            raise ConflictError(
                message="Idempotency key reused with conflicting arguments",
                details={
                    "reason": "request_hash_mismatch",
                    "idempotency_key": idempotency_key,
                    "tool_name": tool_name,
                },
            )

        if existing["status"] == "COMPLETED":
            return AcquireOutcome(
                acquired=False,
                request_hash=req_hash,
                cached_response=existing["response_payload"],
            )

        raise ConflictError(
            message="Tool invocation with this idempotency key is currently IN_PROGRESS",
            details={
                "reason": "in_progress",
                "retryable": True,
                "idempotency_key": idempotency_key,
            },
        )

    def mark_completed(
        self,
        db: Session,
        *,
        tenant_id: str,
        idempotency_key: str,
        response_payload: Dict[str, Any],
    ) -> None:
        db.execute(
            text(
                """
                UPDATE idempotency_keys
                SET status = 'COMPLETED',
                    response_payload = CAST(:payload AS jsonb),
                    updated_at = NOW()
                WHERE tenant_id = :tenant_id AND idempotency_key = :idempotency_key
                """
            ),
            {
                "tenant_id": tenant_id,
                "idempotency_key": idempotency_key,
                "payload": json.dumps(response_payload, default=str),
            },
        )
        db.commit()

    def mark_failed(
        self,
        db: Session,
        *,
        tenant_id: str,
        idempotency_key: str,
        error_payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        db.execute(
            text(
                """
                UPDATE idempotency_keys
                SET status = 'FAILED',
                    response_payload = CAST(:payload AS jsonb),
                    updated_at = NOW()
                WHERE tenant_id = :tenant_id AND idempotency_key = :idempotency_key
                """
            ),
            {
                "tenant_id": tenant_id,
                "idempotency_key": idempotency_key,
                "payload": json.dumps(error_payload or {"ok": False}, default=str),
            },
        )
        db.commit()
