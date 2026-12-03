"""OAuth 2.0 sign-in for IMAP and SMTP (SASL XOAUTH2), for providers such as Gmail where an app
password isn't always available: a long-lived refresh token is traded for short-lived access
tokens at the provider's token endpoint. Tokens are never logged."""

import http.client
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

# Refresh this long before the access token runs out, so no login races its expiry.
EXPIRY_MARGIN_SECONDS = 60
# Short enough that a stalled token endpoint leaves the health check time to report it.
REQUEST_TIMEOUT_SECONDS = 5
# After a failed refresh, report the same failure this long instead of asking again, so one health
# check (IMAP, then SMTP) never waits on a stalled endpoint twice.
RETRY_AFTER_SECONDS = 30
# The token endpoint's errors that mean the client or the refresh token is wrong or revoked.
REJECTED_ERRORS = frozenset({"invalid_grant", "invalid_client", "unauthorized_client", "invalid_scope"})

Post = Callable[[str, dict[str, str]], object]


class TokenRefreshError(Exception):
    """rejected: the provider refused the client or the refresh token (make new credentials);
    otherwise the token endpoint couldn't be reached or answered oddly."""

    def __init__(self, message: str, rejected: bool) -> None:
        super().__init__(message)
        self.message = message
        self.rejected = rejected


def xoauth2(user: str, access_token: str) -> str:
    """The XOAUTH2 initial client response, before base64 (imaplib and smtplib encode it)."""
    return f"user={user}\x01auth=Bearer {access_token}\x01\x01"


def post_form(url: str, fields: dict[str, str]) -> object:
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(fields).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:  # noqa: S310 (the configured https token URL)
        return json.loads(response.read())


def error_name(error: urllib.error.HTTPError) -> str:
    """The OAuth `error` field of a token endpoint's error answer, or "" if there isn't one."""
    try:
        body = json.loads(error.read())
    except OSError, http.client.HTTPException, ValueError:  # unreadable, cut off or not JSON
        return ""
    name = body.get("error") if isinstance(body, dict) else None
    return name if isinstance(name, str) else ""


class AccessTokens:
    """A cached access token, refreshed when it is about to expire. Safe across threads."""

    def __init__(
        self,
        *,
        token_url: str,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        post: Post = post_form,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._token_url = token_url
        self._fields = {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
        }
        self._post = post
        self._clock = clock
        self._token: str | None = None
        self._expires_at = 0.0
        self._failure: TokenRefreshError | None = None
        self._failed_at = 0.0
        self._lock = threading.Lock()

    def current(self) -> str:
        with self._lock:
            if self._token is None or self._clock() >= self._expires_at:
                if self._failure is not None and self._clock() < self._failed_at + RETRY_AFTER_SECONDS:
                    # A fresh error each time: re-raising one instance from many threads would grow its traceback.
                    raise TokenRefreshError(self._failure.message, self._failure.rejected)
                try:
                    token, lifetime = self._refresh()
                except TokenRefreshError as error:
                    self._failure, self._failed_at = error, self._clock()
                    raise
                self._failure = None
                self._token = token
                self._expires_at = self._clock() + max(0.0, lifetime - EXPIRY_MARGIN_SECONDS)
            return self._token

    def forget(self) -> None:
        """Drop the cached token after a server refused it (revoked early), so the next sign-in
        fetches a fresh one instead of failing until it would have expired."""
        with self._lock:
            self._token = None

    def _refresh(self) -> tuple[str, float]:
        try:
            answer = self._post(self._token_url, self._fields)
        except urllib.error.HTTPError as error:
            name = error_name(error)
            if name in REJECTED_ERRORS:
                raise TokenRefreshError(f"The OAuth token server refused the credentials ({name}).", rejected=True) from error
            raise TokenRefreshError(f"The OAuth token server answered HTTP {error.code}.", rejected=False) from error
        # URLError is an OSError; HTTPException covers a cut-off answer; ValueError a non-JSON one.
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise TokenRefreshError("Can't reach the OAuth token server.", rejected=False) from error
        token = answer.get("access_token") if isinstance(answer, dict) else None
        lifetime = answer.get("expires_in") if isinstance(answer, dict) else None
        if not isinstance(token, str) or not token:
            raise TokenRefreshError("The OAuth token server returned no access token.", rejected=False)
        return token, float(lifetime) if isinstance(lifetime, int | float) else 0.0
