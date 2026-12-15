"""Private static-GTFS download: bearer token, github: shorthand, no token leak to the redirect target."""

import asyncio

import httpx
import pytest

import bustracker.app as appmod
from bustracker.config import Settings
from bustracker.simulator import build_network, write_gtfs_zip


@pytest.fixture()
def zip_bytes(tmp_path):
    write_gtfs_zip(build_network(3, seed=1), tmp_path / "s.zip")
    return (tmp_path / "s.zip").read_bytes()


def run(tmp_path, monkeypatch, zip_bytes, url, token="TOK"):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.host, req.url.path, req.headers.get("authorization"), req.headers.get("accept")))
        if req.url.path == "/repos/o/r/releases/tags/v1":
            return httpx.Response(
                200,
                json={
                    "assets": [
                        {"name": "x.txt", "url": "u"},
                        {"name": "g.zip", "url": "https://api.github.com/repos/o/r/releases/assets/7"},
                    ]
                },
            )
        if req.url.path == "/repos/o/r/releases/assets/7":
            return httpx.Response(302, headers={"location": "https://objects.example.test/blob"})
        if req.url.host == "objects.example.test":
            return httpx.Response(200, content=zip_bytes)
        return httpx.Response(404)

    real = httpx.AsyncClient
    monkeypatch.setattr(appmod.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    s = Settings(mode="live", otd_api_key="k", gtfs_static_url=url, gtfs_static_token=token, data_dir=tmp_path)
    rt = appmod.Runtime(s)
    path = asyncio.run(rt._download_static())
    return path, seen


def test_github_shorthand_private_asset(tmp_path, monkeypatch, zip_bytes):
    path, seen = run(tmp_path, monkeypatch, zip_bytes, "github:o/r@v1/g.zip")
    assert path.read_bytes() == zip_bytes
    by_host = {(h, p): (a, ac) for h, p, a, ac in seen}
    assert by_host[("api.github.com", "/repos/o/r/releases/assets/7")] == ("Bearer TOK", "application/octet-stream")
    # the token must not follow the redirect to the storage host
    assert by_host[("objects.example.test", "/blob")][0] is None


def test_missing_asset_is_a_clear_error(tmp_path, monkeypatch, zip_bytes):
    with pytest.raises(RuntimeError, match="no asset named"):
        run(tmp_path, monkeypatch, zip_bytes, "github:o/r@v1/nope.zip")


def test_bad_shorthand(tmp_path, monkeypatch, zip_bytes):
    with pytest.raises(RuntimeError, match="github:owner/repo@tag"):
        run(tmp_path, monkeypatch, zip_bytes, "github:garbage")


def test_github_file_shorthand(tmp_path, monkeypatch, zip_bytes):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((str(req.url), req.headers.get("authorization"), req.headers.get("accept")))
        return httpx.Response(200, content=zip_bytes)

    real = httpx.AsyncClient
    monkeypatch.setattr(appmod.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    s = Settings(
        mode="live", gtfs_static_url="github-file:o/r@main/data/g.zip", gtfs_static_token="TOK", data_dir=tmp_path
    )
    path = asyncio.run(appmod.Runtime(s)._download_static())
    assert path.read_bytes() == zip_bytes
    assert seen == [
        (
            "https://api.github.com/repos/o/r/contents/data/g.zip?ref=main",
            "Bearer TOK",
            "application/vnd.github.raw+json",
        )
    ]


def test_github_file_bad_spec():
    with pytest.raises(RuntimeError, match="github-file:owner/repo@branch"):
        appmod.github_file_url("github-file:nonsense")


def _run_status(tmp_path, monkeypatch, repo_status, rate_status=200):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/rate_limit"):
            return httpx.Response(rate_status, json={})
        if req.url.path == "/repos/o/r":
            return httpx.Response(repo_status, json={})
        return httpx.Response(404)

    real = httpx.AsyncClient
    monkeypatch.setattr(appmod.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    s = Settings(
        mode="live", gtfs_static_url="github-file:o/r@main/d/g.zip", gtfs_static_token="github_pat_x", data_dir=tmp_path
    )
    return asyncio.run(appmod.Runtime(s)._download_static())


def test_diagnosis_token_cannot_see_repo(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="cannot see o/r"):
        _run_status(tmp_path, monkeypatch, 404)


def test_diagnosis_bad_token(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="rejects the token"):
        _run_status(tmp_path, monkeypatch, 404, rate_status=401)


def test_diagnosis_wrong_path(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="check branch and path"):
        _run_status(tmp_path, monkeypatch, 200)
