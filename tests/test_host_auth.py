"""The opt-in operator token: with one configured, the operator binding is no longer
handed to whoever asks."""

from fastapi.testclient import TestClient

from host.app import create_app

TOKEN = "s3cret-operator-token"


def client(tmp_path, **kwargs):
    return TestClient(create_app(str(tmp_path / "store.db"), **kwargs))


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_without_a_token_configured_the_operator_session_is_open_and_says_so(tmp_path):
    c = client(tmp_path)
    assert c.post("/merchant/session").status_code == 200
    assert c.get("/capabilities").json()["operator_auth"] == "open"


def test_with_a_token_configured_a_bare_request_gets_no_operator_session(tmp_path):
    c = client(tmp_path, operator_token=TOKEN)
    assert c.get("/capabilities").json()["operator_auth"] == "required"
    for headers in ({}, _bearer("wrong"), {"Authorization": TOKEN}, _bearer("")):
        response = c.post("/merchant/session", headers=headers)
        assert response.status_code == 401, headers
        assert "session_id" not in response.json()


def test_the_right_token_mints_a_session_that_works_without_resending_it(tmp_path):
    c = client(tmp_path, operator_token=TOKEN)
    session_id = c.post("/merchant/session", headers=_bearer(TOKEN)).json()["session_id"]
    assert c.get("/merchant/changes", headers={"X-Session-Id": session_id}).status_code == 200


def test_the_token_is_read_from_the_environment_when_not_passed(tmp_path, monkeypatch):
    monkeypatch.setenv("MERCHANT_OPERATOR_TOKEN", TOKEN)
    c = client(tmp_path)
    assert c.post("/merchant/session").status_code == 401
    assert c.post("/merchant/session", headers=_bearer(TOKEN)).status_code == 200


def test_a_shopping_session_never_needs_the_operator_token(tmp_path):
    c = client(tmp_path, operator_token=TOKEN)
    assert c.post("/shopping/session").status_code == 200


def test_capabilities_never_echoes_the_token(tmp_path):
    c = client(tmp_path, operator_token=TOKEN)
    assert TOKEN not in c.get("/capabilities").text


def test_a_browser_preflight_may_send_the_authorization_header(tmp_path):
    c = client(tmp_path, operator_token=TOKEN)
    response = c.options(
        "/merchant/session",
        headers={
            "Origin": "http://localhost:3100",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert response.status_code == 200
    assert "authorization" in response.headers["access-control-allow-headers"].lower()
