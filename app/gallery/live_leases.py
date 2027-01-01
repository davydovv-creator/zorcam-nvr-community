"""Broker short-lived viewer leases without exposing the media control key."""
import http.client
import re
import secrets
import threading
import time
from urllib.parse import quote, urlsplit

TTL = 15
MAX_VIEWERS = 128
_LOCK = threading.Lock()
_viewers = {}


def _request(url, method, headers, body=None, limit=0):
    # The internal API must not use a system proxy or follow redirects.
    endpoint = urlsplit(url)
    if endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1":
        raise ValueError("Invalid media endpoint")
    conn = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=12 if body else 2)
    try:
        path = endpoint.path + ("?" + endpoint.query if endpoint.query else "")
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, response.getheader("X-Zorcam-Lease"), response.read(limit + 1)
    finally:
        conn.close()


def offer(url, camera, data, limit):
    status, lease, answer = _request(url + "?src=" + quote(camera, safe=""), "POST",
                                     {"Content-Type": "application/sdp"}, data, limit)
    if (status != 201 or not re.fullmatch("[0-9a-f]{64}", lease or "") or not answer or len(answer) > limit):
        raise ValueError("Managed media session unavailable")
    return answer, lease


def control(url, lease, method):
    return _request(url, method, {"X-Zorcam-Lease": lease})[0]


def register(scope, lease):
    now = time.monotonic()
    with _LOCK:
        for ticket in list(_viewers):
            if _viewers[ticket][2] <= now:
                del _viewers[ticket]
        if len(_viewers) >= MAX_VIEWERS:
            raise ValueError("Too many viewers")
        ticket = secrets.token_urlsafe(32)
        _viewers[ticket] = (scope, lease, now + TTL)
        return ticket


def update(url, scope, ticket, action):
    if action not in ("renew", "stop") or not ticket or len(ticket) != 43:
        return 400
    now = time.monotonic()
    with _LOCK:
        entry = _viewers.get(ticket)
        if not entry or entry[0] != scope or entry[2] <= now:
            return 404
        if action == "stop":
            del _viewers[ticket]
    try:
        result = control(url, entry[1], "DELETE" if action == "stop" else "PATCH")
    except (OSError, ValueError, http.client.HTTPException):
        return 502
    with _LOCK:
        if action == "renew" and _viewers.get(ticket) == entry:
            if result == 204:
                _viewers[ticket] = (scope, entry[1], now + TTL)
            elif result == 404:
                del _viewers[ticket]
    return result if result in (204, 404) else 502
