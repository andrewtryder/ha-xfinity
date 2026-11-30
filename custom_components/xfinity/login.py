"""Sign in through Browserless and exchange the authorization code."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from urllib.parse import parse_qs, urlencode, urlparse
import uuid

from .const import (
    AUTH_TOKEN_URL,
    AUTH_URL,
    CLIENT_ID,
    CLIENT_SECRET,
    REDIRECT_URI,
    TOKEN_REDIRECT_URI,
)

BROWSERLESS_URL = "https://production-sfo.browserless.io/stealth/bql"
_LOGIN = """
mutation Login($url: String!, $user: String!, $pass: String!) {
  goto(url: $url, waitUntil: domContentLoaded) { status }
  waitUser: waitForSelector(selector: "#user", timeout: 30000) { time }
  typeUser: type(selector: "#user", text: $user) { time }
  clickUser: click(selector: "#sign_in", visible: true) { time }
  waitPass: waitForSelector(selector: "input[type=password]", timeout: 30000) { time }
  typePass: type(selector: "input[type=password]", text: $pass) { time }
  clickPass: click(selector: "#sign_in", visible: true) { time }
  callback: waitForRequest(url: "*xfinitydigitalhome*", timeout: 45000) { url time }
}
"""


class XfinityLoginError(Exception):
    """Sign-in failed."""


class XfinityLoginRejected(XfinityLoginError):
    """Xfinity did not accept the username or password."""


class XfinityMfaRequired(XfinityLoginError):
    """Xfinity asked for a verification code this integration cannot enter."""


class BrowserlessError(XfinityLoginError):
    """Browserless rejected the key or could not run the browser."""


class XfinityTokenExchangeError(XfinityLoginError):
    """The OAuth token exchange endpoint rejected or failed the request."""


class XfinityInvalidCallbackError(XfinityLoginError):
    """The OAuth callback URL was invalid, corrupted, or mismatched."""


class XfinityBrowserSessionExpiredError(XfinityLoginError):
    """The browser authorization session timed out or was already consumed."""


def pkce_authorize_url() -> tuple[str, str, str, str]:
    """Return the authorize URL, PKCE verifier, activity id, and state."""
    verifier = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    activity = str(uuid.uuid4())
    state = secrets.token_urlsafe(24)
    query = urlencode(
        {
            "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_ID,
            "response_type": "code",
            "prompt": "select_account",
            "state": state,
            "scope": "profile",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "activity_id": activity,
            "active_x1_account_count": "true",
            "rm_hint": "true",
            "partner_id": "comcast",
            "mso_partner_hint": "true",
        }
    )
    return f"{AUTH_URL}?{query}", verifier, activity, state


def validate_and_extract_code(callback_input: str, expected_state: str) -> str:
    """Validate and extract the authorization code from the complete callback URL."""
    if not isinstance(callback_input, str) or not callback_input.strip():
        raise XfinityInvalidCallbackError("Callback URL is empty")

    raw = callback_input.strip().strip('"').strip("'").strip()
    try:
        parsed = urlparse(raw)
        params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32)
    except ValueError:
        raise XfinityInvalidCallbackError("Callback URL is malformed") from None
    expected = urlparse(REDIRECT_URI)

    if parsed.scheme != expected.scheme:
        raise XfinityInvalidCallbackError(
            f"Callback URL must begin with {expected.scheme}://"
        )

    if (
        parsed.netloc != expected.netloc
        or parsed.path not in ("", "/")
        or parsed.fragment
        or parsed.params
    ):
        raise XfinityInvalidCallbackError("Callback URL destination is invalid")

    states = params.get("state", [])
    if (
        len(states) != 1
        or not states[0]
        or not states[0].isascii()
        or not hmac.compare_digest(states[0], expected_state)
    ):
        raise XfinityInvalidCallbackError("OAuth state mismatch or missing")

    if "error" in params:
        if params["error"] == ["access_denied"]:
            raise XfinityInvalidCallbackError("OAuth error: access_denied")
        raise XfinityInvalidCallbackError("OAuth authorization failed")

    codes = params.get("code", [])
    if (
        len(codes) != 1
        or not codes[0].startswith("oi-")
        or len(codes[0]) <= 3
        or not codes[0].isascii()
        or any(
            character.isspace() or ord(character) < 32 or ord(character) == 127
            for character in codes[0]
        )
    ):
        raise XfinityInvalidCallbackError(
            "OAuth authorization code missing or malformed"
        )

    return codes[0]


def code_from_callback(url: str, state: str) -> str:
    """Return the authorization code when the callback matches this attempt."""
    return validate_and_extract_code(url, state)


def _failed_step(errors: list, data: dict) -> XfinityLoginError:
    reached_password = bool(data.get("typePass"))
    if reached_password:
        return XfinityMfaRequired("verification required")
    if data.get("waitUser") and not data.get("waitPass"):
        return XfinityLoginRejected("sign-in rejected")
    return BrowserlessError("browserless login did not finish")


async def async_browserless_login(
    session, username: str, password: str, api_key: str
) -> dict:
    """Sign in with Browserless and return the token response. Raises on failure."""
    import aiohttp

    authorize_url, verifier, activity, state = pkce_authorize_url()
    try:
        async with session.post(
            BROWSERLESS_URL,
            params={
                "token": api_key,
                "proxy": "residential",
                "proxyCountry": "us",
                "humanlike": "true",
                "timeout": "110000",
            },
            json={
                "query": _LOGIN,
                "operationName": "Login",
                "variables": {"url": authorize_url, "user": username, "pass": password},
            },
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=120),
        ) as response:
            if response.status == 401:
                raise BrowserlessError("browserless rejected the api key")
            if response.status == 429:
                raise BrowserlessError("browserless rate limited")
            if not 200 <= response.status < 300:
                raise BrowserlessError(f"browserless returned HTTP {response.status}")
            payload = await response.json(content_type=None)
    except aiohttp.ClientError as err:
        raise BrowserlessError("browserless request failed") from err
    except TimeoutError as err:
        raise BrowserlessError("browserless request failed") from err
    if not isinstance(payload, dict):
        raise BrowserlessError("browserless response was not an object")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    callback = (
        (data.get("callback") or {}) if isinstance(data.get("callback"), dict) else {}
    ).get("url")
    if payload.get("errors") or not isinstance(callback, str):
        raise _failed_step(payload.get("errors") or [], data) from None
    code = code_from_callback(callback, state)
    return await _exchange(session, code, verifier, activity)


async def _exchange(session, code: str, verifier: str, activity: str) -> dict:
    import aiohttp

    try:
        async with session.post(
            AUTH_TOKEN_URL,
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "active_x1_account_count": "true",
                "partner_id": "comcast",
                "mso_partner_hint": "true",
                "scope": "profile",
                "rm_hint": "true",
                "grant_type": "authorization_code",
                "code": code,
                "activity_id": activity,
                "redirect_uri": TOKEN_REDIRECT_URI,
                "code_verifier": verifier,
            },
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 14; SM-G991B)",
            },
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as response:
            if response.status in (400, 401):
                raise XfinityLoginRejected("token exchange rejected")
            if response.status < 200 or response.status >= 300:
                raise XfinityTokenExchangeError(
                    f"token endpoint returned HTTP {response.status}"
                )
            payload = await response.json(content_type=None)
    except aiohttp.ClientError as err:
        raise XfinityTokenExchangeError("token exchange failed") from err
    except TimeoutError as err:
        raise XfinityTokenExchangeError("token exchange failed") from err
    if (
        not isinstance(payload, dict)
        or not payload.get("refresh_token")
        or not payload.get("access_token")
    ):
        raise XfinityLoginRejected("token exchange rejected")
    return payload
