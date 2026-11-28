"""End-to-end tests for publishing rehearsed env to the K8s stand-in."""

from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

DEPLOY = "demo-app"
CONTAINER = "app"


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as test_client:
        yield test_client


def rehearse(client, env, tool="ci", deployment=DEPLOY, container=CONTAINER):
    """Make env values effective in the rehearsal system."""
    response = client.post(
        "/submissions",
        json={
            "tool": tool,
            "env": env,
            "deployment": deployment,
            "container": container,
        },
    )
    assert response.status_code == 200, response.text
    return response


def deployment_doc(containers, name=DEPLOY):
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name},
        "spec": {"template": {"spec": {"containers": containers}}},
    }


def put_deployment(client, containers, name=DEPLOY):
    return client.put(
        f"/k8s/deployments/{name}", json=deployment_doc(containers, name)
    )


def live_env(client, container=CONTAINER, name=DEPLOY):
    response = client.get(f"/k8s/deployments/{name}")
    assert response.status_code == 200, response.text
    for c in response.json()["spec"]["template"]["spec"]["containers"]:
        if c["name"] == container:
            return {
                e["name"]: {k: v for k, v in e.items() if k != "name"}
                for e in c.get("env", [])
            }
    raise AssertionError(f"container {container} not found")


def resource_version(client, name=DEPLOY):
    return client.get(f"/k8s/deployments/{name}").json()["metadata"][
        "resourceVersion"
    ]


def submit_ticket(
    client, variables, ticket_no="REL-1", deployment=DEPLOY, container=CONTAINER
):
    return client.post(
        "/tickets",
        json={
            "ticket_no": ticket_no,
            "deployment": deployment,
            "container": container,
            "variables": variables,
        },
    )


# ----------------------------------------------------------------------
# Happy path
# ----------------------------------------------------------------------
def test_publish_writes_only_listed_variables(client):
    rehearse(client, {"LOG_LEVEL": "debug", "FEATURE_X": "on"})
    put_deployment(
        client,
        [
            {
                "name": "app",
                "env": [
                    {"name": "LOG_LEVEL", "value": "info"},
                    {"name": "UNRELATED", "value": "keep"},
                ],
            },
            {"name": "sidecar", "env": [{"name": "LOG_LEVEL", "value": "trace"}]},
        ],
    )

    response = submit_ticket(
        client,
        [
            {"name": "LOG_LEVEL", "live": {"value": "info"}},
            {"name": "FEATURE_X", "live": None},
        ],
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "applied"
    assert body["applied"] is True
    assert body["written_env"] == {"LOG_LEVEL": "debug", "FEATURE_X": "on"}
    assert body["changes"] == [
        {
            "variable": "LOG_LEVEL",
            "previous_live": {"value": "info"},
            "written": {"value": "debug"},
        },
        {
            "variable": "FEATURE_X",
            "previous_live": None,
            "written": {"value": "on"},
        },
    ]

    # Only the listed variables of the target container changed.
    assert live_env(client) == {
        "LOG_LEVEL": {"value": "debug"},
        "FEATURE_X": {"value": "on"},
        "UNRELATED": {"value": "keep"},
    }
    assert live_env(client, container="sidecar") == {
        "LOG_LEVEL": {"value": "trace"}
    }

    ticket = client.get("/tickets/REL-1").json()
    assert ticket["status"] == "applied"
    assert ticket["receipt"] == body
    # The whole container env was pinned at acceptance time.
    assert ticket["pinned_env"] == {"LOG_LEVEL": "debug", "FEATURE_X": "on"}


def test_valuefrom_definitions_are_matched_and_replaced(client):
    rehearse(client, {"FROM_CM": "literal"})
    put_deployment(
        client,
        [
            {
                "name": "app",
                "env": [
                    {
                        "name": "FROM_CM",
                        "valueFrom": {
                            "configMapKeyRef": {"name": "cm", "key": "k"}
                        },
                    }
                ],
            }
        ],
    )
    response = submit_ticket(
        client,
        [
            {
                "name": "FROM_CM",
                "live": {"valueFrom": {"configMapKeyRef": {"name": "cm", "key": "k"}}},
            }
        ],
    )
    assert response.status_code == 200, response.text
    assert live_env(client) == {"FROM_CM": {"value": "literal"}}


def test_changes_elsewhere_do_not_block_and_are_preserved(client):
    rehearse(client, {"A": "1"})
    put_deployment(
        client,
        [
            {
                "name": "app",
                "env": [
                    {"name": "A", "value": "old"},
                    {"name": "B", "value": "keep"},
                ],
            },
            {"name": "sidecar", "env": [{"name": "C", "value": "x"}]},
        ],
    )
    # Meanwhile someone edits other variables and the other container.
    put_deployment(
        client,
        [
            {
                "name": "app",
                "env": [
                    {"name": "A", "value": "old"},
                    {"name": "B", "value": "changed"},
                ],
            },
            {"name": "sidecar", "env": [{"name": "C", "value": "y"}]},
        ],
    )

    response = submit_ticket(client, [{"name": "A", "live": {"value": "old"}}])
    assert response.status_code == 200, response.text
    assert live_env(client) == {"A": {"value": "1"}, "B": {"value": "changed"}}
    assert live_env(client, container="sidecar") == {"C": {"value": "y"}}


# ----------------------------------------------------------------------
# Conflicts against the reviewed live definitions
# ----------------------------------------------------------------------
def test_live_mismatch_lists_conflicts_and_writes_nothing(client):
    rehearse(client, {"LOG_LEVEL": "debug", "TIMEOUT": "60"})
    put_deployment(
        client,
        [
            {
                "name": "app",
                "env": [
                    {"name": "LOG_LEVEL", "value": "info"},
                    {"name": "TIMEOUT", "value": "30"},
                ],
            }
        ],
    )

    # The reviewer saw different live definitions than what is live now.
    response = submit_ticket(
        client,
        [
            {"name": "LOG_LEVEL", "live": {"value": "warn"}},
            {"name": "TIMEOUT", "live": {"value": "45"}},
        ],
    )
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["error"] == "live_conflict"
    assert body["applied"] is False
    assert body["conflicts"] == [
        {
            "variable": "LOG_LEVEL",
            "reviewed_live": {"value": "warn"},
            "current_live": {"value": "info"},
        },
        {
            "variable": "TIMEOUT",
            "reviewed_live": {"value": "45"},
            "current_live": {"value": "30"},
        },
    ]
    # Nothing was written.
    assert live_env(client) == {
        "LOG_LEVEL": {"value": "info"},
        "TIMEOUT": {"value": "30"},
    }
    assert client.get("/tickets/REL-1").json()["status"] == "pending"

    # Once live matches the review again, the same ticket goes through.
    put_deployment(
        client,
        [
            {
                "name": "app",
                "env": [
                    {"name": "LOG_LEVEL", "value": "warn"},
                    {"name": "TIMEOUT", "value": "45"},
                ],
            }
        ],
    )
    retry = submit_ticket(
        client,
        [
            {"name": "LOG_LEVEL", "live": {"value": "warn"}},
            {"name": "TIMEOUT", "live": {"value": "45"}},
        ],
    )
    assert retry.status_code == 200, retry.text
    assert live_env(client) == {
        "LOG_LEVEL": {"value": "debug"},
        "TIMEOUT": {"value": "60"},
    }


def test_variable_marked_nonexistent_but_present_live_conflicts(client):
    rehearse(client, {"X": "1"})
    put_deployment(client, [{"name": "app", "env": [{"name": "X", "value": "5"}]}])

    response = submit_ticket(client, [{"name": "X", "live": None}])
    assert response.status_code == 409, response.text
    assert response.json()["conflicts"] == [
        {"variable": "X", "reviewed_live": None, "current_live": {"value": "5"}}
    ]
    assert live_env(client) == {"X": {"value": "5"}}


def test_variable_marked_nonexistent_is_created(client):
    rehearse(client, {"NEW_VAR": "v"})
    put_deployment(client, [{"name": "app", "env": []}])

    response = submit_ticket(client, [{"name": "NEW_VAR", "live": None}])
    assert response.status_code == 200, response.text
    assert live_env(client) == {"NEW_VAR": {"value": "v"}}


# ----------------------------------------------------------------------
# Idempotent resend of applied tickets
# ----------------------------------------------------------------------
def test_resend_of_applied_ticket_returns_original_receipt(client):
    rehearse(client, {"LOG_LEVEL": "debug"})
    put_deployment(
        client, [{"name": "app", "env": [{"name": "LOG_LEVEL", "value": "info"}]}]
    )
    variables = [{"name": "LOG_LEVEL", "live": {"value": "info"}}]

    first = submit_ticket(client, variables)
    assert first.status_code == 200
    receipt = first.json()

    # Identical resend: same receipt, no new write.
    again = submit_ticket(client, variables)
    assert again.status_code == 200
    assert again.json() == receipt
    assert resource_version(client) == receipt["resource_version"]

    # Even after the live deployment changed underneath, the original
    # receipt is returned and nothing is written back.
    put_deployment(
        client, [{"name": "app", "env": [{"name": "LOG_LEVEL", "value": "trace"}]}]
    )
    third = submit_ticket(client, variables)
    assert third.status_code == 200
    assert third.json() == receipt
    assert live_env(client) == {"LOG_LEVEL": {"value": "trace"}}


def test_applied_receipt_survives_restart(client, tmp_path):
    db_path = str(tmp_path / "test.db")
    rehearse(client, {"LOG_LEVEL": "debug"})
    put_deployment(
        client, [{"name": "app", "env": [{"name": "LOG_LEVEL", "value": "info"}]}]
    )
    variables = [{"name": "LOG_LEVEL", "live": {"value": "info"}}]
    first = submit_ticket(client, variables)
    assert first.status_code == 200
    receipt = first.json()

    # Simulate a restart: a brand new app on the same database files.
    restarted = create_app(db_path)
    with TestClient(restarted) as client2:
        response = client2.post(
            "/tickets",
            json={
                "ticket_no": "REL-1",
                "deployment": DEPLOY,
                "container": CONTAINER,
                "variables": variables,
            },
        )
        assert response.status_code == 200
        assert response.json() == receipt
        # The live deployment survived the restart too and was not rewritten.
        assert (
            client2.get(f"/k8s/deployments/{DEPLOY}").json()["metadata"][
                "resourceVersion"
            ]
            == receipt["resource_version"]
        )


def test_same_ticket_number_with_different_body_is_rejected(client):
    rehearse(client, {"X": "1", "Y": "2"})
    put_deployment(
        client,
        [
            {
                "name": "app",
                "env": [{"name": "X", "value": "0"}, {"name": "Y", "value": "0"}],
            }
        ],
    )
    assert (
        submit_ticket(client, [{"name": "X", "live": {"value": "0"}}]).status_code
        == 200
    )
    response = submit_ticket(client, [{"name": "Y", "live": {"value": "0"}}])
    assert response.status_code == 409
    assert response.json()["error"] == "ticket_mismatch"


# ----------------------------------------------------------------------
# Lost responses and interrupted writes
# ----------------------------------------------------------------------
def test_lost_response_after_write_blocks_until_resent(client):
    rehearse(client, {"LOG_LEVEL": "debug", "TIMEOUT": "60"})
    put_deployment(
        client,
        [
            {
                "name": "app",
                "env": [
                    {"name": "LOG_LEVEL", "value": "info"},
                    {"name": "TIMEOUT", "value": "30"},
                ],
            }
        ],
    )
    client.put("/k8s/faults", json={"mode": "drop_response_after_write"})

    response = submit_ticket(client, [{"name": "LOG_LEVEL", "live": {"value": "info"}}])
    assert response.status_code == 502, response.text
    assert response.json()["error"] == "result_unknown"
    # The write actually landed, the answer was just lost.
    assert live_env(client)["LOG_LEVEL"] == {"value": "debug"}
    assert client.get("/tickets/REL-1").json()["status"] == "unknown"

    # The same Deployment accepts no new tickets while the outcome is unknown.
    blocked = submit_ticket(
        client, [{"name": "TIMEOUT", "live": {"value": "30"}}], ticket_no="REL-2"
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "deployment_blocked"
    assert blocked.json()["blocking_ticket_no"] == "REL-1"

    # Resending the original ticket resolves it without writing again.
    version_before = resource_version(client)
    retry = submit_ticket(client, [{"name": "LOG_LEVEL", "live": {"value": "info"}}])
    assert retry.status_code == 200, retry.text
    assert retry.json()["status"] == "applied"
    assert resource_version(client) == version_before
    assert client.get("/tickets/REL-1").json()["status"] == "applied"

    # The block is lifted: the queued ticket now publishes normally.
    unblocked = submit_ticket(
        client, [{"name": "TIMEOUT", "live": {"value": "30"}}], ticket_no="REL-2"
    )
    assert unblocked.status_code == 200, unblocked.text
    assert live_env(client)["TIMEOUT"] == {"value": "60"}


def test_interrupt_before_write_leaves_live_untouched(client):
    rehearse(client, {"LOG_LEVEL": "debug"})
    put_deployment(
        client, [{"name": "app", "env": [{"name": "LOG_LEVEL", "value": "info"}]}]
    )
    client.put("/k8s/faults", json={"mode": "fail_before_write"})

    response = submit_ticket(client, [{"name": "LOG_LEVEL", "live": {"value": "info"}}])
    assert response.status_code == 502
    # Nothing was written this time.
    assert live_env(client) == {"LOG_LEVEL": {"value": "info"}}
    assert client.get("/tickets/REL-1").json()["status"] == "unknown"

    # Resend with a healthy stand-in: the write goes through.
    retry = submit_ticket(client, [{"name": "LOG_LEVEL", "live": {"value": "info"}}])
    assert retry.status_code == 200, retry.text
    assert live_env(client) == {"LOG_LEVEL": {"value": "debug"}}


def test_repeated_faults_keep_the_deployment_blocked(client):
    rehearse(client, {"X": "1"})
    put_deployment(client, [{"name": "app", "env": [{"name": "X", "value": "0"}]}])
    variables = [{"name": "X", "live": {"value": "0"}}]

    client.put("/k8s/faults", json={"mode": "fail_before_write"})
    assert submit_ticket(client, variables).status_code == 502

    # The resent ticket hits another injected fault: still unknown.
    client.put("/k8s/faults", json={"mode": "fail_before_write"})
    assert submit_ticket(client, variables).status_code == 502
    assert client.get("/tickets/REL-1").json()["status"] == "unknown"
    blocked = submit_ticket(client, variables, ticket_no="REL-9")
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "deployment_blocked"

    # Once the stand-in answers again the original ticket completes.
    assert submit_ticket(client, variables).status_code == 200
    assert live_env(client) == {"X": {"value": "1"}}


def test_unknown_outcome_blocks_only_the_same_deployment(client):
    rehearse(client, {"X": "1"})
    rehearse(client, {"X": "9"}, deployment="other-app")
    put_deployment(client, [{"name": "app", "env": [{"name": "X", "value": "0"}]}])
    put_deployment(
        client, [{"name": "app", "env": [{"name": "X", "value": "0"}]}], name="other-app"
    )
    client.put("/k8s/faults", json={"mode": "fail_before_write"})
    assert submit_ticket(client, [{"name": "X", "live": {"value": "0"}}]).status_code == 502

    # A different deployment is not affected by the unknown outcome.
    other = submit_ticket(
        client,
        [{"name": "X", "live": {"value": "0"}}],
        ticket_no="REL-2",
        deployment="other-app",
    )
    assert other.status_code == 200, other.text
    assert live_env(client, name="other-app") == {"X": {"value": "9"}}


def test_resend_uses_values_pinned_at_first_acceptance(client):
    rehearse(client, {"X": "1"})
    put_deployment(client, [{"name": "app", "env": [{"name": "X", "value": "live"}]}])
    variables = [{"name": "X", "live": {"value": "reviewed"}}]

    # First attempt conflicts, but the values are already pinned.
    conflicted = submit_ticket(client, variables)
    assert conflicted.status_code == 409

    # The rehearsal value moves on after the ticket was accepted.
    rehearse(client, {"X": "2"})

    # Live is repaired to what the reviewer saw; the resend must still
    # publish the value pinned at first acceptance, not the newer one.
    put_deployment(
        client, [{"name": "app", "env": [{"name": "X", "value": "reviewed"}]}]
    )
    retry = submit_ticket(client, variables)
    assert retry.status_code == 200, retry.text
    assert retry.json()["written_env"] == {"X": "1"}
    assert live_env(client) == {"X": {"value": "1"}}


# ----------------------------------------------------------------------
# Guard rails
# ----------------------------------------------------------------------
def test_variable_without_effective_value_is_rejected(client):
    put_deployment(client, [{"name": "app", "env": []}])
    response = submit_ticket(client, [{"name": "GHOST", "live": None}])
    assert response.status_code == 409
    assert response.json()["error"] == "no_effective_value"
    assert response.json()["variables"] == ["GHOST"]
    # No ticket was created, so nothing is stuck.
    assert client.get("/tickets/REL-1").status_code == 404


def test_unknown_live_deployment_and_container(client):
    rehearse(client, {"X": "1"}, deployment="ghost-app")
    response = submit_ticket(
        client, [{"name": "X", "live": None}], deployment="ghost-app"
    )
    assert response.status_code == 404
    assert response.json()["error"] == "live_deployment_not_found"
    # The ticket was not accepted, so the number is still free.
    assert client.get("/tickets/REL-1").status_code == 404

    rehearse(client, {"X": "1"}, container="worker")
    put_deployment(client, [{"name": "app", "env": []}])
    response = submit_ticket(
        client, [{"name": "X", "live": None}], container="worker"
    )
    assert response.status_code == 404
    assert response.json()["error"] == "live_container_not_found"
    assert client.get("/tickets/REL-1").status_code == 404


def test_ticket_validation(client):
    # Duplicate variable names.
    response = submit_ticket(
        client,
        [{"name": "X", "live": None}, {"name": "X", "live": None}],
    )
    assert response.status_code == 422
    # Empty variable list.
    assert submit_ticket(client, []).status_code == 422
    # The live definition must not smuggle in a name.
    response = submit_ticket(
        client, [{"name": "X", "live": {"name": "X", "value": "1"}}]
    )
    assert response.status_code == 422
    # Whitespace in the ticket number.
    response = client.post(
        "/tickets",
        json={
            "ticket_no": "REL 1",
            "deployment": DEPLOY,
            "container": CONTAINER,
            "variables": [{"name": "X", "live": None}],
        },
    )
    assert response.status_code == 422


def test_list_tickets(client):
    rehearse(client, {"X": "1"})
    put_deployment(client, [{"name": "app", "env": [{"name": "X", "value": "0"}]}])
    submit_ticket(client, [{"name": "X", "live": {"value": "0"}}], ticket_no="REL-1")

    listed = client.get("/tickets").json()["items"]
    assert [item["ticket_no"] for item in listed] == ["REL-1"]
    assert listed[0]["status"] == "applied"

    assert client.get("/tickets", params={"deployment": "nope"}).json()["items"] == []
    assert client.get("/tickets/NOPE").status_code == 404


# ----------------------------------------------------------------------
# The stand-in itself
# ----------------------------------------------------------------------
def test_stand_in_crud_and_cas(client):
    created = put_deployment(
        client, [{"name": "app", "env": [{"name": "A", "value": "1"}]}]
    )
    assert created.status_code == 201
    doc = created.json()
    assert doc["metadata"]["resourceVersion"] == "1"

    # Compare-and-swap with the current version succeeds.
    doc["spec"]["template"]["spec"]["containers"][0]["env"].append(
        {"name": "B", "value": "2"}
    )
    updated = client.put(f"/k8s/deployments/{DEPLOY}", json=doc)
    assert updated.status_code == 200
    assert updated.json()["metadata"]["resourceVersion"] == "2"

    # Replaying the stale document is rejected.
    stale = client.put(f"/k8s/deployments/{DEPLOY}", json=doc)
    assert stale.status_code == 409
    assert stale.json()["error"] == "resource_version_conflict"

    listing = client.get("/k8s/deployments").json()["items"]
    assert [item["metadata"]["name"] for item in listing] == [DEPLOY]
    assert client.get("/k8s/deployments/nope").status_code == 404


def test_stand_in_validates_documents(client):
    response = client.put(
        f"/k8s/deployments/{DEPLOY}",
        json=deployment_doc(
            [{"name": "app", "env": [{"name": "A", "value": 123}]}]
        ),
    )
    assert response.status_code == 422
    response = client.put(f"/k8s/deployments/{DEPLOY}", json={"spec": "junk"})
    assert response.status_code == 422


def test_stand_in_fault_injection(client):
    put_deployment(client, [{"name": "app", "env": [{"name": "A", "value": "1"}]}])
    assert client.get("/k8s/faults").json() == {"mode": "none", "times": 0}

    # Interrupted before the write: 500 and nothing changes.
    client.put("/k8s/faults", json={"mode": "fail_before_write"})
    failed = put_deployment(
        client, [{"name": "app", "env": [{"name": "A", "value": "2"}]}]
    )
    assert failed.status_code == 500
    assert failed.json()["error"] == "injected_fault"
    assert live_env(client) == {"A": {"value": "1"}}
    # One-shot by default: the fault disarmed itself.
    assert client.get("/k8s/faults").json() == {"mode": "none", "times": 0}

    # Lost response after the write: 500 but the write landed.
    client.put("/k8s/faults", json={"mode": "drop_response_after_write"})
    failed = put_deployment(
        client, [{"name": "app", "env": [{"name": "A", "value": "3"}]}]
    )
    assert failed.status_code == 500
    assert live_env(client) == {"A": {"value": "3"}}

    # Faults can be armed for several writes and cleared manually.
    client.put("/k8s/faults", json={"mode": "fail_before_write", "times": 5})
    assert client.get("/k8s/faults").json() == {"mode": "fail_before_write", "times": 5}
    client.delete("/k8s/faults")
    assert client.get("/k8s/faults").json() == {"mode": "none", "times": 0}


# ----------------------------------------------------------------------
# Concurrency
# ----------------------------------------------------------------------
def test_parallel_tickets_on_disjoint_variables_both_apply(client):
    rehearse(client, {"A": "1", "B": "2"})
    put_deployment(
        client,
        [
            {
                "name": "app",
                "env": [
                    {"name": "A", "value": "a"},
                    {"name": "B", "value": "b"},
                    {"name": "C", "value": "keep"},
                ],
            }
        ],
    )

    barrier = threading.Barrier(2)
    results: dict[str, int] = {}

    def run(ticket_no, variables):
        barrier.wait()
        response = submit_ticket(client, variables, ticket_no=ticket_no)
        results[ticket_no] = response.status_code

    threads = [
        threading.Thread(
            target=run, args=("REL-1", [{"name": "A", "live": {"value": "a"}}])
        ),
        threading.Thread(
            target=run, args=("REL-2", [{"name": "B", "live": {"value": "b"}}])
        ),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results == {"REL-1": 200, "REL-2": 200}
    assert live_env(client) == {
        "A": {"value": "1"},
        "B": {"value": "2"},
        "C": {"value": "keep"},
    }


def test_parallel_identical_tickets_share_one_receipt(client):
    rehearse(client, {"X": "1"})
    put_deployment(client, [{"name": "app", "env": [{"name": "X", "value": "0"}]}])
    variables = [{"name": "X", "live": {"value": "0"}}]

    barrier = threading.Barrier(6)
    bodies: list[dict] = []
    failures: list[str] = []

    def run():
        barrier.wait()
        response = submit_ticket(client, variables)
        if response.status_code != 200:
            failures.append(f"{response.status_code} {response.text}")
        else:
            bodies.append(response.json())

    threads = [threading.Thread(target=run) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not failures, failures
    # Every concurrent retry of the same ticket got the very same receipt.
    assert len({json.dumps(body, sort_keys=True) for body in bodies}) == 1
    assert live_env(client) == {"X": {"value": "1"}}
