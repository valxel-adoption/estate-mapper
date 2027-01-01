"""The store on Postgres, so any Estate Mapper pod can serve any workspace (`serve --database`).

One table holds every record (jobs, extracts, inventories, snapshots, runtime facts, the estate
graph) as JSON, keyed by workspace, kind and key, the same records FileStore keeps as files. Row-level
security scopes every query to the workspace the transaction names (`mapper.workspace`), forced on
the table's owner too: one workspace's records are never read or written through another's.

Pods share nothing else:

- **Locks across pods.** A repo's snapshot is read, merged and written under `lock("repo:<name>")`,
  and the estate graph is rebuilt under `lock("estate")`: Postgres advisory locks on the workspace
  and the name, held on their own connection, so two pods mapping the same estate take turns.
- **Leases on running jobs.** The pod running a job holds its lease (`lease_owner`, `lease_until`),
  renewed on every save and by a heartbeat while the job runs. A job whose lease ran out lost its pod:
  `sweep` fails it as interrupted, when anyone next reads jobs. The tool retries it, with a fresh
  read-only token (tokens are never stored, so another pod can't pick the job up by itself), and every
  extract finished before is reused from the cache.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from . import telemetry
from .models import ExtractRecord, ExtractStatus, Job, JobStage, RepoInventory, RepoSnapshot, RuntimeFact, SystemGraph
from .store import FinishedAttempt, _runtime_key

TERMINAL = (JobStage.DONE.value, JobStage.FAILED.value)
INTERRUPTED = "interrupted: its Estate Mapper pod stopped mid-job; retry it"

SCHEMA = """
CREATE TABLE IF NOT EXISTS mapper_records (
  workspace   text        NOT NULL,
  kind        text        NOT NULL,
  key         text        NOT NULL,
  body        jsonb       NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now(),
  lease_owner text,
  lease_until timestamptz,
  PRIMARY KEY (workspace, kind, key)
);
ALTER TABLE mapper_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE mapper_records FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'mapper_records' AND policyname = 'one_workspace') THEN
    CREATE POLICY one_workspace ON mapper_records
      USING (workspace = current_setting('mapper.workspace', true))
      WITH CHECK (workspace = current_setting('mapper.workspace', true));
  END IF;
END $$;
CREATE TABLE IF NOT EXISTS mapper_grants (
    workspace text NOT NULL,
    grant_id text NOT NULL,
    body jsonb,
    issued_by jsonb,
    issued_at timestamptz,
    withdrawn_by jsonb,
    withdrawn_at timestamptz,
    PRIMARY KEY (workspace, grant_id),
    CHECK ((body IS NULL) = (withdrawn_at IS NOT NULL))
);
ALTER TABLE mapper_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE mapper_grants FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_policy WHERE polrelid = 'mapper_grants'::regclass AND polname = 'one_workspace') THEN
    CREATE POLICY one_workspace ON mapper_grants
      USING (workspace = current_setting('mapper.workspace', true))
      WITH CHECK (workspace = current_setting('mapper.workspace', true));
  END IF;
END $$;
"""


def open_pool(url: str, max_size: int = 10) -> ConnectionPool:
    """A pool on Estate Mapper's database, with the table in place (safe to repeat)."""
    pool = ConnectionPool(url, min_size=1, max_size=max_size, kwargs={"autocommit": True}, open=True)
    with pool.connection() as conn:
        bypass = conn.execute("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user").fetchone()
        if bypass and bypass[0]:  # row-level security is what keeps workspaces apart
            pool.close()
            raise RuntimeError("Estate Mapper's database login must not be a superuser or bypass row-level security")
    with pool.connection() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('mapper_records:schema'))")
        conn.execute(SCHEMA)
    return pool


def pod_id() -> str:
    return f"{os.environ.get('HOSTNAME', 'estate-mapper')}-{uuid.uuid4().hex[:6]}"


class PostgresStore:
    """One workspace's records in the shared database."""

    def __init__(self, pool: ConnectionPool, workspace: str, *, owner: str | None = None, lease_s: int = 120) -> None:
        self.pool, self.workspace = pool, workspace
        self.owner, self.lease_s = owner or pod_id(), lease_s
        self._running: set[str] = set()
        self._running_lock = threading.Lock()
        self._beat: threading.Thread | None = None

    # ------------------------------------------------------------------ plumbing

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("SELECT set_config('mapper.workspace', %s, true)", (self.workspace,))
            yield conn

    def get_grant(self, grant_id: str) -> dict | None:
        with self._tx() as c:
            row = c.execute(
                "SELECT body FROM mapper_grants WHERE workspace=%s AND grant_id=%s", (self.workspace, grant_id)
            ).fetchone()
            return row[0] if row else None

    def change_grant(self, grant_id: str, body: dict | None, actor: dict) -> bool:
        """Never recycle an ID, even if withdrawal arrives before the original PUT."""
        with self._tx() as c:
            if body is None:
                c.execute(
                    """INSERT INTO mapper_grants (workspace, grant_id, withdrawn_by, withdrawn_at)
                    VALUES (%s,%s,%s,now()) ON CONFLICT (workspace,grant_id) DO UPDATE
                    SET body=NULL, withdrawn_by=EXCLUDED.withdrawn_by, withdrawn_at=now()
                    WHERE mapper_grants.withdrawn_at IS NULL""",
                    (self.workspace, grant_id, Jsonb(actor)),
                )
                return True
            row = c.execute(
                """INSERT INTO mapper_grants (workspace,grant_id,body,issued_by,issued_at)
                VALUES (%s,%s,%s,%s,now()) ON CONFLICT (workspace,grant_id) DO UPDATE
                SET body=EXCLUDED.body WHERE mapper_grants.body=EXCLUDED.body RETURNING grant_id""",
                (self.workspace, grant_id, Jsonb(body), Jsonb(actor)),
            ).fetchone()
            return row is not None

    def _put(self, kind: str, key: str, body: Any, conn: Any = None) -> None:
        sql = (
            "INSERT INTO mapper_records (workspace, kind, key, body) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (workspace, kind, key) DO UPDATE SET body = EXCLUDED.body, updated_at = now()"
        )
        if conn is not None:
            conn.execute(sql, (self.workspace, kind, key, Jsonb(body)))
            return
        with self._tx() as c:
            c.execute(sql, (self.workspace, kind, key, Jsonb(body)))

    def _get(self, kind: str, key: str) -> Any:
        with self._tx() as c:
            row = c.execute("SELECT body FROM mapper_records WHERE kind = %s AND key = %s", (kind, key)).fetchone()
        return row[0] if row else None

    _ALL = {  # every query _all runs: fixed text, values only as parameters
        "": "SELECT body FROM mapper_records WHERE kind = %s ORDER BY key",
        "keys": "SELECT body FROM mapper_records WHERE kind = %s AND key = ANY(%s) ORDER BY key",
        "prefix": "SELECT body FROM mapper_records WHERE kind = %s AND key LIKE %s ORDER BY key",
    }

    def _all(self, kind: str, where: str = "", args: tuple = ()) -> list[Any]:
        with self._tx() as c:
            rows = c.execute(self._ALL[where], (kind, *args)).fetchall()
        return [r[0] for r in rows]

    @contextmanager
    def lock(self, name: str) -> Iterator[None]:
        """Held across pods: an advisory lock on this workspace and name, on its own connection."""
        with self.pool.connection() as conn:
            key = f"{self.workspace}:{name}"
            conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
            try:
                yield
            finally:
                conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))

    # ------------------------------------------------------------------ jobs and leases

    def save_job(self, job: Job) -> None:
        running = job.stage.value not in TERMINAL
        with self._tx() as c:
            saved = c.execute(
                "INSERT INTO mapper_records (workspace, kind, key, body, lease_owner, lease_until) "
                "VALUES (%s, 'job', %s, %s, %s, CASE WHEN %s THEN now() + make_interval(secs => %s) END) "
                "ON CONFLICT (workspace, kind, key) DO UPDATE SET body = EXCLUDED.body, updated_at = now(), "
                "lease_owner = EXCLUDED.lease_owner, lease_until = EXCLUDED.lease_until "
                "WHERE NOT (mapper_records.body->>'stage' = ANY(%s)) RETURNING key",
                (
                    self.workspace,
                    job.job_id,
                    Jsonb(job.model_dump(mode="json")),
                    self.owner if running else None,
                    running,
                    self.lease_s,
                    list(TERMINAL),
                ),
            ).fetchone()
        with self._running_lock:
            if not saved:
                self._running.discard(job.job_id)
                raise FinishedAttempt(job.job_id)
            (self._running.add if running else self._running.discard)(job.job_id)
            if running and (self._beat is None or not self._beat.is_alive()):
                self._beat = threading.Thread(target=self._heartbeat, daemon=True, name=f"lease-{self.workspace}")
                self._beat.start()

    def abandon(self, job_id: str) -> None:
        """Stop renewing a job whose final write failed. A read sweep will reconcile it."""
        with self._running_lock:
            self._running.discard(job_id)

    def _heartbeat(self) -> None:
        """Renews this pod's leases while it has a job running here; stops when it has none."""
        stop = threading.Event()
        while not stop.wait(self.lease_s / 3):
            with self._running_lock:
                ids = list(self._running)
                if not ids:
                    return
            self.renew(ids)

    def renew(self, job_ids: list[str]) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE mapper_records SET lease_until = now() + make_interval(secs => %s) "
                "WHERE kind = 'job' AND key = ANY(%s) AND lease_owner = %s",
                (self.lease_s, job_ids, self.owner),
            )

    def sweep(self) -> int:
        """Fail the jobs whose pod stopped holding them: they will never finish."""
        with self._tx() as c:
            rows = c.execute(
                "UPDATE mapper_records SET body = body || jsonb_build_object('stage', %s::text, 'error', %s::text, "
                "'updated_at', to_jsonb(now())), lease_owner = NULL, lease_until = NULL, updated_at = now() "
                "WHERE kind = 'job' AND lease_until < now() AND NOT (body->>'stage' = ANY(%s)) "
                "RETURNING EXTRACT(EPOCH FROM now() - (body->>'created_at')::timestamptz)",
                (JobStage.FAILED.value, INTERRUPTED, list(TERMINAL)),
            ).fetchall()
        for (seconds,) in rows:
            telemetry.terminal("interrupted", float(seconds))
        return len(rows)

    def get_job(self, job_id: str) -> Job | None:
        self.sweep()
        body = self._get("job", job_id)
        return Job.model_validate(body) if body else None

    def list_jobs(self) -> list[Job]:
        self.sweep()
        return sorted((Job.model_validate(b) for b in self._all("job")), key=lambda j: j.created_at, reverse=True)

    # ------------------------------------------------------------------ extracts and the rest

    def get_extract(self, cache_key: str) -> ExtractRecord | None:
        body = self._get("extract", cache_key)
        if body is None or body.get("status") == ExtractStatus.SUPERSEDED.value:
            return None
        return ExtractRecord.model_validate(body)

    def put_extract(self, record: ExtractRecord) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE mapper_records SET body = jsonb_set(body, '{status}', to_jsonb(%s::text)), updated_at = now() "
                "WHERE kind = 'extract' AND body->>'repo' = %s AND body->>'unit_id' = %s AND key <> %s",
                (ExtractStatus.SUPERSEDED.value, record.repo, record.unit_id, record.cache_key),
            )
            self._put("extract", record.cache_key, record.model_dump(mode="json"), c)

    def extracts_for(self, job_id: str) -> list[ExtractRecord]:
        keys = self._get("job_extracts", job_id) or []
        if not keys:
            return []
        found = {b["cache_key"]: b for b in self._all("extract", "keys", (keys,))}
        return [ExtractRecord.model_validate(found[k]) for k in keys if k in found]

    def link_extracts(self, job_id: str, cache_keys: list[str]) -> None:
        with self._tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{self.workspace}:links:{job_id}",))
            row = c.execute(
                "SELECT body FROM mapper_records WHERE kind = 'job_extracts' AND key = %s", (job_id,)
            ).fetchone()
            self._put("job_extracts", job_id, list(dict.fromkeys((row[0] if row else []) + cache_keys)), c)

    def save_inventory(self, job_id: str, inv: RepoInventory) -> None:
        self._put("inventory", f"{job_id}|{inv.repo}", inv.model_dump(mode="json"))

    def inventories(self, job_id: str) -> list[RepoInventory]:
        return [RepoInventory.model_validate(b) for b in self._all("inventory", "prefix", (f"{job_id}|%",))]

    def put_snapshot(self, snap: RepoSnapshot) -> None:
        self._put("snapshot", snap.repo, snap.model_dump(mode="json"))

    def get_snapshot(self, repo: str) -> RepoSnapshot | None:
        body = self._get("snapshot", repo)
        return RepoSnapshot.model_validate(body) if body else None

    def snapshots(self) -> list[RepoSnapshot]:
        return [RepoSnapshot.model_validate(b) for b in self._all("snapshot")]

    def delete_snapshot(self, repo: str) -> bool:
        with self._tx() as c:
            return c.execute("DELETE FROM mapper_records WHERE kind = 'snapshot' AND key = %s", (repo,)).rowcount > 0

    def add_runtime(self, facts: list[RuntimeFact]) -> None:
        """Newer facts about the same edge replace older ones."""
        with self._tx() as c:
            for f in facts:
                self._put("runtime", _runtime_key(f), f.model_dump(mode="json"), c)

    def runtime(self) -> list[RuntimeFact]:
        return [RuntimeFact.model_validate(b) for b in self._all("runtime")]

    def save_estate(self, graph: SystemGraph) -> None:
        self._put("estate", "estate", graph.stored())

    def get_estate(self) -> SystemGraph | None:
        from .evidence import current

        body = self._get("estate", "estate")
        return current(SystemGraph.model_validate(body)) if body else None
