"""The server's email (auth.mailer): its settings, its links and its messages. Nothing here
sends mail: smtplib is always a fake."""

import logging
import smtplib

import pytest

from job_pipeline.auth import mailer
from job_pipeline.auth.mailer import MailError

ENV = {
    "SMTP_HOST": "smtp.example.com",
    "SMTP_FROM": "Job Pipeline <jobs@example.com>",
    "SMTP_USERNAME": "jobs",
    "SMTP_PASSWORD": "made-up-password",
    "APP_URL": "https://jobs.example.com/",
}


class FakeSMTP:
    """Records what a real smtplib client would have been asked to do."""

    def __init__(self, calls, fail=None):
        self.calls, self.fail = calls, fail

    def __call__(self, host, port, timeout, context=None):
        self.calls.append(("connect", host, port, context is not None))
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context):
        self.calls.append(("starttls", context.check_hostname))

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, message, from_addr, to_addrs):
        if self.fail:
            raise self.fail
        self.calls.append(("send", from_addr, to_addrs, message))


@pytest.fixture
def smtp(monkeypatch):
    calls = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP(calls))
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP(calls))
    return calls


def test_without_a_mail_server_there_is_no_mailer():
    assert mailer.from_env({}) is None
    assert mailer.from_env({"SMTP_HOST": " ", "SMTP_PORT": "x"}) is None


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"SMTP_FROM": ""}, "SMTP_FROM"),
        ({"SMTP_FROM": "not an address"}, "SMTP_FROM"),
        ({"SMTP_FROM": "a@example.com\nBcc: b@example.com"}, "SMTP_FROM"),
        ({"SMTP_PORT": "many"}, "SMTP_PORT"),
        ({"SMTP_PORT": "70000"}, "SMTP_PORT"),
        ({"SMTP_SECURITY": "maybe"}, "SMTP_SECURITY"),
        ({"SMTP_SECURITY": "none"}, "SMTP_SECURITY"),  # a password in the clear
        ({"SMTP_PASSWORD": ""}, "SMTP_PASSWORD"),
        ({"APP_URL": ""}, "APP_URL"),
        ({"APP_URL": "http://jobs.example.com"}, "APP_URL"),  # links would go in the clear
        ({"APP_URL": "https://jobs.example.com/x?y"}, "APP_URL"),
        ({"APP_URL": "https://me:pw@jobs.example.com"}, "APP_URL"),
    ],
)
def test_a_setting_that_cannot_work_stops_the_server_and_is_named(change, named):
    with pytest.raises(RuntimeError, match=named) as raised:
        mailer.from_env(ENV | change)
    assert "made-up-password" not in str(raised.value)


def test_links_go_to_the_configured_address():
    assert mailer.from_env(ENV).url == "https://jobs.example.com"
    hosted = {**ENV, "APP_URL": "", "APP_HOSTNAME": "work.example.com"}
    assert mailer.from_env(hosted).url == "https://work.example.com"
    local = ENV | {"APP_URL": "http://127.0.0.1:8737"}
    assert mailer.from_env(local).url == "http://127.0.0.1:8737"


def test_mail_goes_over_verified_tls_with_the_sign_in(smtp):
    mailer.from_env(ENV).invite("pat@example.com", "c0de")
    connect, tls, login, sent = smtp
    assert connect == ("connect", "smtp.example.com", 587, False)
    assert tls == ("starttls", True)
    assert login == ("login", "jobs", "made-up-password")
    assert sent[1:3] == ("jobs@example.com", ["pat@example.com"])
    smtp.clear()
    mailer.from_env(ENV | {"SMTP_SECURITY": "ssl"}).invite("pat@example.com", "c0de")
    assert smtp[0] == ("connect", "smtp.example.com", 465, True)
    assert smtp[1][0] == "login"


@pytest.mark.parametrize(
    ("kind", "link"),
    [
        ("invite", "https://jobs.example.com/signin#invite=c0de"),
        ("reset", "https://jobs.example.com/signin#reset=c0de"),
        ("forgotten", "https://jobs.example.com/signin#reset=c0de"),
        ("verify", "https://jobs.example.com/account#verify=c0de"),
    ],
)
def test_each_message_carries_its_link(smtp, kind, link):
    getattr(mailer.from_env(ENV), kind)("pat@example.com", "c0de")
    message = smtp[-1][3]
    assert message["To"] == "pat@example.com"
    assert message["From"] == "Job Pipeline <jobs@example.com>"
    assert "c0de" not in message["Subject"]
    assert link in message.get_content().splitlines()


@pytest.mark.parametrize(
    "address",
    [
        "a@example.com,b@example.com",
        "a@example.com\r\nBcc:b@example.com",
        "<a@example.com>",
        "a;b@example.com",
        '"a"@example.com',
        "a@example.com>",
    ],
)
def test_an_address_that_could_name_someone_else_is_never_mailed(smtp, address):
    with pytest.raises(MailError):
        mailer.from_env(ENV).invite(address, "c0de")
    assert smtp == []


@pytest.mark.parametrize("setting", ["SMTP_HOST", "SMTP_PASSWORD"])
def test_encoding_failure_is_reported_as_a_mail_error(monkeypatch, setting, caplog):
    class EncodingSMTP(FakeSMTP):
        def __call__(self, host, port, timeout, context=None):
            host.encode("idna")
            return super().__call__(host, port, timeout, context)

        def login(self, user, password):
            password.encode("ascii")

    monkeypatch.setattr(smtplib, "SMTP", EncodingSMTP([]))
    value = "smtp..example.com" if setting == "SMTP_HOST" else "tést-only"
    with pytest.raises(MailError) as raised:
        mailer.from_env(ENV | {setting: value}).invite("pat@example.com", "c0de")
    assert str(raised.value) == mailer.NOT_SENT
    assert value not in caplog.text
    assert "c0de" not in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        OSError("no route"),
        smtplib.SMTPAuthenticationError(535, b"made-up-password c0de"),
        smtplib.SMTPRecipientsRefused({"pat@example.com": (550, b"c0de")}),
    ],
)
def test_a_failure_is_one_error_that_tells_no_secret(monkeypatch, caplog, error):
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP([], fail=error))
    with caplog.at_level(logging.DEBUG), pytest.raises(MailError) as raised:
        mailer.from_env(ENV).invite("pat@example.com", "c0de")
    assert type(error).__name__ in caplog.text
    for text in (str(raised.value), caplog.text):
        assert "c0de" not in text and "made-up-password" not in text
