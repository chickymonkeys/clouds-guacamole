"""One call to a cloud's own HTTPS API, and what is said when it fails.

Shared by cloud_changes (the account, its tokens, Dropbox) and drive_folders (one Drive folder's
changes). No error raised here carries a token, a secret or anything the cloud answered.
"""

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

# For each socket operation, not the whole call, which may also refresh the token and, on
# Dropbox, first ask whose space it is: several times that. guacd's own wait
# (probing.CLOUD_TIMEOUT) bounds the whole; this keeps a call given up on from holding its
# thread for long
HTTP_TIMEOUT = 8.0
# (url, body=GET) -> the cloud's answer, asked with the access token
Ask = Callable[..., dict[str, Any]]
GET: Any = object()  # a call with no body


class CloudError(Exception):
    """The cloud couldn't say. The message is only a status or a kind of failure."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status  # the HTTP status the cloud refused with, if it did


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """The bearer token would go along to wherever a redirect points: any 3xx is an error."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirects)


def request(req: urllib.request.Request) -> dict[str, Any]:
    """The JSON object the cloud answered, or CloudError."""
    try:
        with _OPENER.open(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read(1 << 20)
    except urllib.error.HTTPError as e:
        e.close()
        raise CloudError(f"HTTP {e.code}", e.code) from None
    # A URLError is an OSError; an answer cut short, or garbled, an HTTPException
    except (OSError, http.client.HTTPException) as e:
        reason = getattr(e, "reason", e)
        raise CloudError(f"no answer ({type(reason).__name__})") from None
    try:
        ans = json.loads(raw)
    except ValueError:
        raise CloudError("unexpected answer") from None
    if not isinstance(ans, dict):
        raise CloudError("unexpected answer")
    return ans
