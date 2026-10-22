"""Client for Remini's undocumented RPC endpoint.

Every call is a form-encoded POST to a single URL, with the operation chosen by `functionName` and
arguments passed as PHP-style `params[...]` fields. See remini-api-findings.md.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

API_URL = "https://www.remini.me/indexWebWebWeb.php"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
)

# Only functions known to be free of side effects may be called. Notably excluded:
# updateNotifications (marks notifications read) and anything touching invitations.
READ_ONLY_FUNCTIONS = frozenset(
    {
        "login",
        "reanalysis",
        "showAdultProfile",
        "showNewsFeed",
        "showFrameProfile",
    }
)

SESSION_ERROR_CODES = {98, 99}  # 99 = idle timeout, 98 = max session lifetime
LOGIN_ERROR_MESSAGES = {"10": "email does not exist", "11": "incorrect password"}


class ReminiError(Exception):
    pass


class AuthError(ReminiError):
    """Credentials were rejected. Never retried automatically, to avoid lockouts."""


class SessionExpired(ReminiError):
    pass


@dataclass(frozen=True)
class Credentials:
    email: str
    token: str  # 40-hex remember-me token returned by login, used with `reanalysis`


@dataclass(frozen=True)
class Session:
    user_id: int
    rsid: str
    first_name: str = ""
    last_name: str = ""


def encode_params(params: Mapping[str, Any], prefix: str = "params") -> list[tuple[str, str]]:
    """Flatten params into PHP-style form fields: params[a]=1, params[b][]=2, params[c][d]=3."""
    fields: list[tuple[str, str]] = []
    for key, value in params.items():
        name = f"{prefix}[{key}]"
        if value is None:
            continue
        if isinstance(value, Mapping):
            fields.extend(encode_params(value, name))
        elif isinstance(value, list | tuple | set):
            fields.extend((f"{name}[]", _scalar(v)) for v in value)
        else:
            fields.append((name, _scalar(value)))
    return fields


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class Client:
    def __init__(
        self,
        credentials: Credentials | None = None,
        *,
        api_delay: float = 2.0,
        jitter: float = 0.5,
        max_retries: int = 4,
        timeout: float = 45.0,
        http: httpx.Client | None = None,
    ) -> None:
        self.credentials = credentials
        self.session: Session | None = None
        self.api_delay = api_delay
        self.jitter = jitter
        self.max_retries = max_retries
        self._http = http or httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT})
        self._last_call = 0.0

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- auth -------------------------------------------------------------------------------

    def login_with_password(self, email: str, password: str) -> Credentials:
        """Log in with email + password; returns the remember-me credentials for later runs."""
        data = self._raw_call("login", {"email": email, "password": password})
        self.session = _session_from_login(data)
        # The main web flow reads user.password; the NRF flow reads a top-level token.
        token = data["user"].get("password") or data.get("token")
        if not token:
            raise AuthError("login response contained no remember-me token")
        self.credentials = Credentials(email=email, token=token)
        return self.credentials

    def login_with_token(self) -> Session:
        if self.credentials is None:
            raise AuthError("no credentials configured")
        data = self._raw_call(
            "reanalysis",
            {
                "email": self.credentials.email,
                "token": self.credentials.token,
                "loginFromMemory": True,
            },
        )
        self.session = _session_from_login(data)
        return self.session

    def ensure_session(self) -> Session:
        return self.session or self.login_with_token()

    # --- calls ------------------------------------------------------------------------------

    def call(self, function: str, **params: Any) -> dict[str, Any]:
        """Authenticated call. Re-logs in once if the session has expired."""
        _check_allowed(function)
        for attempt in (1, 2):
            session = self.ensure_session()
            full = {
                **params,
                "activeUserId": session.user_id,
                "rsid": session.rsid,
                "languageId": params.get("languageId", 1),
            }
            try:
                return self._raw_call(function, full)
            except SessionExpired:
                if attempt == 2 or self.credentials is None:
                    raise
                log.info("session expired; logging in again")
                self.session = None
        raise AssertionError("unreachable")

    def _raw_call(self, function: str, params: Mapping[str, Any]) -> dict[str, Any]:
        _check_allowed(function)
        body = [("functionName", function), *encode_params(params)]
        data = self._post_with_retries(function, body)

        if data.get("errorCode") in SESSION_ERROR_CODES:
            raise SessionExpired(f"{function}: errorCode {data['errorCode']}")
        if function in ("login", "reanalysis") and not data.get("success"):
            code = str((data.get("params") or {}).get("errorCode", ""))
            reason = LOGIN_ERROR_MESSAGES.get(code, f"errorCode {code or 'unknown'}")
            raise AuthError(f"{function} rejected: {reason}")
        if not data.get("success"):
            raise ReminiError(f"{function} failed: {_summarize_error(data)}")
        return data

    def _post_with_retries(self, function: str, body: list[tuple[str, str]]) -> dict[str, Any]:
        for attempt in range(self.max_retries + 1):
            self._throttle()
            try:
                resp = self._http.post(API_URL, data=_form(body))
                if resp.status_code >= 500:
                    raise httpx.HTTPStatusError(
                        f"HTTP {resp.status_code}", request=resp.request, response=resp
                    )
                resp.raise_for_status()
                return resp.json()
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                retriable = isinstance(e, httpx.TransportError) or (
                    e.response is not None and e.response.status_code >= 500
                )
                if not retriable or attempt == self.max_retries:
                    raise ReminiError(f"{function}: {e}") from e
                wait = min(60.0, 2.0 * 2**attempt) + random.uniform(0, 1)
                log.warning("%s: %s; retrying in %.1fs", function, e, wait)
                time.sleep(wait)
        raise AssertionError("unreachable")

    def _throttle(self) -> None:
        wait = self._last_call + self.api_delay + random.uniform(0, self.jitter) - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.monotonic()

    # --- typed helpers ----------------------------------------------------------------------

    def adult_profile(self, date: str) -> dict[str, Any]:
        session = self.ensure_session()
        return self.call("showAdultProfile", id=session.user_id, date=date)

    def news_feed(
        self,
        entity_ids: Iterable[int],
        *,
        is_frame: bool,
        page: int = 1,
        posts_per_page: int = 60,
    ) -> dict[str, Any]:
        """One page of a child's personal feed (is_frame=False) or a classroom feed."""
        session = self.ensure_session()
        data = self.call(
            "showNewsFeed",
            userId=session.user_id,
            userType=0,
            entityIdCollection=list(entity_ids),
            numberOfPosts=posts_per_page,
            pageNum=page,
            withoutFrames=not is_frame,
            withoutFamily=is_frame,
            getDraft=1,
            newComments=True,
        )
        return data.get("newsFeed") or {}


def _check_allowed(function: str) -> None:
    if function not in READ_ONLY_FUNCTIONS:
        raise ReminiError(f"refusing to call non-allowlisted function {function!r}")


def _form(body: list[tuple[str, str]]) -> dict[str, str | list[str]]:
    # httpx wants a mapping; repeated keys (params[x][]) become lists.
    form: dict[str, str | list[str]] = {}
    for key, value in body:
        if key in form:
            existing = form[key]
            form[key] = [*existing, value] if isinstance(existing, list) else [existing, value]
        else:
            form[key] = value
    return form


def _session_from_login(data: Mapping[str, Any]) -> Session:
    user = data.get("user") or {}
    if not user.get("rsId") or not user.get("id"):
        raise AuthError("login response missing user.id / user.rsId")
    return Session(
        user_id=int(user["id"]),
        rsid=user["rsId"],
        first_name=user.get("firstName") or "",
        last_name=user.get("lastName") or "",
    )


def _summarize_error(data: Mapping[str, Any]) -> str:
    parts = []
    for key in ("errorCode", "QerrorMessage", "msg", "code"):
        if data.get(key) not in (None, "", [], [{"mess": None}]):
            parts.append(f"{key}={data[key]!r}")
    return ", ".join(parts) or "success=false"


def as_dict(value: Any) -> dict[str, Any]:
    """PHP serializes empty associative arrays as []; normalize to {}."""
    return value if isinstance(value, dict) else {}
