"""Gmail over IMAP: refs are X-GM-MSGID, and moves are label changes checked with X-GM-LABELS.

In Gmail, folders are labels and "[Gmail]/All Mail" holds every message. Archiving moves the
message out of INBOX (removes the Inbox label); restoring copies it from All Mail back to INBOX
(adds the label). Nothing is ever moved out of All Mail or expunged: in Gmail that trashes mail.
"""

import imaplib
import re
from collections.abc import Sequence
from contextlib import suppress
from email.message import EmailMessage
from email.utils import make_msgid

from imap_mailbox.mailbox import ImapMailbox, MailboxError
from mailbox_contract import Capability, ErrorCode, MailboxInfo, MoveResult
from pydantic import BaseModel

GMAIL_ID = re.compile(rb"X-GM-(MSGID|THRID) (\d+)")
APPENDUID = re.compile(rb"\[APPENDUID (\d+) (\d+)\]")
# A LIST line: (attributes) "delimiter" name, the name quoted or not.
LIST_LINE = re.compile(rb'\((?P<attributes>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>"(?:[^"\\]|\\.)*"|\S+)$')
DEFAULT_TRASH = "[Gmail]/Trash"
# The Auto-Expunge probe's own label. It's kept afterwards: removing it can't be done safely, since
# IMAP has no DELETE-if-empty and the owner could file a message there between the check and the DELETE.
PROBE_LABEL = "Email assistant setup check"
AUTO_EXPUNGE_SETTING = "Gmail → Settings → See all settings → Forwarding and POP/IMAP"
AUTO_EXPUNGE_WARNING = (
    "Gmail's Auto-Expunge is on: anything a mail app marks as deleted leaves that folder at once, with no "
    "chance to undo it. This app never deletes or expunges mail, but other apps on this account can. To be "
    f'safe, in {AUTO_EXPUNGE_SETTING} choose "Auto-Expunge off" and "Archive the message".'
)
PROBE_SUBJECT = "Email assistant setup check (safe to ignore)"
PROBE_LEFT_BEHIND = f"The setup check couldn't move its test message, \"{PROBE_SUBJECT}\", to the Trash. It's safe to delete it yourself."
LABEL_TOKEN = re.compile(rb'"(?:[^"\\]|\\.)*"|\)|[^\s()"]+')
INBOX_LABEL = "\\inbox"
# X-GM-MSGID is an unsigned 64-bit integer.
MAX_ID_DIGITS = 20


def gmail_ids(fetch_line: bytes) -> dict[str, str]:
    """{"MSGID": …, "THRID": …} from a FETCH response line."""
    return {name.decode(): value.decode() for name, value in GMAIL_ID.findall(fetch_line)}


def gmail_labels(fetch_response: list[object]) -> set[str]:
    """The labels in an `X-GM-LABELS (…)` FETCH response, lowercased, quotes removed. A label
    sent as a literal shows only as its `{n}` marker: system labels such as \\Inbox never are."""
    line = b" ".join(item[0] if isinstance(item, tuple) else item for item in fetch_response if isinstance(item, (bytes, tuple)))
    _, found, rest = line.partition(b"X-GM-LABELS (")
    if not found:
        raise MailboxError(ErrorCode.UNAVAILABLE, "Gmail didn't return the message's labels.")
    labels = set()
    for token in LABEL_TOKEN.findall(rest):
        if token == b")":
            break
        if token.startswith(b'"'):
            # Only \\ and \" are escapes (RFC 3501); a loosely quoted "\Inbox" keeps its backslash.
            token = re.sub(rb'\\([\\"])', rb"\1", token[1:-1])
        labels.add(token.decode(errors="replace").lower())
    return labels


def left_behind_note(message: str, put_away: bool) -> str:
    return message if put_away else f"{message} {PROBE_LEFT_BEHIND}"


def special_folder(listing: Sequence[object], use: bytes, default: str) -> str:
    """The folder LIST marks with a SPECIAL-USE flag (so any interface language), else default."""
    for line in listing:
        if isinstance(line, bytes) and (match := LIST_LINE.match(line)) and use in match["attributes"].lower().split():
            return match["name"].strip(b'"').decode()
    return default


def trash_folder(listing: Sequence[object]) -> str:
    """The folder LIST marks \\Trash, else the English name."""
    return special_folder(listing, b"\\trash", DEFAULT_TRASH)


def append_uid(response: Sequence[object]) -> tuple[str, int] | None:
    """(UIDVALIDITY, UID) from an APPEND's [APPENDUID …] response code (UIDPLUS)."""
    for item in response:
        if isinstance(item, bytes) and (match := APPENDUID.search(item)):
            return match[1].decode(), int(match[2])
    return None


def server_text(response: Sequence[object]) -> str:
    """The server's own words from a tagged NO/BAD response, for a message the owner can search."""
    text = " ".join(item.decode(errors="replace") for item in response if isinstance(item, bytes)).strip()
    return text[:200] or "no reason given"


FETCH_UID = re.compile(rb"\bUID (\d+)")


def probe_expunged(fetch_response: Sequence[object], uid: str) -> bool:
    """Whether the probe marked \\Deleted is gone (Auto-Expunge on) or still there, marked (off).
    Only the probe's own lines count: Gmail can send an unasked-for FETCH about another message in
    the label in the same answer, and a UID FETCH answer always names its message's UID."""
    lines = [
        item for item in fetch_response if isinstance(item, bytes) and (found := FETCH_UID.search(item)) and found.group(1).decode() == uid
    ]
    if not lines:
        return True
    if b"\\Deleted" not in b" ".join(lines):
        raise MailboxError(ErrorCode.UNAVAILABLE, "Gmail didn't mark the test message deleted.")
    return False


class SetupWarnings(BaseModel):
    warnings: list[str]


class GmailMailbox(ImapMailbox):
    FETCH_ITEMS = "(X-GM-MSGID X-GM-THRID BODY.PEEK[])"

    # --- plain-language failures ---------------------------------------------------------

    def login_rejected_message(self, protocol: str) -> str:
        if self.settings.uses_oauth:
            return (
                f"Gmail rejected the {protocol} OAuth sign-in. Make the refresh token again with gmail-oauth-token, "
                "signed in as this Gmail address (plugins/gmail/README.md)."
            )
        return (
            f"Gmail rejected the {protocol} login. Use an app password (Google Account → Security → "
            "2-Step Verification → App passwords), not your Google password, and check that IMAP is on."
        )

    def token_refused_message(self, detail: str) -> str:
        return f"{detail} Make the refresh token again with gmail-oauth-token (plugins/gmail/README.md)."

    # --- refs: X-GM-MSGID ----------------------------------------------------------------

    def _add_server_headers(self, message: EmailMessage, fetch_line: bytes) -> None:
        ids = gmail_ids(fetch_line)
        if "MSGID" not in ids:
            raise MailboxError(ErrorCode.UNAVAILABLE, "Gmail didn't return the message's X-GM-MSGID.")
        # Replace any copies the sender put in the mail: only the server's ids count. mailbox/1 has
        # no thread field, so get_message's headers carry X-GM-THRID.
        for name, value in ids.items():
            del message[f"X-GM-{name}"]
            message[f"X-GM-{name}"] = value

    def _ref(self, message: EmailMessage) -> str:
        return str(message["X-GM-MSGID"])

    def _find_uid(self, connection: imaplib.IMAP4, folder: str, ref: str) -> int | None:
        # Anything but an X-GM-MSGID can't name a Gmail message (and never reaches the command).
        if not (ref.isascii() and ref.isdigit() and len(ref) <= MAX_ID_DIGITS):
            return None
        if not self._folder_exists(connection, folder):
            return None
        self._select(connection, folder)
        uids = self._search(connection, "X-GM-MSGID", ref)
        return uids[0] if uids else None

    # --- archive / restore ----------------------------------------------------------------

    def _labels(self, connection: imaplib.IMAP4, ref: str) -> tuple[int, set[str]] | None:
        """The message's UID in All Mail and its labels, or None if it isn't in All Mail."""
        uid = self._find_uid(connection, self.folders.archive, ref)
        if uid is None:
            return None
        status, data = connection.uid("FETCH", str(uid), "(X-GM-LABELS)")
        if status != "OK" or not data:
            raise MailboxError(ErrorCode.UNAVAILABLE, "Gmail didn't return the message's labels.")
        return uid, gmail_labels(data)

    def archive(self, ref: str) -> MoveResult:
        with self._imap() as connection:
            uid = self._find_uid(connection, self.folders.inbox, ref)
            if uid is not None:
                if "MOVE" not in connection.capabilities:
                    raise MailboxError(ErrorCode.UNSUPPORTED, "This server doesn't support IMAP MOVE.")
                self._select(connection, self.folders.inbox, readonly=False)
                status, _ = connection.uid("MOVE", str(uid), f'"{self.folders.archive}"')
                if status != "OK":
                    return MoveResult(ok=False, verified=False)
            found = self._labels(connection, ref)
            if found is None:
                if uid is None:
                    raise MailboxError(ErrorCode.NOT_FOUND, "No message with that ref.")
                return MoveResult(ok=True, verified=False)
            return MoveResult(ok=True, verified=INBOX_LABEL not in found[1])

    def restore(self, ref: str) -> MoveResult:
        with self._imap() as connection:
            found = self._labels(connection, ref)
            if found is None:
                raise MailboxError(ErrorCode.NOT_FOUND, "No message with that ref.")
            uid, labels = found
            if INBOX_LABEL in labels:
                return MoveResult(ok=True, verified=True)  # already in the inbox
            # COPY, not MOVE: moving out of All Mail would trash the message.
            self._select(connection, self.folders.archive, readonly=False)
            status, _ = connection.uid("COPY", str(uid), f'"{self.folders.inbox}"')
            if status != "OK":
                return MoveResult(ok=False, verified=False)
            after = self._labels(connection, ref)
            return MoveResult(ok=True, verified=after is not None and INBOX_LABEL in after[1])

    # --- setup: the Auto-Expunge setting ----------------------------------------------------

    def setup_warnings(self) -> SetupWarnings:
        try:
            on, put_away = self._auto_expunge_on()
        except MailboxError as error:
            return SetupWarnings(
                warnings=[f"Couldn't check Gmail's Auto-Expunge setting: {error.message} Check it in {AUTO_EXPUNGE_SETTING}."]
            )
        return SetupWarnings(warnings=([AUTO_EXPUNGE_WARNING] if on else []) + ([] if put_away else [PROBE_LEFT_BEHIND]))

    def _auto_expunge_on(self) -> tuple[bool, bool]:
        """IMAP doesn't report the setting, so probe it: append a message to a label of the app's own,
        mark only that message \\Deleted, and see whether Gmail drops it at once. Not in the Trash:
        Gmail kept a \\Deleted probe there with Auto-Expunge on (live check, Dec 2026). Afterwards the
        probe goes to the Trash, which Gmail empties after 30 days; the label stays. Nothing is ever
        expunged or removed, and no other message is touched.
        Returns (Auto-Expunge on, probe put away)."""
        probe = EmailMessage()
        probe["From"] = probe["To"] = self.settings.account
        probe["Subject"] = PROBE_SUBJECT
        probe["Message-ID"] = make_msgid(domain="email-assistant.invalid")
        probe.set_content("The email assistant's setup checklist added this to test Gmail's Auto-Expunge setting.")
        message_id = str(probe["Message-ID"])
        sent = stored = False  # the probe was sent to Gmail; Gmail said it took it
        expunged: bool | None = None
        try:
            with self._imap() as connection:
                uid: str | None = None
                try:
                    if not self._folder_exists(connection, PROBE_LABEL):
                        status, response = connection.create(f'"{PROBE_LABEL}"')
                        if status != "OK":
                            raise MailboxError(
                                ErrorCode.UNAVAILABLE, f"Gmail wouldn't make the label {PROBE_LABEL} ({server_text(response)})."
                            )
                    sent = True
                    status, response = connection.append(f'"{PROBE_LABEL}"', None, None, probe.as_bytes())
                    if status != "OK":
                        raise MailboxError(
                            ErrorCode.UNAVAILABLE,
                            f"Gmail wouldn't take a test message in {PROBE_LABEL} ({server_text(response)}).",
                        )
                    stored = True
                    appended = append_uid(response)
                    if appended is None:
                        raise MailboxError(ErrorCode.UNAVAILABLE, "Gmail didn't say where it put the test message.")
                    validity, uid = appended[0], str(appended[1])
                    # Only ever the UID Gmail gave this probe, in this label's UID numbering, checked on
                    # every open: a label deleted and made again numbers its messages afresh.
                    self._open_probe_label(connection, validity)
                    status, _ = connection.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                    if status != "OK":
                        raise MailboxError(ErrorCode.UNAVAILABLE, "Gmail wouldn't mark the test message deleted.")
                    connection.noop()  # lets Gmail report the expunge
                    # Open the label again (never CLOSE: that expunges) so the answer doesn't hang on when
                    # Gmail tells an open session about an expunge.
                    self._open_probe_label(connection, validity)
                    status, fetched = connection.uid("FETCH", uid, "(FLAGS)")
                    if status != "OK":
                        raise MailboxError(ErrorCode.UNAVAILABLE, "Gmail didn't answer about the test message.")
                    expunged = probe_expunged(fetched, uid)
                except imaplib.IMAP4.abort:
                    raise  # the connection is gone: put away over a new one, below
                except (MailboxError, imaplib.IMAP4.error) as error:
                    # Gmail answered NO or BAD before taking the probe, so there's nothing to put away.
                    # Otherwise it's found again by its Message-ID, never by a UID that may no longer be the probe's.
                    put_away = not stored or self._put_probe_away(connection, None, message_id, stored)
                    message = error.message if isinstance(error, MailboxError) else f"Gmail refused a step of the check ({error})."
                    raise MailboxError(ErrorCode.UNAVAILABLE, left_behind_note(message, put_away)) from error
                put_away = self._put_probe_away(connection, None if expunged else uid, message_id, stored)
                return expunged, put_away
        except (OSError, imaplib.IMAP4.abort) as error:
            # The connection broke mid-check (a timeout, a reset, an abort): put the probe away over a new one.
            # Never sent: nothing to put away. Sent but unanswered counts as taken: Gmail may have
            # stored it before the answer was lost.
            put_away = not sent
            if sent:
                with suppress(MailboxError, imaplib.IMAP4.error, OSError), self._imap() as connection:
                    put_away = self._put_probe_away(connection, None, message_id, sent)
            if expunged is not None:
                return expunged, put_away  # it broke while putting the probe away: the answer still stands
            raise MailboxError(
                ErrorCode.UNAVAILABLE, left_behind_note("Gmail stopped answering during the check.", put_away), restartable=True
            ) from error

    def _open_probe_label(self, connection: imaplib.IMAP4, validity: str) -> None:
        self._select(connection, PROBE_LABEL, readonly=False)
        current = connection.response("UIDVALIDITY")[1][0]
        if not isinstance(current, bytes) or current.decode("ascii") != validity:
            raise MailboxError(ErrorCode.UNAVAILABLE, f"The label {PROBE_LABEL} changed while the check ran.")

    def _put_probe_away(self, connection: imaplib.IMAP4, uid: str | None, message_id: str, stored: bool) -> bool:
        """Best effort, never expunging, and never failing the check: the probe to the Trash. uid is only ever given while the probe
        label is open with the UID numbering the probe was given in; otherwise the probe is found by
        its Message-ID in the label, or in All Mail (where a probe Gmail dropped from the label still is).
        A broken connection (a timeout, a reset, an abort) is raised, for the caller to retry over a new one.
        False when the probe may still be outside the Trash: Gmail refused both MOVE and COPY, refused a
        step of the clean-up, or took the probe (stored) but it can't be found again, as when All Mail is
        hidden from IMAP."""
        try:
            status, listing = connection.list('""', "*")
            listed = listing if status == "OK" else ()
            trash = trash_folder(listed)
            # All Mail by its \\All flag, so a Gmail in another interface language is covered too.
            for folder in (PROBE_LABEL, special_folder(listed, b"\\all", self.folders.archive)):
                if uid is None:
                    uid = self._find_probe(connection, folder, message_id)
            # Not where it was, but already in the Trash: a MOVE went through and its answer was lost
            # with the connection. Looked for last, so a copy that left the probe behind isn't missed.
            in_trash = uid is None and self._find_probe(connection, trash, message_id) is not None
            if uid is not None:
                # When MOVE isn't offered or is refused (NO, or BAD, which imaplib raises), a COPY still
                # puts the probe in the Trash. A copy can leave the probe where it was too, so look.
                if not self._probe_moved(connection, uid, trash) and (
                    connection.uid("COPY", uid, f'"{trash}"')[0] != "OK"
                    or self._search(connection, "HEADER", "Message-ID", f'"{message_id}"')
                ):
                    return False  # still where it was
                # An OK names no message when the UID was already gone (another client moved the probe
                # meanwhile), so only finding the probe in the Trash shows it got there.
                if self._find_probe(connection, trash, message_id) is None:
                    return False
            put_away = in_trash or uid is not None or not stored
        except imaplib.IMAP4.abort:
            raise
        except MailboxError, imaplib.IMAP4.error:
            return False
        return put_away

    def _find_probe(self, connection: imaplib.IMAP4, folder: str, message_id: str) -> str | None:
        """The probe's UID in folder, which is left open, or None if it isn't there (or the folder isn't)."""
        if not self._folder_exists(connection, folder):
            return None
        self._select(connection, folder, readonly=False)
        found = self._search(connection, "HEADER", "Message-ID", f'"{message_id}"')
        return str(found[0]) if len(found) == 1 else None

    @staticmethod
    def _probe_moved(connection: imaplib.IMAP4, uid: str, trash: str) -> bool:
        if "MOVE" not in connection.capabilities:
            return False
        try:
            return connection.uid("MOVE", uid, f'"{trash}"')[0] == "OK"
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            return False

    # --- tools ---------------------------------------------------------------------------

    def mailbox_info(self) -> MailboxInfo:
        return super().mailbox_info().model_copy(update={"capabilities": [Capability.PUSH]})
