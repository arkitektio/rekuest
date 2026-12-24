# Examples: two small labs

Both are simulated, so you need no hardware, only an Arkitekt deployment to log in to. Every
file is one program. The comments that start with "Why" say what a line is there for; this
page collects the reasons that go beyond one line.

| Lab | What it does | What it shows |
|---|---|---|
| [`well_screen/`](well_screen) | Images the wells of a plate and counts the nuclei in each | images between apps, locks, live state, parallel analysis |
| [`normalise_od/`](normalise_od) | Dilutes cultures until they have the same optical density | steps that cannot be undone, lost steps, scripts that are safe to run twice |

## Running them

Start each app in a terminal of its own, then the script. The well screen also needs mikro,
which stores the images.

```bash
uv run --script examples/well_screen/microscope.py
uv run --script examples/well_screen/nuclei.py
uv run --script examples/well_screen/screen.py
uv run --script examples/well_screen/run_screen.py
```

```bash
uv run --script examples/normalise_od/liquid_handler.py
uv run --script examples/normalise_od/normalise.py
uv run --script examples/normalise_od/run_normalise.py PLATE-17
```

You can also start `Screen Wells` and `Normalise Od` from Orkestrator instead of the script.

## Why it is built this way

### Why three apps and not one program?

The microscope's code has to run at the microscope, the analysis where there is a good
computer, and the protocol changes more often than either. As separate apps, each can be
restarted, updated or replaced without the others. The microscope can also be used by hand,
or by a protocol nobody has thought of yet.

### Why does the image go through mikro?

The app that counts may run on another machine, so it cannot see the microscope's memory.
`snap` stores the image and returns a reference to it; whoever needs the pixels loads them.
You also still have the image when you doubt a count.

### Why is the stage position a state?

An action is something you ask for. A position is something you want to *see*: in
Orkestrator, in another app, at any time. A state is sent whenever it changes, so there is no
`get_position` that everybody has to keep calling.

`read_od` is an action although it only reads, because it makes the robot do something. What
the robot already knows is in its state.

### Why locks, in the action and in the workflow?

`locks=["motion"]` on an action keeps two actions from using the stage at the same time. That
is not enough for a workflow: between `move_to_well` and `snap`, somebody else could move the
stage, and you would have an image of the wrong well. `async with microscope.motion:` keeps
the stage for both steps.

The screen lets go of it after every well, so another user waits for one well, not for the
whole plate.

### Why does one stop on a lost connection, and the other not?

Ask what is safer when nobody can press stop any more. For a moving stage it is stopping, so
`move_to_well` has `CancelOnDisconnect`. For a pipette halfway through a well it is finishing,
because half a volume is worse than a full one. Finishing is the default.

### Why must I pick the microscope, but not the analysis?

A count is the same on every computer, so `Nuclei` is `auto_resolvable`. The apps that are
online when the screen starts are used, and each count goes to one of them, picked at random.

Your plate, however, is on one particular microscope. `Microscope` is not `auto_resolvable`, so
the screen does not start until somebody says which one: `bind={"microscope": ...}`.

### Why are some steps repeated when an app dies, and others not?

Because only some may be. Counting or reading twice does no harm, so the workflow says
`on_lost="RESTART"` for them. Adding medium twice ruins the well, so `add_medium` says
nothing, and a lost step is reported as `AgentLost`.

The robot declares `effects=IRREVERSIBLE`, but that only informs. Whether a repeat is fine
depends on what the step is for, so the workflow's author decides.

### Why measure again after a lost step?

When a robot is lost while it dispenses, nobody knows whether the medium went in. The
workflow does not guess: it reads the well again and adds only what is still missing. A
protocol that measures, acts and measures again needs no special recovery.

The robot has to be back for that reading. If it is not, the reading is refused and the run
fails. (The simulated robot also forgets its plate when it restarts. A real plate stays.)

### Why is the protocol a workflow?

Only a workflow may call other apps, because it can be resumed. If its process dies after 40
wells and is started again, it runs from the top, but the calls that finished return what they
returned the first time. It goes on at well 41 and nothing is imaged twice.
[Workflows](../docs/workflows.md) has the details.

### Why do the scripts say `policy=TaskPolicy.AUTO`?

It lets the workflow's steps run without a person approving each one, which a script needs
when nobody is watching. While you try out a new protocol on real samples, you may want
exactly the opposite: leave it away and approve the steps in Orkestrator.

### Why does the script not just check the deck first?

Between looking and loading, somebody else could put a plate there. `state_requires` sends the
condition with the call, and the robot checks it right before it would start.

### Why the `reference`?

So that starting the script twice does not dilute the plate twice. The second call finds the
first one and returns its result. That is also true if the first one failed: to really run it
again, use another reference.

## Going on

- [Calling actions](../docs/calling.md): every option of a call, with an example
- [Agent dependencies](../docs/agent-dependencies.md): more on protocols like `Microscope`
- [Disconnect policy](../docs/disconnect-policy.md): what happens when the connection drops
