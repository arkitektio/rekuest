# /// script
# requires-python = ">=3.11"
# dependencies = ["arkitekt[rekuest,mikro]>=19"]
# ///
"""The screen: image every well, count the nuclei in each.

Run:  uv run --script examples/well_screen/screen.py

It drives no hardware and analyses nothing itself. It says what it needs of the other two
apps, and in which order things happen.
"""

import asyncio
from typing import Protocol

from arkitekt import App, Lock, Task, policy, run
from mikro.arkitekt.specs import SingleChannelImage

app = App("demo-screen", "0.1.0")


# Why a protocol: the screen never imports the microscope's code. Any app that offers these
# actions would do, and a call with a wrong argument shows up in your editor.
# Why not `auto_resolvable`: your plate is on one microscope. Whoever starts the screen
# has to say which.
@app.declare(app="demo-microscope", min=1, max=1)
class Microscope(Protocol):
    """What the screen needs of a microscope."""

    motion: Lock

    async def move_to_well(self, well: str) -> None:
        """Move To Well"""
        ...

    # Why the default is repeated: it makes the argument optional, as it is over there.
    async def snap(self, exposure_ms: float = 50.0) -> SingleChannelImage:
        """Snap"""
        ...


# Why `auto_resolvable` here: a count is the same on any machine. Every one that is online
# when the screen starts is used, and each count goes to the least busy of them.
@app.declare(app="demo-nuclei", auto_resolvable=True, min=1)
class Nuclei(Protocol):
    """What the screen needs of an analysis app."""

    # Why RESTART: counting changes nothing, so if its computer dies, just count again.
    # `move_to_well` and `snap` do not say this: there, somebody should look first.
    @policy(on_lost="RESTART", max_resumes=2)
    async def count_nuclei(self, image: SingleChannelImage) -> int:
        """Count Nuclei"""
        ...


@app.model
class WellCount:
    """What was found in one well, and the image it was found in."""

    well: str
    nuclei: int
    image: SingleChannelImage


# Why a workflow: only a workflow may call other apps. If this process dies after 40 wells
# and is started again, it goes on at well 41: the finished calls return what they returned.
@app.workflow
async def screen_wells(
    microscope: Microscope,
    nuclei: Nuclei,
    wells: list[str],
    exposure_ms: float = 50.0,
    *,
    task: Task,
) -> list[WellCount]:
    """Screen Wells"""
    images: list[SingleChannelImage] = []
    for number, well in enumerate(wells):
        await task.aprogress(number * 90 // len(wells), f"Imaging {well}")
        # Why the lock: `move_to_well` and `snap` each take it, but in between somebody
        # else could move the stage, and this would image the wrong well.
        async with microscope.motion:
            await microscope.move_to_well(well)
            images.append(await microscope.snap(exposure_ms=exposure_ms))

    # Why all at once: there is one stage, but `count_nuclei` runs in parallel, maybe on
    # several computers.
    await task.aprogress(90, "Counting")
    counts = await asyncio.gather(*[nuclei.count_nuclei(image) for image in images])
    return [
        WellCount(well=well, nuclei=count, image=image)
        for well, count, image in zip(wells, counts, images, strict=True)
    ]


if __name__ == "__main__":
    run(app)
