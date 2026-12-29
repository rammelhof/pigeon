"""Shared outbound HTTP to Nextcloud (Talk bot API, WebDAV, CalDAV,
CardDAV): one pooled session with retries on connection errors and
429/5xx.

Why one session: the app talks to the Nextcloud server from many threads;
bare requests.request() opens a fresh TCP connection per call. That churn
makes Windows dev machines abort connections under bursty load
(ConnectionAbortedError 10053 — the flaky smoke suite) and wastes a
connection per message in production. A pooled session keeps connections
warm; the Retry makes transient 429/5xx and aborted connections invisible.

Note: retrying a POST (post_message) on 5xx can duplicate a chat message
if the server processed it anyway — losing an answer is worse than a
duplicate, so this is accepted.
"""

import threading

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# retry these responses (gateway/rate-limit class); 4xx stay the caller's
RETRY_STATUSES = (429, 500, 502, 503, 504)
RETRY_TOTAL = 4

_session = None
_session_lock = threading.Lock()


def session():
    """The shared, retry-enabled requests Session (lazy, thread-safe)."""
    global _session
    if _session is None:
        with _session_lock:
            if _session is None:
                s = requests.Session()
                retry = Retry(
                    total=RETRY_TOTAL,
                    status=RETRY_TOTAL,
                    connect=RETRY_TOTAL,
                    read=RETRY_TOTAL,
                    backoff_factor=0.3,
                    backoff_jitter=0.1,
                    status_forcelist=RETRY_STATUSES,
                    # None = retry EVERY method (PROPFIND, SEARCH, REPORT,
                    # PUT, DELETE — the defaults would skip them)
                    allowed_methods=None,
                    # exhausted retries return the last response, so callers
                    # keep their own status handling (e.g. post_message's
                    # RuntimeError on >= 400)
                    raise_on_status=False,
                )
                adapter = HTTPAdapter(max_retries=retry)
                s.mount("http://", adapter)
                s.mount("https://", adapter)
                _session = s
    return _session


def request(method, url, **kw):
    """requests-style call through the shared session."""
    return session().request(method, url, **kw)
