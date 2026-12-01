"""GET /auth/spotify/me: who is logged in, read from the signed session cookie."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.db import get_session
from app.main import app
from app.session import COOKIE_NAME, make_session_cookie

USERS = {"u1": SimpleNamespace(id="u1", spotify_display_name="Hazel")}


class FakeSession:
    async def get(self, model, user_id):
        return USERS.get(user_id)


async def fake_session():
    yield FakeSession()


@pytest.fixture
def client():
    app.dependency_overrides[get_session] = fake_session
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_logged_in_returns_only_the_name(client):
    client.cookies.set(COOKIE_NAME, make_session_cookie("u1"))
    r = client.get("/auth/spotify/me")
    assert r.status_code == 200
    assert r.json() == {"display_name": "Hazel"}  # never the tokens


def test_no_cookie_is_401(client):
    assert client.get("/auth/spotify/me").status_code == 401


def test_tampered_cookie_is_401(client):
    client.cookies.set(COOKIE_NAME, make_session_cookie("u1") + "x")
    assert client.get("/auth/spotify/me").status_code == 401


def test_deleted_user_is_401(client):
    client.cookies.set(COOKIE_NAME, make_session_cookie("gone"))
    assert client.get("/auth/spotify/me").status_code == 401
