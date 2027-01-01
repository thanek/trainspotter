from __future__ import annotations

import hashlib
from pathlib import Path
from urllib.parse import parse_qs

from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.staticfiles import NotModifiedResponse
from starlette.types import Scope

VERSION_HEADER = "X-App-Version"
VERSION_PLACEHOLDER = "{{version}}"
VERSION_LENGTH = 12
VERSIONED_TEMPLATES = {"index.html": "text/html", "sw.js": "text/javascript"}
REVALIDATE = "no-cache"
KEEP_FOREVER = "public, max-age=31536000, immutable"


class FrontendVersion:
    def __init__(self, directory: Path):
        self._directory = directory
        self._signature: tuple | None = None
        self._version = ""

    def current(self) -> str:
        files = sorted(p for p in self._directory.rglob("*") if p.is_file())
        signature = tuple((str(p), (stat := p.stat()).st_mtime_ns, stat.st_size) for p in files)
        if signature != self._signature:
            self._version = self._digest(files)
            self._signature = signature
        return self._version

    def _digest(self, files: list[Path]) -> str:
        digest = hashlib.sha256()
        for path in files:
            content = path.read_bytes()
            digest.update(f"{path.relative_to(self._directory)}\0{len(content)}\0".encode())
            digest.update(content)
        return digest.hexdigest()[:VERSION_LENGTH]


class VersionedFrontend(StaticFiles):
    def __init__(self, directory: Path, version: FrontendVersion):
        super().__init__(directory=directory, html=True)
        self._root = directory
        self._version = version

    async def get_response(self, path: str, scope: Scope) -> Response:
        name = "index.html" if path == "." else path
        if name in VERSIONED_TEMPLATES and scope["method"] in ("GET", "HEAD"):
            return self._rendered(name, scope)
        response = await super().get_response(path, scope)
        requested = parse_qs(scope["query_string"].decode()).get("v")
        response.headers["Cache-Control"] = KEEP_FOREVER if requested == [self._version.current()] else REVALIDATE
        return response

    def _rendered(self, name: str, scope: Scope) -> Response:
        version = self._version.current()
        content = (self._root / name).read_text(encoding="utf-8").replace(VERSION_PLACEHOLDER, version)
        response = Response(content, media_type=VERSIONED_TEMPLATES[name],
                            headers={"ETag": f'"{version}"', "Cache-Control": REVALIDATE})
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            return NotModifiedResponse(response.headers)
        return response
