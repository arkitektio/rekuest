# /// script
# requires-python = ">=3.11"
# dependencies = ["arkitekt[rekuest,mikro]>=19", "koil>=3.3.4", "numpy>=1.26", "xarray>=2024.3.0"]
# ///
"""A microscope that goes to a well and takes an image. Simulated: no hardware needed.

Run:  uv run --script examples/well_screen/microscope.py
"""

import zlib

import koil
import numpy as np
import xarray as xr
from arkitekt import App, CancelOnDisconnect, Effects, Task, run
from mikro import Mikro
from mikro.arkitekt.specs import SingleChannelImage

app = App("demo-microscope", "0.1.0")

WELL_PITCH_MM = 9.0  # a 96-well plate
STEPS = 20


# Why a state and not a `get_position` action: everyone sees it live, nobody has to ask.
@app.state(name="stage")
class Stage:
    """Where the stage is."""

    well: str = ""  # empty while it is between wells
    x_mm: float = 0.0
    y_mm: float = 0.0


@app.startup
def home() -> Stage:
    """Start at the origin, over no well."""
    return Stage()


def position_of(well: str) -> tuple[float, float]:
    """The centre of a well such as ``B3``, in millimeters from ``A1``."""
    row, column = "ABCDEFGH".index(well[0]), int(well[1:]) - 1
    if not 0 <= column < 12:
        raise ValueError(f"{well} is not a well of a 96-well plate.")
    return column * WELL_PITCH_MM, row * WELL_PITCH_MM


# Why `locks`: moving and imaging use the same stage, so they must never overlap.
# Why `REPEATABLE`: going to B3 twice ends at B3.
# Why `CancelOnDisconnect`: with the connection gone nobody could stop the stage any more.
@app.action(
    locks=["motion"],
    effects=Effects.REPEATABLE,
    policy=CancelOnDisconnect(grace=2.0),
)
def move_to_well(stage: Stage, well: str, *, task: Task) -> None:
    """Move To Well"""
    x_mm, y_mm = position_of(well)
    from_x, from_y = stage.x_mm, stage.y_mm
    # Cleared first: if the move is cancelled half way, the state does not claim a well.
    stage.well = ""
    for step in range(1, STEPS + 1):
        # Also where a cancel takes effect: a plain function only stops where it reports.
        task.progress(step * 100 // STEPS, f"Moving to {well}")
        with task.updating(stage):  # x and y as one change, never half of it
            stage.x_mm = from_x + (x_mm - from_x) * step / STEPS
            stage.y_mm = from_y + (y_mm - from_y) * step / STEPS
        koil.sleep(0.05)
    stage.well = well


# Why no `effects`: running it again stores a second image. Nobody can call that harmless
# for you, so it makes no claim.
@app.action(locks=["motion"])
def snap(
    stage: Stage, mikro: Mikro, exposure_ms: float = 50.0, *, task: Task
) -> SingleChannelImage:
    """Snap"""
    if not stage.well:
        raise ValueError("The stage is not at a well: move to one first.")
    task.progress(10, f"Exposing {stage.well}")
    pixels = simulate_nuclei(stage.well, exposure_ms)
    # Why it goes to mikro: the counter runs in another process, maybe on another machine.
    # What travels between the apps is only the image's id.
    dataset = mikro.create_array_dataset(
        data=xr.DataArray(pixels, dims=["y", "x"]),
        scales=[],
        name=f"Well {stage.well}",
        axes=["y", "x"],
    )
    return dataset.lens()


def simulate_nuclei(well: str, exposure_ms: float) -> np.ndarray:
    """Bright round spots on a noisy background: the same ones for the same well."""
    rng = np.random.default_rng(zlib.crc32(well.encode()))
    y, x = np.mgrid[0:512, 0:512]
    signal = np.zeros((512, 512))
    for _ in range(rng.integers(10, 60)):
        cy, cx = rng.uniform(20, 492, size=2)
        signal += np.exp(-((y - cy) ** 2 + (x - cx) ** 2) / (2 * 6.0**2))
    noisy = 100 + signal * exposure_ms * 20 + rng.normal(0, 10, signal.shape)
    return noisy.clip(0, 65535).astype(np.uint16)


if __name__ == "__main__":
    run(app)
