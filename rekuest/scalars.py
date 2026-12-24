"""The Python types of rekuest's GraphQL scalars. The search query's is arkitekt-spec's."""

import io
from typing import IO, Any

from pydantic import GetCoreSchemaHandler
from pydantic_core import CoreSchema, core_schema

ActionHash = str
QString = str

MediaLikeCoercible = str | IO[bytes]
Args = dict[str, Any]
#: A blok's demo state: the values its paths read before agents provide them.
Props = dict[str, Any]
JSONSerializable = str | int | float | bool | None | dict | list


class Identifier(str):
    """An identifier is a string that is used to identify a structure
    uniquely. Structures are core data types that are used to define the
    interface of a function. They are used to define the input and output
    types of a function.
    """

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,  # noqa: ANN401
        handler: GetCoreSchemaHandler,  # noqa: ANN401
    ) -> CoreSchema:
        """Get the pydantic core schema for the identifier"""
        return core_schema.no_info_after_validator_function(cls.validate, handler(str))

    @classmethod
    def validate(cls, v: str) -> "Identifier":
        """Validate the identifier"""
        if "@" in v and "/" not in v:
            raise ValueError(
                "Identifier must contain follow '@package/module' when trying to mimic a global module "
            )
        return Identifier(v)


class MediaLike:
    """A file to upload as an argument: a path, or an open binary file. The upload link
    stores it and sends its store key."""

    def __init__(self, value: IO[bytes]) -> None:
        """Initialize the MediaLike scalar with a file-like object."""
        self.value = value
        self.key = str(value.name)
        self.file_name = str(value.name)

    def __get__(self, instance, owner) -> "MediaLike": ...  # noqa: ANN001, D105 # type: ignore

    def __set__(self, instance, value: MediaLikeCoercible) -> None: ...  # noqa: ANN001, D105 # type: ignore

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,  # noqa: ANN401
        handler: GetCoreSchemaHandler,  # noqa: ANN401
    ) -> CoreSchema:
        """Get the pydantic core schema for the validator function"""
        return core_schema.no_info_after_validator_function(
            cls.validate, handler(object)
        )

    @classmethod
    def validate(cls, v: MediaLikeCoercible) -> "MediaLike":
        """Open a path; take an open file as it is."""

        if isinstance(v, str):
            v = open(v, "rb")

        if not isinstance(v, io.IOBase):
            raise ValueError("This needs to be a instance of a file")

        return cls(v)

    def __repr__(self) -> str:
        """Return a string representation of the MediaLike scalar."""
        return f"MediaLike({self.value})"
