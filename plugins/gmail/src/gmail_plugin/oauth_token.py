# /// script
# requires-python = ">=3.14"
# ///
"""Get the refresh token for Gmail's OAuth sign-in, once, on a machine with a browser.

    gmail-oauth-token client_secret.json --account you@gmail.com

(or, without installing anything: `uv run plugins/gmail/src/gmail_plugin/oauth_token.py …`).
`client_secret.json` is the Desktop app OAuth client downloaded from Google Cloud
(plugins/gmail/README.md). The script opens Google's consent page; sign in as the Gmail account
and allow access. It then prints the client id, client secret and refresh token to store as
secrets. Standard library only, so it runs anywhere Python does.
"""

import argparse
import base64
import hashlib
import http.client
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
# Google's scope for IMAP, SMTP and POP; Gmail's narrower scopes don't cover IMAP.
SCOPE = "https://mail.google.com/"
WAIT_SECONDS = 300
# How long one browser connection may take to send its request, so an idle one (browsers open
# spare connections) can't hold up the redirect queued behind it.
REQUEST_SECONDS = 10


class SetupError(Exception):
    pass


def desktop_client(path: Path) -> tuple[str, str]:
    """(client id, client secret) from a downloaded Desktop app client file."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise SetupError(f"Can't read {path}: {error}") from error
    client = data.get("installed") if isinstance(data, dict) else None
    if not isinstance(client, dict):
        raise SetupError(f"{path} isn't a Desktop app OAuth client. Create one with the application type Desktop app.")
    client_id, client_secret = client.get("client_id"), client.get("client_secret")
    if not (isinstance(client_id, str) and client_id and isinstance(client_secret, str) and client_secret):
        raise SetupError(f"{path} has no client_id or client_secret.")
    return client_id, client_secret


def code_challenge(verifier: str) -> str:
    """PKCE S256: base64url, no padding, of the verifier's SHA-256."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def authorization_url(*, client_id: str, redirect_uri: str, verifier: str, state: str, account: str | None) -> str:
    query = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",  # so Google issues a refresh token even if this account consented before
        "code_challenge": code_challenge(verifier),
        "code_challenge_method": "S256",
        "state": state,
    }
    if account:
        query["login_hint"] = account
    return f"{AUTHORIZATION_URL}?{urllib.parse.urlencode(query)}"


def callback_code(path: str, state: str) -> str | None:
    """The authorization code from Google's redirect for this request; None for anything else (a
    favicon, or a stale redirect from an earlier run), which is ignored while the wait goes on."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
    if query.get("state") != [state]:
        return None
    if "error" in query:
        raise SetupError(f"Google didn't grant access: {query['error'][0]}.")
    if "code" not in query:
        return None
    return query["code"][0]


class LoopbackServer(HTTPServer):
    """Takes Google's redirect to http://127.0.0.1:<port> and keeps the code (or the refusal)."""

    def __init__(self, state: str) -> None:
        self.state = state
        self.code: str | None = None
        self.error: SetupError | None = None
        self.timed_out = False
        super().__init__(("127.0.0.1", 0), CallbackHandler)
        self.timeout = WAIT_SECONDS

    def handle_timeout(self) -> None:
        self.timed_out = True


class CallbackHandler(BaseHTTPRequestHandler):
    server: LoopbackServer
    timeout = REQUEST_SECONDS

    def do_GET(self) -> None:
        try:
            code = callback_code(self.path, self.server.state)
        except SetupError as error:
            self.server.error = error
            self.answer(400, str(error))
            return
        if code is None:
            self.answer(404, "Not found.")
            return
        self.server.code = code
        self.answer(200, "Done. You can close this tab and go back to the terminal.")

    def answer(self, status: int, text: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, format: str, *args: object) -> None:
        """Quiet: the request line carries the authorization code."""


def wait_for_code(server: LoopbackServer, wait_seconds: float = WAIT_SECONDS) -> str:
    deadline = time.monotonic() + wait_seconds
    while server.code is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or server.timed_out:
            raise SetupError(f"No answer from the browser within {wait_seconds / 60:g} minutes.")
        server.timeout = remaining  # the whole wait, not each connection's
        server.handle_request()
        if server.error is not None:
            raise server.error
    return server.code


def exchange_code(*, client_id: str, client_secret: str, code: str, verifier: str, redirect_uri: str) -> str:
    fields = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": redirect_uri,
    }
    request = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(fields).encode(), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 (Google's https token URL)
            answer = json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            detail = error.read().decode(errors="replace")
        except OSError, http.client.HTTPException:  # the error body itself was cut off or stalled
            detail = "no details"
        raise SetupError(f"Google refused the code (HTTP {error.code}): {detail}") from error
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise SetupError(f"Can't reach Google's token server: {error}") from error
    refresh_token = answer.get("refresh_token") if isinstance(answer, dict) else None
    if not isinstance(refresh_token, str) or not refresh_token:
        raise SetupError("Google returned no refresh token. Run the command again.")
    return refresh_token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Get the refresh token for the Gmail plugin's OAuth sign-in.")
    parser.add_argument("client_file", type=Path, help="the Desktop app OAuth client JSON downloaded from Google Cloud")
    parser.add_argument("--account", help="the Gmail address to sign in as (pre-fills Google's sign-in page)")
    parser.add_argument("--no-browser", action="store_true", help="only print the address to open")
    arguments = parser.parse_args(argv)
    try:
        client_id, client_secret = desktop_client(arguments.client_file)
        verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(16)
        with LoopbackServer(state) as server:
            redirect_uri = f"http://127.0.0.1:{server.server_port}"
            url = authorization_url(
                client_id=client_id, redirect_uri=redirect_uri, verifier=verifier, state=state, account=arguments.account
            )
            print("Open this page in a browser on this machine, sign in as the Gmail account and allow access:\n")
            print(url, "\n", flush=True)
            if not arguments.no_browser:
                webbrowser.open(url)
            code = wait_for_code(server)
        refresh_token = exchange_code(
            client_id=client_id, client_secret=client_secret, code=code, verifier=verifier, redirect_uri=redirect_uri
        )
    except SetupError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print("Store these three values as secrets (they are credentials: don't paste them anywhere else):\n")
    print(f"MAILBOX_OAUTH_CLIENT_ID / GMAIL_OAUTH_CLIENT_ID          = {client_id}")
    print(f"MAILBOX_OAUTH_CLIENT_SECRET / GMAIL_OAUTH_CLIENT_SECRET  = {client_secret}")
    print(f"MAILBOX_OAUTH_REFRESH_TOKEN / GMAIL_OAUTH_REFRESH_TOKEN  = {refresh_token}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
