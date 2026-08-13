"""One short, safe line out of a network exception.

Every API call here goes through requests, and a failed one raises an
exception whose str() is a nested wall of urllib3 internals. A plain "the
machine is offline" arrives looking like this -- confirmed live:

    HTTPSConnectionPool(host='api.backpack.tf', port=443): Max retries
    exceeded with url: /api/IGetPrices/v4?key=<the real api key> (Caused by
    NameResolutionError("HTTPSConnection(host='api.backpack.tf', port=443):
    Failed to resolve 'api.backpack.tf' ([Errno 11001] getaddrinfo failed)"))

Two problems with printing that as-is. It buries the one fact that matters
(no network) under three clauses of stack plumbing, and it leaks the API
key: backpack.tf takes credentials as query parameters, and requests puts
the full URL in the message. That log then gets pasted into chat.

describe() gives the diagnosis instead -- "can't reach api.backpack.tf --
DNS lookup failed (no internet connection?)" -- and redact() scrubs
credentials out of anything unrecognized that still falls through to the
raw text.

is_transient() marks the failures worth retrying rather than giving up on:
connection/timeout errors, 429s, and 5xx. A 401 or a 404 will fail the same
way forever, so those aren't retried.
"""

import re

import requests

# key= / token= / apiKey= as query parameters -- how both backpack.tf
# endpoints authenticate, so both appear in any URL echoed by an exception.
_CREDENTIAL_PARAM = re.compile(r"([?&](?:key|token|api_?key)=)[^&\s'\"]+", re.IGNORECASE)

# Substrings distinguishing "the name didn't resolve" from "the host
# refused/dropped the connection" -- both surface as ConnectionError, but
# the first almost always means no internet at all, which is worth saying
# outright rather than leaving as a generic connection failure.
_DNS_MARKERS = (
    "nameresolutionerror",
    "getaddrinfo",
    "name or service not known",
    "temporary failure in name resolution",
    "nodename nor servname",
)


def redact(text) -> str:
    return _CREDENTIAL_PARAM.sub(r"\1<redacted>", str(text))


def status_code(exc):
    """HTTP status behind an HTTPError, or None if the request never got a
    response (connection refused, DNS failure, timeout)."""
    return getattr(getattr(exc, "response", None), "status_code", None)


def host(exc) -> str:
    """Best available name for whatever was being talked to. Prefers the
    request's own URL; falls back to the host='...' urllib3 puts in its
    message, since a DNS failure never produces a response object."""
    url = getattr(getattr(exc, "request", None), "url", "") or ""
    match = re.match(r"https?://([^/]+)", url)
    if match:
        return match.group(1)
    match = re.search(r"host='([^']+)'", str(exc))
    return match.group(1) if match else "the API"


def is_transient(exc) -> bool:
    """True if retrying the same request could plausibly succeed. 429 is
    included deliberately -- it means "not yet", not "never"."""
    code = status_code(exc)
    if code is not None:
        return code == 429 or 500 <= code < 600
    return isinstance(exc, (requests.ConnectionError, requests.Timeout))


def describe(exc) -> str:
    where = host(exc)
    text = str(exc).lower()

    if isinstance(exc, requests.ConnectionError) and any(m in text for m in _DNS_MARKERS):
        return f"can't reach {where} -- DNS lookup failed (no internet connection?)"
    # Checked before ConnectionError: ConnectTimeout subclasses both, and
    # "timed out" is the more specific of the two descriptions.
    if isinstance(exc, requests.Timeout):
        return f"{where} timed out"
    if isinstance(exc, requests.ConnectionError):
        return f"can't reach {where} -- connection failed"

    code = status_code(exc)
    if code == 429:
        return f"{where} rate-limited this request (HTTP 429)"
    if code == 401 or code == 403:
        return f"{where} rejected the credentials (HTTP {code}) -- check BPTF_TOKEN / BPTF_API_KEY in .env"
    if code is not None:
        return f"{where} returned HTTP {code}"
    return redact(exc)
