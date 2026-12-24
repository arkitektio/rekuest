"""The backend of a Rekuest server, reached over the agent's own socket."""

import uuid

from pydantic import BaseModel


class SocketAgentBackend(BaseModel):
    """The backend of a Rekuest server, reached over the agent's own socket.

    Registration is the transport handshake: ``Init`` names the agent, which records it here.
    Sessions are minted locally (the backend learns them from ``SessionInit``).
    """

    agent_id: str | None = None
    """The id the server assigned this agent (``Init.agent``)."""

    @property
    def registered_agent_id(self) -> str | None:
        """The server-assigned agent id, once ``Init`` has arrived."""
        return self.agent_id

    async def acreate_session(self) -> str:
        """A fresh identifier per process; the backend learns it from ``SessionInit``."""
        return str(uuid.uuid4())
