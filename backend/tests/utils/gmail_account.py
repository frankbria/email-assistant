# backend/tests/utils/gmail_account.py
"""A disposable Gmail account standing in for a GreenMail mailbox, for the live conformance run.

Opt in with GMAIL_ADDRESS and either GMAIL_APP_PASSWORD (an app password, never your Google
password) or, where Google offers no app password, GMAIL_OAUTH_CLIENT_ID, GMAIL_OAUTH_CLIENT_SECRET
and GMAIL_OAUTH_REFRESH_TOKEN (from `gmail-oauth-token`, plugins/gmail/README.md). Use an account
you can lose: the suite archives everything in its inbox before each test.
"""

import imaplib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage

from gmail_plugin.settings import GOOGLE_TOKEN_URL
from imap_mailbox.mailbox import sign_out
from imap_mailbox.oauth import AccessTokens, xoauth2

from tests.utils.mail_server import Mailbox, build_message

ADDRESS_ENV, APP_KEY_ENV = "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"
# The plugin's OAuth settings → the environment variables holding them.
OAUTH_ENV = {
    "MAILBOX_OAUTH_CLIENT_ID": "GMAIL_OAUTH_CLIENT_ID",
    "MAILBOX_OAUTH_CLIENT_SECRET": "GMAIL_OAUTH_CLIENT_SECRET",
    "MAILBOX_OAUTH_REFRESH_TOKEN": "GMAIL_OAUTH_REFRESH_TOKEN",
}
GMAIL_ADDRESS = os.environ.get(ADDRESS_ENV, "")
GMAIL_APP_KEY = os.environ.get(APP_KEY_ENV, "")
# An app password wins when both are set, as with the plugin's settings (which take one or the other).
GMAIL_OAUTH = not GMAIL_APP_KEY and all(os.environ.get(name) for name in OAUTH_ENV.values())
GMAIL_CONFIGURED = bool(GMAIL_ADDRESS and (GMAIL_APP_KEY or GMAIL_OAUTH))
NOT_CONFIGURED = f"set {ADDRESS_ENV} and {APP_KEY_ENV}, or {ADDRESS_ENV} and {', '.join(OAUTH_ENV.values())}"


def plugin_env_from() -> dict[str, str]:
    """The plugin's settings → the environment variables that hold them (plugins.yaml env_from)."""
    sign_in = OAUTH_ENV if GMAIL_OAUTH else {"MAILBOX_PASSWORD": APP_KEY_ENV}
    return {"MAILBOX_ACCOUNT": ADDRESS_ENV, **sign_in}


def plugin_settings() -> dict[str, str]:
    """The same settings with their values, for tests that write their own plugins.yaml."""
    return {setting: os.environ.get(variable, "") for setting, variable in plugin_env_from().items()}


def oauth_tokens() -> AccessTokens | None:
    if not GMAIL_OAUTH:
        return None
    return AccessTokens(
        token_url=GOOGLE_TOKEN_URL,
        client_id=os.environ[OAUTH_ENV["MAILBOX_OAUTH_CLIENT_ID"]],
        client_secret=os.environ[OAUTH_ENV["MAILBOX_OAUTH_CLIENT_SECRET"]],
        refresh_token=os.environ[OAUTH_ENV["MAILBOX_OAUTH_REFRESH_TOKEN"]],
    )


# The suite's folder names → Gmail's (English interface).
FOLDERS = {"Archive": "[Gmail]/All Mail", "Sent": "[Gmail]/Sent Mail"}


@dataclass
class GmailAccount(Mailbox):
    password: str = ""
    tokens: AccessTokens | None = None

    @contextmanager
    def imap(self) -> Iterator[imaplib.IMAP4]:
        connection = imaplib.IMAP4_SSL("imap.gmail.com", timeout=30)
        try:
            if self.tokens is None:
                connection.login(self.address, self.password)
            else:
                answers = iter([xoauth2(self.address, self.tokens.current()).encode()])
                connection.authenticate("XOAUTH2", lambda _challenge: next(answers, b""))
            yield connection
        finally:
            sign_out(connection)  # Gmail sometimes holds a LOGOUT answer past the 30-second read timeout (#95)

    def create_folder(self, folder: str) -> None:
        """Gmail already has its archive (All Mail) and Sent."""

    def deliver(self, *, sender: str, subject: str, body: str) -> str:
        """Arrives in the inbox: an APPEND, since mail sent from outside would need a second account."""
        return self.append("INBOX", sender=sender, subject=subject, body=body)

    def append(
        self,
        folder: str,
        *,
        sender: str,
        subject: str,
        body: str,
        to: str | None = None,
        received: datetime | None = None,
        headers: dict[str, str] | None = None,
    ) -> str:
        message = build_message(sender=sender, to=to or self.address, subject=subject, body=body)
        for name, value in (headers or {}).items():
            message[name] = value
        with self.imap() as connection:
            status, _ = connection.append(f'"{FOLDERS.get(folder, folder)}"', None, received, message.as_bytes())
            assert status == "OK", f"APPEND to {folder} failed"
        return message["Message-ID"]

    def messages(self, folder: str) -> list[EmailMessage]:
        return super().messages(f'"{FOLDERS.get(folder, folder)}"')

    def empty_inbox(self) -> None:
        """Archive (never delete) everything in the inbox, so each test starts from an empty one."""
        with self.imap() as connection:
            status, detail = connection.select("INBOX")
            assert status == "OK", f"SELECT INBOX failed: {detail}"
            _, found = connection.uid("SEARCH", None, "ALL")
            if found and found[0]:
                status, detail = connection.uid("MOVE", "1:*", f'"{FOLDERS["Archive"]}"')
                assert status == "OK", f"Emptying the inbox failed: {detail}"


def gmail_account() -> GmailAccount:
    account = GmailAccount(address=GMAIL_ADDRESS, password=GMAIL_APP_KEY, tokens=oauth_tokens())
    account.empty_inbox()
    return account
