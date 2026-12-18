"""This app's own tokens for the portal's AI services, which no process it starts may have: with
one, an agent could ask for other people's keys (central_ai) or spend the AI the owner lends."""

from __future__ import annotations

from collections.abc import Mapping

PROFILE_TOKEN_VAR = "AI_PROFILE_TOKEN"
SERVICE_TOKEN_VARS = (PROFILE_TOKEN_VAR, "SHARED_AI_TOKEN")
# For a `job-pipeline` run: it loads .env without overriding what is set, so a token that was
# only left out would come back.
BLANK = dict.fromkeys(SERVICE_TOKEN_VARS, "")


def without(environ: Mapping[str, str]) -> dict[str, str]:
    """environ with neither token."""
    return {k: v for k, v in environ.items() if k.upper() not in SERVICE_TOKEN_VARS}
