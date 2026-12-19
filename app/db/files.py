"""Binary file storage for receipts and statements.

Production uses MongoDB GridFS (bucket `files`). Tests use the in-memory store.
"""

import uuid
from typing import Protocol

from motor.motor_asyncio import AsyncIOMotorDatabase, AsyncIOMotorGridFSBucket

from app.core.errors import NotFound
from app.core.util import oid


class FileStore(Protocol):
    async def put(self, data: bytes, filename: str, content_type: str, user_id: str) -> str: ...
    async def get(self, file_id: str) -> tuple[bytes, str, str]: ...
    async def delete(self, file_id: str) -> None: ...


class GridFSStore:
    def __init__(self, db: AsyncIOMotorDatabase) -> None:
        self.bucket = AsyncIOMotorGridFSBucket(db, bucket_name="files")

    async def put(self, data: bytes, filename: str, content_type: str, user_id: str) -> str:
        file_id = await self.bucket.upload_from_stream(
            filename, data, metadata={"content_type": content_type, "user_id": user_id}
        )
        return str(file_id)

    async def get(self, file_id: str) -> tuple[bytes, str, str]:
        key = oid(file_id)
        if key is None:
            raise NotFound("File not found")
        try:
            stream = await self.bucket.open_download_stream(key)
        except Exception as exc:  # noqa: BLE001 - gridfs raises NoFile
            raise NotFound("File not found") from exc
        data = await stream.read()
        meta = stream.metadata or {}
        return data, stream.filename, meta.get("content_type", "application/octet-stream")

    async def delete(self, file_id: str) -> None:
        key = oid(file_id)
        if key is not None:
            try:
                await self.bucket.delete(key)
            except Exception:  # noqa: BLE001, S110 - already gone
                pass


class MemoryFileStore:
    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, str, str]] = {}

    async def put(self, data: bytes, filename: str, content_type: str, user_id: str) -> str:
        file_id = uuid.uuid4().hex[:24]
        self.files[file_id] = (data, filename, content_type)
        return file_id

    async def get(self, file_id: str) -> tuple[bytes, str, str]:
        if file_id not in self.files:
            raise NotFound("File not found")
        return self.files[file_id]

    async def delete(self, file_id: str) -> None:
        self.files.pop(file_id, None)
