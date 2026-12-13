"""Signing out of IMAP never holds the caller up for long (#95: Gmail sometimes sits on its LOGOUT answer)."""

import imaplib

import pytest
from imap_mailbox.mailbox import LOGOUT_SECONDS, sign_out

from tests.utils.mail_server import IMAP_PORT, MAIL_HOST


def connect() -> imaplib.IMAP4:
    return imaplib.IMAP4(MAIL_HOST, IMAP_PORT, timeout=30)


def test_logout_is_waited_for_only_briefly(mail_server: None, monkeypatch: pytest.MonkeyPatch):
    waited: list[float | None] = []
    logout = imaplib.IMAP4.logout

    def timed_logout(self: imaplib.IMAP4) -> tuple[str, list[bytes]]:
        waited.append(self.sock.gettimeout())
        return logout(self)

    monkeypatch.setattr(imaplib.IMAP4, "logout", timed_logout)
    connection = connect()
    sign_out(connection)

    assert waited == [LOGOUT_SECONDS]
    assert connection.sock.fileno() == -1


def test_a_logout_answer_that_never_comes_still_closes_the_connection(mail_server: None, monkeypatch: pytest.MonkeyPatch):
    def stalled(self: imaplib.IMAP4) -> tuple[str, list[bytes]]:
        raise TimeoutError("The read operation timed out")  # as when the LOGOUT answer is late

    monkeypatch.setattr(imaplib.IMAP4, "logout", stalled)
    connection = connect()
    sign_out(connection)  # doesn't raise

    assert connection.sock.fileno() == -1
