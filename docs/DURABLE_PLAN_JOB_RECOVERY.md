# Durable plan job recovery

`POST /v1/plan-jobs` and `GET /v1/plan-jobs/{id}` support an optional shared coordinator on the application's existing Supabase PostgreSQL database. The default backend is `memory`. Both modes use the existing public progress fields, strategy builder and trusted plan writer.

## Operator opt-in

1. In a database with the multiple-portfolios migration installed, apply the optional [fenced plan scan migration](../supabase/optional/20261204091500_fenced_plan_scan_recovery.sql). It sits outside automatic migrations and adds a private job table and service-role RPCs.
2. Drain active scans before switching. Configure **all** API workers serving the same database with `STOCK_COMP_PLAN_JOB_BACKEND=supabase`. Mixed memory and shared workers coordinate different slots. The existing server-side trusted writer credentials provide the RPC access.
3. To return to process-local coordination, drain scans, select `memory` on all workers and use a single API process. The optional schema can remain installed. Saved plans and portfolio history use their existing tables.

This option uses database requests during admission, polling, heartbeat and completion. It requires no extra service, scheduler, paid provider or always-running worker. The synchronous compatibility endpoint `POST /v1/plans/current` retains its separate request timeout and execution path. The shared concurrency and admission quotas below apply to the plan-job endpoints.

## Recovery and retries

- Any API instance can return the job's stored progress. The caller's session and selected portfolio still govern the snapshot read. A successful job returns its snapshot only while the saved plan ID and portfolio version still match. A replacement plan or changed portfolio gives HTTP 409.
- The database grants one worker a 60-second lease. That worker sends a progress heartbeat every 10 seconds during execution. A terminated or partitioned worker eventually loses its lease. A status poll then reports an interrupted scan. Polling only reads status and the caller's current snapshot.
- After an interruption, resubmit the authenticated start with the **same request ID, portfolio and settings**. Within the original ten-minute deadline, one new worker can reclaim the job and rebuild using the remaining time. The builder starts from the beginning. A resumed attempt uses a new private lease token. A fresh request for the same portfolio supersedes abandoned work when it acquires the slot.
- A timed-out price thread can finish reading prices. While it drains, its live worker retains capacity and the database rejects its result. A disconnected worker can briefly overlap another instance's computation after lease expiry. The stale worker cannot commit.
- The completion RPC locks the job and portfolio, checks the worker token, deadline, account version and plan ID seen at admission, calls the existing trusted writer, and records its returned plan ID in the same transaction. A lost commit response is resolved by polling the original ID. Failure of the shared store gives an error and leaves admission under database control.

## Ownership and limits

The job table holds the owner, portfolio, version, scan settings, request aliases, worker lease, progress and result identifiers. User access tokens, account snapshots and generated recommendations stay out of job records. Account deletion cascades to its job rows.

| Limit | Behavior |
| --- | --- |
| Active work | One shared lease. A matching start joins it. Other requests receive HTTP 429. |
| Retry identity | An owner can use up to 16 request IDs for one active job. Reusing an ID with a different portfolio, version or settings gives HTTP 409. |
| Attempts | At most two worker claims per job, including the original, within ten minutes of admission. |
| Retention | Completed or abandoned progress is readable for 15 minutes after completion or lease expiry. A later admission removes expired rows. |
| Capacity | At most 10 retained jobs per owner and 50 globally. A full registry rejects new work with HTTP 429. Existing request IDs remain available throughout retention. |

## Local verification

Run the API and worker tests from the repository root with `python -m pytest -q tests/test_plan_jobs.py tests/test_plan_jobs_durable.py tests/test_multiple_portfolios.py tests/test_account_deletion.py`. From `web`, run `node --test tests/plan-jobs-durable-db.test.mjs tests/plan-job-client.test.mjs`. The SQL suite applies the migrations and actual trusted writer to disposable in-memory PostgreSQL (PGlite). The two-instance HTTP test uses a shared RPC fixture.
