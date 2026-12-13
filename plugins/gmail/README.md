# Gmail mailbox plugin

`mailbox/1` plugin for Gmail over IMAP (`imap.gmail.com:993`, TLS) and SMTP
(`smtp.gmail.com:465`, or `587` with STARTTLS), signing in with the address and a Google
**app password**, or with **OAuth** (SASL `XOAUTH2`) where Google offers the account no app
password. Built on the reference IMAP/SMTP plugin (`packages/imap-mailbox`); the app
starts it over stdio.

## Settings

Secrets come from environment variables, never from `plugins.yaml` (which names them with
`env_from`):

| Variable | Meaning |
|---|---|
| `MAILBOX_ACCOUNT` | The Gmail address (also the IMAP/SMTP username) |
| `MAILBOX_PASSWORD` | An app password (needs 2-Step Verification), not your Google password |
| `MAILBOX_OAUTH_CLIENT_ID`, `MAILBOX_OAUTH_CLIENT_SECRET`, `MAILBOX_OAUTH_REFRESH_TOKEN` | Instead of `MAILBOX_PASSWORD`: OAuth sign-in (below). Set all three, and no password |
| `MAILBOX_SMTP_PORT` | `465` (default, TLS) or `587` (STARTTLS, picked automatically) |
| `MAILBOX_FOLDER_ARCHIVE`, `MAILBOX_FOLDER_SENT` | Only if Gmail's folders aren't `[Gmail]/All Mail` and `[Gmail]/Sent Mail` (other interface languages, `[Google Mail]` accounts) |

Unencrypted connections are refused.

## Signing in with OAuth

Use this when **myaccount.google.com/apppasswords** says app passwords aren't available for the
account. The plugin then trades a long-lived refresh token for a short-lived access token at
Google's token endpoint (`https://oauth2.googleapis.com/token`) and signs in to IMAP and SMTP with
it. The scope is `https://mail.google.com/`, the one Google offers for IMAP and SMTP. You do this
once, on any computer with a browser, **signed in to Google as the Gmail account itself**.

1. **Make an OAuth client in Personal mode.** In a browser signed in as the Gmail account, open
   <https://console.cloud.google.com/auth/overview/personal> (Google Cloud's Personal mode
   onboarding page).
   - If you have no Personal mode project yet, one named `personal-mode-app` is created when you
     continue. If you have one, pick it in **Personal mode project**.
   - Application type: **Desktop app**.
   - Tick the box to agree to the Terms of Service, then click **Continue**.
   - In the **OAuth client created** dialog, click **Download JSON** before closing it: Google
     never shows the full client secret again. Save the file as `client_secret.json`.

   Personal mode means only the account that created the client can authorize it, with no app
   verification, no unverified-app screen and no 7-day token expiry for test users. The project
   can't be switched to another mode later. Google's help doesn't say whether every personal
   `@gmail.com` account can use Personal mode; if the page won't let you, see *Without Personal
   mode* below.
2. **Get the refresh token.** From the repository root, with
   [uv](https://docs.astral.sh/uv/) installed (nothing else to install; the script uses only
   Python's standard library):

   ```bash
   uv run plugins/gmail/src/gmail_plugin/oauth_token.py client_secret.json --account you@gmail.com
   ```

   (Inside the backend's environment it is also on the path as `gmail-oauth-token`.) It opens
   Google's consent page in your browser; sign in as the Gmail account and allow access. Google
   sends the browser back to a one-time address on `127.0.0.1`, and the script prints the client id,
   client secret and refresh token. Add `--no-browser` to only print the address to open, in a
   browser on the same computer.
3. **Store the three values as secrets**, never in `plugins.yaml` or the repository: for the app,
   as `GMAIL_OAUTH_CLIENT_ID`, `GMAIL_OAUTH_CLIENT_SECRET` and `GMAIL_OAUTH_REFRESH_TOKEN` in
   `.env`, named in `plugins.yaml` (below); for the live checks in GitHub Actions, as repository
   secrets with the same names. Delete `client_secret.json` afterwards, or keep it somewhere
   private.

The refresh token stops working if it goes unused for six months, if the account's password
changes, or if you remove the app's access in your Google Account's security settings. The plugin then reports the sign-in as refused and says to run
step 2 again.

**Without Personal mode**, a regular OAuth client works too, with one catch. In Google Cloud's
Google Auth Platform (<https://console.cloud.google.com/auth/overview>), set the app's audience to
External, keep it in Testing with the Gmail address as a test user, and create a **Desktop app**
client. Google then shows an unverified-app screen at consent, and in Testing a refresh token
expires after **7 days**, so step 2 has to be repeated weekly. Fine for a one-off live check, not
for everyday use.

## How it maps Gmail

- **Refs** are Gmail's `X-GM-MSGID`, which never changes when labels do. `get_message`'s
  headers include `X-GM-MSGID` and `X-GM-THRID` (Gmail's thread id) as the server reports them;
  copies of those headers inside the mail itself are replaced.
- **Archive** is `UID MOVE` from `INBOX` to `[Gmail]/All Mail` (removing the Inbox label), and
  counts only when `X-GM-LABELS` no longer lists `\Inbox`.
- **Restore** copies the message from All Mail back to `INBOX` (adding the label) and counts only
  when `X-GM-LABELS` lists `\Inbox` again. It never moves anything out of All Mail, and the plugin
  never issues `EXPUNGE`: in Gmail either can send mail to the Trash.
- **Push**: the plugin keeps an IMAP IDLE on the inbox and publishes `mailbox://inbox` on new
  mail, so the app polls at once instead of waiting for its interval.

## Setup checklist

Connections → **Setup checklist** walks through 2-Step Verification, the app password, IMAP and
the connection, and checks Gmail's **Auto-Expunge** setting (Settings → Forwarding and POP/IMAP).
IMAP doesn't report that setting, so the check (the plugin's `setup_warnings` tool, run only when
the owner checks setup) appends one probe message to a label of its own, **Email assistant setup
check**, marks only that message deleted, and sees whether Gmail drops it at once. If it does,
Auto-Expunge is on and the checklist warns. The probe can't run in the Trash: Gmail keeps a
deleted-marked message there even with Auto-Expunge on. Afterwards the probe moves to the Trash,
which Gmail empties after 30 days, even when the check can't finish. The label stays afterwards,
empty, and you can delete it in Gmail if you like: removing it safely isn't possible over IMAP,
because a message filed there in the same instant would lose the label. If Gmail won't move the probe,
the checklist says so, and it's safe to delete it yourself. No other message is touched, and the plugin still never issues `EXPUNGE`. The Trash is found by its SPECIAL-USE flag,
so other interface languages work.

Live check (GreenMail has no such setting), against an account whose setting you know:

```bash
cd backend
GMAIL_ADDRESS=… GMAIL_APP_PASSWORD=… GMAIL_AUTO_EXPUNGE=on uv run pytest tests/plugins/test_gmail_setup_live.py -rs
```

With OAuth, set `GMAIL_OAUTH_CLIENT_ID`, `GMAIL_OAUTH_CLIENT_SECRET` and
`GMAIL_OAUTH_REFRESH_TOKEN` instead of `GMAIL_APP_PASSWORD` (here and in the conformance run below).

Run it once with Auto-Expunge on and once with it off (`GMAIL_AUTO_EXPUNGE=off`).

Both live checks also run in GitHub Actions, without a local checkout: add the repository secrets
`GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD`, or `GMAIL_ADDRESS` and the three `GMAIL_OAUTH_*` values
(Settings > Secrets and variables > Actions; with both, the app password is used), then run the
**Gmail live** workflow (Actions > Gmail live > Run workflow), choosing what Auto-Expunge is set to.
Run it once with each setting; the run's summary has the result lines to record.

## Running

The plugin is a runtime dependency of the backend, so its `gmail-plugin` script is on the backend's
path, both in the Docker image and under `uv run` locally. In `plugins.yaml`:

```yaml
- id: gmail
  transport:
    type: stdio
    command: gmail-plugin
    env_from:
      MAILBOX_ACCOUNT: GMAIL_ADDRESS
      MAILBOX_PASSWORD: GMAIL_APP_PASSWORD
```

With OAuth, replace the `MAILBOX_PASSWORD` line with:

```yaml
      MAILBOX_OAUTH_CLIENT_ID: GMAIL_OAUTH_CLIENT_ID
      MAILBOX_OAUTH_CLIENT_SECRET: GMAIL_OAUTH_CLIENT_SECRET
      MAILBOX_OAUTH_REFRESH_TOKEN: GMAIL_OAUTH_REFRESH_TOKEN
```

## Conformance

The CI mail server has no Gmail extensions, so the Gmail half of the conformance suite runs
live, against a **disposable** account (the suite archives everything in its inbox before each
test, and sends mail to itself):

```bash
cd backend
GMAIL_ADDRESS=… GMAIL_APP_PASSWORD=… uv run pytest tests/conformance -k gmail -rs
```

Without those variables (or the `GMAIL_OAUTH_*` ones) the Gmail target is skipped.
