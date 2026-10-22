import httpx
import pytest
import respx

from remini_dl.client import (
    API_URL,
    AuthError,
    Client,
    Credentials,
    ReminiError,
    SessionExpired,
    encode_params,
)

LOGIN_OK = {
    "success": True,
    "action": "login",
    "user": {"id": 42, "rsId": "r" * 64, "password": "a" * 40, "firstName": "P", "lastName": "Q"},
}


def make_client(**kw) -> Client:
    return Client(Credentials("p@example.com", "a" * 40), api_delay=0, jitter=0, **kw)


def form_of(request: httpx.Request) -> list[tuple[str, str]]:
    from urllib.parse import parse_qsl

    return parse_qsl(request.content.decode())


def test_encode_params_php_style():
    fields = encode_params(
        {"id": 5, "flag": True, "off": False, "ids": [1, 2], "nested": {"a": "x"}, "skip": None}
    )
    assert fields == [
        ("params[id]", "5"),
        ("params[flag]", "true"),
        ("params[off]", "false"),
        ("params[ids][]", "1"),
        ("params[ids][]", "2"),
        ("params[nested][a]", "x"),
    ]


def test_refuses_non_allowlisted_function():
    with pytest.raises(ReminiError, match="non-allowlisted"):
        make_client().call("updateNotifications")


def test_call_logs_in_and_injects_session_params():
    route = respx.post(API_URL).mock(
        side_effect=[
            httpx.Response(200, json=LOGIN_OK),
            httpx.Response(200, json={"success": True}),
        ]
    )
    make_client().call("showAdultProfile", id=42)

    login, call = (form_of(c.request) for c in route.calls)
    assert ("functionName", "reanalysis") in login
    assert ("params[token]", "a" * 40) in login
    assert ("functionName", "showAdultProfile") in call
    assert ("params[rsid]", "r" * 64) in call
    assert ("params[activeUserId]", "42") in call
    assert ("params[languageId]", "1") in call


def test_session_expiry_triggers_one_relogin():
    expired = httpx.Response(200, json={"success": False, "errorCode": 99})
    ok = httpx.Response(200, json={"success": True, "x": 1})
    login = httpx.Response(200, json=LOGIN_OK)
    respx.post(API_URL).mock(side_effect=[login, expired, login, ok])
    assert make_client().call("showAdultProfile")["x"] == 1


def test_session_expiry_twice_raises():
    expired = httpx.Response(200, json={"success": False, "errorCode": 98})
    login = httpx.Response(200, json=LOGIN_OK)
    respx.post(API_URL).mock(side_effect=[login, expired, login, expired])
    with pytest.raises(SessionExpired):
        make_client().call("showAdultProfile")


def test_bad_password_raises_auth_error_without_retry():
    route = respx.post(API_URL).mock(
        return_value=httpx.Response(200, json={"success": False, "params": {"errorCode": "11"}})
    )
    with pytest.raises(AuthError, match="incorrect password"):
        Client(api_delay=0).login_with_password("p@example.com", "nope")
    assert route.call_count == 1


def test_login_with_password_returns_token():
    respx.post(API_URL).mock(return_value=httpx.Response(200, json=LOGIN_OK))
    client = Client(api_delay=0)
    creds = client.login_with_password("p@example.com", "secret")
    assert creds == Credentials("p@example.com", "a" * 40)
    assert client.session.rsid == "r" * 64


def test_retries_5xx(monkeypatch):
    monkeypatch.setattr("remini_dl.client.time.sleep", lambda s: None)
    respx.post(API_URL).mock(side_effect=[httpx.Response(503), httpx.Response(200, json=LOGIN_OK)])
    assert make_client().login_with_token().user_id == 42
