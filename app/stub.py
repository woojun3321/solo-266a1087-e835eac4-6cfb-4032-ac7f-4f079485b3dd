"""A local Kubernetes API stand-in (替身).

It stores Deployment documents in its own SQLite database, hands them out
for inspection, accepts full-document writes guarded by ``resourceVersion``
compare-and-swap, and can be armed to fail the next write(s) in one of two
ways:

* ``fail_before_write`` — the write is interrupted before anything is
  stored; the live state is untouched.
* ``drop_response_after_write`` — the write is committed but the answer
  never reaches the caller; the caller cannot tell whether it landed.

Both surface to the caller as an error, so a client honestly cannot
distinguish "definitely not written" from "written but lost" — which is
exactly the uncertainty the publisher has to handle.
"""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Literal

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.db import utcnow

DEFAULT_STUB_DB_PATH = os.environ.get("STUB_DB_PATH", "data/k8s_stub.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS deployments (
    name             TEXT PRIMARY KEY,
    resource_version INTEGER NOT NULL,
    doc_json         TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
"""

FAULT_NONE = "none"
FAULT_FAIL_BEFORE_WRITE = "fail_before_write"
FAULT_DROP_RESPONSE_AFTER_WRITE = "drop_response_after_write"
FAULT_MODES = (
    FAULT_NONE,
    FAULT_FAIL_BEFORE_WRITE,
    FAULT_DROP_RESPONSE_AFTER_WRITE,
)


class ResourceVersionConflict(Exception):
    """The caller's expected resourceVersion is stale."""


class InjectedFault(Exception):
    """A configured fault was triggered on the write path."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        if mode == FAULT_FAIL_BEFORE_WRITE:
            message = "write interrupted before anything was stored"
        else:
            message = "write was stored but the response was lost"
        super().__init__(message)


class FaultConfig:
    """In-memory fault arming, shared by the HTTP API and the publisher.

    Faults deliberately live in memory only: a restart of the rehearsal
    environment clears them, just like a network recovers.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._mode = FAULT_NONE
        self._times = 0

    def arm(self, mode: str, times: int) -> None:
        if mode not in FAULT_MODES:
            raise ValueError(f"unknown fault mode: {mode}")
        with self._lock:
            self._mode = mode
            self._times = times if mode != FAULT_NONE else 0

    def clear(self) -> None:
        self.arm(FAULT_NONE, 0)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"mode": self._mode, "times": self._times}

    def consume(self) -> str | None:
        """Return the armed fault mode for one write, if any."""
        with self._lock:
            if self._mode == FAULT_NONE or self._times <= 0:
                return None
            mode = self._mode
            self._times -= 1
            if self._times == 0:
                self._mode = FAULT_NONE
            return mode


class StubDatabase:
    """SQLite storage for the stand-in, deliberately separate from the
    publisher's database so a 'lost response after commit' is real: the
    write is durable before the caller finds out anything went wrong."""

    def __init__(self, path: str = DEFAULT_STUB_DB_PATH) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()


def validate_deployment_doc(doc: Any) -> dict[str, Any]:
    """Structurally validate a Deployment document; return it unchanged.

    The stand-in is lenient about anything it does not understand (labels,
    strategy, ...) but strict about the parts the publisher relies on.
    """
    if not isinstance(doc, dict):
        raise ValueError("deployment document must be a JSON object")
    spec = doc.get("spec", {})
    if not isinstance(spec, dict):
        raise ValueError("spec must be an object")
    template = spec.get("template", {})
    if not isinstance(template, dict):
        raise ValueError("spec.template must be an object")
    pod_spec = template.get("spec", {})
    if not isinstance(pod_spec, dict):
        raise ValueError("spec.template.spec must be an object")
    containers = pod_spec.get("containers", [])
    if not isinstance(containers, list):
        raise ValueError("spec.template.spec.containers must be a list")
    seen: set[str] = set()
    for container in containers:
        if not isinstance(container, dict) or not isinstance(
            container.get("name"), str
        ):
            raise ValueError("every container must be an object with a name")
        if container["name"] in seen:
            raise ValueError(f"duplicate container name: {container['name']}")
        seen.add(container["name"])
        env = container.get("env", [])
        if not isinstance(env, list):
            raise ValueError("container env must be a list")
        env_seen: set[str] = set()
        for entry in env:
            if not isinstance(entry, dict) or not isinstance(
                entry.get("name"), str
            ):
                raise ValueError("every env entry must be an object with a name")
            if entry["name"] in env_seen:
                raise ValueError(f"duplicate env name: {entry['name']}")
            env_seen.add(entry["name"])
            if "value" in entry and not isinstance(entry["value"], str):
                raise ValueError("env value must be a string")
            if "valueFrom" in entry and not isinstance(entry["valueFrom"], dict):
                raise ValueError("env valueFrom must be an object")
    return doc


def _normalize(doc: dict[str, Any], name: str, resource_version: int) -> dict:
    stored = copy.deepcopy(doc)
    stored.setdefault("apiVersion", "apps/v1")
    stored.setdefault("kind", "Deployment")
    metadata = stored.setdefault("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
        stored["metadata"] = metadata
    metadata["name"] = name
    metadata["resourceVersion"] = str(resource_version)
    metadata.pop("creationTimestamp", None)
    spec = stored.setdefault("spec", {})
    template = spec.setdefault("template", {})
    pod_spec = template.setdefault("spec", {})
    pod_spec.setdefault("containers", [])
    return stored


class StubService:
    """The stand-in's behaviour, shared by its HTTP router and the publisher."""

    def __init__(self, db_path: str = DEFAULT_STUB_DB_PATH) -> None:
        self.db = StubDatabase(db_path)
        self.faults = FaultConfig()

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    def get_deployment(self, name: str) -> dict[str, Any] | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT doc_json FROM deployments WHERE name = ?", (name,)
            ).fetchone()
        return json.loads(row["doc_json"]) if row else None

    def list_deployments(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT doc_json FROM deployments ORDER BY name"
            ).fetchall()
        return [json.loads(row["doc_json"]) for row in rows]

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------
    def put_deployment(
        self,
        name: str,
        doc: dict[str, Any],
        expected_resource_version: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Create or replace a Deployment.

        When ``expected_resource_version`` is given the write only succeeds
        if the stored document is still at that version (compare-and-swap).
        Armed faults fire on this path.
        """
        validate_deployment_doc(doc)
        fault = self.faults.consume()
        if fault == FAULT_FAIL_BEFORE_WRITE:
            raise InjectedFault(fault)

        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT resource_version FROM deployments WHERE name = ?",
                (name,),
            ).fetchone()
            current_version = row["resource_version"] if row else None
            if expected_resource_version is not None and (
                current_version is None
                or str(current_version) != str(expected_resource_version)
            ):
                raise ResourceVersionConflict(
                    f"deployment {name!r} is no longer at "
                    f"resourceVersion {expected_resource_version}"
                )
            new_version = (current_version or 0) + 1
            stored = _normalize(doc, name, new_version)
            conn.execute(
                """
                INSERT INTO deployments (name, resource_version, doc_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (name) DO UPDATE SET
                    resource_version = excluded.resource_version,
                    doc_json = excluded.doc_json,
                    updated_at = excluded.updated_at
                """,
                (name, new_version, json.dumps(stored, sort_keys=True), utcnow()),
            )
            created = current_version is None

        if fault == FAULT_DROP_RESPONSE_AFTER_WRITE:
            raise InjectedFault(fault)
        return stored, created


class FaultRequest(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal[
        "none", "fail_before_write", "drop_response_after_write"
    ] = Field(description="Fault to inject on the next write(s)")
    times: int = Field(
        default=1, ge=1, description="How many writes the fault affects"
    )


def create_stub_router(service: StubService) -> APIRouter:
    router = APIRouter(prefix="/k8s", tags=["k8s-stand-in"])

    @router.get("/deployments")
    def list_deployments() -> dict[str, Any]:
        return {"items": service.list_deployments()}

    @router.get("/deployments/{name}")
    def get_deployment(name: str) -> Any:
        doc = service.get_deployment(name)
        if doc is None:
            raise HTTPException(status_code=404, detail="deployment not found")
        return doc

    @router.put("/deployments/{name}")
    def put_deployment(name: str, doc: dict[str, Any] = Body(...)) -> Any:
        try:
            validate_deployment_doc(doc)
        except ValueError as exc:
            return JSONResponse(
                status_code=422, content={"error": "invalid", "message": str(exc)}
            )
        expected = None
        metadata = doc.get("metadata")
        if isinstance(metadata, dict):
            expected = metadata.get("resourceVersion")
        try:
            stored, created = service.put_deployment(
                name, doc, expected_resource_version=expected
            )
        except ResourceVersionConflict as exc:
            return JSONResponse(
                status_code=409,
                content={"error": "resource_version_conflict", "message": str(exc)},
            )
        except InjectedFault as exc:
            return JSONResponse(
                status_code=500,
                content={
                    "error": "injected_fault",
                    "mode": exc.mode,
                    "message": str(exc),
                },
            )
        return JSONResponse(
            status_code=201 if created else 200, content=stored
        )

    @router.get("/faults")
    def get_faults() -> dict[str, Any]:
        return service.faults.snapshot()

    @router.put("/faults")
    def put_faults(request: FaultRequest) -> dict[str, Any]:
        service.faults.arm(request.mode, request.times)
        return service.faults.snapshot()

    @router.delete("/faults")
    def clear_faults() -> dict[str, Any]:
        service.faults.clear()
        return service.faults.snapshot()

    return router
