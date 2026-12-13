# OAuth (SASL XOAUTH2) sign-in for the IMAP-based plugins, the fallback for Gmail accounts
# that can't make an app password (spec §7). Google's token endpoint and IMAP/SMTP servers are
# stood in for here; the live run (tests/conformance -k gmail with the GMAIL_OAUTH_* settings)
# signs in for real.
import base64
import hashlib
import http.client
import imaplib
import io
import json
import smtplib
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message

import pytest
from gmail_plugin import oauth_token
from gmail_plugin.mailbox import GmailMailbox
from gmail_plugin.settings import GOOGLE_TOKEN_URL, GmailSettings
from imap_mailbox.mailbox import MailboxError
from imap_mailbox.oauth import AccessTokens, TokenRefreshError, xoauth2
from imap_mailbox.settings import ImapMailboxSettings
from mailbox_contract import ErrorCode
from pydantic import ValidationError

OAUTH = {"oauth_client_id": "client-id", "oauth_client_secret": "client-secret", "oauth_refresh_token": "refresh-token"}


def http_error(status: int, body: object) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(GOOGLE_TOKEN_URL, status, "error", Message(), io.BytesIO(json.dumps(body).encode()))


class FakeTokenEndpoint:
    """Hands out access-1, access-2, … each valid for `lifetime` seconds, and records each request."""

    def __init__(self, lifetime: float = 3600) -> None:
        self.lifetime = lifetime
        self.requests: list[dict[str, str]] = []

    def __call__(self, url: str, fields: dict[str, str]) -> object:
        assert url == GOOGLE_TOKEN_URL
        self.requests.append(fields)
        return {"access_token": f"access-{len(self.requests)}", "expires_in": self.lifetime, "token_type": "Bearer"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def tokens(post: object, clock: Clock | None = None) -> AccessTokens:
    return AccessTokens(
        token_url=GOOGLE_TOKEN_URL,
        client_id="client-id",
        client_secret="client-secret",
        refresh_token="refresh-token",
        post=post,  # type: ignore[arg-type]
        clock=clock or Clock(),
    )


# --- the XOAUTH2 client response ----------------------------------------------------------


def test_xoauth2_is_googles_documented_format():
    assert xoauth2("someone@gmail.com", "ya29.token") == "user=someone@gmail.com\x01auth=Bearer ya29.token\x01\x01"


# --- access tokens ---------------------------------------------------------------------------


def test_a_refresh_token_is_traded_for_an_access_token_and_reused_until_near_expiry():
    endpoint, clock = FakeTokenEndpoint(lifetime=3600), Clock()
    cache = tokens(endpoint, clock)

    assert cache.current() == "access-1"
    assert endpoint.requests == [
        {"grant_type": "refresh_token", "client_id": "client-id", "client_secret": "client-secret", "refresh_token": "refresh-token"}
    ]
    clock.now += 3600 - 61  # still more than a minute left
    assert cache.current() == "access-1"
    clock.now += 2  # inside the last minute: refreshed before Gmail would refuse it
    assert cache.current() == "access-2"
    assert len(endpoint.requests) == 2


def test_a_refused_token_is_forgotten_so_the_next_sign_in_fetches_a_new_one():
    endpoint = FakeTokenEndpoint()
    cache = tokens(endpoint)
    assert cache.current() == "access-1"
    cache.forget()
    assert cache.current() == "access-2"


@pytest.mark.parametrize("error", ["invalid_grant", "invalid_client", "unauthorized_client"])
def test_refused_credentials_are_reported_as_rejected(error):
    def post(url: str, fields: dict[str, str]) -> object:
        raise http_error(400, {"error": error, "error_description": "Token has been expired or revoked."})

    with pytest.raises(TokenRefreshError) as raised:
        tokens(post).current()
    assert raised.value.rejected
    assert error in raised.value.message
    assert "refresh-token" not in raised.value.message  # credentials never reach an error message


@pytest.mark.parametrize(
    "failure",
    [
        http_error(503, {"error": "backend_error"}),
        urllib.error.URLError("no route to host"),
        TimeoutError("timed out"),
        ValueError("not JSON"),
    ],
)
def test_an_unreachable_token_server_is_not_a_credentials_problem(failure):
    def post(url: str, fields: dict[str, str]) -> object:
        raise failure

    with pytest.raises(TokenRefreshError) as raised:
        tokens(post).current()
    assert not raised.value.rejected


def test_a_cut_off_error_answer_is_not_a_credentials_problem():
    class CutOff(io.BytesIO):
        def read(self, *args):
            raise http.client.IncompleteRead(b"{", 30)

    def post(url: str, fields: dict[str, str]) -> object:
        raise urllib.error.HTTPError(GOOGLE_TOKEN_URL, 503, "unavailable", Message(), CutOff())

    with pytest.raises(TokenRefreshError) as raised:
        tokens(post).current()
    assert not raised.value.rejected
    assert "HTTP 503" in raised.value.message


def test_a_cut_off_answer_is_not_a_credentials_problem():
    def post(url: str, fields: dict[str, str]) -> object:
        raise http.client.IncompleteRead(b'{"access_tok', 40)

    with pytest.raises(TokenRefreshError) as raised:
        tokens(post).current()
    assert not raised.value.rejected


def test_a_failed_refresh_isnt_retried_at_once():
    """One health check signs in to IMAP and then SMTP: a stalled endpoint is waited on once."""
    calls: list[str] = []
    clock = Clock()

    def post(url: str, fields: dict[str, str]) -> object:
        calls.append(url)
        if len(calls) == 1:
            raise TimeoutError("timed out")
        return {"access_token": "access", "expires_in": 3600}

    cache = tokens(post, clock)
    errors = []
    for _ in range(2):
        with pytest.raises(TokenRefreshError) as raised:
            cache.current()
        errors.append(raised.value)
    assert len(calls) == 1
    assert errors[1] is not errors[0]
    assert (errors[1].message, errors[1].rejected) == (errors[0].message, errors[0].rejected)
    clock.now += 31
    assert cache.current() == "access"
    assert len(calls) == 2


@pytest.mark.parametrize("answer", [{}, {"access_token": ""}, ["not", "an", "object"]])
def test_an_answer_without_an_access_token_is_an_error(answer):
    with pytest.raises(TokenRefreshError, match="no access token"):
        tokens(lambda url, fields: answer).current()


# --- settings: one way to sign in -----------------------------------------------------------


def test_settings_take_a_password_or_oauth():
    assert not ImapMailboxSettings(account="a@example.com", username="a", password="secret").uses_oauth
    oauth = ImapMailboxSettings(account="a@example.com", username="a", oauth_token_url=GOOGLE_TOKEN_URL, **OAUTH)
    assert oauth.uses_oauth


@pytest.mark.parametrize(
    "settings",
    [
        {},  # neither
        {"password": "secret", **OAUTH},  # both
        {"oauth_client_id": "client-id", "oauth_refresh_token": "refresh-token"},  # OAuth without its secret
        dict(OAUTH),  # OAuth without a token URL (the generic plugin has no default)
        {"oauth_token_url": "http://oauth2.example.com/token", **OAUTH},  # credentials in cleartext
        {"oauth_token_url": GOOGLE_TOKEN_URL, "tls": "none", **OAUTH},  # bearer token in cleartext
        {"oauth_token_url": GOOGLE_TOKEN_URL, "smtp_tls": "none", **OAUTH},
    ],
)
def test_settings_refuse_anything_but_exactly_one_way(settings):
    with pytest.raises(ValidationError):
        ImapMailboxSettings(account="a@example.com", username="a", **settings)


def test_plain_smtp_without_login_is_fine_with_oauth():
    settings = ImapMailboxSettings(
        account="a@example.com", username="a", oauth_token_url=GOOGLE_TOKEN_URL, smtp_tls="none", smtp_login=False, **OAUTH
    )
    assert settings.uses_oauth


def test_a_refused_setting_never_echoes_the_credentials():
    with pytest.raises(ValidationError) as raised:
        ImapMailboxSettings(account="a@example.com", username="a", password="app-password-value", **OAUTH)
    for secret in ("app-password-value", "client-secret", "refresh-token"):
        assert secret not in str(raised.value)


def test_gmail_oauth_needs_only_the_three_values():
    settings = GmailSettings(account="someone@gmail.com", **OAUTH)  # type: ignore[arg-type]
    assert settings.uses_oauth
    assert settings.oauth_token_url == GOOGLE_TOKEN_URL
    assert settings.username == "someone@gmail.com"


# --- signing in -------------------------------------------------------------------------------


def oauth_mailbox(endpoint: object) -> GmailMailbox:
    mailbox = GmailMailbox(GmailSettings(account="someone@gmail.com", **OAUTH))  # type: ignore[arg-type]
    mailbox._tokens = tokens(endpoint)
    return mailbox


class FakeImap:
    """Answers AUTHENTICATE the way imaplib's caller sees it: the mechanism and each challenge."""

    def __init__(self, accept: bool) -> None:
        self.accept = accept
        self.answers: list[bytes] = []
        self.mechanism = ""

    def authenticate(self, mechanism: str, respond):
        self.mechanism = mechanism
        self.answers.append(respond(b""))
        if not self.accept:
            # Gmail's refusal: an error challenge, answered with an empty line, then NO.
            self.answers.append(respond(b'{"status":"400","schemes":"Bearer","scope":"https://mail.google.com/"}'))
            raise imaplib.IMAP4.error("AUTHENTICATE failed")
        return "OK", [b"Success"]


def test_imap_signs_in_with_xoauth2():
    endpoint = FakeTokenEndpoint()
    mailbox = oauth_mailbox(endpoint)
    connection = FakeImap(accept=True)

    mailbox._imap_sign_in(connection, mailbox._oauth_response())  # type: ignore[arg-type]

    assert connection.mechanism == "XOAUTH2"
    assert connection.answers == [b"user=someone@gmail.com\x01auth=Bearer access-1\x01\x01"]


def test_a_refused_imap_sign_in_answers_the_error_challenge_empty_and_drops_the_token():
    endpoint = FakeTokenEndpoint()
    mailbox = oauth_mailbox(endpoint)
    connection = FakeImap(accept=False)

    with pytest.raises(imaplib.IMAP4.error):
        mailbox._imap_sign_in(connection, mailbox._oauth_response())  # type: ignore[arg-type]

    assert connection.answers[1] == b""
    assert mailbox._oauth_response() == xoauth2("someone@gmail.com", "access-2")


class RecordingSmtp(smtplib.SMTP):
    """smtplib's own AUTH code, with the server's replies scripted instead of a socket."""

    def __init__(self, replies: list[tuple[int, bytes]]) -> None:
        super().__init__()  # no host: doesn't connect
        self.replies = replies
        self.sent: list[str] = []
        self.ehlo_resp = b"smtp.gmail.com"
        self.esmtp_features = {"auth": "LOGIN PLAIN XOAUTH2"}
        self.does_esmtp = True

    def docmd(self, cmd: str, args: str = "") -> tuple[int, bytes]:
        self.sent.append(f"{cmd} {args}".strip())
        return self.replies.pop(0)


def test_smtp_signs_in_with_xoauth2_as_an_initial_response():
    mailbox = oauth_mailbox(FakeTokenEndpoint())
    connection = RecordingSmtp([(235, b"2.7.0 Accepted")])

    mailbox._smtp_sign_in(connection, mailbox._oauth_response())

    expected = base64.b64encode(b"user=someone@gmail.com\x01auth=Bearer access-1\x01\x01").decode()
    assert connection.sent == [f"AUTH XOAUTH2 {expected}"]


def test_a_refused_smtp_sign_in_answers_the_error_challenge_empty_and_drops_the_token():
    mailbox = oauth_mailbox(FakeTokenEndpoint())
    challenge = base64.b64encode(b'{"status":"400","schemes":"Bearer","scope":"https://mail.google.com/"}')
    connection = RecordingSmtp([(334, challenge), (535, b"5.7.8 Username and Password not accepted")])

    with pytest.raises(smtplib.SMTPAuthenticationError):
        mailbox._smtp_sign_in(connection, mailbox._oauth_response())

    assert connection.sent[1] == ""  # the empty answer to Google's error challenge
    assert mailbox._oauth_response() == xoauth2("someone@gmail.com", "access-2")


def test_revoked_credentials_are_an_auth_failure_with_the_fix():
    def post(url: str, fields: dict[str, str]) -> object:
        raise http_error(400, {"error": "invalid_grant"})

    mailbox = oauth_mailbox(post)
    with pytest.raises(MailboxError) as raised:
        mailbox._oauth_response()
    assert raised.value.code == ErrorCode.AUTH_FAILED
    assert "gmail-oauth-token" in raised.value.message


def test_an_unreachable_token_server_is_reported_as_unavailable():
    def post(url: str, fields: dict[str, str]) -> object:
        raise urllib.error.URLError("no route to host")

    mailbox = oauth_mailbox(post)
    with pytest.raises(MailboxError) as raised:
        mailbox._oauth_response()
    assert raised.value.code == ErrorCode.UNAVAILABLE


def test_gmail_explains_a_rejected_oauth_sign_in_without_mentioning_app_passwords():
    message = oauth_mailbox(FakeTokenEndpoint()).login_rejected_message("IMAP")
    assert "gmail-oauth-token" in message
    assert "app password" not in message


def test_password_sign_in_is_unchanged():
    mailbox = GmailMailbox(GmailSettings(account="someone@gmail.com", password="app-password"))  # type: ignore[arg-type]
    assert mailbox._oauth_response() is None
    assert "app password" in mailbox.login_rejected_message("IMAP")


# --- gmail-oauth-token: getting the refresh token once ----------------------------------------


def client_file(tmp_path, content: object):
    path = tmp_path / "client_secret.json"
    path.write_text(json.dumps(content))
    return path


def test_the_desktop_client_file_gives_the_id_and_secret(tmp_path):
    path = client_file(tmp_path, {"installed": {"client_id": "id.apps.googleusercontent.com", "client_secret": "GOCSPX-x"}})
    assert oauth_token.desktop_client(path) == ("id.apps.googleusercontent.com", "GOCSPX-x")


@pytest.mark.parametrize("content", [{"web": {"client_id": "id", "client_secret": "s"}}, {"installed": {"client_id": "id"}}, []])
def test_anything_but_a_desktop_client_is_refused(tmp_path, content):
    with pytest.raises(oauth_token.SetupError):
        oauth_token.desktop_client(client_file(tmp_path, content))


def test_the_pkce_challenge_matches_rfc_7636():
    # RFC 7636 appendix B's published example verifier and challenge: public test values, not a secret.
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"  # ggignore
    assert oauth_token.code_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"  # ggignore


def test_the_consent_page_asks_for_offline_mail_access_with_pkce():
    url = oauth_token.authorization_url(
        client_id="id", redirect_uri="http://127.0.0.1:5000", verifier="v" * 43, state="s1", account="someone@gmail.com"
    )
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert query["scope"] == "https://mail.google.com/"
    assert query["access_type"] == "offline"
    assert query["prompt"] == "consent"
    assert query["code_challenge_method"] == "S256"
    assert query["code_challenge"] == base64.urlsafe_b64encode(hashlib.sha256(b"v" * 43).digest()).rstrip(b"=").decode()
    assert query["login_hint"] == "someone@gmail.com"
    assert query["redirect_uri"] == "http://127.0.0.1:5000"


def test_the_browser_redirect_gives_the_code_only_with_the_right_state():
    assert oauth_token.callback_code("/?state=s1&code=abc&scope=https://mail.google.com/", "s1") == "abc"
    assert oauth_token.callback_code("/favicon.ico", "s1") is None
    # A redirect for another run (stale, or not ours) is ignored rather than ending this one.
    assert oauth_token.callback_code("/?state=other&code=abc", "s1") is None
    assert oauth_token.callback_code("/?error=access_denied&state=other", "s1") is None
    with pytest.raises(oauth_token.SetupError, match="access_denied"):
        oauth_token.callback_code("/?error=access_denied&state=s1", "s1")


def test_the_loopback_server_waits_for_googles_redirect():
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # no proxy for 127.0.0.1
    statuses: list[int] = []

    def browser(port: int) -> None:
        # Browsers ask for a favicon too; that mustn't end the wait.
        for path in ("/favicon.ico", "/?state=s1&code=the-code"):
            try:
                with direct.open(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
                    statuses.append(response.status)
            except urllib.error.HTTPError as error:
                statuses.append(error.code)

    with oauth_token.LoopbackServer("s1") as server:
        thread = threading.Thread(target=browser, args=(server.server_port,))
        thread.start()
        assert oauth_token.wait_for_code(server) == "the-code"
        thread.join(timeout=5)
    assert statuses == [404, 200]


def test_an_idle_browser_connection_doesnt_hold_up_the_redirect(monkeypatch):
    monkeypatch.setattr(oauth_token.CallbackHandler, "timeout", 0.5)
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    statuses: list[int] = []

    with oauth_token.LoopbackServer("s1") as server:
        port = server.server_port
        idle = socket.create_connection(("127.0.0.1", port))  # a spare connection that never sends

        def browser() -> None:
            with direct.open(f"http://127.0.0.1:{port}/?state=s1&code=the-code", timeout=5) as response:
                statuses.append(response.status)

        thread = threading.Thread(target=browser)
        thread.start()
        assert oauth_token.wait_for_code(server, wait_seconds=10) == "the-code"
        thread.join(timeout=5)
        idle.close()
    assert statuses == [200]


def test_the_wait_gives_up_after_its_deadline():
    with oauth_token.LoopbackServer("s1") as server, pytest.raises(oauth_token.SetupError, match="No answer"):
        oauth_token.wait_for_code(server, wait_seconds=0.2)


def test_the_code_is_exchanged_for_the_refresh_token(monkeypatch):
    sent = {}

    class Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(request, timeout):
        sent["url"] = request.full_url
        sent["fields"] = dict(urllib.parse.parse_qsl(request.data.decode()))
        return Answer(json.dumps({"access_token": "a", "refresh_token": "1//refresh", "expires_in": 3599}).encode())

    monkeypatch.setattr(oauth_token.urllib.request, "urlopen", urlopen)
    refresh = oauth_token.exchange_code(
        client_id="id", client_secret="secret", code="the-code", verifier="v" * 43, redirect_uri="http://127.0.0.1:5000"
    )

    assert refresh == "1//refresh"
    assert sent["url"] == "https://oauth2.googleapis.com/token"
    assert sent["fields"] == {
        "grant_type": "authorization_code",
        "client_id": "id",
        "client_secret": "secret",
        "code": "the-code",
        "code_verifier": "v" * 43,
        "redirect_uri": "http://127.0.0.1:5000",
    }
