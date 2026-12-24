# /// script
# requires-python = ">=3.11"
# dependencies = ["arkitekt[rekuest]>=19"]
# ///
"""Start the screen from a script and print what it found.

Run:  uv run --script examples/well_screen/run_screen.py

The other three apps of this folder must be running.
"""

from arkitekt import connect
from arkitekt_runtime.types import TaskPolicy

from rekuest.client.client import RekuestCaller


def main() -> None:
    """Screen four wells."""
    with connect(RekuestCaller, identifier="demo-screen-runner") as rekuest:
        found = rekuest.search_actions(search="Screen Wells")
        if not found:
            raise SystemExit("Nobody offers 'Screen Wells': is screen.py running?")
        microscope = rekuest.get_agent_by_identifiers(app="demo-microscope")

        results = rekuest.call(
            found[0].value,
            wells=["A1", "A2", "B1", "B2"],
            # The workflow's `microscope` is this one. `nuclei` is found by itself.
            bind={"microscope": microscope},
            # Why AUTO: otherwise a person approves every move and every image, and with
            # nobody there the script would seem to hang.
            policy=TaskPolicy.AUTO,
        )

        # Why dicts: a script does not have the workflow's classes. `image` is a reference,
        # and nothing was downloaded; `["image"].to(...)` would fetch it.
        for result in results:
            print(f"{result['well']}: {result['nuclei']} nuclei ({result['image'].id})")


if __name__ == "__main__":
    main()
