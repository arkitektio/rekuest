# /// script
# requires-python = ">=3.11"
# dependencies = ["arkitekt[rekuest]>=19", "koil>=3.3.4"]
# ///
"""A liquid handler with a built-in plate reader. Simulated: no hardware needed.

Run:  uv run --script examples/normalise_od/liquid_handler.py
"""

import random
from dataclasses import dataclass, field

import koil
from arkitekt import App, Effects, Task, run

# Why on the whole app: a robot's actions happen again in the real world when they are run
# again. The one that only reads says so itself.
app = App("demo-liquid-handler", "0.1.0", effects=Effects.IRREVERSIBLE)

WELL_CAPACITY_UL = 300.0


@app.state(name="deck")
class Deck:
    """What the robot knows: which plate it has, and what it put into each well."""

    barcode: str = ""  # empty: no plate
    added_ul: dict[str, float] = field(default_factory=dict)


@app.startup
def start_empty() -> Deck:
    """Start with no plate."""
    return Deck()


@dataclass
class Culture:
    """The simulated truth in one well. A real robot cannot know this; it has to measure."""

    od: float = field(default_factory=lambda: random.uniform(0.2, 0.5))
    volume_ul: float = 50.0


cultures: dict[str, Culture] = {}


@app.action(locks=["gantry"])
def load_plate(deck: Deck, barcode: str, *, task: Task) -> None:
    """Load Plate"""
    cultures.clear()
    with task.updating(deck):
        deck.barcode = barcode
        deck.added_ul = {}


# Why it takes the barcode: the caller says which plate it means, and the robot refuses if
# another one is there. Liquid in the wrong plate cannot be taken back.
# Why no `CancelOnDisconnect`, unlike the microscope's stage: stopping half way would leave
# an unknown volume in the well. Finishing is the safer thing to do.
@app.action(locks=["gantry"])
def add_medium(
    deck: Deck, barcode: str, well: str, volume_ul: float, *, task: Task
) -> None:
    """Add Medium"""
    if deck.barcode != barcode:
        raise ValueError(f"The deck has plate {deck.barcode!r}, not {barcode!r}.")
    culture = cultures.setdefault(well, Culture())
    # Why before moving: a refused step has changed nothing.
    if not 0 < volume_ul <= WELL_CAPACITY_UL - culture.volume_ul:
        raise ValueError(f"{volume_ul:.1f} µl does not fit into {well}.")
    task.progress(50, f"Adding {volume_ul:.1f} µl to {well}")
    koil.sleep(1)
    culture.od *= culture.volume_ul / (culture.volume_ul + volume_ul)
    culture.volume_ul += volume_ul
    deck.added_ul = {
        **deck.added_ul,
        well: deck.added_ul.get(well, 0.0) + volume_ul,
    }


# Why an action, though it reads: it makes the reader measure something. What the robot
# already knows is in `Deck`, and needs no action.
@app.action(locks=["gantry"], effects=Effects.NONE)
def read_od(deck: Deck, barcode: str, well: str) -> float:
    """Read OD"""
    if deck.barcode != barcode:
        raise ValueError(f"The deck has plate {deck.barcode!r}, not {barcode!r}.")
    koil.sleep(0.5)
    return cultures.setdefault(well, Culture()).od * random.gauss(1, 0.01)


if __name__ == "__main__":
    run(app)
