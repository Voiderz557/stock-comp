"""Bounded, owner-scoped scan coordination. Shared storage is explicitly opt-in."""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import suppress
from dataclasses import dataclass, field
from time import monotonic
from uuid import uuid4

import httpx
from fastapi import HTTPException
from api.cloud_repository import _trusted_plan_writer_headers
from api.snapshot_visibility import visible_snapshot

LOGGER = logging.getLogger(__name__)
JOB_TIMEOUT_SECONDS = 600
JOB_RETENTION_SECONDS = 900
MAX_RETAINED_JOBS = 50
STALE_RESULT = "The scan lease, portfolio or saved plan changed. Refresh before retrying."
SCAN_TIMEOUT = "The market scan exceeded its safety limit. No new plan was saved. Wait for price loading to finish before retrying."


@dataclass
class PlanJob:
    owner: str
    request_id: str
    fingerprint: tuple
    id: str = field(default_factory=lambda: str(uuid4()))
    started: float = field(default_factory=monotonic)
    status: str = "RUNNING"
    stage: str = "Starting market scan"
    detail: str = ""
    error: str | None = None
    finished: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    def public(self):
        return {"id": self.id, "status": self.status, "stage": self.stage,
                "detail": self.detail, "elapsed_seconds": round((self.finished or monotonic()) - self.started, 1),
                "error": self.error}


class PlanJobs:
    def __init__(self, timeout=JOB_TIMEOUT_SECONDS):
        self.timeout = timeout
        self.jobs: dict[str, PlanJob] = {}
        self.active: PlanJob | None = None

    async def owner_active(self, owner):
        return self.active is not None and self.active.owner == owner

    async def admit(self, owner, request_id, fingerprint, base_plan, execute):
        return self.start(owner, request_id, fingerprint, execute).public()

    async def lookup(self, owner, job_id):
        job = self.get(owner, job_id)
        return JobResult(job.public(), job.fingerprint[0])

    async def persist(self, job, payload, access_token, save):
        await save(access_token, payload, user_id=job.owner)

    async def drain(self, job, worker):
        await asyncio.gather(worker, return_exceptions=True)

    def get(self, owner, job_id):
        job = self.jobs.get(str(job_id))
        if job is None or job.owner != owner:
            raise HTTPException(404, "Scan progress expired or the service restarted. Refresh saved plans before starting another scan.")
        return job

    def start(self, owner, request_id, fingerprint, execute):
        now = monotonic()
        self.jobs = {key: job for key, job in self.jobs.items()
                     if job.finished is None or now - job.finished < JOB_RETENTION_SECONDS}
        for job in self.jobs.values():
            if job.owner == owner and job.request_id == request_id:
                if job.fingerprint != fingerprint:
                    raise HTTPException(409, "This scan retry identifier was already used with different settings.")
                return job
        if self.active is not None:
            if self.active.owner == owner and self.active.fingerprint == fingerprint and self.active.status == "RUNNING":
                return self.active
            raise HTTPException(429, "A scan is already using the free service. Wait for it to finish before starting another.")
        if len(self.jobs) >= MAX_RETAINED_JOBS:
            oldest = min(self.jobs.values(), key=lambda job: job.started)
            self.jobs.pop(oldest.id)
        job = PlanJob(owner, request_id, fingerprint)
        self.jobs[job.id] = job
        self.active = job
        job.task = asyncio.create_task(self._run(job, execute))
        return job

    async def _run(self, job, execute, *, timeout=None):
        loop = asyncio.get_running_loop()

        def progress(stage, detail=""):
            def update():
                if job.status == "RUNNING":
                    job.stage, job.detail = str(stage)[:120], str(detail)[:300]
            loop.call_soon_threadsafe(update)

        try:
            # execute owns the non-cancellable price thread. On timeout it waits
            # for that thread to drain without saving, keeping the capacity slot.
            await execute(progress, self.timeout if timeout is None else timeout, job)
            job.status, job.stage = "SUCCEEDED", "Plan saved"
            job.detail = "Reloading the saved account under your current session."
        except asyncio.CancelledError:
            job.status, job.stage = "FAILED", "Service interrupted"
            job.error = "The service stopped before completion was confirmed. Refresh saved plans before retrying."
            raise
        except HTTPException as error:
            job.status, job.stage = "FAILED", "Scan stopped"
            job.error = str(error.detail)[:600]
        except ValueError as error:
            job.status, job.stage = "FAILED", "Market data unavailable"
            job.error = str(error)[:600]
        except Exception as error:
            LOGGER.error("plan_job_failed category=%s", type(error).__name__)
            job.status, job.stage = "FAILED", "Scan failed"
            job.error = "The scan could not be completed. No result was confirmed; refresh saved plans before retrying."
        finally:
            job.finished = job.finished or monotonic()
            if self.active is job:
                self.active = None


@dataclass
class JobResult:
    progress: dict
    account_id: str | None
    version: int | None = None
    plan_id: str | None = None

    def with_snapshot(self, snapshot):
        if self.account_id != snapshot["account"].get("id"):
            raise HTTPException(404, "This scan belongs to a different portfolio.")
        if self.progress["status"] != "SUCCEEDED":
            return self.progress
        plan = snapshot.get("plan") or {}
        if self.version is not None and (not self.plan_id or plan.get("id") != self.plan_id
                or plan.get("status") != "CURRENT" or snapshot["account"]["portfolio_version"] != self.version):
            raise HTTPException(409, "The saved scan is no longer current. Refresh the portfolio and plan history.")
        return {**self.progress, "snapshot": visible_snapshot(snapshot)}


def configured_plan_jobs():
    backend = os.getenv("STOCK_COMP_PLAN_JOB_BACKEND", "memory").strip().lower()
    if backend == "memory":
        return PlanJobs()
    if backend == "supabase":
        return DurablePlanJobs()
    raise ValueError("STOCK_COMP_PLAN_JOB_BACKEND must be memory or supabase.")


async def _scan_rpc(name, **params):
    url = os.environ.get("STOCK_COMP_SUPABASE_URL", "").strip().rstrip("/")
    headers = _trusted_plan_writer_headers()
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            response = await client.post(f"{url}/rest/v1/rpc/plan_scan_{name}", headers=headers,
                                         json={"p_" + key: value for key, value in params.items()})
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError):
        # Never fall back to an independent local lease or expose a provider body.
        raise HTTPException(503, "Shared scan storage is unavailable. Refresh scan status before retrying.") from None


_CLAIM_ERRORS = {
    "busy": (429, "A scan is already using the free service. Wait for it to finish before starting another."),
    "quota": (429, "The scan limit was reached. Retry after the retention window."),
    "conflict": (409, "This scan retry identifier was already used with different settings."),
    "stale": (409, "Portfolio or saved plan changed. Refresh before rebuilding the plan."),
    "missing": (404, "This portfolio is unavailable."),
}


@dataclass
class LeasedJob(PlanJob):
    token: str = field(default="", repr=False)


class DurablePlanJobs(PlanJobs):
    """A worker keeps credentials in memory. Only PostgreSQL can authorize a save."""

    def __init__(self, rpc=_scan_rpc):
        super().__init__()
        self.rpc = rpc
        self.admission = asyncio.Lock()

    async def owner_active(self, owner):
        return await self.rpc("owner_active", owner=owner)

    async def admit(self, owner, request_id, fingerprint, base_plan, execute):
        account, version, *settings = fingerprint
        token = str(uuid4())
        async with self.admission:
            row = await self.rpc("claim", owner=owner, request=request_id, account=account, version=version,
                                 settings=settings, base_plan=base_plan, token=token, can_run=self.active is None)
            if row.get("error"):
                status, message = _CLAIM_ERRORS[row["error"]]
                raise HTTPException(status, message)
            progress = row["progress"]
            if row["claimed"]:
                job = LeasedJob(owner, request_id, fingerprint, id=progress["id"], token=token)
                self.active = job
                job.task = asyncio.create_task(self._run_leased(job, execute, min(self.timeout, row["remaining_seconds"])))
            return progress

    async def lookup(self, owner, job_id):
        row = await self.rpc("lookup", owner=owner, job=str(job_id))
        if not row:
            raise HTTPException(404, "Scan progress expired or is unavailable. Refresh saved plans before retrying.")
        return JobResult(row["progress"], row["account_id"], row["version"], row["plan_id"])

    async def _update(self, job, operation, **fields):
        return await self.rpc("update", owner=job.owner, job=job.id, token=job.token, op=operation, **fields)

    async def persist(self, job, payload, access_token, save):
        outcome = await self._update(job, "commit", payload=payload)
        if outcome != "ok":
            raise HTTPException(409, STALE_RESULT)

    async def drain(self, job, worker):
        try:
            with suppress(HTTPException):
                await self._update(job, "drain")
        finally:
            await super().drain(job, worker)

    async def _heartbeat(self, job):
        while True:
            await asyncio.sleep(10)
            try:
                # A timed-out price thread still holds capacity until it drains.
                outcome = await self._update(job, "drain" if job.status == "FAILED" else "pulse",
                                             stage=job.stage, detail=job.detail)
            except HTTPException:
                continue  # The database clock, including lease expiry, remains authoritative.
            if outcome != "ok":
                return

    async def _run_leased(self, job, execute, timeout):
        pulse = asyncio.create_task(self._heartbeat(job))
        try:
            await self._run(job, execute, timeout=timeout)
            if job.status == "FAILED":
                # Persist only controlled diagnostics. Provider errors can contain private paths.
                detail = (job.error if job.error in (STALE_RESULT, SCAN_TIMEOUT) else
                          "The scan could not complete. Refresh saved plans before retrying.")
                await self._update(job, "fail", stage=job.stage, detail=detail)
        except HTTPException:
            LOGGER.warning("plan_job_terminal_status_unconfirmed")
        finally:
            pulse.cancel()
            with suppress(asyncio.CancelledError):
                await pulse
