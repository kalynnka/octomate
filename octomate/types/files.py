"""File storage providers and asynchronous binary streams."""

from collections.abc import Awaitable
from typing import Literal, Protocol

FileProviderName = Literal["filesystem", "s3"]


class AsyncFileStream(Protocol):
    """Binary I/O on a file whose lifetime is managed by its opener."""

    def read(self, size: int, /) -> Awaitable[bytes]: ...

    def write(self, data: bytes, /) -> Awaitable[int]: ...
