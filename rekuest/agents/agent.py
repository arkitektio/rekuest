"""The socket agent: the core agent, connected to a Rekuest server.

:class:`~arkitekt_runtime.agents.base.BaseAgent` runs a declared app's actions over any
transport. :class:`RekuestAgent` is that agent in distributed mode, and adds what only
means something against a Rekuest server over its websocket:

* the delivery side of the agent-report contract (rekuest's ``docs/design/journal.md``):
  every numbered frame is retained -- on disk, :mod:`rekuest.agents.retention` -- until a
  ``JOURNAL_ACK`` covers it; nothing goes out between ``REGISTER`` and ``INIT``; after
  ``INIT``, which says how far the server has each session, the rest is sent again,
  earlier sessions' first, in ``(session created, pos)`` order; a ``JOURNAL_NACK`` (a gap)
  has that session sent again from the position named;
* a send window: at most ``send_window`` numbered frames are out and unacknowledged at a
  time, and the rest wait their turn in the retained backlog. The acknowledgements are the
  credit, so what the server has to hold of this agent is bounded, and a backlog built up
  while it was away goes out at the pace the server takes it. The server's own ``limits``
  (``INIT``) hold too, and a report larger than it reads ends its task instead;
* the receiving side of the command contract: what the server sends is handled once per
  position and acknowledged (``COMMAND_ACK``), so the server can send it again after a
  dropped connection without it being run twice;
* calls to other actions, routed through the server (:class:`~rekuest.agents.caller.AgentPostman`),
  each child call taking its parent's next task step as its ``reference``;
* rath's task scope, so rath-based service clients attribute requests to the running task;
* what follows a registration (``after_registration``): rekuest's provider uploads the
  assets the app registered there, once the server knows the bloks that name them.
"""

import asyncio
import contextlib
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, ClassVar, cast

from arkitekt_runtime import messages
from arkitekt_runtime.agents.backend import LocalAgentBackend
from arkitekt_runtime.agents.base import BaseAgent
from arkitekt_runtime.agents.journal import JournalEntry
from arkitekt_runtime.agents.transport.types import HandshakeParams
from arkitekt_runtime.trace import trace_scope
from arkitekt_spec.base import current_spec_version
from arkitekt_spec.declare.agents.errors import AgentException
from arkitekt_spec.declare.agents.types import AppContext
from pydantic import Field, PrivateAttr, TypeAdapter
from rath.task import task_scope

from rekuest.agents.backend import SocketAgentBackend
from rekuest.agents.caller import AgentPostman
from rekuest.agents.control import SocketControlPlane
from rekuest.agents.persisted_state import (
    PersistedStates,
    StoredState,
    schema_hash,
    state_store_path,
)
from rekuest.agents.retention import RetainedFrames, default_journal_path
from rekuest.agents.transport.unreadable import UnreadableCommand

logger = logging.getLogger(__name__)

#: Rebuilds a retained frame from what was sent.
_FRAME: TypeAdapter[messages.FromAgentMessage] = TypeAdapter(
    Annotated[messages.FromAgentMessage, Field(discriminator="type")]
)

#: A retained frame's key: its session and position.
RetainedKey = tuple[str, int]

#: The commands that are about a task this agent runs, by their ``type``.
_TASK_COMMANDS = frozenset(
    {"ASSIGN", "CANCEL", "INTERRUPT", "PAUSE", "RESUME", "DECIDE", "BLOK_REFUSED"}
)

#: The events of a delegated task its call cannot do without: a result, and any end.
_NEEDED_EVENTS = frozenset(
    {
        "YIELD_EVENT",
        "COMPLETED_EVENT",
        "FAILED_EVENT",
        "CRITICAL_EVENT",
        "LOST_EVENT",
        "DENIED_EVENT",
        "CANCELLED_EVENT",
        "INTERRUPTED_EVENT",
    }
)

#: How long handled commands wait to be acknowledged together.
COMMAND_ACK_DELAY = 0.05


class _OrderedSink:
    """Where the caller postman puts a message: on the agent's ordered path, so a request
    is numbered and retained like a report, behind what its task reported before it."""

    def __init__(self, agent: "RekuestAgent") -> None:
        self._agent = agent

    @property
    def connected(self) -> bool:
        return self._agent.transport.connected

    async def asend(self, message: messages.FromAgentMessage) -> None:
        await self._agent._adispatch(message)


class RekuestAgent(BaseAgent):
    """The core agent in distributed mode: registered with, and assigned work by, a Rekuest server."""

    task_scopes: list[Any] = Field(
        default_factory=lambda: [trace_scope, task_scope],
        description="Scopes entered around every assignment: the task's trace (what the assignment asks of others belongs to it), and rath's, so rath-based service clients attribute their requests to the running task.",
    )
    journal_path: str | None = Field(
        default_factory=default_journal_path,
        description="The SQLite file the agent keeps its unacknowledged frames in, across restarts ($REKUEST_JOURNAL_PATH, else .arkitekt/rekuest_journal.db). None keeps them in memory only.",
    )

    send_window: int = Field(
        default=256,
        ge=1,
        description="How many numbered frames may be sent and not yet acknowledged (JOURNAL_ACK) at a time. What is reported beyond it waits in the retained backlog, in order, and goes out as acknowledgements come in.",
    )

    ack_drain_timeout: float = Field(
        default=1.0,
        description="Seconds teardown waits for the server to acknowledge its last frames, so the next run has none to re-send.",
    )

    after_registration: Callable[[], Awaitable[None]] | None = Field(
        default=None,
        exclude=True,
        description="Run beside the agent once the server accepted its registration, and again after a reconnect if it failed. It never holds the agent back, and what it raises is logged.",
    )

    leaves_stopped_tasks_to_backend: ClassVar[bool] = True
    """The server notices that this process is gone, and does with each task it had what
    its caller asked for when it was lost: nothing is said for them at teardown."""

    holds_sends_until_init: ClassVar[bool] = True
    """Tells the transport to send nothing between ``Register`` and ``Init``: after
    ``Init`` the agent first re-sends what the server may be missing."""

    _control_plane: "SocketControlPlane | None" = PrivateAttr(default=None)
    _retained: dict[RetainedKey, messages.FromAgentMessage] = PrivateAttr(
        default_factory=dict
    )
    """Numbered frames no ``JournalAck`` covered yet, every session's."""
    _session_created: dict[str, float] = PrivateAttr(default_factory=dict)
    """When each session with retained frames was created (orders the resend)."""
    _sent: set[RetainedKey] = PrivateAttr(default_factory=set)
    """The retained frames handed to the transport and not acknowledged yet: the window."""
    _unsent: "deque[RetainedKey]" = PrivateAttr(default_factory=deque)
    """The retained frames still waiting for room in the window, in the order they go out."""
    _store: RetainedFrames | None = PrivateAttr(default=None)
    _sizes: dict[RetainedKey, int] = PrivateAttr(default_factory=dict)
    """How many bytes each retained frame has on the wire."""
    _limits: messages.Limits | None = PrivateAttr(default=None)
    """What the server said it takes, if it did."""
    _stopping: set["asyncio.Task[None]"] = PrivateAttr(default_factory=set)
    _acks_heard: bool = PrivateAttr(default=False)
    """A ``JournalAck`` came in: this server acknowledges, so teardown may wait for one."""
    _state_store: PersistedStates | None = PrivateAttr(default=None)
    """Only when a state opts in with ``persist=``."""
    _state_policies: dict[str, Any] = PrivateAttr(default_factory=dict)
    """Each persisted state's ``persist``, by state."""
    _state_hashes: dict[str, str] = PrivateAttr(default_factory=dict)
    _previous_states: dict[str, Any] = PrivateAttr(default_factory=dict)
    """What earlier runs persisted, read before this run can overwrite it."""
    _dirty_states: set[str] = PrivateAttr(default_factory=set)
    _state_flushers: list["asyncio.Task[None]"] = PrivateAttr(default_factory=list)
    _state_flush_stop: asyncio.Event | None = PrivateAttr(default=None)
    _after_registration_task: "asyncio.Task[None] | None" = PrivateAttr(default=None)
    _commands_seen: int = PrivateAttr(default=0)
    """The highest command position this process has handled."""
    _command_ack_task: "asyncio.Task[None] | None" = PrivateAttr(default=None)
    _skipped: set[tuple[str, int]] = PrivateAttr(default_factory=set)
    """The gaps already declared gone, by session and first position: said once."""

    @property
    def control_plane(self) -> "SocketControlPlane":
        """Init bookkeeping over this agent's socket (lazily built)."""
        if self._control_plane is None:
            self._control_plane = SocketControlPlane(self.transport)
        return self._control_plane

    def model_post_init(self, __context: Any) -> None:  # noqa: ANN401
        """Register over the socket and call through it, unless the caller wired its own."""
        super().model_post_init(__context)
        if isinstance(self.backend, LocalAgentBackend):
            self.backend = SocketAgentBackend(control_plane=self.control_plane)
        if self._caller_postman is None:
            self.use_caller(
                AgentPostman(_OrderedSink(self), child_step=self.areserve_call_step)
            )

    def _task_ended(self, task: str) -> None:
        """Its child calls' counters (the derived call keys' occurrences) go with it."""
        postman = self.caller_postman
        if isinstance(postman, AgentPostman):
            postman.forget_parent(task)

    # ------------------------------------------------------------- retention

    @property
    def retained(self) -> list[messages.FromAgentMessage]:
        """The frames no ``JournalAck`` covered yet, in the order they are re-sent."""
        return [self._retained[key] for key in self._resend_order()]

    def _resend_order(self) -> list[RetainedKey]:
        return sorted(
            self._retained,
            key=lambda key: (self._session_created.get(key[0], 0.0), key[0], key[1]),
        )

    def _open_store(self) -> RetainedFrames:
        """The on-disk store, opened on first use; loads what earlier runs left."""
        if self._store is None:
            try:
                self._store = RetainedFrames(
                    self.journal_path,
                    agent=self.name or "",
                    spec_version=current_spec_version(),
                )
            except Exception:  # noqa: BLE001 — an unwritable path must not stop the agent
                logger.error(
                    "Could not open %s; unacknowledged frames are kept in memory only, "
                    "and will not survive a restart",
                    self.journal_path,
                    exc_info=True,
                )
                self._store = RetainedFrames(None, agent=self.name or "")
            try:
                moved, dump = self._store.move_aside()
            except Exception:  # noqa: BLE001 — they stay unsent in the journal
                logger.error(
                    "Could not move aside frames of another spec", exc_info=True
                )
            else:
                if moved:
                    logger.warning(
                        "%d unsent frames from an earlier run were written by another spec "
                        "major than this agent runs (%s); the server can't read them. Moved "
                        "to %s, safe to delete.",
                        moved,
                        current_spec_version(),
                        dump or "nowhere (in-memory journal)",
                    )
            for stored in self._store.load():
                try:
                    frame = _FRAME.validate_json(stored.frame)
                except Exception:  # noqa: BLE001 — one unreadable frame must not stop the start
                    logger.error(
                        "Could not read retained frame %s/%s",
                        stored.session_id,
                        stored.pos,
                        exc_info=True,
                    )
                    continue
                self._session_created.setdefault(stored.session_id, stored.created_at)
                key = (stored.session_id, stored.pos)
                self._retained.setdefault(key, frame)
                self._sizes.setdefault(key, len(stored.frame.encode()))
            if self._retained:
                logger.info(
                    "%d frames of earlier runs are waiting to be sent",
                    len(self._retained),
                )
        return self._store

    def _complete_resume(self, message: messages.Assign) -> messages.Assign:
        """Add the task's effects and calls this agent still holds unsent to its resume journal.

        A process that died may have recorded a value (the clock, a model's answer) that
        never reached the server. Its successor has it in the journal on disk, and the frame
        will be resent after ``Init``: the resumed run must replay that value, not take a
        new one. Its steps count too, so none is numbered twice.
        """
        assert message.resume is not None
        self._open_store()
        known = {effect.key for effect in message.resume.effects}
        held = [
            frame
            for frame in self._retained.values()
            if isinstance(frame, messages.Effect)
            and frame.task == message.task
            and frame.key
            and frame.key not in known
        ]
        steps = [
            frame.task_step
            for frame in self._retained.values()
            if getattr(frame, "task", None) == message.task
            and getattr(frame, "task_step", None)
        ]
        # A call it asked for that never reached the server is resent too: the resumed run
        # makes it again like any the server knows.
        calls = [
            frame.call_key
            for frame in self._retained.values()
            if isinstance(frame, messages.AssignRequest)
            and frame.parent == message.task
            and frame.call_key
            and frame.call_key not in message.resume.calls
        ]
        if not held and not steps and not calls:
            return message
        journal = message.resume.model_copy(
            update={
                "effects": [
                    *message.resume.effects,
                    *(
                        messages.RecordedEffect(
                            key=f.key, effect=f.effect, value=f.value
                        )
                        for f in held
                    ),
                ],
                "last_step": max([message.resume.last_step, *steps]),
                "calls": [*message.resume.calls, *calls],
            }
        )
        return message.model_copy(update={"resume": journal})

    def _know_session(self, session: str) -> None:
        if session not in self._session_created:
            self._session_created[session] = self._open_store().open_session(
                session, time.time()
            )

    async def astart(self, app_context: AppContext | None = None) -> None:
        """Mint the session, and read what earlier runs could not deliver: it is sent
        first, after ``Init``."""
        await super().astart(app_context)
        self._open_store()
        self._know_session(self.current_session)
        self._open_state_store()

    def _retain_emitted(
        self, message: messages.FromAgentMessage, entry: JournalEntry | None
    ) -> None:
        """Keep every numbered frame until a ``JournalAck`` covers it, on disk too."""
        if entry is None:
            return
        self._retained[(entry.session_id, entry.pos)] = message
        # Behind everything that waits: it is the newest frame of the newest session.
        self._unsent.append((entry.session_id, entry.pos))
        try:
            frame = message.model_dump_json()
            self._sizes[(entry.session_id, entry.pos)] = len(frame.encode())
            self._know_session(entry.session_id)
            self._open_store().add(entry.session_id, entry.pos, frame)
        except Exception:  # noqa: BLE001 — memory still has it; report the loss of durability
            logger.error(
                "Could not persist frame %s/%s",
                entry.session_id,
                entry.pos,
                exc_info=True,
            )
        self._note_state_change(message)

    def _journal_ack(self, session: str, pos: int) -> None:
        """Everything of ``session`` up to ``pos`` is projected by the server."""
        self._acks_heard = True
        for key in [k for k in self._retained if k[0] == session and k[1] <= pos]:
            del self._retained[key]
            self._sizes.pop(key, None)
            self._sent.discard(key)
        store = self._open_store()
        try:
            store.ack(session, pos)
            if not any(key[0] == session for key in self._retained):
                store.prune(keep=self.current_session)
        except Exception:  # noqa: BLE001
            logger.error("Could not record the ack %s/%s", session, pos, exc_info=True)

    async def _asend_out(
        self, message: messages.FromAgentMessage, entry: JournalEntry | None = None
    ) -> None:
        """A numbered frame goes out through the window, in its turn; anything else at once."""
        if entry is None:
            await self.transport.asend(message)
            return
        await self._apump()

    async def _apump(self) -> None:
        """Hand the transport what waits, in order, for as long as the window has room."""
        window = self.send_window
        if self._limits is not None:
            window = max(1, min(window, self._limits.send_window))
        while self._unsent and len(self._sent) < window:
            key = self._unsent.popleft()
            message = self._retained.get(key)
            if message is None or key in self._sent:
                continue  # acknowledged while it waited, or already out
            self._sent.add(key)
            await self.transport.asend(self._within_limits(key, message))

    def _within_limits(
        self, key: RetainedKey, message: messages.FromAgentMessage
    ) -> messages.FromAgentMessage:
        """The frame to send at a position: ``message``, unless the server would not read it.

        One too large would close the connection, and again on every connection after. A
        task's report goes out as the end of that task instead, at the same position; a
        request fails where it was made, and its position, like that of a state too large,
        is passed over.
        """
        size = self._sizes.get(key, 0)
        if self._limits is None or size <= self._limits.max_frame_bytes:
            return message
        error = (
            f"A {type(message).__name__} of {size} bytes is larger than the "
            f"{self._limits.max_frame_bytes} bytes the server reads. Store large values "
            "elsewhere and pass a reference to them."
        )
        logger.error("%s (%s/%s)", error, *key)
        task = getattr(message, "task", None)
        if isinstance(message, messages.FromAgentEvent) and task is not None:
            end = messages.Critical(
                id=message.id,
                task=task,
                error=error,
                pos=message.pos,
                journal_session=message.journal_session,
                agent_ts=message.agent_ts,
                task_step=message.task_step,
            )
            self._retained[key] = end
            self._sizes[key] = len(end.model_dump_json().encode())
            self._stop_task(task)
            return end
        postman = self.caller_postman
        if isinstance(postman, AgentPostman):
            postman.fail_request(message.id, error)
        return messages.JournalSkip(session=key[0], first=key[1], last=key[1])

    def _stop_task(self, task: str) -> None:
        """Interrupt a task whose end was already said for it, if it runs. In a task of its
        own: stopping waits for the reports the caller of this may be the one to send."""
        assignment = self.managed_assignments.get(task)
        actor = self.managed_actors.get(assignment.interface) if assignment else None
        if actor is None:
            return

        async def stop() -> None:
            try:
                await actor.apass(messages.Interrupt(task=task))
            except Exception:  # noqa: BLE001 — its end is reported either way
                logger.error("Could not stop task %s", task, exc_info=True)

        stopping = asyncio.create_task(stop())
        self._stopping.add(stopping)
        stopping.add_done_callback(self._stopping.discard)

    async def _aresend_retained(
        self, session: str | None = None, start: int = 0
    ) -> None:
        """Send retained frames again, as they were, in ``(session created, pos)`` order:
        earlier sessions' first, then this one's. All of them (after ``Init``), or those of
        ``session`` from ``start`` on (after a gap there). The server skips what it has
        already projected, and acks again. What the transport still queued of them is
        dropped first, so nothing goes out twice or out of order."""
        discard = getattr(self.transport, "discard_journaled", None)
        if discard is not None:
            if session is None:
                discard()
            else:
                discard(session)

        def again(key: RetainedKey) -> bool:
            return session is None or (key[0] == session and key[1] >= start)

        self._sent = {
            key for key in self._sent if key in self._retained and not again(key)
        }
        self._unsent = deque(
            key for key in self._resend_order() if key not in self._sent
        )
        await self._apump()

    def _retained_terminal_reports(self, task: str) -> list[messages.FromAgentMessage]:
        return [
            message
            for message in self.retained
            if isinstance(message, messages.TERMINAL_REPORTS) and message.task == task
        ]

    def _has_retained_terminal_report(self, task: str) -> bool:
        """Whether a terminal report for this task is still waiting to be acked."""
        return bool(self._retained_terminal_reports(task))

    async def _aresend_retained_report(self, task: str) -> bool:
        """A redelivered Assign for a finished task gets its unconfirmed report again."""
        reports = self._retained_terminal_reports(task)
        if not reports:
            return False
        logger.warning(
            f"Duplicate Assign for finished task {task}; re-sending its report"
        )
        for report in reports:
            await self.transport.asend(report)
        return True

    # ------------------------------------------------------- persisted states

    def _open_state_store(self) -> None:
        """Read what earlier runs persisted, if a state opted in, and start its flushing."""
        if self._state_store is not None:
            return
        registry = self.app_registry
        policies = {
            interface: registry.structure_registry.state_for(cls).persist
            for interface, cls in registry.state_interface_classes.items()
        }
        policies = {
            interface: policy
            for interface, policy in policies.items()
            if policy is not None
        }
        if not policies:
            return
        if self.journal_path in (None, ":memory:"):
            logger.error(
                "The states %s are declared persist=, but this agent keeps no journal file "
                "to put them beside: they are not persisted",
                sorted(policies),
            )
            return
        try:
            store = PersistedStates(
                state_store_path(self.journal_path), agent=self.name or ""
            )
            stored = store.load()
        except Exception:  # noqa: BLE001 — an unwritable path must not stop the agent
            logger.error(
                "Could not open the persisted states; they are not persisted",
                exc_info=True,
            )
            return

        self._state_store = store
        self._state_policies = policies
        self._state_hashes = {
            interface: schema_hash(self._collected_state_schemas[interface])
            for interface in policies
        }
        self._previous_states = {}
        for interface, state in stored.items():
            if interface not in policies:
                continue
            if state.schema_hash != self._state_hashes[interface]:
                logger.warning(
                    "The persisted state %s has other ports than the state now; starting without it",
                    interface,
                )
                continue
            self._previous_states[interface] = json.loads(state.value)

        self._state_flush_stop = asyncio.Event()
        self._state_flushers = [
            asyncio.create_task(
                self._aflush_state_loop(interface, policy, self._state_flush_stop)
            )
            for interface, policy in policies.items()
            if not isinstance(policy, str)
        ]

    async def aload_previous_states(self) -> dict[str, Any]:
        """What earlier runs persisted, shrunk, of the states whose ports are unchanged."""
        return self._previous_states

    def _note_state_change(self, message: messages.FromAgentMessage) -> None:
        """A persisted state changed: write it (``"synchronous"``), or leave it to its flusher."""
        if self._state_store is None:
            return
        if isinstance(message, messages.StateUpdate):
            changed = [message.state]
        elif isinstance(message, messages.SessionInit):
            changed = list(self._state_policies)
        else:
            # A snapshot says nothing a patch did not.
            return
        for interface in changed:
            policy = self._state_policies.get(interface)
            if policy is None:
                continue
            self._dirty_states.add(interface)
            if policy == "synchronous":
                state = self._take_dirty_state(interface)
                if state is not None:
                    self._write_state(state)

    def _take_dirty_state(self, interface: str) -> StoredState | None:
        """A state's value to write, if it changed. Serialized here, on the loop, where
        the agent changes it."""
        if interface not in self._dirty_states:
            return None
        self._dirty_states.discard(interface)
        shrunk = self._current_shrunk_states.get(interface)
        if shrunk is None:
            return None
        return StoredState(
            state_name=interface,
            schema_hash=self._state_hashes[interface],
            session_id=self.current_session,
            global_rev=self.global_revision,
            value=json.dumps(shrunk),
        )

    def _write_state(self, state: StoredState) -> None:
        store = self._state_store
        if store is None:
            return
        try:
            store.put(state)
        except Exception:  # noqa: BLE001 — the agent runs on; report the loss of durability
            logger.error(
                "Could not persist the state %s", state.state_name, exc_info=True
            )

    async def _aflush_state_loop(
        self, interface: str, period: float, stop: asyncio.Event
    ) -> None:
        """Write a state at most once per ``period``. Ends on ``stop``, after a last write,
        and is not cancelled: a write under way is not abandoned, to land after a newer one."""
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=period)
            state = self._take_dirty_state(interface)
            if state is not None:
                await asyncio.to_thread(self._write_state, state)

    async def _aclose_state_store(self) -> None:
        """A clean exit keeps the exact last value."""
        if self._state_flush_stop is not None:
            self._state_flush_stop.set()
        flushers, self._state_flushers = self._state_flushers, []
        if flushers:
            await asyncio.gather(*flushers, return_exceptions=True)
        store, self._state_store = self._state_store, None
        if store is not None:
            store.close()

    # ------------------------------------------------------------------ inbound

    async def aget_handshake_params(self) -> HandshakeParams:
        """Where this agent stands, with what it offers: the commands it has handled and
        the sessions it still owes frames of."""
        params = await super().aget_handshake_params()
        self._open_store()
        return params.model_copy(
            update={
                "features": [*params.features, messages.FEATURE_PROTOCOL_2],
                "commands_seen": self._commands_seen,
                "sessions": sorted({session for session, _ in self._retained}),
            }
        )

    def _is_current_init(self, message: messages.Init) -> bool:
        """An ``Init`` names the connection it answers; one of a connection gone since
        would release this connection's sends before its own arrived."""
        current = getattr(self.transport, "nonce", None)
        return message.nonce is None or current is None or message.nonce == current

    async def process(self, message: messages.ToAgentMessage) -> None:
        """Handle a command once per position, and acknowledge it."""
        pos = message.pos if isinstance(message, messages.Command) else None
        if pos is None:
            await super().process(message)
            return
        if pos <= self._commands_seen:
            logger.debug("Command %s was handled before; acknowledging it again", pos)
        else:
            try:
                await super().process(message)
            except Exception as e:  # noqa: BLE001 — one command must not end every task
                await self._aset_aside(message, pos, e)
            self._commands_seen = pos
        if self._command_ack_task is None or self._command_ack_task.done():
            self._command_ack_task = asyncio.create_task(self._aack_commands())

    async def _aset_aside(
        self, command: messages.Command, pos: int, error: Exception
    ) -> None:
        """A command arrived intact and could not be handled: say so, and go on.

        Letting it end the agent would end every other task with it, and solve nothing:
        the command was not acknowledged, so the process that came next would be sent it
        again. It is acknowledged like any other, and where it was about a task this
        agent runs, that task is reported as failed, so nobody waits for it.
        """
        kind = type(command).__name__
        logger.error(
            "Could not handle command %s (%s); it is set aside",
            pos,
            kind,
            exc_info=error,
        )
        ours = (
            messages.Assign,
            messages.Cancel,
            messages.Interrupt,
            messages.Pause,
            messages.Resume,
            messages.Decide,
            messages.BlokRefused,
        )
        if isinstance(command, ours):
            await self._aend_task(
                command.task,
                f"The agent could not handle {kind}: {type(error).__name__}: {error}",
            )

    async def _aend_task(self, task: str, error: str) -> None:
        """Report a task as failed, and stop what runs of it."""
        self._stop_task(
            task
        )  # looks it up now: once its end is reported it is forgotten
        await self._adispatch(messages.Critical(task=task, error=error))

    async def _aprocess_unreadable(self, command: UnreadableCommand) -> None:
        """A command that could not be parsed: nobody is left waiting for what it said."""
        if command.kind in _TASK_COMMANDS and command.task is not None:
            if self._provider_ready:
                await self._aend_unreadable(command.kind, command.task, command.error)
            else:
                # In its turn, behind what else came before this agent was ready.
                self._held_provider_messages.append(cast(Any, command))
            return
        postman = self.caller_postman
        if command.request is not None:
            answer = self._lock_requests.get(command.request)
            if answer is not None and not answer.done():
                answer.set_result(command.error)
            if isinstance(postman, AgentPostman):
                postman.fail_request(command.request, command.error, command.task)
        elif command.kind in _NEEDED_EVENTS and command.task is not None:
            if isinstance(postman, AgentPostman):
                postman.fail_task(command.task, command.error)

    async def _aend_unreadable(self, kind: str, task: str, error: str) -> None:
        # As for a command that can be read: of a task this agent does not have, only an
        # assign is this agent's to answer.
        if kind == "ASSIGN" or task in self.managed_assignments:
            await self._aend_task(task, error)

    async def _arun_provider_message(self, message: Any) -> None:  # noqa: ANN401
        """As the core does; one held until the agent was ready may be unreadable."""
        if isinstance(message, UnreadableCommand):
            await self._aend_unreadable(message.kind, message.task or "", message.error)
        else:
            await super()._arun_provider_message(message)

    async def _aack_commands(self) -> None:
        """One cumulative ``COMMAND_ACK`` for what was handled meanwhile."""
        await asyncio.sleep(COMMAND_ACK_DELAY)
        await self.transport.asend(messages.CommandAck(through=self._commands_seen))

    async def _aprocess_nack(self, session: str, expected: int) -> None:
        """A gap: send again from ``expected``, or say that it is gone."""
        # What is still held from the position asked for on. An acknowledgement on its way
        # may not have retired the frames before it yet: they are not what this is about.
        held = sorted(
            pos for kept, pos in self._retained if kept == session and pos >= expected
        )
        if held and held[0] > expected:
            if (session, expected) in self._skipped:
                # Said once and asked again: the backend did not take it. Saying it over
                # and over would send everything again each time, with no end.
                raise AgentException(
                    f"The backend keeps asking for report {expected} of session {session}, "
                    "which this agent no longer holds and has already said is gone."
                )
            self._skipped.add((session, expected))
            logger.error(
                "The reports %s to %s of session %s are no longer held and cannot be sent again",
                expected,
                held[0] - 1,
                session,
            )
            await self.transport.asend(
                messages.JournalSkip(session=session, first=expected, last=held[0] - 1)
            )
        await self._aresend_retained(session, expected)

    async def _aprocess_runtime_message(self, message: messages.ToAgentMessage) -> None:
        """The socket protocol: acks and caller answers."""
        if isinstance(message, messages.JournalAck):
            self._journal_ack(message.journal_session, message.through)
            await self._apump()  # the window has room again
        elif isinstance(message, messages.JournalNack):
            await self._aprocess_nack(message.journal_session, message.expected)
        elif isinstance(message, UnreadableCommand):
            await self._aprocess_unreadable(message)
        elif isinstance(message, messages.InquireResponse):
            postman = self.caller_postman
            if isinstance(postman, AgentPostman):
                postman.handle_inquire_response(message)
        elif isinstance(
            message,
            (
                messages.AssignResponse,
                messages.ProbeResponse,
                messages.StateRevisionResponse,
                messages.ExecutionEvent,
            ),
        ):
            self._process_caller_message(message)
        elif isinstance(message, messages.ControlResponse):
            # Acknowledgement of a fire-and-forget cancel/interrupt request; the
            # outcome is observed through the task's own event mirrors instead.
            logger.debug(f"Ignoring control acknowledgement {message}")
        else:
            await super()._aprocess_runtime_message(message)

    def _process_caller_message(
        self,
        message: "messages.AssignResponse | messages.ProbeResponse | messages.StateRevisionResponse | messages.ExecutionEvent",
    ) -> None:
        """Route an answer to work this agent delegated to the caller postman.

        ``ExecutionEvent`` is the base of every backend→caller ``…Event`` mirror, so an
        actor-internal ``acall``/``acall_dependency`` can observe what it delegated.
        ``ControlResponse`` is not routed: cancel/interrupt requests are fire-and-forget
        and their outcome is observed through the task's own event mirrors.
        """
        if isinstance(message, messages.AssignResponse):
            self.caller_postman.handle_assign_response(message)
        elif isinstance(message, messages.ProbeResponse):
            self.caller_postman.handle_probe_response(message)
        elif isinstance(message, messages.StateRevisionResponse):
            self.caller_postman.handle_state_revision_response(message)
        else:
            self.caller_postman.handle_execution_event(message)

    def _record_init(self, message: messages.Init) -> None:
        """The server-assigned agent id, recorded before anyone waiting on ``Init`` resumes."""
        self.control_plane.handle_init(message)

    async def _aafter_init(self, message: messages.Init) -> None:
        """Every connection's ``Init`` is also the signal a drop was recovered.

        The transport sent nothing since ``Register``. What it still queues with a
        ``pos`` is dropped there and re-sent from here, after the earlier sessions'
        frames and in order, ahead of everything new; then the transport may send.
        """
        self._limits = message.limits
        try:
            for session, projected in message.positions.items():
                if projected > 0:
                    self._journal_ack(session, projected)
            await self._aresend_retained()
        finally:
            release = getattr(self.transport, "release_sends", None)
            if release is not None:
                release()
        # Neither a probe nor a question survives the connection it was sent on.
        postman = self.caller_postman
        if isinstance(postman, AgentPostman):
            postman.fail_probes()
            postman.fail_questions()
        if (
            self.after_registration is not None
            and self._after_registration_task is None
        ):
            self._after_registration_task = asyncio.create_task(
                self._arun_after_registration(self.after_registration)
            )

    async def _arun_after_registration(
        self, follow_up: Callable[[], Awaitable[None]]
    ) -> None:
        """Run the follow-up once; one that failed is tried again at the next ``Init``."""
        try:
            await follow_up()
        except Exception:
            logger.exception("What follows this agent's registration failed")
            self._after_registration_task = None

    def task_status(self, task: str) -> messages.TaskStatus:
        """As the core knows it; and a task whose end is still waiting to be acknowledged has
        ended, however long ago this agent forgot the rest of it."""
        status = super().task_status(task)
        if status is messages.TaskStatus.UNKNOWN and self._has_retained_terminal_report(
            task
        ):
            return messages.TaskStatus.ENDED
        return status

    def known_tasks(self) -> list[str]:
        """As the core knows them, and every task whose end is still waiting to be
        acknowledged: its report is on its way, however long ago the rest was forgotten."""
        ended = [
            message.task
            for message in self._retained.values()
            if isinstance(message, messages.TERMINAL_REPORTS)
        ]
        return list(dict.fromkeys([*super().known_tasks(), *ended]))

    async def _abefore_disconnect(self) -> None:
        """Wait (bounded) for the acks of what teardown sent. The consumer is stopped by
        now, so they are read here."""
        if not self._retained or not self._acks_heard or not self.transport.connected:
            return

        async def drain() -> None:
            async for message in self.transport.areceive():
                # Anything else (a command) is unacknowledged, so the server re-sends it.
                if isinstance(message, messages.JournalAck | messages.JournalNack):
                    await self._aprocess_runtime_message(message)
                if not self._retained:
                    return

        try:
            await asyncio.wait_for(drain(), self.ack_drain_timeout)
        except Exception:  # noqa: BLE001 — what is left is re-sent by the next run
            logger.debug("Stopped waiting for the last acks", exc_info=True)

    async def atear_down(self) -> None:
        """Tear down, then close the store (what it holds is sent by the next run)."""
        follow_up, self._after_registration_task = self._after_registration_task, None
        acking, self._command_ack_task = self._command_ack_task, None
        for task in (follow_up, acking):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        try:
            await super().atear_down()
        finally:
            await self._aclose_state_store()
            store, self._store = self._store, None
            if store is not None:
                store.close()


__all__ = ["RekuestAgent"]
