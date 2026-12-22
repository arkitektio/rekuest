"""Unit tests for the agent-as-caller postman (``rekuest.agents.caller``).

These exercise the translation/queueing logic with a fake transport — no backend. The
end-to-end behaviour (a real ``AssignResponse`` + mirror stream from the server) is covered
by the integration test ``tests/test_agent_caller.py``.
"""

import asyncio
from collections.abc import Callable

import pytest
from arkitekt_runtime import messages
from arkitekt_runtime.calls import _astream_raw
from arkitekt_runtime.local import MemoryAgentTransport
from arkitekt_runtime.postmans.errors import AssignException, StatefulNeedsAgent
from arkitekt_runtime.types import TaskEventKind
from arkitekt_spec.declare.errors import (
    AgentLost,
    DeniedError,
    ErrorCallError,
    NonDeterministicWorkflow,
    ObjectGone,
)
from arkitekt_spec.declare.task import AssignPrompt

from rekuest.agents.caller import AgentPostman, CallerTaskEvent


def _call(**kwargs: object) -> dict:
    """The call description a postman is handed, with the defaults these tests share."""
    base = dict(
        args={"x": 1},
        reference="ref-1",
        hooks=None,
        parent=None,
        capture=False,
    )
    base.update(kwargs)
    return base


def _probe_call(**kwargs: object) -> dict:
    """The narrower call description a probe takes: no parent, no hooks, no capture."""
    base = dict(args={"x": 1}, reference="ref-1")
    base.update(kwargs)
    return base


async def _until(predicate: Callable[[], object], timeout: float = 1.0) -> None:
    """Yield control until ``predicate()`` is truthy (bounded)."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0)


def _last_request(sink: MemoryAgentTransport) -> messages.AssignRequest:
    for msg in reversed(sink.sent):
        if isinstance(msg, messages.AssignRequest):
            return msg
    raise AssertionError("no AssignRequest was sent")


@pytest.mark.asyncio
async def test_aassign_emits_assign_request_with_field_mapping() -> None:
    """aassign translates the call description → AssignRequest, mapping the key fields."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    call = _call(dependency="dep-key", method="run", capture=True)
    out: list[CallerTaskEvent] = []

    async def consume() -> None:
        async for ev in pm.aassign(**call):
            out.append(ev)

    task = asyncio.create_task(consume())
    await _until(lambda: sink.sent)

    req = _last_request(sink)
    assert req.reference == "ref-1"
    assert req.args == {"x": 1}
    assert req.dependency == "dep-key"
    assert req.method == "run"
    assert req.capture is True
    assert req.parent is None

    pm.handle_assign_response(
        messages.AssignResponse(request=req.id, reference=req.reference, task="t1")
    )
    pm.handle_execution_event(
        messages.YieldEvent(task="t1", event="e1", returns={"0": 5})
    )
    pm.handle_execution_event(messages.CompletedEvent(task="t1", event="e2"))

    await asyncio.wait_for(task, timeout=1.0)

    kinds = [e.kind for e in out]
    assert kinds == [TaskEventKind.YIELD, TaskEventKind.COMPLETED]
    assert out[0].returns == {"0": 5}


@pytest.mark.asyncio
async def test_event_before_response_is_buffered() -> None:
    """A mirror that races ahead of the AssignResponse is still delivered (orphan buffer)."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)
    out: list[CallerTaskEvent] = []

    async def consume() -> None:
        async for ev in pm.aassign(**_call()):
            out.append(ev)

    task = asyncio.create_task(consume())
    await _until(lambda: sink.sent)
    req = _last_request(sink)

    # Yield arrives BEFORE we route reference -> task.
    pm.handle_execution_event(
        messages.YieldEvent(task="t1", event="e1", returns={"0": 9})
    )
    pm.handle_assign_response(
        messages.AssignResponse(request=req.id, reference=req.reference, task="t1")
    )
    pm.handle_execution_event(messages.CompletedEvent(task="t1", event="e2"))

    await asyncio.wait_for(task, timeout=1.0)
    assert out[0].returns == {"0": 9}


@pytest.mark.asyncio
async def test_nack_raises_assign_exception() -> None:
    """An AssignResponse carrying an error makes aassign raise."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    async def consume() -> None:
        async for _ in pm.aassign(**_call()):
            pass

    task = asyncio.create_task(consume())
    await _until(lambda: sink.sent)
    req = _last_request(sink)

    pm.handle_assign_response(
        messages.AssignResponse(
            request=req.id,
            reference=req.reference,
            task=None,
            created=False,
            error="missing can_assign_root",
        )
    )

    with pytest.raises(AssignException, match="can_assign_root"):
        await asyncio.wait_for(task, timeout=1.0)


@pytest.mark.asyncio
async def test_a_stateful_action_refused_for_want_of_an_agent_says_how_to_name_one() -> (
    None
):
    """The server's refusal becomes its own exception, and an agent given goes out beside the action."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    async def consume() -> None:
        async for _ in pm.aassign(**_call(action="a1", agent="agent-1")):
            pass

    task = asyncio.create_task(consume())
    await _until(lambda: sink.sent)
    req = _last_request(sink)
    assert (req.action, req.agent, req.interface) == ("a1", "agent-1", None)

    pm.handle_assign_response(
        messages.AssignResponse(
            request=req.id,
            reference=req.reference,
            task=None,
            created=False,
            error="A stateful action is assigned to a named agent: 'snap' keeps state",
        )
    )

    with pytest.raises(StatefulNeedsAgent, match=r"keeps state\. Pass on_agent="):
        await asyncio.wait_for(task, timeout=1.0)


@pytest.mark.asyncio
async def test_failed_event_raises_error_call_error_through_stream() -> None:
    """A FailedEvent surfaces as ErrorCallError via remote._astream_raw (the real seam)."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    async def run() -> None:
        async for _ in _astream_raw(pm, **_call()):
            pass

    task = asyncio.create_task(run())
    await _until(lambda: sink.sent)
    req = _last_request(sink)

    pm.handle_assign_response(
        messages.AssignResponse(request=req.id, reference=req.reference, task="t1")
    )
    pm.handle_execution_event(messages.FailedEvent(task="t1", event="e1", error="boom"))

    with pytest.raises(ErrorCallError, match="boom"):
        await asyncio.wait_for(task, timeout=1.0)


@pytest.mark.asyncio
async def test_a_lost_event_raises_agent_lost_with_what_is_known() -> None:
    """A LostEvent is not a failure: it surfaces as AgentLost, carrying what is known."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    async def run() -> None:
        async for _ in _astream_raw(pm, **_call()):
            pass

    task = asyncio.create_task(run())
    await _until(lambda: sink.sent)
    req = _last_request(sink)

    pm.handle_assign_response(
        messages.AssignResponse(request=req.id, reference=req.reference, task="t1")
    )
    pm.handle_execution_event(
        messages.LostEvent(
            task="t1",
            event="e1",
            started=True,
            last_progress=60,
            effects="IRREVERSIBLE",
            reason="its agent died",
        )
    )

    with pytest.raises(AgentLost, match="its agent died") as lost:
        await asyncio.wait_for(task, timeout=1.0)
    assert (lost.value.started, lost.value.last_progress, lost.value.effects) == (
        True,
        60,
        "IRREVERSIBLE",
    )


@pytest.mark.asyncio
async def test_a_held_child_carries_its_prompt_and_a_denial_raises_denied_error() -> (
    None
):
    """The prompt rides the request; HELD is surfaced, and DENIED ends the call as DeniedError."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)
    prompt = AssignPrompt(
        title="Delegate to Segmenter", description="It segments nuclei."
    )

    async def call() -> None:
        async for _ in _astream_raw(pm, **_call(parent="p1", prompt=prompt)):
            pass

    task = asyncio.create_task(call())
    await _until(lambda: sink.sent)
    req = _last_request(sink)
    assert req.prompt == prompt

    pm.handle_assign_response(
        messages.AssignResponse(request=req.id, reference=req.reference, task="t1")
    )
    pm.handle_execution_event(messages.HeldEvent(task="t1", event="e1", prompt=prompt))
    await asyncio.sleep(0.05)
    assert not task.done(), "a held child keeps its caller waiting"

    pm.handle_execution_event(
        messages.DeniedEvent(task="t1", event="e2", answer="not today")
    )
    with pytest.raises(DeniedError, match="not today") as denied:
        await asyncio.wait_for(task, timeout=1.0)
    assert (denied.value.answer, denied.value.task) == ("not today", "t1")


@pytest.mark.asyncio
async def test_a_held_event_is_surfaced_to_the_caller() -> None:
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)
    seen: list[CallerTaskEvent] = []

    async def run() -> None:
        async for ev in pm.aassign(**_call(parent="p1")):
            seen.append(ev)

    task = asyncio.create_task(run())
    await _until(lambda: sink.sent)
    req = _last_request(sink)
    assert req.prompt is None
    pm.handle_assign_response(
        messages.AssignResponse(request=req.id, reference=req.reference, task="t1")
    )
    pm.handle_execution_event(
        messages.HeldEvent(task="t1", event="e1", prompt=AssignPrompt(title="Run it"))
    )
    pm.handle_execution_event(messages.CompletedEvent(task="t1", event="e2"))
    await asyncio.wait_for(task, timeout=1.0)

    assert [(e.kind, e.message, e.task) for e in seen] == [
        (TaskEventKind.HELD, "Run it", "t1"),
        (TaskEventKind.COMPLETED, None, None),
    ]


@pytest.mark.asyncio
async def test_cancellation_sends_cancel_request() -> None:
    """Cancelling an in-flight aassign sends a best-effort CancelRequest for the task."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    async def consume() -> None:
        async for _ in pm.aassign(**_call()):
            pass

    task = asyncio.create_task(consume())
    await _until(lambda: sink.sent)
    req = _last_request(sink)

    pm.handle_assign_response(
        messages.AssignResponse(request=req.id, reference=req.reference, task="t1")
    )
    # Let the generator reach the queue.get() await before cancelling.
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    cancels = [m for m in sink.sent if isinstance(m, messages.CancelRequest)]
    assert len(cancels) == 1
    assert cancels[0].task == "t1"


@pytest.mark.asyncio
async def test_concurrent_calls_do_not_cross_deliver() -> None:
    """Two simultaneous calls with distinct references/tasks stay isolated."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)
    out_a: list[CallerTaskEvent] = []
    out_b: list[CallerTaskEvent] = []

    async def consume(call: dict, out: list[CallerTaskEvent]) -> None:
        async for ev in pm.aassign(**call):
            out.append(ev)

    ta = asyncio.create_task(consume(_call(reference="ref-a"), out_a))
    tb = asyncio.create_task(consume(_call(reference="ref-b"), out_b))
    await _until(
        lambda: (
            len([m for m in sink.sent if isinstance(m, messages.AssignRequest)]) == 2
        )
    )

    reqs = {m.reference: m for m in sink.sent if isinstance(m, messages.AssignRequest)}
    pm.handle_assign_response(
        messages.AssignResponse(request=reqs["ref-a"].id, reference="ref-a", task="ta")
    )
    pm.handle_assign_response(
        messages.AssignResponse(request=reqs["ref-b"].id, reference="ref-b", task="tb")
    )

    pm.handle_execution_event(
        messages.YieldEvent(task="tb", event="eb", returns={"0": "B"})
    )
    pm.handle_execution_event(
        messages.YieldEvent(task="ta", event="ea", returns={"0": "A"})
    )
    pm.handle_execution_event(messages.CompletedEvent(task="ta", event="ea2"))
    pm.handle_execution_event(messages.CompletedEvent(task="tb", event="eb2"))

    await asyncio.wait_for(asyncio.gather(ta, tb), timeout=1.0)
    assert out_a[0].returns == {"0": "A"}
    assert out_b[0].returns == {"0": "B"}


@pytest.mark.asyncio
async def test_aprobe_fires_a_probe_and_streams_its_events() -> None:
    """A probe is originated and streamed exactly like an assign, keyed by the probe id.

    Probes are ephemeral: zero persistence, no history, no task tree. The backend answers
    with a ``probe`` id rather than a durable ``task`` id, and the event mirrors are keyed
    by that id — which is the only difference the caller sees.
    """
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    out: list[CallerTaskEvent] = []

    async def consume() -> None:
        async for event in pm.aprobe(**_probe_call()):
            out.append(event)

    task = asyncio.create_task(consume())

    await _until(lambda: any(isinstance(m, messages.ProbeRequest) for m in sink.sent))
    request = next(m for m in sink.sent if isinstance(m, messages.ProbeRequest))
    assert request.args == {"x": 1}
    assert request.reference == "ref-1"

    pm.handle_probe_response(messages.ProbeResponse(request=request.id, probe="p-1"))
    pm.handle_execution_event(
        messages.YieldEvent(task="p-1", event="e-1", returns={"0": "ok"})
    )
    pm.handle_execution_event(messages.CompletedEvent(task="p-1", event="e-2"))

    await asyncio.wait_for(task, timeout=1.0)
    assert [e.kind for e in out] == [TaskEventKind.YIELD, TaskEventKind.COMPLETED]
    assert out[0].returns == {"0": "ok"}


@pytest.mark.asyncio
async def test_aprobe_surfaces_a_refusal() -> None:
    """A probe against an action that did not declare allowProbe is refused."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    async def consume() -> None:
        async for _ in pm.aprobe(**_probe_call()):
            pass

    task = asyncio.create_task(consume())
    await _until(lambda: any(isinstance(m, messages.ProbeRequest) for m in sink.sent))
    request = next(m for m in sink.sent if isinstance(m, messages.ProbeRequest))

    pm.handle_probe_response(
        messages.ProbeResponse(request=request.id, error="allow_probe not declared")
    )

    with pytest.raises(AssignException, match="allow_probe"):
        await asyncio.wait_for(task, timeout=1.0)


async def _request_of(
    pm: AgentPostman, sink: MemoryAgentTransport, **kwargs: object
) -> messages.AssignRequest:
    """Start a call, return the AssignRequest it sent, and let it end."""
    before = len(sink.sent)

    async def run() -> None:
        async for _ in pm.aassign(**_call(**kwargs)):
            pass

    task = asyncio.create_task(run())
    await _until(lambda: len(sink.sent) > before)
    req = _last_request(sink)
    pm.handle_assign_response(
        messages.AssignResponse(
            request=req.id, reference=req.reference, task=f"t-{req.id}"
        )
    )
    pm.handle_execution_event(messages.CompletedEvent(task=f"t-{req.id}", event="e"))
    await asyncio.wait_for(task, timeout=1.0)
    return req


@pytest.mark.asyncio
async def test_a_child_call_is_keyed_by_target_args_and_occurrence() -> None:
    """What a resuming workflow finds its child again by: the same on every run."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    first = await _request_of(pm, sink, parent="p", action="a1", args={"x": 1})
    again = await _request_of(pm, sink, parent="p", action="a1", args={"x": 1})
    other_args = await _request_of(pm, sink, parent="p", action="a1", args={"x": 2})
    other_parent = await _request_of(pm, sink, parent="q", action="a1", args={"x": 1})

    target, digest, occurrence = first.call_key.split(":")
    assert (target, occurrence) == ("a1", "1")
    assert again.call_key == f"a1:{digest}:2"
    assert other_args.call_key.split(":")[1] != digest
    assert other_parent.call_key == first.call_key, "occurrences count per parent"

    # A fresh postman (a restarted agent) derives the same keys in the same order.
    replayed = await _request_of(
        AgentPostman(sink), sink, parent="p", action="a1", args={"x": 1}
    )
    assert replayed.call_key == first.call_key


@pytest.mark.asyncio
async def test_an_explicit_call_key_is_kept_and_roots_have_none() -> None:
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    keyed = await _request_of(pm, sink, parent="p", action="a1", call_key="node-3:1")
    root = await _request_of(pm, sink, parent=None, action="a1")

    assert keyed.call_key == "node-3:1"
    assert root.call_key is None


@pytest.mark.asyncio
async def test_a_replayed_event_that_also_arrives_live_is_delivered_once() -> None:
    """A child found again gets its events so far replayed; live ones may overlap."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)
    out: list[CallerTaskEvent] = []

    async def run() -> None:
        async for ev in pm.aassign(**_call(parent="p", action="a1")):
            out.append(ev)

    task = asyncio.create_task(run())
    await _until(lambda: sink.sent)
    req = _last_request(sink)
    pm.handle_assign_response(
        messages.AssignResponse(
            request=req.id, reference=req.reference, task="t1", created=False
        )
    )
    pm.handle_execution_event(
        messages.YieldEvent(task="t1", event="e1", returns={"0": 5})
    )
    pm.handle_execution_event(
        messages.YieldEvent(task="t1", event="e1", returns={"0": 5})
    )
    pm.handle_execution_event(messages.CompletedEvent(task="t1", event="e2"))
    await asyncio.wait_for(task, timeout=1.0)

    assert [e.kind for e in out] == [TaskEventKind.YIELD, TaskEventKind.COMPLETED]


@pytest.mark.asyncio
async def test_a_parent_that_ended_is_forgotten() -> None:
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)
    await _request_of(pm, sink, parent="p", action="a1", args={"x": 1})
    assert pm._occurrences

    pm.forget_parent("p")

    assert pm._occurrences == {}


@pytest.mark.asyncio
async def test_a_finished_call_cancels_nothing_and_a_probe_fails_with_its_connection() -> (
    None
):
    """A stream closed at its last event has nothing left to cancel. And a probe, which the
    backend ends with the connection it was fired on, fails rather than waiting for an end
    that was lost (a call does not: its request and its child's events are kept)."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    async def call() -> list[CallerTaskEvent]:
        return [ev async for ev in pm.aassign(**_call(parent="p", action="a1"))]

    calling = asyncio.create_task(call())
    await _until(lambda: sink.sent)
    req = _last_request(sink)
    pm.handle_assign_response(
        messages.AssignResponse(
            request=req.id, reference=req.reference, task="t1", created=True
        )
    )
    pm.handle_execution_event(messages.CompletedEvent(task="t1", event="e1"))
    assert [e.kind for e in await asyncio.wait_for(calling, timeout=1.0)] == [
        TaskEventKind.COMPLETED
    ]
    assert not [m for m in sink.sent if isinstance(m, messages.CancelRequest)]

    async def probe() -> None:
        async for _ in pm.aprobe(**_probe_call(action="a1")):
            pass

    probing = asyncio.create_task(probe())
    await _until(lambda: any(isinstance(m, messages.ProbeRequest) for m in sink.sent))
    pm.fail_probes()
    with pytest.raises(AssignException, match="a probe is not resumed"):
        await asyncio.wait_for(probing, timeout=1.0)


@pytest.mark.asyncio
async def test_a_call_given_up_before_its_answer_cancels_the_child_the_answer_names() -> (
    None
):
    """The request is kept until the backend has it, so the child is made whatever the
    caller does meanwhile. Nobody waits for it: it is cancelled once its answer says which
    task it is. An answer nobody asked for (a call of an earlier process) is dropped."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)

    async def call() -> None:
        async for _ in pm.aassign(**_call(parent="p", action="a1")):
            pass

    calling = asyncio.create_task(call())
    await _until(lambda: sink.sent)
    req = _last_request(sink)
    calling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling

    pm.handle_assign_response(
        messages.AssignResponse(
            request=req.id, reference=req.reference, task="t9", created=True
        )
    )
    await _until(
        lambda: [m for m in sink.sent if isinstance(m, messages.CancelRequest)]
    )
    assert [m.task for m in sink.sent if isinstance(m, messages.CancelRequest)] == [
        "t9"
    ]

    pm.handle_assign_response(
        messages.AssignResponse(
            request="someone-else", reference="r", task="t10", created=True
        )
    )
    pm.handle_execution_event(messages.CompletedEvent(task="t10", event="e"))
    assert not pm._task_queues and not pm._orphan_by_task, "nothing is kept for nobody"


@pytest.mark.asyncio
async def test_a_caller_asks_about_a_task_it_assigned() -> None:
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)
    asking = asyncio.create_task(pm.ainquire("t1"))
    await _until(
        lambda: [m for m in sink.sent if isinstance(m, messages.InquireRequest)]
    )
    (request,) = [m for m in sink.sent if isinstance(m, messages.InquireRequest)]
    pm.handle_inquire_response(
        messages.InquireResponse(
            request=request.id,
            task="t1",
            status=messages.TaskStatus.RUNNING,
            asked=True,
            step=3,
        )
    )
    answer = await asyncio.wait_for(asking, timeout=1.0)
    assert (answer.status, answer.asked, answer.step) == (
        messages.TaskStatus.RUNNING,
        True,
        3,
    )


@pytest.mark.asyncio
async def test_a_silent_child_is_asked_about_and_the_call_goes_on_waiting() -> None:
    """After ``inquire_after`` seconds without an event the call asks whether the child's
    agent is still on it. The answer changes nothing here: what an agent that lost the task
    leads to (the backend ends it) arrives as the child's own end."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)
    out: list[CallerTaskEvent] = []

    async def call() -> None:
        async for ev in pm.aassign(
            **_call(parent="p", action="a1"), inquire_after=0.02
        ):
            out.append(ev)

    calling = asyncio.create_task(call())
    await _until(lambda: sink.sent)
    req = _last_request(sink)
    pm.handle_assign_response(
        messages.AssignResponse(
            request=req.id, reference=req.reference, task="t1", created=True
        )
    )

    def asked() -> list[messages.InquireRequest]:
        return [m for m in sink.sent if isinstance(m, messages.InquireRequest)]

    await _until(asked, timeout=2.0)
    assert asked()[0].task == "t1"
    pm.handle_inquire_response(
        messages.InquireResponse(
            request=asked()[0].id,
            task="t1",
            status=messages.TaskStatus.RUNNING,
            asked=True,
        )
    )
    assert not calling.done(), "still running: the call waits on"

    pm.handle_execution_event(messages.CompletedEvent(task="t1", event="e1"))
    await asyncio.wait_for(calling, timeout=2.0)
    assert [e.kind for e in out] == [TaskEventKind.COMPLETED]


@pytest.mark.asyncio
async def test_a_resumed_run_is_refused_a_call_its_earlier_run_did_not_make() -> None:
    """Refused before it is sent, and told that the code changed."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink, replay_grace=0.05)
    pm.begin_replay("7", ["recorded:1"], code_changed=True)

    with pytest.raises(
        NonDeterministicWorkflow, match="'other:1'.*recorded:1.*code changed"
    ):
        async for _ in pm.aassign(**_call(parent="7", call_key="other:1")):
            pass

    assert sink.sent == []
    assert pm.unclaimed_calls("7") == ["recorded:1"]


@pytest.mark.asyncio
async def test_a_resumed_workflow_makes_an_object_again_that_died_with_its_agent() -> (
    None
):
    """What it did about the lost object is recorded too: a second resume repeats nothing."""
    children: dict[str, list[messages.ExecutionEvent]] = {}
    alive: set[str] = set()
    ran: list[str] = []

    def run(
        task: str, request: messages.AssignRequest
    ) -> list[messages.ExecutionEvent]:
        """What the agent keeping the frames does with a call it never had."""
        ran.append(str(request.method))
        if request.method == "capture":
            frame = f"frame-{len(ran)}"
            alive.add(frame)
            returns: dict[str, object] = {"return0": frame}
        elif (request.args or {})["frame"] in alive:
            returns = {"return0": 7}
        else:
            error = "The object is gone"
            return [
                messages.FailedEvent(
                    task=task, event=f"{task}-1", error=error, code="OBJECT_GONE"
                )
            ]
        return [
            messages.YieldEvent(task=task, event=f"{task}-1", returns=returns),
            messages.CompletedEvent(task=task, event=f"{task}-2"),
        ]

    class Server(MemoryAgentTransport):
        """Finds a child by its call key, and sends what it recorded of it."""

        async def asend(self, message: messages.FromAgentMessage) -> None:
            await super().asend(message)
            if not isinstance(message, messages.AssignRequest):
                return
            key = str(message.call_key)
            created = key not in children
            task = f"t{len(children) + 1}" if created else children[key][0].task
            if created:
                children[key] = run(task, message)
            postman.handle_assign_response(
                messages.AssignResponse(
                    request=message.id,
                    reference=str(message.reference),
                    task=task,
                    created=created,
                )
            )
            for event in children[key]:
                postman.handle_execution_event(event)

    async def call(method: str, **args: object) -> object:
        stream = _astream_raw(
            postman, args=args, parent="7", dependency="scope", method=method
        )
        return [returns async for returns in stream][0]["return0"]

    async def workflow() -> object:
        frame = await call("capture")
        try:
            return await call("count", frame=frame)
        except ObjectGone:
            return await call("count", frame=await call("capture"))

    postman = AgentPostman(Server())
    await call("capture")  # as far as its first run got
    alive.clear()  # the agent keeping the frame goes down, and the workflow with it

    postman = AgentPostman(Server(), replay_grace=0.05)
    postman.begin_replay("7", list(children))
    assert await asyncio.wait_for(workflow(), timeout=2.0) == 7
    assert ran == ["capture", "count", "capture", "count"]

    postman = AgentPostman(Server(), replay_grace=0.05)
    postman.begin_replay("7", list(children))
    assert await asyncio.wait_for(workflow(), timeout=2.0) == 7
    assert len(ran) == 4 and postman.unclaimed_calls("7") == []


@pytest.mark.asyncio
async def test_a_new_call_waits_for_a_concurrent_branch_to_make_the_recorded_one() -> (
    None
):
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink, replay_grace=5)
    pm.begin_replay("7", ["recorded:1"])

    async def call(key: str) -> None:
        async for _ in pm.aassign(**_call(parent="7", call_key=key, reference=key)):
            pass

    new = asyncio.create_task(call("new:1"))
    await asyncio.sleep(0.05)
    assert sink.sent == [], "held back while a recorded call is outstanding"

    recorded = asyncio.create_task(call("recorded:1"))
    await _until(lambda: len(sink.sent) == 2)

    requests = sink.of_type(messages.AssignRequest)
    assert len(requests) == len(sink.sent)
    assert [m.call_key for m in requests] == ["recorded:1", "new:1"]
    assert pm.unclaimed_calls("7") == []
    for task in (new, recorded):
        task.cancel()
    await asyncio.gather(new, recorded, return_exceptions=True)


@pytest.mark.asyncio
async def test_identical_calls_are_keyed_in_the_order_they_were_made() -> None:
    """Not the order their arguments finished serializing in: the second gets there first."""
    sink = MemoryAgentTransport()
    pm = AgentPostman(sink)
    first, second = pm.reserve_call("7"), pm.reserve_call("7")

    async def call(ticket: int, reference: str) -> None:
        async for _ in pm.aassign(
            **_call(parent="7", action="a", ticket=ticket, reference=reference)
        ):
            pass

    late = asyncio.create_task(call(second, "second"))
    await asyncio.sleep(0.05)
    assert sink.sent == [], "waits for the call made before it"

    early = asyncio.create_task(call(first, "first"))
    await _until(lambda: len(sink.sent) == 2)

    requests = sink.of_type(messages.AssignRequest)
    assert len(requests) == len(sink.sent)
    occurrence = {m.reference: str(m.call_key).rsplit(":", 1)[1] for m in requests}
    assert occurrence == {"first": "1", "second": "2"}
    for task in (late, early):
        task.cancel()
    await asyncio.gather(late, early, return_exceptions=True)
