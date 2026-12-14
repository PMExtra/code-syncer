"""Error codes shared by Server and Worker (design §8.8)."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import NamedTuple


class ErrorCode(StrEnum):
    AUTH_FAILED = "AUTH_FAILED"
    # Refused although the credential may be fine (HTTP 403): missing permission, an
    # archived repository, an address ban. Unlike AUTH_FAILED it does not invalidate
    # the credential.
    ACCESS_DENIED = "ACCESS_DENIED"
    REPO_NOT_FOUND = "REPO_NOT_FOUND"
    HOST_KEY_MISMATCH = "HOST_KEY_MISMATCH"
    TLS_ERROR = "TLS_ERROR"
    NETWORK_ERROR = "NETWORK_ERROR"
    TIMEOUT = "TIMEOUT"
    NON_FAST_FORWARD = "NON_FAST_FORWARD"
    TARGET_CHANGED = "TARGET_CHANGED"
    PUSH_REJECTED = "PUSH_REJECTED"
    LFS_ERROR = "LFS_ERROR"
    REF_COLLISION = "REF_COLLISION"
    INVALID_REF_NAME = "INVALID_REF_NAME"
    POLICY_DENIED = "POLICY_DENIED"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    CANCELED = "CANCELED"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    # A git failure no known pattern explains; distinct from a defect of the platform.
    UNKNOWN_ERROR = "UNKNOWN_ERROR"


RETRYABLE: frozenset[ErrorCode] = frozenset(
    {
        ErrorCode.NETWORK_ERROR,
        ErrorCode.TIMEOUT,
        ErrorCode.TARGET_CHANGED,
        ErrorCode.LFS_ERROR,
        ErrorCode.LEASE_EXPIRED,
    }
)
# An unrecognised failure may be transient or not: one retry finds out, cheaply.
UNKNOWN_RETRIES = 1


def retry_limit(code: ErrorCode | str | None, max_attempts: int) -> int:
    """How many automatic retries a failure with this code may get in one streak."""
    if code == ErrorCode.UNKNOWN_ERROR:
        return min(UNKNOWN_RETRIES, max_attempts)
    return max_attempts if code in RETRYABLE else 0


class Classified(NamedTuple):
    code: ErrorCode
    pattern: str | None  # name of the pattern that matched, if any


# Git echoes the remote URL in most errors; a repository called ``openssl`` or
# ``timeout-utils`` must not decide the error class, so URLs and quoted text are dropped
# before matching.
_NOISE = re.compile(r"[a-z][a-z0-9+.-]*://\S+|'[^'\n]*'")

# Only messages we are sure of, each under a name so that hits can be counted later.
# Everything else is UNKNOWN_ERROR: a wrong guess could mark a good credential invalid
# or retry a lasting failure, while an unknown error is retried once and kept as it is
# (design §8.8). Extend this from failures observed in practice, not from memory.
# First match wins: an explicit answer from the server outranks whatever broke after it.
_PATTERNS: tuple[tuple[str, ErrorCode, re.Pattern[str]], ...] = tuple(
    (name, code, re.compile(pattern))
    for name, code, pattern in (
        ("resolve-host", ErrorCode.NETWORK_ERROR, r"could not resolve host"),
        ("host-key", ErrorCode.HOST_KEY_MISMATCH, r"host key verification failed"),
        ("auth-failed", ErrorCode.AUTH_FAILED, r"authentication failed for"),
        ("http-401", ErrorCode.AUTH_FAILED, r"returned error:\s*401\b"),
        ("http-403", ErrorCode.ACCESS_DENIED, r"returned error:\s*403\b"),
        ("ssh-denied", ErrorCode.AUTH_FAILED, r"permission denied \(publickey"),
        ("repo-not-found", ErrorCode.REPO_NOT_FOUND, r"repository\s+not found"),
        ("http-404", ErrorCode.REPO_NOT_FOUND, r"returned error:\s*404\b"),
        (
            "not-a-repository",
            ErrorCode.REPO_NOT_FOUND,
            r"does not appear to be a git repository",
        ),
        ("low-speed", ErrorCode.TIMEOUT, r"operation too slow"),
        ("timed-out", ErrorCode.TIMEOUT, r"timed out|timeout was reached"),
        (
            "certificate",
            ErrorCode.TLS_ERROR,
            r"ssl certificate problem|server certificate verification failed",
        ),
        # Windows (schannel, design §8.10): only the identifiers, as observed with Git
        # for Windows 2.56; the descriptions after them are in the system's language.
        (
            "schannel-certificate",
            ErrorCode.TLS_ERROR,
            r"schannel:.*\bsec_e_untrusted_root\b|schannel: certgetnamestring\(\) failed to match",
        ),
        (
            "connect-failed",
            ErrorCode.NETWORK_ERROR,
            r"connection refused|failed to connect to|couldn't connect to server"
            r"|no route to host|network is unreachable",
        ),
        # A ref deleted between listing and fetching; the executor lists again.
        ("source-ref-vanished", ErrorCode.NETWORK_ERROR, r"couldn't find remote ref"),
        # Any other HTTP answer (413, 5xx, ...) is not a network problem, though git ends
        # with the same "hung up" line: named so that it stays unknown and gets counted.
        ("http-other", ErrorCode.UNKNOWN_ERROR, r"returned error:\s*\d{3}\b"),
        ("hung-up", ErrorCode.NETWORK_ERROR, r"remote end hung up unexpectedly|early eof"),
    )
)


def match_git_error(stderr: str) -> Classified:
    """Map git stderr to an error code and the name of the pattern that decided it."""
    text = _NOISE.sub(" ", stderr.lower())
    for name, code, pattern in _PATTERNS:
        if pattern.search(text):
            return Classified(code, name)
    return Classified(ErrorCode.UNKNOWN_ERROR, None)


def classify_git_error(stderr: str) -> ErrorCode:
    return match_git_error(stderr).code
