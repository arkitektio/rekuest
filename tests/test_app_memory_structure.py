"""Integration tests for handing a *memory structure* from one call to the next.

Each test stands up its **own** ``Rekuest`` with a **fresh** ``AppRegistry``
(via :func:`build_fresh_rekuest`) against the shared, already-running deployment,
registers its functions, runs the agent, and drives real calls with ``acall`` --
exactly like ``test_app_run`` does, just with a per-test app instead of a shared
one.

A **memory structure** is any object the structure registry cannot serialise
(here, plain classes with no ``ashrink``/``aexpand``). Instead of being
serialised onto the wire, it is parked on the agent's shelve and only an opaque
reference (a *memory drawer* id, wrapped as ``{"__identifier", "object"}`` on
the wire and exposed client-side as the bare id) travels between server and
client. The object lives as long as the workflow it was made in: within one,
piping that reference from one call's output into the next call's input makes the
second call resolve the *same* live object the first call produced. A call made
on its own is its own workflow, and what it made is gone when it ends.
"""

import asyncio
from typing import Protocol

import pytest
from arkitekt_runtime.types import TaskPolicy
from arkitekt_spec.declare.errors import ObjectGone
from dokker import Deployment

from .conftest import CONNECT_TIMEOUT, build_fresh_rekuest


class Image:
    """A pretend in-memory image -- not serialisable, lives on the shelve."""

    def __init__(self, pixels: list[int]) -> None:
        self.pixels = pixels


class Mask:
    """A pretend in-memory mask derived from an :class:`Image`."""

    def __init__(self, source: Image, threshold: int) -> None:
        self.source = source
        self.threshold = threshold
        self.area = sum(1 for pixel in source.pixels if pixel >= threshold)


def _drawer(reference: object) -> str:
    """A piped memory-structure reference arrives client-side as the bare
    memory-drawer id string, ready to be handed to the next call as-is."""
    assert isinstance(reference, str), (
        f"Expected a memory drawer id string, got {reference!r}"
    )
    return reference


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_what_a_call_on_its_own_made_is_gone_when_it_ends(
    deployment: Deployment,
) -> None:
    """A later call that is handed it is told so, instead of finding another object."""

    app = build_fresh_rekuest(deployment, token="standalone_token")
    # Memory structures are asked for now, never inferred from a signature.
    app.register_memory_structure(Image)
    app.register_memory_structure(Mask)

    def make_image(size: int) -> Image:
        """Create an in-memory image."""
        return Image(pixels=list(range(size)))

    def count_pixels(image: Image) -> int:
        """Count the pixels of an image received from a previous call."""
        return len(image.pixels)

    app.register(make_image)
    app.register(count_pixels)

    async with app as app:
        await app.aconnect(timeout=CONNECT_TIMEOUT)
        task = asyncio.create_task(app.aloop())

        make_impl = await app.amy_implementation_at("make_image")
        reference = await app.acall(make_impl, size=5)

        count_impl = await app.amy_implementation_at("count_pixels")
        with pytest.raises(ObjectGone):
            await app.acall(count_impl, image=_drawer(reference))

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_three_stage_memory_pipeline(deployment: Deployment) -> None:
    """A workflow chains three calls, threading memory structures all the way through."""
    provider = build_fresh_rekuest(deployment, token="atest_token")
    # Memory structures are asked for now, never inferred from a signature.
    provider.register_memory_structure(Image)
    provider.register_memory_structure(Mask)

    def make_image(size: int) -> Image:
        """Create an in-memory image."""
        return Image(pixels=list(range(size)))

    def threshold_image(image: Image, at: int) -> Mask:
        """Derive an in-memory mask from an image."""
        return Mask(source=image, threshold=at)

    def measure_mask(mask: Mask) -> int:
        """Measure the area of a mask received from a previous call."""
        return mask.area

    provider.register(make_image)
    provider.register(threshold_image)
    provider.register(measure_mask)

    workflow_app = build_fresh_rekuest(deployment, token="workflow_token")
    workflow_app.register_memory_structure(Image)
    workflow_app.register_memory_structure(Mask)

    @workflow_app.declare(app="atest", auto_resolvable=True, min=1)
    class Segmenter(Protocol):
        def make_image(self, size: int) -> Image:
            """Create an in-memory image."""
            ...

        def threshold_image(self, image: Image, at: int) -> Mask:
            """Derive an in-memory mask from an image."""
            ...

        def measure_mask(self, mask: Mask) -> int:
            """Measure the area of a mask received from a previous call."""
            ...

    def segment(atest: Segmenter, size: int) -> int:
        """Make an image, threshold it and measure the mask, all on the provider."""
        return atest.measure_mask(atest.threshold_image(atest.make_image(size), 4))

    workflow_app.register_workflow(segment)

    async with provider as provider, workflow_app as workflow_app:
        await provider.aconnect(timeout=CONNECT_TIMEOUT)
        provider_task = asyncio.create_task(provider.aloop())
        await workflow_app.aconnect(timeout=CONNECT_TIMEOUT)
        workflow_task = asyncio.create_task(workflow_app.aloop())

        impl = await workflow_app.amy_implementation_at("segment")
        area = await workflow_app.acall(impl, policy=TaskPolicy.AUTO, size=10)

        # pixels 4..9 are >= 4 -> area 6, computed on the real piped objects.
        assert area == 6, f"Expected mask area 6, got {area}"

        for task in (provider_task, workflow_task):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_each_test_gets_a_fresh_app_registry(deployment: Deployment) -> None:
    """A freshly built app starts with an empty registry, isolated from others.

    Other tests in this module register ``make_image``/``count_pixels`` etc. on
    their own apps; this one must not see any of them -- proving the per-test
    ``AppRegistry`` isolation that ``build_fresh_rekuest`` provides.
    """

    app = build_fresh_rekuest(deployment, token="standalone_token")
    # Memory structures are asked for now, never inferred from a signature.
    app.register_memory_structure(Image)
    app.register_memory_structure(Mask)

    assert app.agent.app_registry.implementations == {}

    def only_here(x: int) -> int:
        """A function registered solely on this test's app."""
        return x

    app.register(only_here)

    assert set(app.agent.app_registry.implementations) == {"only_here"}


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_memory_structure_round_trips_through_dependency(
    deployment: Deployment,
) -> None:
    """A workflow pipes a memory structure between two dependency calls.

    The provider creates an ``Image`` (parked on *its* shelve) and hands back a
    reference; the workflow feeds that reference straight into the provider's
    second method via the declared dependency proxy. Both hops go through the
    actor-side serialisation path (``acall_dependency``), which must speak the
    same ``{"__identifier", "object"}`` envelope as the client path.
    """
    provider = build_fresh_rekuest(deployment, token="atest_token")
    provider.register_memory_structure(Image)
    provider.register_memory_structure(Mask)

    def make_image(size: int) -> Image:
        """Create an in-memory image."""
        return Image(pixels=list(range(size)))

    def count_pixels(image: Image) -> int:
        """Count the pixels of an image received from a previous call."""
        return len(image.pixels)

    provider.register(make_image)
    provider.register(count_pixels)

    workflow_app = build_fresh_rekuest(deployment, token="workflow_token")
    workflow_app.register_memory_structure(Image)
    workflow_app.register_memory_structure(Mask)

    @workflow_app.declare(app="atest", auto_resolvable=True, min=1)
    class ImageProvider(Protocol):
        def make_image(self, size: int) -> Image:
            """Create an in-memory image."""
            ...

        def count_pixels(self, image: Image) -> int:
            """Count the pixels of an image received from a previous call."""
            ...

    def pipe_through_dependency(atest: ImageProvider, size: int) -> int:
        """Create an image on the provider and count its pixels there."""
        reference = atest.make_image(size)
        assert isinstance(reference, str), (
            f"Expected a drawer id from the dependency, got {reference!r}"
        )
        return atest.count_pixels(reference)

    workflow_app.register_workflow(pipe_through_dependency)

    async with provider as provider, workflow_app as workflow_app:
        await provider.aconnect(timeout=CONNECT_TIMEOUT)
        provider_task = asyncio.create_task(provider.aloop())
        await workflow_app.aconnect(timeout=CONNECT_TIMEOUT)
        workflow_task = asyncio.create_task(workflow_app.aloop())

        impl = await workflow_app.amy_implementation_at("pipe_through_dependency")
        result = await workflow_app.acall(
            impl,
            policy=TaskPolicy.AUTO,
            size=7,
        )
        assert result == 7, (
            f"Expected 7 pixels counted via the dependency, got {result}"
        )

        for task in (provider_task, workflow_task):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
