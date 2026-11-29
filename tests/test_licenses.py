"""Unit tests for the license routes, which serve the repository's license files over HTTP.

A running server transmits Open Game Content to every browser it serves, and OGL section 10
requires a copy of the license with every copy distributed. These tests send real requests
through the whole ASGI app, static mount included, so a route that the mount shadows fails
here.
"""

import asyncio
import importlib.resources
import re
from pathlib import Path

import pytest

from server.app import LICENSE_FILES, app

_REPO_DIR = Path(__file__).resolve().parent.parent


def _get(path: str) -> tuple[int, dict[str, str], str]:
    """Send one GET request through the ASGI app and collect the response.

    Args:
        path: The request path, such as `/LICENSE-OGL.md`.

    Returns:
        The status code, the response headers, and the body decoded as UTF-8.
    """
    messages: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))
    start = next(m for m in messages if m["type"] == "http.response.start")
    headers = {key.decode(): value.decode() for key, value in start["headers"]}
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return start["status"], headers, body.decode("utf-8")


def _license_body(text: str) -> str:
    """Cut a license file down to the part from the product identity designation to the end.

    The cut starts at the line that holds the heading alone. A preamble above it may quote the
    heading in a sentence, as osrlib's packaged copy does, and that mention is not the start.

    Args:
        text: A whole OGL license file.

    Returns:
        The text from the `DESIGNATION OF PRODUCT IDENTITY` heading line through `END OF LICENSE`.
    """
    heading = re.search(r"^DESIGNATION OF PRODUCT IDENTITY$", text, re.MULTILINE)
    assert heading is not None, "the license file has no DESIGNATION OF PRODUCT IDENTITY heading line"
    end = text.index("END OF LICENSE", heading.start()) + len("END OF LICENSE")
    return text[heading.start() : end]


def test_the_license_body_starts_at_the_heading_line_not_at_a_mention():
    preamble = 'Everything from "DESIGNATION OF PRODUCT IDENTITY" on reproduces the page.\n\n'
    license_text = "DESIGNATION OF PRODUCT IDENTITY\n\nThe names.\n\nEND OF LICENSE"
    assert _license_body(preamble + license_text + "\n") == license_text


@pytest.mark.parametrize("name", LICENSE_FILES)
def test_each_license_file_is_served_as_plain_text(name):
    status, headers, body = _get(f"/{name}")
    assert status == 200
    assert headers["content-type"].startswith("text/plain")
    assert body == (_REPO_DIR / name).read_text(encoding="utf-8")


def test_the_ogl_route_serves_the_full_license():
    status, _, body = _get("/LICENSE-OGL.md")
    assert status == 200
    assert "OPEN GAME LICENSE Version 1.0a" in body
    assert "15 COPYRIGHT NOTICE" in body
    notice = body[body.index("15 COPYRIGHT NOTICE") : body.index("END OF LICENSE")]
    assert "Open Game License v 1.0 © 2000, Wizards of the Coast, Inc." in notice
    assert "Old-School Essentials System Reference Document © 2019 Gavin Norman. Author Gavin Norman." in notice
    assert "osrlib System Reference Document data compilation © 2026 Marsh Macy." in notice
    assert body.rstrip().endswith("END OF LICENSE")


def test_the_served_ogl_body_matches_osrlibs_packaged_copy():
    packaged = importlib.resources.files("osrlib.data").joinpath("LICENSE-OGL.md").read_text(encoding="utf-8")
    _, _, served = _get("/LICENSE-OGL.md")
    assert _license_body(served) == _license_body(packaged)


def test_the_static_client_is_still_served_beside_the_license_routes():
    status, headers, body = _get("/")
    assert status == 200
    assert headers["content-type"].startswith("text/html")
    assert 'id="overlay"' in body
