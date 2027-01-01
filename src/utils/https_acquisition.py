"""Bound retries for small, idempotent HTTPS acquisitions under one deadline."""

import errno
import http.client
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request

from agent.http_deadline import DeadlineBudget, DeadlineHTTPSHandler, bounded_exchange

# A system resolver may keep running after cancellation. Only its worker may
# release the slot, so repeated calls cannot accumulate blocked DNS threads.
_WORKERS = threading.BoundedSemaphore(2)
_BACKOFF = (1, 2)


class AcquisitionError(OSError):
    """Safe failure details, independent of any test runner's attempt count."""

    def __init__(self, phase, attempts, reason):
        self.phase = phase
        self.transport_attempts = attempts
        super().__init__(f"phase={phase} transport_attempts={attempts} reason={reason}")


class _HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _failure(exc):
    """Return only fixed categories/status codes, never provider error text."""
    if isinstance(exc, urllib.error.HTTPError):
        exc.close()
        return f"http-{exc.code}", exc.code in (408, 429, 500, 502, 503, 504)
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason
    if isinstance(exc, ssl.SSLError):
        return "tls", False
    if isinstance(exc, socket.gaierror):
        return "dns", exc.errno == socket.EAI_AGAIN
    if isinstance(exc, (ConnectionError, TimeoutError, http.client.IncompleteRead)):
        return "connection", True
    if isinstance(exc, OSError) and exc.errno in (
        errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.ETIMEDOUT,
    ):
        return "unreachable", True
    return "request", False


class Acquisition:
    """One GET, including DNS, TLS, response reads, retries and backoff."""

    def __init__(self, phase, timeout):
        self.phase = phase
        self.attempts = 0
        self.budget = DeadlineBudget(timeout)

    def error(self, reason):
        return AcquisitionError(self.phase, self.attempts, reason)

    def check_deadline(self):
        # bounded_exchange cancels the sockets even on success. The original
        # absolute deadline still applies to verification and publication.
        if time.monotonic() >= self.budget.deadline:
            raise self.error("deadline")

    def fetch(self, url, *, headers=None):
        def exchange():
            if not _WORKERS.acquire(blocking=False):
                raise self.error("busy")
            try:
                return self._read(url, headers or {})
            finally:
                _WORKERS.release()

        try:
            payload = bounded_exchange(exchange, self.budget, name="alphagsm-acquisition")
        except TimeoutError:
            raise self.error("deadline") from None
        self.check_deadline()
        return payload

    def _read(self, url, headers):
        if not url.lower().startswith("https://"):
            raise self.error("scheme")
        try:
            opener = urllib.request.build_opener(_HTTPSRedirect(), DeadlineHTTPSHandler(self.budget))
        except (OSError, ValueError):
            raise self.error("initialization") from None
        while True:
            timeout = self.budget.remaining()
            self.attempts += 1
            try:
                request = urllib.request.Request(url, headers=headers)
                with opener.open(request, timeout=timeout) as response:
                    return response.read()
            except (OSError, http.client.HTTPException, ValueError) as exc:
                reason, transient = _failure(exc)
                if not transient or self.attempts > len(_BACKOFF):
                    raise self.error(reason) from None
            delay = _BACKOFF[self.attempts - 1]
            if self.budget.remaining() <= delay:
                raise self.error("deadline")
            time.sleep(delay)
