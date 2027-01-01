import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.mark.parametrize("path", ["/", "/app.js", "/style.css", "/sw.js"])
def test_frontend_files_are_always_revalidated(path):
    client = TestClient(app)
    response = client.get(path)
    assert response.headers["cache-control"] == "no-cache"
    unchanged = client.get(path, headers={"If-None-Match": response.headers["etag"]})
    assert (unchanged.status_code, unchanged.headers["cache-control"]) == (304, "no-cache")
