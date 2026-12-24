# rekuest

[![codecov](https://codecov.io/gh/arkitektio/rekuest/graph/badge.svg?token=xzxX2AQPmS)](https://codecov.io/gh/arkitektio/rekuest)
[![PyPI version](https://badge.fury.io/py/rekuest.svg)](https://pypi.org/project/rekuest/)
[![PyPI pyversions](https://img.shields.io/pypi/pyversions/rekuest.svg)](https://pypi.python.org/pypi/rekuest/)

**The distributed runtime for [Arkitekt](https://arkitekt.live) apps.**

An Arkitekt app is a declaration: the actions, states and hooks it offers. The
declaration itself is [arkitekt-spec](https://github.com/arkitektio/arkitekt-spec)'s,
and executing it locally is [arkitekt-runtime](https://github.com/arkitektio/arkitekt-runtime)'s.
rekuest adds what running it *distributed* takes:

- an **agent** that registers the declaration with a rekuest server over a websocket,
  is assigned tasks, and reports their progress, logs and results back;
- the **caller** through which one app's actions call other apps' actions via the server;
- **`Rekuest`**, the client for the server, which finds actions and implementations, and
  **`RekuestCaller`**, which also calls them.

You rarely import rekuest yourself. `run(app)` in [arkitekt](https://github.com/arkitektio/arkitekt)
uses it, and the names an app is written with (`App`, `Task`, the `Annotated` markers,
the policies) come from `arkitekt`.

## Install

```bash
pip install "arkitekt[rekuest]"   # what an app needs to run(app)
pip install rekuest               # just the runtime and client
```

The optional extras are `units` (physical-quantity ports, via kanne) and `types`
(`annotated-types` constraints). rekuest requires Python 3.11+.

## Offering actions

Declare the app with arkitekt and run it. `run` connects it through rekuest's provider,
which builds the agent and keeps it offering the app's actions until you stop it:

```python
from arkitekt import App, Task, run

app = App("measure", "0.1.0")


@app.action
def double(x: int, task: Task) -> int:
    """Double

    Doubles a number.
    """
    task.log(f"doubling {x}")
    return x * 2


if __name__ == "__main__":
    run(app)
```

An app can also name the provider explicitly: `App(..., provider=rekuest_provider)`
with `from rekuest.arkitekt import rekuest_provider`.

## Calling actions

From a script, connect a `RekuestCaller`, find the action and call it:

```python
from arkitekt import connect
from rekuest.client.client import RekuestCaller

with connect(RekuestCaller) as rekuest:
    found = rekuest.search_actions(search="Double")
    print(rekuest.call(found[0].value, x=21))  # 42
```

**[Calling actions](docs/calling.md)** walks through it: arguments, results, streaming,
errors, and every call option with an example. The ones you are likely to need first:

```python
from arkitekt_runtime.types import TaskPolicy

rekuest.call(snap, on_agent=scope)  # on this microscope, not any that is online
rekuest.call(process_slides, policy=TaskPolicy.AUTO)  # approve nothing by hand
rekuest.call(count_cells, image, on_lost="RESTART")  # run it again if its agent dies
```

The action is found at run time, so the call is untyped: a structure comes back as a
`rekuest.Ref` (its identifier and id), a model as a dict, an enum as its value. Say what you
expect and it is fetched:

```python
from rekuest import to

blurred = rekuest.call(blur, image).to(Image)  # a Ref, expanded as an Image
masks = to(rekuest.call(segment, image), list[Mask])
```

`Ref.to` expands through the clients of the app the call was made in, or the ones you
pass (`ref.to(Image, mikro)`). An argument can be an id, a `Ref` or the object itself.

Only a **workflow** may call other actions. A call made inside one is a *child* of the
task it runs in, so it goes through the task: resolve the target with the client, then
call it on the task. A workflow says with `dynamic_calls=True` that it calls actions it only
finds at run time. A plain `@app.action` that calls raises `NotAWorkflowError`, and
`rekuest.acall` inside a task raises `RootOnlyCallError`:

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

`task.call` returns references the same way. Usually a workflow names what it needs of
another app as a protocol instead (`@app.declare`, see
[Agent dependencies](docs/agent-dependencies.md)) and calls its methods: those calls are
typed, and return the objects the protocol declares. A method annotated as a generator
streams the other action's yields.

Actions, implementations, shortcuts, test cases, test results and task events travel
between actions by id (`@rekuest/action`, `@rekuest/implementation`, …), so an action
can take and return them directly (an untyped call returns them as `Ref`s).

## When an agent dies

Nothing is re-run behind your back.

- **A plain task** whose agent dies mid-run ends **LOST**: not failed, its fate unknown.
  `rekuest.call` raises `AgentLost` with what is known (`started`, `last_progress`, and the
  action's `effects`), and whoever called decides. Work that was never picked up is simply
  delivered again.
- **A workflow** is **resumed**: it runs again from the top, but the calls it already made
  return their recorded results, and `task.now()`, `task.random()`, `task.sleep()` and
  `task.record(fn)` return their recorded values. Inside it, a lost step raises `AgentLost`,
  and `task.retry`, `task.hold` and `task.guard` cover the usual answers.

`effects=` on an action (`NONE`, `REPEATABLE`, `UNKNOWN`, `IRREVERSIBLE`) says what running it
again would do. It is information for whoever decides, never a rule the server acts on.
See [Workflows](docs/workflows.md).

## Package layout

| Module | What it is |
| --- | --- |
| `rekuest.arkitekt` | The agent provider (`rekuest_provider`) |
| `rekuest.structures` | The `@rekuest/*` structures |
| `rekuest.agents` | The agent, its websocket transport and caller |
| `rekuest.client` | `Rekuest`, the GraphQL client, and `RekuestCaller`, which also calls |
| `rekuest.api.schema` | The generated GraphQL operations and types |
| `rekuest.protocol` | The wire protocol the agent speaks with the server |

## Guides

- [Calling actions](docs/calling.md) — your first call, and every call option with an example
- [Examples](examples/README.md) — two small simulated labs to run, and why they are built that way
- [Workflows](docs/workflows.md) — calling other actions, and what happens when an agent dies
- [Agent dependencies](docs/agent-dependencies.md) — declare the actions and states an app depends on
- [Disconnect policy](docs/disconnect-policy.md) — what happens to in-flight work when the agent loses its connection
- [The agent journal](docs/journal.md) — the ordered, persisted record of everything an agent reports

## Development

```bash
uv sync                       # install dependencies
pytest -m "not integration"   # fast unit tests
pytest -m integration         # full integration tests (require Docker)
```

Integration tests spin up the rekuest stack with Docker Compose and exercise real
calls against it; see `tests/conftest.py`.

## Learn more

- 📚 [arkitekt.live](https://arkitekt.live)
- 🐙 [github.com/arkitektio/rekuest](https://github.com/arkitektio/rekuest)

## License

GPL-3.0-or-later
