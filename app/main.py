"""FastAPI rehearsal API for multi-tool env ownership."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from app.db import (
    DEFAULT_DB_PATH,
    Database,
    PreviewAlreadyResolved,
    utcnow,
)
from app.engine import Change, Conflict, Plan, compute_plan
from app.models import (
    DEFAULT_CONTAINER,
    DEFAULT_DEPLOYMENT,
    Submission,
    TicketRequest,
)
from app.publish import Publisher
from app.stub import StubService, create_stub_router


def _change_payload(change: Change) -> dict[str, Any]:
    return {
        "variable": change.variable,
        "action": change.action,
        "previous_value": change.previous_value,
        "value": change.value,
        "previous_managers": list(change.previous_managers),
        "managers": list(change.managers),
    }


def _conflict_payload(conflict: Conflict) -> dict[str, Any]:
    return {
        "variable": conflict.variable,
        "managers": list(conflict.managers),
    }


def _plan_payload(plan: Plan) -> dict[str, Any]:
    return {
        "applicable": plan.applicable,
        "changes": [_change_payload(change) for change in plan.changes],
        "conflicts": [_conflict_payload(c) for c in plan.conflicts],
    }


def _state_payload(state: dict, deployment: str, container: str) -> dict[str, Any]:
    return {
        "deployment": deployment,
        "container": container,
        "variables": [
            {
                "variable": name,
                "value": entry.value,
                "managers": sorted(entry.managers),
            }
            for name, entry in sorted(state.items())
        ],
    }


def _conflict_response(plan: Plan, preview_id: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {
        "error": "conflict",
        "message": (
            "one or more variables are managed by other tools; "
            "list each one explicitly in takeovers to change it"
        ),
        "conflicts": [_conflict_payload(c) for c in plan.conflicts],
        "applied": False,
    }
    if preview_id is not None:
        body["preview_id"] = preview_id
    return JSONResponse(status_code=409, content=body)


def _default_stub_db_path(db_path: str) -> str:
    configured = os.environ.get("STUB_DB_PATH")
    if configured:
        return configured
    if db_path == ":memory:":
        return ":memory:"
    return str(Path(db_path).with_name("k8s_stub.db"))


def create_app(db_path: str | None = None, stub_db_path: str | None = None) -> FastAPI:
    database = Database(db_path or DEFAULT_DB_PATH)
    stub = StubService(stub_db_path or _default_stub_db_path(database.path))
    publisher = Publisher(database, stub)

    app = FastAPI(title="Env Ownership Rehearsal API", version="1.1.0")
    app.state.db = database
    app.state.stub = stub
    app.state.publisher = publisher
    app.include_router(create_stub_router(stub))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/state")
    def get_state(
        deployment: str = Query(DEFAULT_DEPLOYMENT),
        container: str = Query(DEFAULT_CONTAINER),
    ) -> dict[str, Any]:
        with database.read() as conn:
            state = database.load_state(conn, deployment, container)
        return _state_payload(state, deployment, container)

    @app.post("/submissions", status_code=200)
    def submit(submission: Submission) -> Any:
        """Apply a full declaration atomically.

        Returns 409 and applies nothing when a conflict remains.
        """
        with database.transaction() as conn:
            state = database.load_state(
                conn, submission.deployment, submission.container
            )
            plan = compute_plan(state, submission)
            if not plan.applicable:
                return _conflict_response(plan)

            database.save_state(
                conn, submission.deployment, submission.container, plan.state
            )
            return {
                "applied": True,
                "deployment": submission.deployment,
                "container": submission.container,
                "tool": submission.tool,
                **_plan_payload(plan),
                "state": _state_payload(
                    plan.state, submission.deployment, submission.container
                )["variables"],
            }

    @app.post("/previews", status_code=201)
    def create_preview(submission: Submission) -> Any:
        """Compute a preview against the state *now*.

        Nothing is reserved: other tools keep submitting normally until the
        preview is confirmed, and confirmation recomputes from live state.
        """
        preview_id = uuid.uuid4().hex
        created_at = utcnow()
        with database.transaction() as conn:
            state = database.load_state(
                conn, submission.deployment, submission.container
            )
            plan = compute_plan(state, submission)
            result = _plan_payload(plan)
            database.insert_preview(
                conn,
                preview_id=preview_id,
                deployment=submission.deployment,
                container=submission.container,
                tool=submission.tool,
                env=submission.env,
                takeovers=submission.takeovers,
                result=result,
                created_at=created_at,
            )
        return {
            "preview_id": preview_id,
            "status": "pending",
            "tool": submission.tool,
            "deployment": submission.deployment,
            "container": submission.container,
            "created_at": created_at,
            **result,
        }

    def _preview_response(row) -> dict[str, Any]:
        result = row["result_json"]
        result = json.loads(result) if isinstance(result, str) else result
        return {
            "preview_id": row["id"],
            "status": row["status"],
            "tool": row["tool"],
            "deployment": row["deployment"],
            "container": row["container"],
            "created_at": row["created_at"],
            "confirmed_at": row["confirmed_at"],
            **result,
        }

    @app.get("/previews/{preview_id}")
    def get_preview(preview_id: str) -> Any:
        row = database.get_preview(preview_id)
        if row is None:
            raise HTTPException(status_code=404, detail="preview not found")
        return _preview_response(row)

    @app.post("/previews/{preview_id}/confirm")
    def confirm_preview(preview_id: str) -> Any:
        """Recompute the pending submission against live state and apply it.

        The previewed values are only informational; the stored env + takeovers
        are re-evaluated against the ownership in force at confirmation time.
        """
        with database.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM previews WHERE id = ?", (preview_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="preview not found")
            if row["status"] != "pending":
                raise HTTPException(
                    status_code=409,
                    detail=f"preview already {row['status']}",
                )

            submission = Submission(
                tool=row["tool"],
                env=json.loads(row["env_json"]),
                takeovers=json.loads(row["takeovers_json"]),
                deployment=row["deployment"],
                container=row["container"],
            )
            state = database.load_state(
                conn, submission.deployment, submission.container
            )
            plan = compute_plan(state, submission)

            if not plan.applicable:
                # Leave the preview pending: the caller may retry once the
                # clashing tool releases or changes the variable.
                return _conflict_response(plan, preview_id=preview_id)

            database.save_state(
                conn, submission.deployment, submission.container, plan.state
            )
            try:
                database.mark_confirmed(conn, preview_id, utcnow())
            except PreviewAlreadyResolved:
                raise HTTPException(
                    status_code=409, detail="preview no longer pending"
                )

            return {
                "preview_id": preview_id,
                "status": "confirmed",
                "applied": True,
                "deployment": submission.deployment,
                "container": submission.container,
                "tool": submission.tool,
                **_plan_payload(plan),
                "state": _state_payload(
                    plan.state, submission.deployment, submission.container
                )["variables"],
            }

    @app.delete("/previews/{preview_id}")
    def cancel_preview(preview_id: str) -> Any:
        with database.transaction() as conn:
            row = conn.execute(
                "SELECT status FROM previews WHERE id = ?", (preview_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="preview not found")
            if row["status"] != "pending":
                raise HTTPException(
                    status_code=409, detail=f"preview already {row['status']}"
                )
            conn.execute(
                "UPDATE previews SET status = 'cancelled' WHERE id = ?",
                (preview_id,),
            )
        return {"preview_id": preview_id, "status": "cancelled"}

    # ------------------------------------------------------------------
    # Publishing rehearsed env to the Kubernetes API stand-in
    # ------------------------------------------------------------------
    @app.post("/tickets")
    def submit_ticket(ticket: TicketRequest) -> Any:
        """Submit or resend a publish ticket (单).

        First acceptance pins the container's rehearsal-effective env
        literals; every (re)attempt writes those pinned values for the
        listed variables, provided their live definitions still match what
        the reviewer saw.  Resending an applied ticket returns the original
        receipt without writing again.
        """
        status, body = publisher.submit(ticket)
        return JSONResponse(status_code=status, content=body)

    @app.get("/tickets")
    def list_tickets(deployment: str | None = Query(None)) -> dict[str, Any]:
        return {"items": publisher.list(deployment)}

    @app.get("/tickets/{ticket_no}")
    def get_ticket(ticket_no: str) -> Any:
        payload = publisher.get(ticket_no)
        if payload is None:
            raise HTTPException(status_code=404, detail="ticket not found")
        return payload

    return app


app = create_app()
