import re
import shutil

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.frontend import FrontendVersion, VersionedFrontend
from app.main import app


@pytest.mark.parametrize("path", ["/", "/index.html", "/app.js", "/style.css", "/sw.js"])
def test_frontend_files_are_always_revalidated(path):
    client = TestClient(app)
    response = client.get(path)
    assert response.headers["cache-control"] == "no-cache"
    unchanged = client.get(path, headers={"If-None-Match": response.headers["etag"]})
    assert (unchanged.status_code, unchanged.headers["cache-control"]) == (304, "no-cache")


@pytest.fixture
def deployed(tmp_path):
    directory = tmp_path / "frontend"
    shutil.copytree(settings.frontend_dir, directory)
    server = FastAPI()
    version = FrontendVersion(directory)
    server.mount("/", VersionedFrontend(directory, version))
    return TestClient(server), directory, version


def test_page_and_service_worker_refer_to_one_version(deployed):
    client, _, version = deployed
    page, worker = client.get("/").text, client.get("/sw.js").text
    assert set(re.findall(r"\?v=(\w+)", page)) == {version.current()}
    assert f'content="{version.current()}"' in page
    assert f'const VERSION = "{version.current()}"' in worker
    assert "{{" not in page + worker


def test_changing_any_file_changes_the_version_and_the_page(deployed):
    client, directory, version = deployed
    before, page = version.current(), client.get("/")
    with open(directory / "style.css", "a", encoding="utf-8") as css:
        css.write("body { color: red; }")
    assert version.current() != before
    updated = client.get("/", headers={"If-None-Match": page.headers["etag"]})
    assert updated.status_code == 200
    assert version.current() in updated.text


def test_only_files_of_the_current_version_are_cached_forever(deployed):
    client, _, version = deployed
    assert "immutable" in client.get(f"/app.js?v={version.current()}").headers["cache-control"]
    assert client.get("/app.js?v=outdated").headers["cache-control"] == "no-cache"


def test_every_response_announces_the_version():
    client = TestClient(app)
    versions = {client.get(path).headers["x-app-version"] for path in ("/", "/app.js", "/api/v1/sources")}
    assert len(versions) == 1
