"""Browser-based OAuth PKCE authorization for Xfinity without headless browsers."""

from __future__ import annotations

from dataclasses import dataclass
import time

from aiohttp import ClientSession

from .login import (
    XfinityBrowserSessionExpiredError,
    _exchange,
    pkce_authorize_url,
    validate_and_extract_code,
)

DEFAULT_BROWSER_AUTH_TIMEOUT_SECONDS = 900.0


@dataclass(slots=True)
class BrowserAuthorization:
    """Manages an active browser-handoff OAuth authorization session."""

    url: str
    verifier: str
    activity: str
    state: str
    expires_at: float
    consumed: bool = False

    @classmethod
    def create(
        cls, timeout_seconds: float = DEFAULT_BROWSER_AUTH_TIMEOUT_SECONDS
    ) -> BrowserAuthorization:
        """Create a new PKCE authorization URL and session tracker."""
        url, verifier, activity, state = pkce_authorize_url()
        return cls(
            url=url,
            verifier=verifier,
            activity=activity,
            state=state,
            expires_at=time.time() + timeout_seconds,
        )

    def consume(self, callback_url: str) -> tuple[str, str, str]:
        """Validate and consume the callback URL, returning code, verifier, activity."""
        if self.consumed or time.time() >= self.expires_at:
            raise XfinityBrowserSessionExpiredError("Browser sign-in session expired")

        code = validate_and_extract_code(callback_url, self.state)
        self.consumed = True
        return code, self.verifier, self.activity


async def async_complete_browser_auth(
    session: ClientSession,
    browser_auth: BrowserAuthorization,
    callback_url: str,
) -> dict:
    """Exchange authorization code from browser callback for tokens."""
    code, verifier, activity = browser_auth.consume(callback_url)
    return await _exchange(session, code, verifier, activity)
