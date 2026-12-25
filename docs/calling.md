# Calling actions

Start here if you want to use an action somebody else's app offers. For offering your own,
see the [README](../README.md#offering-actions).

There are three ways to call, depending on where your code runs:

| You are in… | Call with | What you get back |
|---|---|---|
| a script or notebook | `rekuest.call(action, ...)` | references, fetched with `.to(...)` |
| a workflow, and you know the app you need | a method of an `@app.declare` protocol | typed objects |
| a workflow, and the action is chosen at run time | `task.call(action, ...)` | references, fetched with `.to(...)` |

Each blocking method has an async twin: `call` / `acall`, `iterate` / `aiterate`.

To see it all in use, run one of the [example labs](../examples/README.md).

## Your first call

Say an app is running that offers this action:

```python
@app.action
def double(x: int) -> int:
    """Double"""
    return x * 2
```

From another file, connect a `RekuestCaller` and call it:

```python
from arkitekt import connect
from rekuest.client.client import RekuestCaller

with connect(RekuestCaller) as rekuest:
    found = rekuest.search_actions(search="Double")
    double = rekuest.find(found[0].value)

    print(rekuest.call(double, x=21))  # 42
```

`Rekuest`, without `Caller`, only looks things up: it has no `call`.

In a notebook, stay connected instead of using `with`:

```python
rekuest = connect(RekuestCaller).enter()
```

## What to call

The first argument is the action. It can be:

```python
rekuest.call("42", x=21)  # an action id
rekuest.call(rekuest.find("42"), x=21)  # an action you fetched
rekuest.call(implementation, x=21)  # one agent's implementation of an action
rekuest.call(double, x=21)  # a function registered on the app you are connected as
```

Name an **action** and the server picks the least busy online agent that offers it ([or
another way](#choosing-among-several-balance)). Name an **implementation** and it runs on that
implementation's agent.

## Passing arguments

Pass the action's arguments by name, or by position in the order it declares them.
Leave out what is optional or has a default:

```python
rekuest.call(blur, image, sigma=2.0)
```

| The action takes | You pass |
|---|---|
| a number, string, bool, date | the value |
| a list or dict | a list or dict |
| a model | a dict of its fields, or an object with them |
| an enum | the member, or its name as a string |
| a structure (an image, a dataset) | the object, its id, or a `Ref` |

The [call options](#call-options) are keywords of the same call. If an action has an
argument with the name of one (`policy`, say), pass that argument by position.

## Using the result

Numbers, strings, lists and dicts come back as they are, a model as a dict. An action with
several returns gives a tuple.

A structure comes back as a `Ref`: its identifier and id, with nothing fetched yet. Say what
you expect to fetch it. That takes the service it lives in, so connect both clients:

```python
from arkitekt import connect
from mikro import Mikro
from mikro.api.schema import ArrayDataset
from rekuest import to
from rekuest.client.client import RekuestCaller

with connect(RekuestCaller, Mikro) as (rekuest, mikro):
    blurred = rekuest.call(blur, "17").to(ArrayDataset)
    tiles = to(rekuest.call(split, blurred), list[ArrayDataset])
```

To hand a result to the next call, skip the fetch: a `Ref` is a valid argument.

```python
rekuest.call(segment, rekuest.call(blur, "17"))
```

## Streaming

A generator action yields several values. `iterate` gives you each one as it arrives;
`call` runs it to the end and returns only the last:

```python
for step in rekuest.iterate(count, to=3):
    print(step)
```

Leaving the loop early cancels the task. When you `break` out of an `aiterate`, close it, so
that the cancel goes out at once and not when Python collects the stream:

```python
from contextlib import aclosing

async with aclosing(rekuest.aiterate(count, to=1000)) as steps:
    async for step in steps:
        if step > 10:
            break
```

## Several calls at once

```python
import asyncio

results = await asyncio.gather(*[rekuest.acall(double, x=n) for n in range(4)])
```

## Calling from a workflow

Only an `@app.workflow` may call other actions. A plain `@app.action` that tries raises
`NotAWorkflowError`.

**If you know the app you need, declare it.** Calls are typed and return real objects:

```python
from typing import Protocol

from arkitekt import App, run

app = App("quadruple", "0.1.0")


@app.declare(app="measure", auto_resolvable=True, min=1)
class Measure(Protocol):
    def double(self, x: int) -> int:
        """Double"""
        ...


@app.workflow
def quadruple(measure: Measure, x: int) -> int:
    """Quadruple"""
    return measure.double(x=measure.double(x=x))


if __name__ == "__main__":
    run(app)
```

See [Agent dependencies](./agent-dependencies.md). How these calls are treated is said once,
on the method, with [`@policy`](#when-the-agent-dies-on_lost-max_resumes).

**If the action is only known at run time**, set `dynamic_calls=True`. Look the action up
with the client, then call it through the *task*:

```python
from arkitekt import App, Task
from rekuest.client.client import Rekuest

app = App("orchestrate", "0.1.0")


@app.workflow(dynamic_calls=True)
async def double_twice(x: int, action_id: str, task: Task, rekuest: Rekuest) -> int:
    """Double Twice"""
    action = await rekuest.aresolve(action_id)
    once = await task.acall(action, x=x)
    return await task.acall(action, x=once)
```

Calling through the task makes the call its *child*: it shows up under the workflow, is
approved with it and is found again when the workflow [resumes](./workflows.md#resume).
`rekuest.call` starts a new top-level task (a *root*), so inside a task it raises
`RootOnlyCallError`.

## Call options

All are optional keywords, and most calls need none.

| Option | Default | What it does |
|---|---|---|
| [`on_agent`](#choosing-the-agent-on_agent) | the least busy online one | The agent to run on: its id, or a fetched agent. |
| [`balance`](#choosing-among-several-balance) | `LEAST_BUSY` | How the server picks when several agents could run it. |
| [`bind`](#choosing-what-a-workflow-uses-bind) ¹ | resolved, if `auto_resolvable` | The agents a workflow's dependencies use. |
| [`policy`](#running-unattended-policy) ¹ | `ASK` | Whether a person approves the calls the task makes. |
| [`prompt`](#saying-why-prompt) ² | none | What that person is told about why. |
| [`state_requires`](#checking-the-agents-state-first-state_requires) | nothing | What the agent's state must hold, or nothing runs. |
| [`on_lost`](#when-the-agent-dies-on_lost-max_resumes) | resume a workflow, else fail | What happens if the agent dies while the task runs. |
| `max_resumes` | 3 | How often it may be sent again after that. |
| [`cancel_timeout`](#cancelling-cancel_timeout-escalate_to_interrupt) | 5 s | How long a cancelled call waits for the task to end. |
| `escalate_to_interrupt` | `False` | Interrupt the task if it has not ended by then. |
| [`ephemeral`](#previews-ephemeral) | `False` | Drop the task's record a while after it ended. |
| [`reference`](#not-starting-it-twice-reference) | a new one | Your name for this call: asking again finds the same task. |
| `inquire_after` | 30 s | After this much silence, ask the agent if it is still on it. `0` never asks. |
| `capture` | `False` | Put what the action prints into the task's log. The agent starts no other task meanwhile. |
| `hooks` | none | Actions the server starts along with the task (`HookKind.INIT`). |
| `call_key` ² | derived | Tells two identical concurrent calls apart when a workflow [resumes](./workflows.md#resume). |

¹ only on `rekuest.call`, ² only on `task.call`.

### Choosing the agent: `on_agent`

A microscope action has to run on *your* microscope, not on any that is online:

```python
scope = rekuest.get_agent_by_identifiers(app="microscope")
rekuest.call(snap, exposure_ms=10, on_agent=scope)
rekuest.call(snap, exposure_ms=10, on_agent="7")  # by id
```

An action that uses its agent's state always needs one, and raises `StatefulNeedsAgent`
without. An implementation already names its agent, so giving both is a `ValueError`.

### Choosing among several: `balance`

When it does not matter which agent runs it, say how the server is to pick one:

| `balance` | Picks | Use it when |
|---|---|---|
| `"LEAST_BUSY"` | the agent with the fewest open tasks | calls take differently long (the default) |
| `"ROUND_ROBIN"` | the one that was given this action longest ago | every machine should get its share, e.g. to wear them evenly |
| `"RANDOM"` | any | you want no pattern, e.g. to compare machines |

```python
rekuest.call(count_cells, image, balance="ROUND_ROBIN")
```

An open task counts the same whether it is quick or slow. A workflow says it for its own
calls, on the method of the protocol:

```python
@app.declare(app="cell-counter", auto_resolvable=True)
class Counter(Protocol):
    @policy(balance="ROUND_ROBIN")
    def count_cells(self, image: Image) -> int:
        """Count Cells"""
        ...
```

### Choosing what a workflow uses: `bind`

The server finds the agents for a dependency declared `auto_resolvable=True`
([how](./agent-dependencies.md#how-agents-are-found)). For any other
that is not optional you have to say which, with `bind`, by the name of the workflow's
parameter. You can pin an `auto_resolvable` one the same way:

```python
rekuest.call(image_slide, bind={"microscope": scope})
rekuest.call(load_racks, bind={"racks": [rack_a, rack_b]})  # a dependency on several
```

A robot that carries something, a thing, or an agent whose slots the workflow uses is always
[yours to choose](./agent-dependencies.md#when-a-person-has-to-choose).

If the agent names its slots differently from the workflow, map them with `Bind`:

```python
from rekuest import Bind

rekuest.call(load, bind={"bench": Bind(bench, slots={"left": "tray_a"})})
```

The same goes for its actions and their arguments. Here the workflow calls
`microscope.acquire(exposure=20)`, and this microscope calls it `snap(exposure_ms=20)`:

```python
other_scope = Bind(
    scope,
    actions={"acquire": "snap"},
    args={"acquire": {"exposure": "exposure_ms"}},
)
rekuest.call(image_slide, bind={"microscope": other_scope})
```

Only the name changes, the value goes over as it is. Make sure both mean the same unit.

### Running unattended: `policy`

When a workflow calls other apps, each of those calls waits until a person approves it. In a
script nobody is there to do so, and the call seems to hang. `AUTO` lets them run:

```python
from arkitekt_runtime.types import TaskPolicy

rekuest.call(process_slides, slides=slides, policy=TaskPolicy.AUTO)
```

It is chosen for the whole run, where it starts: children take it from their parent.

### Saying why: `prompt`

```python
from arkitekt import AssignPrompt

await task.acall(
    dispense,
    volume_ul=50,
    prompt=AssignPrompt(
        title="Dispense 50 µl into B3",
        description="The well was empty in the last image.",
    ),
)
```

If the person says no, the call raises `DeniedError` and nothing ran.

### Checking the agent's state first: `state_requires`

```python
from arkitekt import DescriptorOperator, StatePreconditionFailed, StateRequirement

idle = StateRequirement(
    state="stage",  # the state's name on the agent
    path="/busy",  # where in it to look
    operator=DescriptorOperator.EQUALS,
    value=False,
)

try:
    rekuest.call(move, x=100, on_agent=scope, state_requires=[idle])
except StatePreconditionFailed:
    print("The stage is busy; nothing moved.")
```

The agent checks just before it runs the action, so this is safer than reading the state
yourself and then calling.

### When the agent dies: `on_lost`, `max_resumes`

| `on_lost` | For | What happens |
|---|---|---|
| not set | any | a workflow resumes, anything else ends lost |
| `"FAIL"` | any | it ends lost, and the call raises `AgentLost` |
| `"RESUME"` | workflows | it goes on from what it recorded |
| `"RESTART"` | anything else | it runs again from the start |

```python
rekuest.call(count_cells, image, on_lost="RESTART", max_resumes=1)
```

Choose `RESTART` only if running the action twice is fine: counting cells is, dispensing is
not. The action's `effects` tell you what its author thinks, but nothing checks them.

For a declared dependency, say it on the method. `@policy` takes `on_lost`, `max_resumes` and
`inquire_after`:

```python
from arkitekt import policy


@app.declare(app="analyzer")
class Analyzer(Protocol):
    @policy(on_lost="RESTART", max_resumes=1, inquire_after="10s")
    def count_cells(self, image: Image) -> int: ...
```

### Cancelling: `cancel_timeout`, `escalate_to_interrupt`

Cancelling the call cancels the task. This gives the action a minute, then stops waiting:

```python
async with asyncio.timeout(60):
    await rekuest.acall(scan, cancel_timeout=10, escalate_to_interrupt=True)
```

A cancel asks the task to stop. If it has not after `cancel_timeout`, an interrupt forces it,
if you asked for that.

### Previews: `ephemeral`

For calls whose history nobody will look for, such as a preview while a slider moves:

```python
rekuest.call(threshold, image, level=0.4, ephemeral=True)
```

The server drops the task and everything it called, a day after it ended unless the server
is set up otherwise. A structure it *returned* keeps its record; other data it made does not.

### Not starting it twice: `reference`

Give a call a name of your own, and making the same call again finds the first task instead of
starting another. That helps a script that may be run twice:

```python
rekuest.call(process, plate="P-17", reference="process-P-17")
```

It is found among the calls of the same app and user. The same name with another action or
other arguments is refused.

## When a call fails

| Exception | What happened | Did it run? |
|---|---|---|
| `ErrorCallError` | the action raised an error | yes |
| `CriticalCallError` | it ended badly, or somebody cancelled it | maybe |
| `AgentLost` | its agent died; the outcome is unknown | see `.started` |
| `StatePreconditionFailed` | `state_requires` did not hold | no |
| `DeniedError` | a person refused it | no |
| `ObjectGone` | an in-memory object you passed no longer exists | no |
| `MemoryFull` | its result did not fit in the app's memory | yes |
| `StatefulNeedsAgent` | the action needs `on_agent` | no |
| `PostmanException` | the server refused the call, or the connection was closed | maybe |

```python
from arkitekt import AgentLost
from arkitekt_spec.declare.errors import ErrorCallError

try:
    result = rekuest.call(double, x=21)
except AgentLost as lost:
    if not lost.started:  # never picked up: safe to call again
        result = rekuest.call(double, x=21)
    else:
        raise
except ErrorCallError as error:
    print("The action failed:", error)
```

`StatePreconditionFailed`, `ObjectGone` and `MemoryFull` are `ErrorCallError`s, so catch them
first. For a lost step inside a workflow, see [Workflows](./workflows.md#handling-a-lost-step).

## From the command line

To try an action without writing a script:

```bash
arkitekt call remote double -a x=21            # one of the app's in this folder
arkitekt call remote <action-hash> -a x=21     # any action on the server
arkitekt call remote snap -a exposure_ms=10 --agent 7
```
