"""Local tools for evals: the production tool handlers, without the database, GitHub or S3.

- `repo.*` read a fixture repository given in the case (`context.repository: {path: content}`),
  through the same functions the gateway uses on a GitHub snapshot.
- `artifacts.*` use an in-memory store.
- `sandbox.*` (developer evals only) use the real Docker sandbox backend, seeded with the same
  fixture repository. Agent-written code runs only inside that container: no network, no host
  mounts, the usual limits (see `aieos.sandbox.docker`). It is never run on the host.

What is not here: the permission engine, approvals and the audit trail. Agents in evals get only
the tools their contract lists, as in production, and nothing above Level 2 is wired.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from aieos.artifacts.store import ArtifactStore
from aieos.contracts.tools import ToolRequest, ToolResult
from aieos.gateway import github_handlers as repo_tools
from aieos.gateway.catalog import ToolCatalog
from aieos.gateway.handlers import (
    Handler,
    ToolContext,
    ToolFailedError,
    ToolInputError,
    ToolTransientError,
    artifact_handlers,
)
from aieos.gateway.sandbox_handlers import sandbox_handlers
from aieos.sandbox.base import SandboxManager

MAX_FIXTURE_BYTES = 2 * 1024 * 1024


def fixture_tarball(files: Mapping[str, str]) -> bytes:
    """A gzipped tarball in GitHub's layout (one top-level directory), from {path: text}."""
    total = sum(len(c.encode()) for c in files.values())
    if total > MAX_FIXTURE_BYTES:
        raise ValueError(f"fixture repository larger than {MAX_FIXTURE_BYTES} bytes")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path, content in sorted(files.items()):
            clean = path.strip("/")
            if not clean or ".." in clean.split("/"):
                raise ValueError(f"bad fixture path {path!r}")
            data = content.encode("utf-8")
            info = tarfile.TarInfo(f"repo/{clean}")
            info.size, info.mode, info.mtime = len(data), 0o644, int(time.time())
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(buf.getvalue(), mtime=0)


@dataclass(frozen=True)
class _Row:
    id: UUID
    org_id: UUID
    workflow_id: UUID | None
    kind: str
    sha256: str
    size_bytes: int
    content_type: str
    created_at: datetime


class MemoryArtifacts:
    """The parts of ArtifactStore the tool handlers use, kept in memory for one eval case."""

    def __init__(self) -> None:
        self.rows: dict[UUID, tuple[_Row, bytes]] = {}

    async def put(
        self, org_id: UUID, data: bytes, *, kind: str, content_type: str, workflow_id: UUID | None = None, **_: Any
    ) -> _Row:
        row = _Row(
            uuid.uuid4(),
            org_id,
            workflow_id,
            kind,
            hashlib.sha256(data).hexdigest(),
            len(data),
            content_type,
            datetime.now(UTC),
        )
        self.rows[row.id] = (row, data)
        return row

    async def get(self, org_id: UUID, artifact_id: UUID) -> tuple[_Row, bytes]:
        found = self.rows.get(artifact_id)
        if found is None or found[0].org_id != org_id:
            raise ToolInputError(f"no artifact {artifact_id}")
        return found

    async def get_bytes(self, org_id: UUID, artifact_id: UUID) -> bytes:
        return (await self.get(org_id, artifact_id))[1]

    async def presign_download(self, org_id: UUID, artifact_id: UUID) -> str:
        raise ToolFailedError("downloads are not available in evals")

    def by_kind(self, kind: str) -> list[bytes]:
        return [data for row, data in self.rows.values() if row.kind == kind]


class LocalTools:
    """A ToolInvoker over the production handlers, mapping errors the way the gateway does."""

    def __init__(
        self,
        catalog: ToolCatalog,
        *,
        agent_key: str,
        repository: Mapping[str, str] | None = None,
        sandboxes: SandboxManager | None = None,
    ) -> None:
        self._catalog = catalog
        self._agent_key = agent_key
        self.artifacts = MemoryArtifacts()
        store = cast(ArtifactStore, self.artifacts)  # duck-typed: put/get/get_bytes/presign_download
        self.calls: list[str] = []
        handlers: dict[str, Handler] = dict(artifact_handlers(store))
        tarball = fixture_tarball(repository or {})
        snapshot = repo_tools.RepoSnapshot(tarball)

        def bind(fn: Any) -> Handler:
            async def handler(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
                result: dict[str, Any] = fn(snapshot, args)
                return result

            return handler

        handlers |= {
            "repo.list_tree": bind(repo_tools.list_tree),
            "repo.read_file": bind(repo_tools.read_file),
            "repo.search": bind(repo_tools.search),
        }
        if sandboxes is not None:

            async def seed(ctx: ToolContext) -> bytes:
                return tarball

            handlers |= sandbox_handlers(sandboxes, store, snapshot=seed)
        self._handlers = handlers

    async def invoke(self, request: ToolRequest) -> ToolResult:
        self.calls.append(request.tool_name)
        spec = self._catalog.get(request.tool_name)
        handler = self._handlers.get(request.tool_name)
        if spec is None or handler is None:
            return ToolResult(status="failed", reason=f"{request.tool_name} is not available in evals")
        ctx = ToolContext(request.org_id, request.workflow_id, request.agent_run_id, self._agent_key, spec)
        try:
            result = await handler(ctx, request.arguments)
            json.dumps(result, default=str)
        except ToolInputError as exc:
            return ToolResult(status="failed", reason=f"invalid input: {exc}")
        except (ToolFailedError, ToolTransientError) as exc:
            return ToolResult(status="failed", reason=str(exc)[:500])
        return ToolResult(status="succeeded", reason="ok", result=result)
