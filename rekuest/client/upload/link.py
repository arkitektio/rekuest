import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, TypeVar

from rath.links.parsing import ParsingLink
from rath.operation import Operation, opify

from rekuest.client.upload.media import (
    astore_media_file,
)
from rekuest.datalayer import DataLayer
from rekuest.scalars import MediaLike

if TYPE_CHECKING:
    from rekuest.api.schema import (
        MediaUploadGrant,
    )


T = TypeVar("T")


async def apply_recursive(
    func: Callable[[T], Awaitable[object]],
    obj: object,
    typeguard: type[T] | tuple[type[T], ...],
) -> object:
    """Recursively applies an asynchronous function to elements in a nested structure.

    Args:
        func (callable): The asynchronous function to apply.
        obj (any): The nested structure (dict, list, tuple, etc.) to process.
        typeguard (type): The type of elements to apply the function to.

    Returns:
        any: The nested structure with the function applied to elements of the specified type.
    """
    if isinstance(obj, dict):
        return {k: await apply_recursive(func, v, typeguard) for k, v in obj.items()}
    if isinstance(obj, list):
        return await asyncio.gather(
            *[apply_recursive(func, elem, typeguard) for elem in obj]
        )
    if isinstance(obj, tuple):
        return tuple(
            await asyncio.gather(
                *[apply_recursive(func, elem, typeguard) for elem in obj]
            )
        )
    if isinstance(obj, typeguard):
        return await func(obj)
    return obj


class UploadLink(ParsingLink):
    """Uploads the media files among an operation's variables, and sends their store keys."""

    datalayer: DataLayer

    async def aget_media_upload_credentials(
        self, file: MediaLike
    ) -> "MediaUploadGrant":
        from rekuest.api.schema import RequestMediaUploadMutation
        from rekuest.protocol.schema import RequestMediaUploadInput

        if not self.next:
            raise ValueError("No next link found. Please set the next link.")

        operation = opify(
            RequestMediaUploadMutation.Meta.document,
            variables={
                "input": RequestMediaUploadInput(
                    originalFileName=file.file_name,
                ).model_dump(by_alias=True, exclude_unset=True)
            },
        )

        async for result in self.next.aexecute(operation):
            return RequestMediaUploadMutation(**result.data).request_media_upload

        raise ValueError("No result found for media upload credentials")

    async def aupload_mediafile(
        self,
        file: MediaLike,
        datalayer: "DataLayer",
    ) -> str:
        """Upload a media file to the DataLayer asynchronously."""
        credentials = await self.aget_media_upload_credentials(file)

        return await astore_media_file(
            file,
            credentials,
            datalayer,
        )

    async def aparse(self, operation: Operation) -> Operation:
        """Upload the operation's media files, and put their store keys in their place."""

        variables = await apply_recursive(
            partial(self.aupload_mediafile, datalayer=self.datalayer),
            operation.variables,
            MediaLike,
        )
        # A dict in is a dict out: only the MediaLike leaves are replaced.
        assert isinstance(variables, dict)
        operation.variables = variables
        return operation
