"""The email the page's own sign-in sends (`AUTH_PROVIDER=app`), when the owner set a mail server:
invites, password resets and email verification, each a link with a one-time code.

Off unless SMTP_HOST is set. Links go only to the address the owner configured (APP_URL, else
APP_HOSTNAME), never to one a request names. A code goes in the link's fragment, which browsers
don't send to servers, and never in a log or an error.
"""

from __future__ import annotations

import logging
import os
import re
import smtplib
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import parseaddr
from urllib.parse import quote, urlsplit

from ..service_tokens import MAIL_PASSWORD_VAR

HOST_VAR, PORT_VAR, SECURITY_VAR = "SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY"
USER_VAR, PASSWORD_VAR, FROM_VAR = "SMTP_USERNAME", MAIL_PASSWORD_VAR, "SMTP_FROM"
URL_VAR = "APP_URL"
PORTS = {"starttls": 587, "ssl": 465, "none": 25}  # each SMTP_SECURITY and its usual port
TIMEOUT = 15.0  # seconds the mail server has for each step
# One plain address: no list, display name, quoting or line break that could name someone else.
ADDRESS_RE = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")

NOT_SENT = "The email couldn't be sent."


class MailError(Exception):
    """An email that wasn't sent; its text is for people to read and holds no detail."""


@dataclass(frozen=True)
class Mailer:
    """Sends each kind of email through one mail server. MailError when it can't."""

    host: str
    port: int
    security: str
    sender: str  # the From header: an address, or "Name <address>"
    url: str  # the page's own address, with no slash at the end
    username: str = ""
    password: str = field(default="", repr=False)

    def invite(self, email: str, code: str) -> None:
        self._send(
            email,
            "Your job-pipeline invite",
            "You're invited to job-pipeline. Open this link to create your account:",
            f"signin#invite={quote(code)}",
            "It works once, for 7 days, with this email address.",
        )

    def reset(self, email: str, code: str) -> None:
        self._send(
            email,
            "Reset your job-pipeline password",
            "Open this link to set a new password for your job-pipeline account:",
            f"signin#reset={quote(code)}",
            "It works once, for 7 days.",
        )

    def forgotten(self, email: str, code: str) -> None:
        self._send(
            email,
            "Reset your job-pipeline password",
            "Someone asked to reset the password of your job-pipeline account. If it was you, "
            "open this link to set a new one:",
            f"signin#reset={quote(code)}",
            "It works once, for 1 hour. If it wasn't you, ignore this email: your password "
            "hasn't changed.",
        )

    def verify(self, email: str, code: str) -> None:
        self._send(
            email,
            "Verify your job-pipeline email",
            "Open this link, signed in to your job-pipeline account, to verify this email address:",
            f"account#verify={quote(code)}",
            "It works once, for 24 hours. If you didn't ask for it, ignore this email.",
        )

    def _send(self, email: str, subject: str, lead: str, path: str, after: str) -> None:
        if not ADDRESS_RE.fullmatch(email):
            raise MailError(f"{NOT_SENT} The server can't mail an address like that one.")
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self.sender
        message["To"] = email
        message.set_content(f"{lead}\n\n{self.url}/{path}\n\n{after}\n")
        try:
            with self._connect() as smtp:
                if self.username:
                    smtp.login(self.username, self.password)
                smtp.send_message(message, parseaddr(self.sender)[1], [email])
        except (OSError, smtplib.SMTPException, UnicodeError) as e:
            # the kind of failure and the server's number only: its words may quote the message
            status = getattr(e, "smtp_code", None)
            logging.getLogger(__name__).warning(
                "Sending an email failed: %s%s", type(e).__name__, f" {status}" if status else ""
            )
            raise MailError(NOT_SENT) from None

    def _connect(self) -> smtplib.SMTP:
        if self.security == "ssl":
            context = ssl.create_default_context()
            return smtplib.SMTP_SSL(self.host, self.port, timeout=TIMEOUT, context=context)
        smtp = smtplib.SMTP(self.host, self.port, timeout=TIMEOUT)
        if self.security == "starttls":
            try:
                smtp.starttls(context=ssl.create_default_context())
            except BaseException:
                smtp.close()
                raise
        return smtp


def from_env(environ: Mapping[str, str] | None = None) -> Mailer | None:
    """The mailer the environment sets, or None with no SMTP_HOST. RuntimeError, naming the
    variable, for a setting that can't work."""
    env = os.environ if environ is None else environ

    def value(name: str) -> str:
        return (env.get(name) or "").strip()

    host = value(HOST_VAR)
    if not host:
        return None
    security = value(SECURITY_VAR).lower() or "starttls"
    if security not in PORTS:
        raise RuntimeError(f"{SECURITY_VAR} must be starttls, ssl or none, not {security!r}")
    port = value(PORT_VAR) or str(PORTS[security])
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) < 65536:
        raise RuntimeError(f"{PORT_VAR} must be a port number, not {port!r}")
    username, password = value(USER_VAR), value(PASSWORD_VAR)
    if bool(username) != bool(password):
        raise RuntimeError(f"Set both {USER_VAR} and {PASSWORD_VAR}, or neither")
    if username and security == "none":
        raise RuntimeError(f"{SECURITY_VAR}=none would send {PASSWORD_VAR} in the clear")
    return Mailer(
        host=host,
        port=int(port),
        security=security,
        sender=_sender(value(FROM_VAR)),
        url=_page_url(value(URL_VAR), value("APP_HOSTNAME")),
        username=username,
        password=password,
    )


def _sender(text: str) -> str:
    name, address = parseaddr(text)
    if not ADDRESS_RE.fullmatch(address) or not text.isprintable():
        raise RuntimeError(
            f"{HOST_VAR} needs {FROM_VAR}: the address emails come from, such as "
            "jobs@example.com or Job Pipeline <jobs@example.com>"
        )
    return str(Address(name, addr_spec=address))


def _page_url(url: str, hostname: str) -> str:
    """The page's address for links: APP_URL, else https on APP_HOSTNAME."""
    url = url or (f"https://{hostname}" if hostname else "")
    problem = RuntimeError(
        f"{HOST_VAR} needs {URL_VAR}: the page's address for the links it emails, such as "
        "https://jobs.example.com (http only for this computer, like http://127.0.0.1:8737)"
    )
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port  # reading port checks it
    except ValueError:
        raise problem from None
    local = host in ("127.0.0.1", "localhost", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise problem
    extra = parts.path.strip("/") or parts.query or parts.fragment or "@" in parts.netloc
    if not host or extra or not re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", parts.netloc):
        raise problem
    return f"{parts.scheme}://{parts.netloc}"
