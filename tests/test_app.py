import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import app


@pytest.fixture()
def client():
    app.config.update(TESTING=True)
    with app.test_client() as test_client:
        yield test_client


def login_admin(client):
    response = client.post("/api/user/login", json={"username": "admin", "password": "Admin@12345"})
    assert response.status_code == 200
    csrf = response.get_json()["data"]["csrf"]
    return {"X-CSRF-Token": csrf}


def test_pages_do_not_block_on_external_frontend_dependencies(client):
    home_html = client.get("/").get_data(as_text=True)
    watch_html = client.get("/watch/mov-dune").get_data(as_text=True)
    assert "fonts.googleapis.com" not in home_html
    assert "cdn.jsdelivr.net" not in watch_html  # HLS.js is loaded lazily only when a rendition needs it


def test_home_and_search_are_public(client):
    home = client.get("/api/home")
    assert home.status_code == 200
    payload = home.get_json()["data"]
    assert payload["movies"]
    assert payload["series"]
    assert "featured" in payload
    assert payload["featured"]["playable"] is False  # seed metadata is honest until a source is mapped

    result = client.get("/api/search?q=دارك")
    assert result.status_code == 200
    assert any(item["id"] == "ser-dark" for item in result.get_json()["data"])


def test_only_real_episode_seasons_are_returned(client):
    response = client.get("/api/content/ser-dark")
    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["seasons"] == [1, 2, 4]
    assert 3 not in data["seasons"]


def test_public_content_does_not_expose_internal_source_details(client):
    body = client.get("/api/content/mov-dune").get_data(as_text=True)
    forbidden = ["local_path", "remote_path", "password_enc", "storage_id", "source_id", "magnet", "torrent"]
    assert not any(key in body for key in forbidden)
    assert client.get("/data/settings/app.json").status_code == 404
    assert client.get("/storage/media/example.mp4").status_code == 404


def test_admin_auth_and_csrf(client):
    assert client.get("/api/admin/dashboard").status_code == 401
    headers = login_admin(client)
    dashboard = client.get("/api/admin/dashboard")
    assert dashboard.status_code == 200
    assert "system" in dashboard.get_json()["data"]

    no_csrf = client.post("/api/admin/library/scan", json={})
    assert no_csrf.status_code == 403
    accepted = client.post("/api/admin/library/scan", json={}, headers=headers)
    assert accepted.status_code == 202


def test_player_requires_auth_and_hides_missing_mapping(client):
    anonymous = client.post("/api/player/start", json={"content_id": "mov-dune"})
    assert anonymous.status_code == 401
    headers = login_admin(client)
    response = client.post("/api/player/start", json={"content_id": "mov-dune"}, headers=headers)
    assert response.status_code == 409
    data = response.get_json()
    assert data["error"]["code"] == "no_playable_source"
    assert "path" not in json.dumps(data).lower()


def test_storage_input_validation_blocks_url_schemes(client):
    headers = login_admin(client)
    response = client.post(
        "/api/admin/storage/test",
        headers=headers,
        json={
            "name": "Bad",
            "protocol": "SFTP",
            "host": "https://internal.example",
            "port": 22,
            "username": "media",
            "password": "secret",
            "remote_path": "/media",
            "priority": 1,
            "purpose": "primary",
        },
    )
    assert response.status_code == 400
