"""Request schemas for the env-ownership rehearsal API."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_DEPLOYMENT = "demo-app"
DEFAULT_CONTAINER = "app"

# Tool names, deployment names, container names and env var names are used as
# opaque identifiers.  Kubernetes itself forbids whitespace in all of them, so
# reject it up front instead of silently accepting values that are hard to see.
_IDENTIFIER = re.compile(r"^\S+$")


def _validate_identifier(value: str, field: str, max_length: int) -> str:
    if not value or len(value) > max_length or not _IDENTIFIER.match(value):
        raise ValueError(
            f"{field} must be a non-empty string without whitespace "
            f"(maximum {max_length} characters)"
        )
    return value


class Submission(BaseModel):
    """A full env declaration made by one tool for one container.

    ``env`` is the complete literal env map: any variable that the tool
    previously managed but does not list here is released by that tool.

    ``takeovers`` lists, item by item, variables whose current value is
    managed by another party and whose value this submission changes.  A
    successful takeover makes the submitting tool the sole manager.
    """

    model_config = ConfigDict(extra="forbid")

    tool: str = Field(description="Identifier of the submitting tool")
    env: dict[str, str] = Field(
        description="Complete literal env declaration for the container"
    )
    takeovers: list[str] = Field(
        default_factory=list,
        description="Variables explicitly taken over from other managers",
    )
    deployment: str = DEFAULT_DEPLOYMENT
    container: str = DEFAULT_CONTAINER

    @field_validator("tool")
    @classmethod
    def _validate_tool(cls, value: str) -> str:
        return _validate_identifier(value, "tool", 100)

    @field_validator("deployment", "container")
    @classmethod
    def _validate_target(cls, value: str, info) -> str:
        return _validate_identifier(value, info.field_name, 253)

    @field_validator("env")
    @classmethod
    def _validate_env(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            _validate_identifier(name, "env variable name", 255)
        return value

    @field_validator("takeovers")
    @classmethod
    def _validate_takeover_names(cls, value: list[str]) -> list[str]:
        for name in value:
            _validate_identifier(name, "takeover variable name", 255)
        if len(set(value)) != len(value):
            raise ValueError("takeovers must not contain duplicates")
        return value

    @model_validator(mode="after")
    def _takeovers_must_be_declared(self) -> "Submission":
        unknown = sorted(set(self.takeovers) - set(self.env))
        if unknown:
            raise ValueError(
                "takeover variables must also be present in env: "
                + ", ".join(unknown)
            )
        return self


class ReviewedVariable(BaseModel):
    """One variable a publish ticket intends to write.

    ``live`` is the variable's *live* definition on the Deployment as the
    reviewer saw it — an env entry without its name, e.g. ``{"value": "info"}``
    or ``{"valueFrom": {...}}``.  ``null`` means the reviewer verified the
    variable does **not** exist on the live container.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="Name of the env variable to publish")
    live: dict[str, Any] | None = Field(
        description=(
            "Live env definition seen at review time (entry without its "
            "name), or null when the variable does not exist live"
        )
    )

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_identifier(value, "variable name", 255)

    @field_validator("live")
    @classmethod
    def _validate_live(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None and "name" in value:
            raise ValueError(
                "live definition must not repeat the variable name; "
                "it belongs in the name field"
            )
        return value


class TicketRequest(BaseModel):
    """A publish ticket (单) submitted by the release publisher.

    The ticket carries no values: the values to write are the container's
    rehearsal-effective env literals, pinned when the ticket is first
    accepted.  ``variables`` lists every variable to write together with the
    live definition the reviewer signed off; if any of them no longer matches
    live, the whole ticket is rejected and nothing is written.

    Resending the same ``ticket_no`` with the identical body is the retry /
    idempotency mechanism.
    """

    model_config = ConfigDict(extra="forbid")

    ticket_no: str = Field(description="Unique ticket number (单号)")
    deployment: str = DEFAULT_DEPLOYMENT
    container: str = DEFAULT_CONTAINER
    variables: list[ReviewedVariable] = Field(
        min_length=1,
        description="Variables to write, each with its reviewed live definition",
    )

    @field_validator("ticket_no")
    @classmethod
    def _validate_ticket_no(cls, value: str) -> str:
        return _validate_identifier(value, "ticket_no", 128)

    @field_validator("deployment", "container")
    @classmethod
    def _validate_target(cls, value: str, info) -> str:
        return _validate_identifier(value, info.field_name, 253)

    @field_validator("variables")
    @classmethod
    def _validate_unique_names(
        cls, value: list[ReviewedVariable]
    ) -> list[ReviewedVariable]:
        names = [variable.name for variable in value]
        if len(set(names)) != len(names):
            raise ValueError("variables must not contain duplicate names")
        return value
