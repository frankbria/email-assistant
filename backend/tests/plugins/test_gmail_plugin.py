# Gmail plugin (#96). GreenMail has no X-GM extensions, so Gmail's response parsing is tested
# on Gmail-format response bytes, and everything else (settings, push over IDLE, the tool set)
# against GreenMail behind the TLS stand-in. The whole contract runs live in
# tests/conformance with GMAIL_ADDRESS and GMAIL_APP_PASSWORD set.
import asyncio
import imaplib
import os
import sys
from email import message_from_bytes, policy
from email.message import EmailMessage

import pytest
from gmail_plugin import mailbox as gmail_mailbox
from gmail_plugin.mailbox import (
    AUTO_EXPUNGE_WARNING,
    PROBE_LABEL,
    PROBE_LEFT_BEHIND,
    GmailMailbox,
    append_uid,
    gmail_ids,
    gmail_labels,
    probe_expunged,
    server_text,
    special_folder,
    trash_folder,
)
from gmail_plugin.settings import GmailSettings
from imap_mailbox.mailbox import MailboxError
from mailbox_contract import INBOX_URI, Capability, ErrorCode, MailboxInfo
from pydantic import ValidationError

from app.plugins.config import PluginConfig, StdioTransport
from app.plugins.registry import PluginRegistry
from tests.conformance.test_no_permanent_remove import DESTRUCTIVE_NAME
from tests.utils.mail_server import Mailbox
from tests.utils.tls_relay import fake_bridge

# The first line of Gmail's answer to UID FETCH n (X-GM-MSGID X-GM-THRID BODY.PEEK[]).
FETCH_LINE = b"7 (X-GM-THRID 1278455344230334865 X-GM-MSGID 1278455344230334866 UID 42 BODY[] {312}"
RAW_MESSAGE = (
    b"From: ana@example.com\r\nTo: owner@example.com\r\nSubject: Q3\r\nMessage-ID: <q3@example.com>\r\nX-GM-MSGID: 1\r\n\r\nThursday?\r\n"
)


def gmail(**overrides: object) -> GmailMailbox:
    return GmailMailbox(GmailSettings(account="owner@example.com", password="unused", **overrides))  # type: ignore[arg-type]


def parsed(raw: bytes) -> EmailMessage:
    message = message_from_bytes(raw, policy=policy.default)
    assert isinstance(message, EmailMessage)
    return message


# --- X-GM-MSGID / X-GM-THRID ----------------------------------------------------------


def test_ids_are_read_from_the_fetch_line():
    assert gmail_ids(FETCH_LINE) == {"MSGID": "1278455344230334866", "THRID": "1278455344230334865"}


def test_the_ref_is_the_servers_msgid_and_a_forged_header_is_replaced():
    mailbox, message = gmail(), parsed(RAW_MESSAGE)

    mailbox._add_server_headers(message, FETCH_LINE)
    summary = mailbox._summary(message)

    assert summary.ref == "1278455344230334866" and summary.message_id == "<q3@example.com>"
    assert message.get_all("X-GM-MSGID") == ["1278455344230334866"]
    assert message["X-GM-THRID"] == "1278455344230334865"


def test_a_fetch_without_msgid_is_an_error_not_a_message_without_a_ref():
    with pytest.raises(MailboxError) as raised:
        gmail()._add_server_headers(parsed(RAW_MESSAGE), b"7 (UID 42 BODY[] {312}")

    assert raised.value.code == ErrorCode.UNAVAILABLE


@pytest.mark.parametrize("ref", ["<q3@example.com>", "12 OR ALL", "1\r\nA1 LOGOUT", "١٢٣", "1" * 21, ""])
def test_refs_that_arent_gmail_ids_are_not_found_without_reaching_the_server(ref: str):
    assert gmail()._find_uid(None, "INBOX", ref) is None  # type: ignore[arg-type]  # never touched


# --- X-GM-LABELS ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "labels"),
    [
        ([b"3 (X-GM-LABELS (\\Inbox \\Important) UID 12)"], {"\\inbox", "\\important"}),
        ([b'3 (X-GM-LABELS ("\\\\Inbox" "\\\\Sent" Work) UID 12)'], {"\\inbox", "\\sent", "work"}),
        ([b'3 (X-GM-LABELS ("\\Inbox" "\\Important") UID 12)'], {"\\inbox", "\\important"}),
        ([b"3 (UID 12 X-GM-LABELS ())"], set()),
        ([b'3 (X-GM-LABELS ("Inbox (old)" "say \\"hi\\"") UID 12)'], {"inbox (old)", 'say "hi"'}),
        ([(b"3 (X-GM-LABELS (\\Important {6}", b"R\xc3\xa9sum"), b" \\Inbox) UID 12)"], {"\\important", "{6}", "\\inbox"}),
    ],
    ids=["atoms", "quoted", "loosely-quoted", "archived", "user-labels", "literal"],
)
def test_labels_are_parsed_from_gmail_responses(response: list[object], labels: set[str]):
    assert gmail_labels(response) == labels


def test_a_user_label_named_inbox_is_not_the_inbox():
    assert "\\inbox" not in gmail_labels([b'3 (X-GM-LABELS ("Inbox (old)" Inbox) UID 12)'])


def test_a_response_without_labels_is_an_error():
    with pytest.raises(MailboxError):
        gmail_labels([b"3 (UID 12)"])


# --- settings ---------------------------------------------------------------------------


def test_defaults_are_gmails_servers_and_folders():
    settings = gmail().settings

    assert (settings.imap_host, settings.imap_port, settings.smtp_host, settings.smtp_port) == (
        "imap.gmail.com",
        993,
        "smtp.gmail.com",
        465,
    )
    assert settings.tls == "ssl" and settings.username == "owner@example.com" and not settings.append_sent
    info = gmail().mailbox_info()
    assert info.folders.model_dump() == {"inbox": "INBOX", "archive": "[Gmail]/All Mail", "sent": "[Gmail]/Sent Mail"}
    assert info.capabilities == [Capability.PUSH] and info.plugin_name == "gmail"


def test_port_587_uses_starttls_unless_set_otherwise():
    assert gmail(smtp_port=587).settings.smtp_tls == "starttls"
    assert gmail(smtp_port=587, smtp_tls="ssl").settings.smtp_tls == "ssl"
    assert gmail().settings.smtp_tls is None


def test_gmail_connections_must_be_encrypted():
    for field in ("tls", "imap_tls", "smtp_tls"):
        with pytest.raises(ValidationError, match="TLS"):
            gmail(**{field: "none"})


def test_address_and_app_password_come_from_the_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MAILBOX_ACCOUNT", "owner@example.com")
    monkeypatch.setenv("MAILBOX_PASSWORD", "unused")
    monkeypatch.setenv("MAILBOX_SMTP_PORT", "587")
    monkeypatch.setenv("MAILBOX_FOLDER_ARCHIVE", "[Google Mail]/All Mail")

    settings = GmailSettings()  # type: ignore[call-arg]

    assert settings.username == "owner@example.com" and settings.password == "unused"
    assert settings.smtp_tls == "starttls" and settings.folder_archive == "[Google Mail]/All Mail"


def test_the_plugin_refuses_to_start_without_an_app_password_or_oauth(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MAILBOX_ACCOUNT", "owner@example.com")
    for name in ("MAILBOX_PASSWORD", "MAILBOX_OAUTH_CLIENT_ID", "MAILBOX_OAUTH_CLIENT_SECRET", "MAILBOX_OAUTH_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(ValidationError, match="Set MAILBOX_PASSWORD, or all of MAILBOX_OAUTH_"):
        GmailSettings()  # type: ignore[call-arg]


# --- the running plugin: push over IDLE ----------------------------------------------------


async def test_new_mail_is_pushed_over_idle_and_no_tool_removes_mail(mailbox: Mailbox):
    """The plugin as the app runs it (stdio, secrets via env_from), on GreenMail over pinned TLS."""
    bridge = fake_bridge()
    environment = {
        "MAILBOX_ACCOUNT": mailbox.address,
        "MAILBOX_PASSWORD": "unused",
        "MAILBOX_IMAP_HOST": "127.0.0.1",
        "MAILBOX_IMAP_PORT": str(bridge.imap_port),
        "MAILBOX_SMTP_HOST": "127.0.0.1",
        "MAILBOX_SMTP_PORT": str(bridge.smtp_port),
        "MAILBOX_CA_CERT_PATH": str(bridge.cert),
    }
    for name, value in environment.items():
        os.environ[f"GMAIL_TEST_{name}"] = value
    config = PluginConfig(
        id="gmail",
        transport=StdioTransport(
            type="stdio",
            command=sys.executable,
            args=["-m", "gmail_plugin.server"],
            env_from={name: f"GMAIL_TEST_{name}" for name in environment},
        ),
    )
    registry = PluginRegistry()
    await registry.connect_all([config])
    try:
        assert registry.states["gmail"].status == "connected", registry.states["gmail"].reason
        client = registry.clients["gmail"]
        info = MailboxInfo.model_validate((await client.call_tool("mailbox_info", {})).structured_content)
        tools = [tool.name for tool in (await client.list_tools()).tools]
        assert Capability.PUSH in info.capabilities
        assert tools and not [name for name in tools if DESTRUCTIVE_NAME.search(name)]

        async with client.listen(resource_subscriptions=[INBOX_URI]) as subscription:

            async def deliver_until_pushed() -> None:
                # Mail that lands before the plugin is idling (or before the stream is
                # acknowledged) isn't pushed, so keep delivering.
                while True:
                    await asyncio.to_thread(mailbox.deliver, sender="ana@example.com", subject="new", body="x")
                    await asyncio.sleep(1)

            delivering = asyncio.create_task(deliver_until_pushed())
            try:
                event = await asyncio.wait_for(anext(aiter(subscription)), timeout=30)
            finally:
                delivering.cancel()
        assert INBOX_URI in str(event)
    finally:
        await registry.close()


# --- setup: Gmail's Auto-Expunge setting (#97) ------------------------------------------
# IMAP doesn't report the setting, so the plugin probes: it appends a message to a label of its
# own, marks only that message \Deleted and sees whether Gmail drops it at once. GreenMail never auto-expunges
# (the "off" case); the "on" case is Gmail's response data here and the live run in
# test_gmail_setup_live.py.

GMAIL_LIST = [
    b'(\\HasNoChildren) "/" "INBOX"',
    b'(\\All \\HasNoChildren) "/" "[Gmail]/All Mail"',
    b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Papierkorb"',
]


def test_the_trash_is_found_by_its_special_use_flag_whatever_its_name():
    assert trash_folder(GMAIL_LIST) == "[Gmail]/Papierkorb"


def test_all_mail_is_found_by_its_special_use_flag_whatever_its_name():
    listing = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\All \\HasNoChildren) "/" "[Gmail]/Alle Nachrichten"']
    assert special_folder(listing, b"\\all", "[Gmail]/All Mail") == "[Gmail]/Alle Nachrichten"
    # \\Allow-ish words aren't \\All: only the whole flag counts.
    assert special_folder([b'(\\Allfoo) "/" "Other"'], b"\\all", "[Gmail]/All Mail") == "[Gmail]/All Mail"


def test_without_a_special_use_trash_the_english_name_is_assumed():
    assert trash_folder([b'() "." "INBOX"', b'() "." "Trash-ish"']) == "[Gmail]/Trash"


def test_a_refused_probe_names_gmails_reason():
    assert server_text([b"[CANNOT] Unable to append (Failure)"]) == "[CANNOT] Unable to append (Failure)"
    assert server_text([None]) == "no reason given"
    assert len(server_text([b"x" * 500])) == 200


def test_the_probes_uid_comes_from_appenduid():
    assert append_uid([b"[APPENDUID 663 4521] (Success)"]) == ("663", 4521)
    assert append_uid([b"APPEND completed."]) is None


@pytest.mark.parametrize(
    ("response", "expunged"),
    [([None], True), ([b"5 (UID 42 FLAGS (\\Deleted))"], False), ([b"5 (FLAGS (\\Seen \\Deleted) UID 42)"], False)],
    ids=["gone", "kept", "kept-seen"],
)
def test_a_probe_gmail_drops_at_once_means_auto_expunge_is_on(response: list[object], expunged: bool):
    assert probe_expunged(response, "42") is expunged


def test_a_probe_that_kept_no_deleted_flag_tells_nothing():
    with pytest.raises(MailboxError):
        probe_expunged([b"5 (UID 42 FLAGS (\\Seen))"], "42")


def test_another_messages_flags_in_the_same_answer_dont_count():
    # The probe is gone, and Gmail reports another message in the label marked deleted meanwhile.
    assert probe_expunged([b"3 (FLAGS (\\Deleted) UID 17)"], "42") is True
    assert probe_expunged([b"3 (FLAGS (\\Deleted) UID 17)", b"5 (UID 42 FLAGS (\\Deleted))"], "42") is False


def assert_probe_label_kept_empty(mailbox: Mailbox) -> None:
    """The check never removes its label (no safe DELETE-if-empty in IMAP), and leaves nothing in it."""
    with mailbox.imap() as connection:
        assert connection.list('""', f'"{PROBE_LABEL}"')[1] != [None]
    assert flags_by_message_id(mailbox, f'"{PROBE_LABEL}"') == {}


def on_greenmail(mailbox: Mailbox) -> GmailMailbox:
    bridge = fake_bridge()
    return GmailMailbox(
        GmailSettings(  # type: ignore[call-arg]  # the rest default
            account=mailbox.address,
            imap_host="127.0.0.1",
            imap_port=bridge.imap_port,
            password="unused",
            smtp_host="127.0.0.1",
            smtp_port=bridge.smtp_port,
            ca_cert_path=str(bridge.cert),
        )
    )


def flags_by_message_id(mailbox: Mailbox, folder: str) -> dict[str, bytes]:
    with mailbox.imap() as connection:
        connection.select(folder, readonly=True)
        _, data = connection.uid("FETCH", "1:*", "(FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
    return {parsed(item[1])["Message-ID"]: item[0] for item in data if isinstance(item, tuple)}


def test_with_auto_expunge_off_there_is_no_warning_and_the_probe_ends_in_the_trash(mailbox: Mailbox):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    in_inbox = mailbox.deliver(sender="ana@example.com", subject="keep", body="x")
    in_trash = mailbox.append(trash, sender="ana@example.com", subject="trashed by the owner", body="x")
    # Another mail app marked this one deleted: a CLOSE or EXPUNGE anywhere in the probe would remove it.
    marked = mailbox.append(trash, sender="ana@example.com", subject="marked by another app", body="x")
    with mailbox.imap() as connection:
        connection.select(trash)
        connection.uid("STORE", "1:*", "+FLAGS.SILENT", "(\\Deleted)")
        connection.uid("STORE", "1", "-FLAGS.SILENT", "(\\Deleted)")  # in_trash, appended first

    assert on_greenmail(mailbox).setup_warnings().warnings == []

    # The probe ran in its own label (Gmail ignores Auto-Expunge in the Trash), then went to the
    # Trash. The label stays, empty: nothing is ever removed.
    trash_flags = flags_by_message_id(mailbox, trash)
    probes = [flags for message_id, flags in trash_flags.items() if message_id not in (in_trash, marked)]
    assert len(probes) == 1 and b"\\Deleted" in probes[0]
    assert b"\\Deleted" not in trash_flags[in_trash] and b"\\Deleted" in trash_flags[marked]
    assert b"\\Deleted" not in flags_by_message_id(mailbox, "INBOX")[in_inbox]
    assert_probe_label_kept_empty(mailbox)


def test_a_probe_label_already_there_is_reused_and_its_other_mail_kept(mailbox: Mailbox):
    mailbox.create_folder('"[Gmail]/Trash"')
    other = mailbox.append(f'"{PROBE_LABEL}"', sender="ana@example.com", subject="filed here by hand", body="x")

    assert on_greenmail(mailbox).setup_warnings().warnings == []

    # The label isn't empty, so it stays, and the owner's message in it is untouched.
    label_flags = flags_by_message_id(mailbox, f'"{PROBE_LABEL}"')
    assert list(label_flags) == [other] and b"\\Deleted" not in label_flags[other]


def test_when_gmail_refuses_the_probe_the_owner_is_told_why_and_to_check_the_setting(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    def refuse(self: object, *args: object) -> tuple[str, list[bytes]]:
        return "NO", [b"[CANNOT] Unable to append (Failure)"]

    monkeypatch.setattr(imaplib.IMAP4, "append", refuse)
    [warning] = on_greenmail(mailbox).setup_warnings().warnings

    assert "couldn't check" in warning.lower() and "Auto-Expunge" in warning
    assert "[CANNOT] Unable to append (Failure)" in warning


def test_a_refused_probe_isnt_reported_left_behind_when_clean_up_fails(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    def refuse(self: object, *args: object) -> tuple[str, list[bytes]]:
        return "NO", [b"[OVERQUOTA] Account exceeded storage quota"]

    def no_search(self: object, *args: object) -> tuple[str, list[bytes]]:
        raise imaplib.IMAP4.error("SEARCH refused")

    monkeypatch.setattr(imaplib.IMAP4, "append", refuse)
    monkeypatch.setattr(imaplib.IMAP4, "uid", no_search)
    [warning] = on_greenmail(mailbox).setup_warnings().warnings

    assert "[OVERQUOTA]" in warning and PROBE_LEFT_BEHIND not in warning


def test_an_empty_probe_label_the_owner_already_had_is_kept(mailbox: Mailbox):
    mailbox.create_folder('"[Gmail]/Trash"')
    mailbox.create_folder(f'"{PROBE_LABEL}"')

    assert on_greenmail(mailbox).setup_warnings().warnings == []

    assert_probe_label_kept_empty(mailbox)


def test_a_probe_gmail_took_without_saying_where_is_still_put_away(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    append = imaplib.IMAP4.append

    def without_appenduid(self: imaplib.IMAP4, *args: object) -> tuple[str, list[bytes]]:
        status, _ = append(self, *args)  # type: ignore[arg-type]
        return status, [b"APPEND completed"]

    monkeypatch.setattr(imaplib.IMAP4, "append", without_appenduid)
    [warning] = on_greenmail(mailbox).setup_warnings().warnings

    assert "couldn't check" in warning.lower() and "didn't say where" in warning
    # Found again by its Message-ID and moved to the Trash, unmarked; the label stays, empty.
    probes = list(flags_by_message_id(mailbox, trash).values())
    assert len(probes) == 1 and b"\\Deleted" not in probes[0]
    assert_probe_label_kept_empty(mailbox)


def test_a_probe_label_renumbered_mid_check_is_not_trusted(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    response = imaplib.IMAP4.response

    def renumbered(self: imaplib.IMAP4, code: str) -> tuple[str, list[object]]:
        typ, data = response(self, code)
        return (typ, [b"999999"]) if code == "UIDVALIDITY" else (typ, data)

    monkeypatch.setattr(imaplib.IMAP4, "response", renumbered)
    [warning] = on_greenmail(mailbox).setup_warnings().warnings

    assert "couldn't check" in warning.lower() and "changed while the check ran" in warning
    # Nothing was marked by a UID that may not be the probe's; the probe still went to the Trash.
    probes = list(flags_by_message_id(mailbox, trash).values())
    assert len(probes) == 1 and b"\\Deleted" not in probes[0]


def test_a_failed_clean_up_doesnt_hide_auto_expunge_being_on(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    mailbox.create_folder('"[Gmail]/Trash"')
    mailbox.create_folder('"[Gmail]/All Mail"')  # where clean-up looks for a dropped probe
    gmail = on_greenmail(mailbox)

    def refused(*args: object) -> list[int]:
        raise MailboxError(ErrorCode.INTERNAL, "IMAP SEARCH failed")

    # GreenMail never auto-expunges, so stand in for Gmail dropping the probe.
    monkeypatch.setattr(gmail_mailbox, "probe_expunged", lambda fetched, uid: True)
    monkeypatch.setattr(gmail, "_search", refused)

    # The answer still stands, and the owner hears the test message may not be in the Trash.
    assert gmail.setup_warnings().warnings == [AUTO_EXPUNGE_WARNING, PROBE_LEFT_BEHIND]


def test_an_imap_error_mid_check_is_a_warning_and_leaves_the_label_empty(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    mailbox.create_folder('"[Gmail]/Trash"')

    def bad(self: object, *args: object) -> tuple[str, list[bytes]]:
        raise imaplib.IMAP4.error("APPEND command error: BAD [b'Could not parse command']")

    monkeypatch.setattr(imaplib.IMAP4, "append", bad)
    [warning] = on_greenmail(mailbox).setup_warnings().warnings

    assert "couldn't check" in warning.lower() and "Could not parse command" in warning
    assert_probe_label_kept_empty(mailbox)


def test_a_probe_gmail_wouldnt_mark_is_still_put_away(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    uid = imaplib.IMAP4.uid

    def ignoring_store(self: imaplib.IMAP4, command: str, *args: str) -> tuple[str, list[object]]:
        return ("OK", [None]) if command == "STORE" else uid(self, command, *args)

    monkeypatch.setattr(imaplib.IMAP4, "uid", ignoring_store)
    [warning] = on_greenmail(mailbox).setup_warnings().warnings

    assert "couldn't check" in warning.lower() and "didn't mark" in warning
    probes = list(flags_by_message_id(mailbox, trash).values())
    assert len(probes) == 1 and b"\\Deleted" not in probes[0]
    assert_probe_label_kept_empty(mailbox)


@pytest.mark.parametrize(
    "broken", [TimeoutError("The read operation timed out"), imaplib.IMAP4.abort("socket error: EOF")], ids=["timeout", "abort"]
)
def test_a_connection_that_breaks_mid_check_is_a_warning_and_the_probe_is_put_away(
    mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch, broken: Exception
):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)

    def hung(self: object) -> tuple[str, list[bytes]]:
        raise broken

    monkeypatch.setattr(imaplib.IMAP4, "noop", hung)
    [warning] = on_greenmail(mailbox).setup_warnings().warnings

    assert "couldn't check" in warning.lower() and "stopped answering" in warning
    # Put away over a new connection: in the Trash, and the label stays, empty.
    assert len(flags_by_message_id(mailbox, trash)) == 1
    assert_probe_label_kept_empty(mailbox)


@pytest.mark.parametrize(
    "broken", [TimeoutError("The read operation timed out"), imaplib.IMAP4.abort("socket error: EOF")], ids=["timeout", "abort"]
)
@pytest.mark.parametrize("on", [False, True], ids=["off", "on"])
def test_a_connection_that_breaks_while_putting_the_probe_away_keeps_the_answer(
    mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch, broken: Exception, on: bool
):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    listing = imaplib.IMAP4.list
    calls: list[tuple[object, ...]] = []

    def breaks_once(self: imaplib.IMAP4, *args: str) -> tuple[str, list[object]]:
        if args == ('""', "*"):  # only clean-up lists every folder
            calls.append(args)
            if len(calls) == 1:
                raise broken
        return listing(self, *args)

    monkeypatch.setattr(imaplib.IMAP4, "list", breaks_once)
    if on:  # GreenMail never auto-expunges, so stand in for Gmail dropping the probe.
        monkeypatch.setattr(gmail_mailbox, "probe_expunged", lambda fetched, uid: True)

    assert on_greenmail(mailbox).setup_warnings().warnings == ([AUTO_EXPUNGE_WARNING] if on else [])
    # Put away over a new connection all the same.
    assert len(calls) == 2
    if not on:
        assert len(flags_by_message_id(mailbox, trash)) == 1


def test_a_refused_move_falls_back_to_copying_the_probe_to_the_trash(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    uid = imaplib.IMAP4.uid

    def refusing_move(self: imaplib.IMAP4, command: str, *args: str) -> tuple[str, list[object]]:
        return ("NO", [b"[CANNOT] Move refused"]) if command == "MOVE" else uid(self, command, *args)

    monkeypatch.setattr(imaplib.IMAP4, "uid", refusing_move)

    # GreenMail's COPY keeps the source, so the probe is also still in the label: say so.
    assert on_greenmail(mailbox).setup_warnings().warnings == [PROBE_LEFT_BEHIND]
    # The probe still reached the Trash.
    assert len(flags_by_message_id(mailbox, trash)) == 1


def test_a_probe_gmail_wont_move_or_copy_to_the_trash_is_reported(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    uid = imaplib.IMAP4.uid

    def refusing(self: imaplib.IMAP4, command: str, *args: str) -> tuple[str, list[object]]:
        return ("NO", [b"[CANNOT] Refused"]) if command in ("MOVE", "COPY") else uid(self, command, *args)

    monkeypatch.setattr(imaplib.IMAP4, "uid", refusing)

    # Auto-Expunge is off, but the owner hears that the test message wasn't put away.
    assert on_greenmail(mailbox).setup_warnings().warnings == [PROBE_LEFT_BEHIND]
    assert flags_by_message_id(mailbox, trash) == {}


def test_a_check_that_cant_finish_says_when_its_probe_was_left_behind(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    mailbox.create_folder('"[Gmail]/Trash"')
    uid = imaplib.IMAP4.uid

    def refusing(self: imaplib.IMAP4, command: str, *args: str) -> tuple[str, list[object]]:
        if command == "STORE":
            return ("NO", [b"Refused"])
        return ("NO", [b"[CANNOT] Refused"]) if command in ("MOVE", "COPY") else uid(self, command, *args)

    monkeypatch.setattr(imaplib.IMAP4, "uid", refusing)
    [warning] = on_greenmail(mailbox).setup_warnings().warnings

    assert "couldn't check" in warning.lower() and PROBE_LEFT_BEHIND in warning


def test_a_move_gmail_answers_bad_still_falls_back_to_copying(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    uid = imaplib.IMAP4.uid

    def bad_move(self: imaplib.IMAP4, command: str, *args: str) -> tuple[str, list[object]]:
        if command == "MOVE":
            raise imaplib.IMAP4.error("UID command error: BAD [b'Could not parse command']")
        return uid(self, command, *args)

    monkeypatch.setattr(imaplib.IMAP4, "uid", bad_move)

    # GreenMail's COPY keeps the source, so the probe is also still in the label: say so.
    assert on_greenmail(mailbox).setup_warnings().warnings == [PROBE_LEFT_BEHIND]
    assert len(flags_by_message_id(mailbox, trash)) == 1


def test_a_probe_that_cant_be_found_again_is_reported(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    mailbox.create_folder('"[Gmail]/Trash"')
    gmail = on_greenmail(mailbox)
    # Gmail dropped the probe from the label, and All Mail is hidden from IMAP: nowhere to find it.
    monkeypatch.setattr(gmail_mailbox, "probe_expunged", lambda fetched, uid: True)
    monkeypatch.setattr(gmail, "_search", lambda *args: [])

    assert gmail.setup_warnings().warnings == [AUTO_EXPUNGE_WARNING, PROBE_LEFT_BEHIND]


def test_a_move_whose_answer_is_lost_is_found_in_the_trash(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    uid = imaplib.IMAP4.uid

    def lost_answer(self: imaplib.IMAP4, command: str, *args: str) -> tuple[str, list[object]]:
        answer = uid(self, command, *args)
        if command == "MOVE":  # Gmail moved it; the connection dropped before the OK arrived.
            raise imaplib.IMAP4.abort("socket error: EOF")
        return answer

    monkeypatch.setattr(imaplib.IMAP4, "uid", lost_answer)

    assert on_greenmail(mailbox).setup_warnings().warnings == []
    assert len(flags_by_message_id(mailbox, trash)) == 1


def test_a_probe_whose_append_answer_is_lost_counts_as_taken(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    mailbox.create_folder('"[Gmail]/Trash"')
    gmail = on_greenmail(mailbox)
    append = imaplib.IMAP4.append

    def lost_answer(self: imaplib.IMAP4, *args: object) -> tuple[str, list[object]]:
        append(self, *args)  # Gmail took it; the connection dropped before the answer arrived.
        raise imaplib.IMAP4.abort("socket error: EOF")

    monkeypatch.setattr(imaplib.IMAP4, "append", lost_answer)
    # And the retry can't find it (dropped from the label, All Mail hidden from IMAP).
    monkeypatch.setattr(gmail, "_search", lambda *args: [])
    [warning] = gmail.setup_warnings().warnings

    assert "stopped answering" in warning and PROBE_LEFT_BEHIND in warning


def test_a_check_cut_off_before_the_probe_was_sent_reports_nothing_left_behind(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    def timed_out(self: imaplib.IMAP4, *args: object) -> tuple[str, list[object]]:
        raise TimeoutError("timed out")

    # LIST times out before the probe is sent, and again on any clean-up connection.
    monkeypatch.setattr(imaplib.IMAP4, "list", timed_out)
    [warning] = on_greenmail(mailbox).setup_warnings().warnings

    assert "stopped answering" in warning and PROBE_LEFT_BEHIND not in warning


def test_a_copy_in_the_trash_doesnt_hide_a_probe_left_in_the_label(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    uid = imaplib.IMAP4.uid
    copies: list[str] = []

    def lost_copy_answer(self: imaplib.IMAP4, command: str, *args: str) -> tuple[str, list[object]]:
        if command == "MOVE":
            return ("NO", [b"[CANNOT] Move refused"])
        answer = uid(self, command, *args)
        if command == "COPY":
            copies.append(args[0])
            if len(copies) == 1:  # copied (GreenMail keeps the source); the answer is lost
                raise imaplib.IMAP4.abort("socket error: EOF")
        return answer

    monkeypatch.setattr(imaplib.IMAP4, "uid", lost_copy_answer)

    # The retry finds the probe still in the label, not just the copy in the Trash.
    assert on_greenmail(mailbox).setup_warnings().warnings == [PROBE_LEFT_BEHIND]
    assert len(copies) == 2


def test_a_move_answered_ok_that_moved_nothing_is_reported(mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch):
    trash = '"[Gmail]/Trash"'
    mailbox.create_folder(trash)
    uid = imaplib.IMAP4.uid

    def empty_ok(self: imaplib.IMAP4, command: str, *args: str) -> tuple[str, list[object]]:
        # As when the UID was already gone: IMAP allows OK for a MOVE that matched nothing.
        return ("OK", [None]) if command == "MOVE" else uid(self, command, *args)

    monkeypatch.setattr(imaplib.IMAP4, "uid", empty_ok)
    monkeypatch.setattr(imaplib.IMAP4, "capabilities", ("IMAP4REV1", "MOVE", "UIDPLUS"), raising=False)

    assert on_greenmail(mailbox).setup_warnings().warnings == [PROBE_LEFT_BEHIND]
    assert flags_by_message_id(mailbox, trash) == {}
