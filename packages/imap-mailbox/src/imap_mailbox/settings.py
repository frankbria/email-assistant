from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ImapMailboxSettings(BaseSettings):
    """Read from the environment (the app passes secrets via plugins.yaml env_from)."""

    # Errors never echo the input: it holds the password or the OAuth credentials.
    model_config = SettingsConfigDict(env_prefix="MAILBOX_", hide_input_in_errors=True)

    account: str = Field(description="The mailbox address.")
    username: str
    # Sign in with a password, or with OAuth (SASL XOAUTH2) where the provider offers no password.
    password: str | None = Field(default=None, description="Leave unset to sign in with OAuth.")
    oauth_token_url: str | None = Field(default=None, description="The provider's OAuth token endpoint.")
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None
    oauth_refresh_token: str | None = None
    imap_host: str = "127.0.0.1"
    imap_port: int = 993
    smtp_host: str = "127.0.0.1"
    smtp_port: int = 465
    smtp_login: bool = True
    tls: Literal["ssl", "starttls", "none"] = "ssl"
    imap_tls: Literal["ssl", "starttls", "none"] | None = Field(default=None, description="Overrides tls for IMAP.")
    smtp_tls: Literal["ssl", "starttls", "none"] | None = Field(default=None, description="Overrides tls for SMTP.")
    ca_cert_path: str | None = Field(default=None, description="Pin this CA instead of the system store.")
    folder_inbox: str = "INBOX"
    folder_archive: str = "Archive"
    folder_sent: str = "Sent"
    append_sent: bool = Field(default=False, description="Save sent mail to Sent (when the server doesn't).")
    plugin_name: str = "imap"
    plugin_version: str = "0.1.0"

    @model_validator(mode="after")
    def one_way_to_sign_in(self) -> Self:
        oauth = (self.oauth_client_id, self.oauth_client_secret, self.oauth_refresh_token)
        if self.password and any(oauth):
            raise ValueError("Set either MAILBOX_PASSWORD or the MAILBOX_OAUTH_* settings, not both.")
        if not self.password:
            if not all(oauth):
                raise ValueError(
                    "Set MAILBOX_PASSWORD, or all of MAILBOX_OAUTH_CLIENT_ID, MAILBOX_OAUTH_CLIENT_SECRET and MAILBOX_OAUTH_REFRESH_TOKEN."
                )
            if not self.oauth_token_url:
                raise ValueError("OAuth sign-in needs MAILBOX_OAUTH_TOKEN_URL.")
            # The refresh token and client secret travel in the request body.
            if not self.oauth_token_url.lower().startswith("https://"):
                raise ValueError("MAILBOX_OAUTH_TOKEN_URL must be an https:// address.")
            # A bearer token is as good as a password to whoever reads it off the wire.
            if (self.imap_tls or self.tls) == "none" or (self.smtp_login and (self.smtp_tls or self.tls) == "none"):
                raise ValueError("OAuth sign-in needs TLS (ssl or starttls) for IMAP and SMTP.")
        return self

    @property
    def uses_oauth(self) -> bool:
        return not self.password
