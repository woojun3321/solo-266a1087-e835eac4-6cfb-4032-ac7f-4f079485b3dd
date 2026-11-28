"""Publishing rehearsal-effective env to the Kubernetes API stand-in.

A publish *ticket* (单) names a Deployment, a container and — for every
variable it intends to write — the live definition the reviewer signed off
(``null`` when the variable did not exist live).  The ticket carries no
values: at first acceptance the container's rehearsal-effective env literals
are pinned, and those pinned values are what every (re)attempt writes.

Rules implemented here:

* If a variable's live definition no longer matches what was reviewed, the
  conflicting variables are listed and the whole ticket writes nothing.
  Changes to *other* variables or containers never block a publish, and
  their live definitions are preserved untouched.
* When the stand-in's answer is lost (injected fault), the outcome is
  unknown: the ticket is parked and the same Deployment accepts no new
  tickets until the original ticket is resent and resolved.
* Resending a ticket always uses the values pinned at first acceptance.
* Once a ticket has taken effect, resending it — even after a restart or
  later live changes — only returns the original receipt; nothing is
  written again.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from app.db import Database, utcnow
from app.models import TicketRequest
from app.stub import InjectedFault, ResourceVersionConflict, StubService

# How often a publish attempt re-reads and retries when the live Deployment
# is concurrently modified (resourceVersion compare-and-swap fails).
MAX_WRITE_ATTEMPTS = 5


def env_definition(entry: dict[str, Any]) -> dict[str, Any]:
    """An env entry's definition: everything except its name."""
    return {key: value for key, value in entry.items() if key != "name"}


def find_container(doc: dict[str, Any], name: str) -> dict[str, Any] | None:
    containers = (
        doc.get("spec", {})
        .get("template", {})
        .get("spec", {})
        .get("containers", [])
    )
    for container in containers:
        if isinstance(container, dict) and container.get("name") == name:
            return container
    return None


def live_definitions(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Variable name -> live definition for one container."""
    return {
        entry["name"]: env_definition(entry)
        for entry in container.get("env", [])
        if isinstance(entry, dict) and "name" in entry
    }


def merge_env(
    doc: dict[str, Any], container_name: str, values: dict[str, str]
) -> dict[str, Any]:
    """Return a copy of ``doc`` with ``values`` merged into one container.

    Entries for the written variables are replaced (or appended, in the
    order given); every other variable and container is preserved exactly
    as it was.
    """
    new_doc = copy.deepcopy(doc)
    container = find_container(new_doc, container_name)
    assert container is not None  # checked by the caller beforehand
    env = container.get("env")
    if not isinstance(env, list):
        env = []
        container["env"] = env

    remaining = dict(values)
    for index, entry in enumerate(env):
        if isinstance(entry, dict) and entry.get("name") in remaining:
            name = entry["name"]
            env[index] = {"name": name, "value": remaining.pop(name)}
    for name, value in remaining.items():
        env.append({"name": name, "value": value})
    return new_doc


def _resource_version(doc: dict[str, Any]) -> str | None:
    metadata = doc.get("metadata")
    if isinstance(metadata, dict):
        version = metadata.get("resourceVersion")
        return str(version) if version is not None else None
    return None


class Publisher:
    def __init__(self, database: Database, stub: StubService) -> None:
        self.db = database
        self.stub = stub

    # ------------------------------------------------------------------
    # Submission / resend
    # ------------------------------------------------------------------
    def submit(self, request: TicketRequest) -> tuple[int, dict[str, Any]]:
        request_json = json.dumps(
            request.model_dump(mode="json"), sort_keys=True
        )

        # Phase 1: accept the ticket (pinning the effective env on first
        # sight) or recognise a resend.  Runs in one write transaction so
        # concurrent submissions serialise.
        with self.db.transaction() as conn:
            row = self.db.get_ticket(conn, request.ticket_no)
            if row is None:
                blocker = self.db.find_unknown_ticket(conn, request.deployment)
                if blocker is not None:
                    return 409, {
                        "error": "deployment_blocked",
                        "message": (
                            f"deployment {request.deployment!r} has ticket "
                            f"{blocker['ticket_no']!r} with an unknown "
                            "outcome; resend that ticket to resolve it "
                            "before submitting new ones"
                        ),
                        "blocking_ticket_no": blocker["ticket_no"],
                        "applied": False,
                    }
                state = self.db.load_state(
                    conn, request.deployment, request.container
                )
                pinned = {name: entry.value for name, entry in state.items()}
                missing = [
                    variable.name
                    for variable in request.variables
                    if variable.name not in pinned
                ]
                if missing:
                    return 409, {
                        "error": "no_effective_value",
                        "message": (
                            "no rehearsal-effective env value to publish "
                            "for: " + ", ".join(missing)
                        ),
                        "variables": missing,
                        "applied": False,
                    }
                # A new ticket is only accepted if its live target exists;
                # otherwise the publisher gets an immediate 404 and the
                # ticket number is not burned.
                doc = self.stub.get_deployment(request.deployment)
                if doc is None:
                    return 404, {
                        "error": "live_deployment_not_found",
                        "message": (
                            f"deployment {request.deployment!r} does not "
                            "exist on the stand-in"
                        ),
                        "applied": False,
                    }
                if find_container(doc, request.container) is None:
                    return 404, {
                        "error": "live_container_not_found",
                        "message": (
                            f"deployment {request.deployment!r} has no "
                            f"container {request.container!r} on the stand-in"
                        ),
                        "applied": False,
                    }
                self.db.insert_ticket(
                    conn,
                    ticket_no=request.ticket_no,
                    deployment=request.deployment,
                    container=request.container,
                    request_json=request_json,
                    pinned_env=pinned,
                    created_at=utcnow(),
                )
            else:
                if row["request_json"] != request_json:
                    return 409, {
                        "error": "ticket_mismatch",
                        "message": (
                            f"ticket {request.ticket_no!r} was already "
                            "submitted with different content; resend the "
                            "original body"
                        ),
                        "applied": False,
                    }
                if row["status"] == "applied":
                    # Already took effect: only ever return the original
                    # receipt, whatever live looks like now.
                    return 200, json.loads(row["receipt_json"])
                pinned = json.loads(row["pinned_env_json"])

        # Phase 2: check the reviewed definitions against live and write.
        reviewed = {v.name: v.live for v in request.variables}
        order = [v.name for v in request.variables]
        desired = {name: {"value": pinned[name]} for name in order}

        for _attempt in range(MAX_WRITE_ATTEMPTS):
            doc = self.stub.get_deployment(request.deployment)
            if doc is None:
                return 404, {
                    "error": "live_deployment_not_found",
                    "message": (
                        f"deployment {request.deployment!r} does not exist "
                        "on the stand-in"
                    ),
                    "applied": False,
                }
            container = find_container(doc, request.container)
            if container is None:
                return 404, {
                    "error": "live_container_not_found",
                    "message": (
                        f"deployment {request.deployment!r} has no "
                        f"container {request.container!r} on the stand-in"
                    ),
                    "applied": False,
                }

            live = live_definitions(container)
            conflicts = []
            for name in order:
                current = live.get(name)
                if current == desired[name]:
                    continue  # already in the desired state
                if current == reviewed[name]:
                    continue  # as reviewed: cleared to write
                conflicts.append(
                    {
                        "variable": name,
                        "reviewed_live": reviewed[name],
                        "current_live": current,
                    }
                )
            if conflicts:
                # The outcome is now known (nothing of ours is in doubt),
                # so an unknown ticket unblocks its deployment again.
                self.db.mark_pending_if_unknown(request.ticket_no, utcnow())
                return 409, {
                    "error": "live_conflict",
                    "message": (
                        "live definitions of the listed variables no longer "
                        "match what was reviewed; nothing was written"
                    ),
                    "ticket_no": request.ticket_no,
                    "applied": False,
                    "conflicts": conflicts,
                }

            to_write = {
                name: pinned[name]
                for name in order
                if live.get(name) != desired[name]
            }
            if not to_write:
                # Everything is already at the pinned values (e.g. a lost
                # response after the write actually landed).
                now = utcnow()
                receipt = self._receipt(
                    request, order, desired, live, _resource_version(doc), now
                )
                return 200, self.db.store_receipt(
                    request.ticket_no, receipt, now, now
                )

            new_doc = merge_env(doc, request.container, to_write)
            try:
                stored, _created = self.stub.put_deployment(
                    request.deployment,
                    new_doc,
                    expected_resource_version=_resource_version(doc),
                )
            except ResourceVersionConflict:
                continue  # someone edited live: re-read and re-check
            except InjectedFault:
                status = self.db.mark_unknown(request.ticket_no, utcnow())
                if status == "applied":
                    # A concurrent resend already stored the receipt.
                    row = self.db.get_ticket_readonly(request.ticket_no)
                    return 200, json.loads(row["receipt_json"])
                return 502, {
                    "error": "result_unknown",
                    "message": (
                        "the stand-in did not answer; the write may or may "
                        "not have landed. This deployment accepts no new "
                        "tickets until this one is resolved — resend the "
                        "identical ticket to finish it"
                    ),
                    "ticket_no": request.ticket_no,
                    "applied": False,
                }

            now = utcnow()
            receipt = self._receipt(
                request, order, desired, live, _resource_version(stored), now
            )
            return 200, self.db.store_receipt(
                request.ticket_no, receipt, now, now
            )

        return 409, {
            "error": "live_contended",
            "message": (
                "the live deployment kept changing under us; "
                "resend the ticket to retry"
            ),
            "ticket_no": request.ticket_no,
            "applied": False,
        }

    # ------------------------------------------------------------------
    # Inspection
    # ------------------------------------------------------------------
    def get(self, ticket_no: str) -> dict[str, Any] | None:
        row = self.db.get_ticket_readonly(ticket_no)
        return self._ticket_payload(row) if row else None

    def list(self, deployment: str | None = None) -> list[dict[str, Any]]:
        return [
            self._ticket_payload(row) for row in self.db.list_tickets(deployment)
        ]

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _receipt(
        self,
        request: TicketRequest,
        order: list[str],
        desired: dict[str, dict[str, Any]],
        live_before: dict[str, dict[str, Any]],
        resource_version: str | None,
        applied_at: str,
    ) -> dict[str, Any]:
        return {
            "ticket_no": request.ticket_no,
            "status": "applied",
            "applied": True,
            "deployment": request.deployment,
            "container": request.container,
            "written_env": {name: desired[name]["value"] for name in order},
            "changes": [
                {
                    "variable": name,
                    "previous_live": live_before.get(name),
                    "written": desired[name],
                }
                for name in order
            ],
            "resource_version": resource_version,
            "applied_at": applied_at,
        }

    def _ticket_payload(self, row) -> dict[str, Any]:
        request = json.loads(row["request_json"])
        receipt = row["receipt_json"]
        return {
            "ticket_no": row["ticket_no"],
            "status": row["status"],
            "deployment": row["deployment"],
            "container": row["container"],
            "variables": request["variables"],
            "pinned_env": json.loads(row["pinned_env_json"]),
            "receipt": json.loads(receipt) if receipt else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "applied_at": row["applied_at"],
        }
