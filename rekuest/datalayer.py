"""Where rekuest's uploads (media, assets) are stored: an S3 endpoint, as a run resolved it."""

import ssl
from types import TracebackType
from typing import TypeVar

from fakts import Alias
from koil.composition import KoiledModel

DataLayerT = TypeVar("DataLayerT", bound="DataLayer")


class DataLayer(KoiledModel):
    """An S3 store's address, and how to reach it. Credentials come with each upload grant."""

    endpoint_url: str = ""
    host: str = ""
    port: int | None = None
    protocol: str = "https"
    proxy: str | None = None
    """The HTTP forward proxy (``http://host:port``) the store is only reachable
    through, when it is reached over the mesh."""

    certificates: list[str] = []
    """The certificate(s) the store's hub registered, when its alias is pinned:
    TLS to it is verified by those alone (``arkitekt_spec.declare.tls``). Empty
    for any other store."""

    def ssl_context(self) -> ssl.SSLContext:
        """The context to reach the store with: its hub's certificate alone when
        pinned, the public roots otherwise."""
        from arkitekt_spec.declare import tls

        return (
            tls.pinned_context(self.certificates)
            if self.certificates
            else tls.default_context()
        )

    @classmethod
    def from_alias(cls, alias: "Alias") -> "DataLayer":
        """Point a datalayer at a resolved address.

        Args:
            alias: Where the store is, resolved when the run connected.

        Returns:
            The datalayer, ready to use.
        """
        # Every obstore store built for it takes these certificates as its own roots
        # (`create_s3_store(certificates=...)`): nothing process-wide.
        return cls(
            endpoint_url=alias.to_http_path(),
            host=alias.host,
            port=alias.port,
            protocol="https" if alias.ssl else "http",
            proxy=alias.proxy,
            certificates=list(alias.certificates) if alias.is_pinned() else [],
        )

    async def get_endpoint_url(self) -> str:
        return self.endpoint_url

    async def __aenter__(self: DataLayerT) -> DataLayerT:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None
