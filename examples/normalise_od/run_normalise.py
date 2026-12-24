# /// script
# requires-python = ">=3.11"
# dependencies = ["arkitekt[rekuest]>=19"]
# ///
"""Load a plate and normalise it, from a script that is safe to run twice.

Run:  uv run --script examples/normalise_od/run_normalise.py PLATE-17

The other two apps of this folder must be running.
"""

import sys

from arkitekt import (
    DescriptorOperator,
    StatePreconditionFailed,
    StateRequirement,
    connect,
)
from arkitekt_runtime.types import TaskPolicy

from rekuest.client.client import RekuestCaller

WELLS = ["A1", "A2", "A3"]

# Why not just look at the state first: it could change between looking and calling. The
# robot checks this itself, right before it would load.
DECK_IS_EMPTY = StateRequirement(
    state="deck",
    path="/barcode",
    operator=DescriptorOperator.EQUALS,
    value="",
)


def action_id(rekuest: RekuestCaller, name: str) -> str:
    """The id of the action with this name."""
    found = rekuest.search_actions(search=name)
    if not found:
        raise SystemExit(f"Nobody offers {name!r}: are the other apps running?")
    return found[0].value


def main(barcode: str) -> None:
    """Load the plate if the deck is free, then dilute its wells."""
    with connect(RekuestCaller, identifier="demo-normalise-runner") as rekuest:
        robot = rekuest.get_agent_by_identifiers(app="demo-liquid-handler")

        try:
            rekuest.call(
                action_id(rekuest, "Load Plate"),
                barcode=barcode,
                on_agent=robot,  # the robot in front of you, not any that is online
                state_requires=[DECK_IS_EMPTY],
            )
        except StatePreconditionFailed:
            # Fine if it is this plate. If it is another, the first step refuses it.
            print("There is a plate on the deck already.")

        densities = rekuest.call(
            action_id(rekuest, "Normalise OD"),
            barcode=barcode,
            wells=WELLS,
            bind={"handler": robot},
            # Why AUTO: nobody is there to approve each step. While you still try out a
            # protocol, leave it away and approve them one by one.
            policy=TaskPolicy.AUTO,
            # Why a reference: run this script again for the same plate, and you get the
            # first run's result. The plate is not diluted a second time.
            reference=f"normalise-{barcode}",
        )
        for well, od in zip(WELLS, densities, strict=True):
            print(f"{well}: OD {od:.3f}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "PLATE-1")
