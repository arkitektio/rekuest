"""What the transport hands the agent for a command it could not parse."""

from typing import Literal

from arkitekt_runtime import messages


class UnreadableCommand(messages.Command):
    """A command that arrived and does not match the schema (a backend of another version).

    Never on the wire. It keeps its position, so the agent acknowledges it in its turn like
    any other command, and what could be read of it, so nobody waits for what it was about.
    """

    type: Literal["UNREADABLE"] = "UNREADABLE"
    kind: str
    """The ``type`` the frame had."""
    task: str | None = None
    request: str | None = None
    """The request of this agent it answered."""
    error: str


__all__ = ["UnreadableCommand"]
