# /// script
# requires-python = ">=3.11"
# dependencies = ["arkitekt[rekuest]>=19"]
# ///
"""Dilute cultures to the same optical density, measuring instead of trusting.

Run:  uv run --script examples/normalise_od/normalise.py

It measures, adds what is missing and measures again. That also answers what to do when
the robot dies while it dispenses: nobody knows how much went in, so look.
"""

from typing import Protocol

from arkitekt import AgentLost, App, Task, policy, run

app = App("demo-normalise-od", "0.1.0")

TOLERANCE = 0.05  # done within 5 % of the target
MAX_ROUNDS = 4


# Why not `auto_resolvable`: the plate stands on one robot.
@app.declare(app="demo-liquid-handler", min=1, max=1)
class LiquidHandler(Protocol):
    """What the workflow needs of a robot."""

    # Why nothing about being lost: by default a lost step is reported here, not repeated.
    # Repeating it could add the medium twice.
    def add_medium(self, barcode: str, well: str, volume_ul: float) -> None:
        """Add Medium"""
        ...

    # Why RESTART here: a second reading does no harm.
    @policy(on_lost="RESTART")
    def read_od(self, barcode: str, well: str) -> float:
        """Read OD"""
        ...


# Why not `async`, unlike the screen: one robot does one thing at a time, so there is
# nothing to do in parallel, and plain code is easier to read.
@app.workflow
def normalise_od(
    handler: LiquidHandler,
    barcode: str,
    wells: list[str],
    target_od: float = 0.1,
    culture_ul: float = 50.0,
    *,
    task: Task,
) -> list[float]:
    """Normalise OD"""
    final = []
    for number, well in enumerate(wells):
        task.progress(number * 100 // len(wells), f"Diluting {well}")
        final.append(dilute(handler, barcode, well, target_od, culture_ul, task))
    return final


def dilute(
    handler: LiquidHandler,
    barcode: str,
    well: str,
    target_od: float,
    culture_ul: float,
    task: Task,
) -> float:
    """Bring one well to the target, and return the OD it ended at."""
    od = handler.read_od(barcode, well)
    # Diluting does not change how many cells there are, only how much liquid they are in.
    cells = od * culture_ul
    for _ in range(MAX_ROUNDS):
        if is_done(od, target_od):
            break
        missing_ul = cells / target_od - cells / od
        try:
            handler.add_medium(barcode, well, missing_ul)
        except AgentLost as lost:
            # Why not simply again: maybe all of it went in, maybe none. The next reading
            # tells, and the next round adds only what is still missing.
            task.log(f"Lost while adding to {well} (started: {lost.started})")
        od = handler.read_od(barcode, well)
    if not is_done(od, target_od):
        raise RuntimeError(f"{well} is still at OD {od:.3f} after {MAX_ROUNDS} rounds.")
    return od


def is_done(od: float, target_od: float) -> bool:
    """Whether it is diluted enough. Too thin counts too: nothing can be taken out again."""
    return od <= target_od * (1 + TOLERANCE)


if __name__ == "__main__":
    run(app)
