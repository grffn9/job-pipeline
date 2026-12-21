"""This app's own tokens for the portal's AI services, which no process it starts may have: with
one, an agent could ask for other people's keys (central_ai) or spend the AI the owner lends. Nor
may another program have its secrets: the one that decrypts every account's saved keys, and its
GitHub App's, and the mail server's password."""

from __future__ import annotations

from collections.abc import Mapping

PROFILE_TOKEN_VAR = "AI_PROFILE_TOKEN"
MAIL_PASSWORD_VAR = "SMTP_PASSWORD"
SERVICE_TOKEN_VARS = (PROFILE_TOKEN_VAR, "SHARED_AI_TOKEN")
APP_SECRET_VARS = ("JOB_PIPELINE_SECRET_KEY", "GITHUB_APP_CLIENT_SECRET", MAIL_PASSWORD_VAR)
# For a `job-pipeline` run: it loads .env without overriding what is set, so a token that was
# only left out would come back.
BLANK = dict.fromkeys((*SERVICE_TOKEN_VARS, MAIL_PASSWORD_VAR), "")


def without(environ: Mapping[str, str]) -> dict[str, str]:
    """environ for another program: with none of them."""
    drop = {*SERVICE_TOKEN_VARS, *APP_SECRET_VARS}
    return {k: v for k, v in environ.items() if k.upper() not in drop}
