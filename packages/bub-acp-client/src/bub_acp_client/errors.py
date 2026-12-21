from __future__ import annotations

import re

from acp.exceptions import RequestError

_QUOTA = re.compile(
    r"\b(?:RESOURCE_EXHAUSTED|quota (?:reached|exceeded)|rate limit (?:reached|exceeded)|"
    r"(?:code|status)[\s:'\"=]+429|HTTP\s+429|429\s+Too Many Requests)\b",
    re.IGNORECASE,
)
_SUBSCRIPTION = re.compile(r"\bSUBSCRIPTION_REQUIRED\b", re.IGNORECASE)


class AcpClientError(RuntimeError):
    """The ACP agent could not complete an operation."""


class AcpAuthError(AcpClientError):
    """The ACP agent requires authentication."""


class AcpQuotaError(AcpClientError):
    """The ACP agent reported an exhausted quota or rate limit."""


def service_error(
    detail: str,
    *,
    code: int | None = None,
    agent_title: str = "ACP agent",
    auth_hint: str = "Authenticate the configured ACP agent and try again.",
) -> AcpClientError | None:
    if code == -32000:
        return AcpAuthError(f"{agent_title} requires authentication. {auth_hint}")
    if code == 429 or _QUOTA.search(detail):
        return AcpQuotaError(f"{agent_title} quota or rate limit reached.")
    if _SUBSCRIPTION.search(detail):
        return AcpClientError(
            f"{agent_title} reported SUBSCRIPTION_REQUIRED for this request."
        )
    return None


def request_error(
    error: RequestError,
    *,
    agent_title: str = "ACP agent",
    auth_hint: str = "Authenticate the configured ACP agent and try again.",
) -> AcpClientError:
    return service_error(
        f"{error} {error.data}",
        code=error.code,
        agent_title=agent_title,
        auth_hint=auth_hint,
    ) or AcpClientError(f"{agent_title} ACP request failed ({error.code}): {error}")
