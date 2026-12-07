"""Shared hardened HTTP plumbing for the zero-dependency API clients.

`github.py` and `linear.py` both need the same transport hardening: same-origin
`Link: rel="next"` pagination parsing, a redirect handler that never forwards
the `Authorization` header cross-origin, and a shared default timeout. The
helpers live here so no client module imports underscore-private names from
another client module.
"""

from __future__ import annotations

import contextlib
import re
import urllib.parse
import urllib.request
from typing import Any

# Single source of truth for the clients' User-Agent header, derived from the
# package version so releases cannot drift the header (REC-94 review).
from recursion_foundry_ci import __version__

DEFAULT_USER_AGENT = f"recursion-foundry-ci/{__version__}"
DEFAULT_TIMEOUT_S = 30
_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


def parse_next_link(link_header: str | None) -> str | None:
    """Extract the `rel="next"` URL from an HTTP `Link` header."""
    if not link_header:
        return None
    match = _NEXT_LINK_RE.search(link_header)
    return match.group(1) if match else None


def _is_same_origin(url: str, api_url: str) -> bool:
    """Return True when `url` shares scheme and netloc with `api_url`.

    `Link: rel="next"` pagination URLs come from response bodies/headers and must
    never redirect the bearer token to a foreign origin.
    """
    try:
        got = urllib.parse.urlsplit(url)
        expected = urllib.parse.urlsplit(api_url)
    except ValueError:
        return False
    return (
        got.scheme.lower() == expected.scheme.lower()
        and got.netloc.lower() == expected.netloc.lower()
    )


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that never forwards the Authorization header cross-origin.

    urllib's default handler copies request headers (including `Authorization:
    Bearer ...`) to every redirect target up to its hop limit; a hostile or
    compromised upstream endpoint could otherwise harvest the token. "Same
    origin" means scheme AND host: an https->http redirect to the same host is
    a plaintext downgrade and must strip the credential too.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and not _is_same_origin(newurl, req.full_url):
            # Two separate suppress blocks: failing to delete one header
            # variant must not skip the other.
            with contextlib.suppress(KeyError):
                del new_req.headers["Authorization"]
            with contextlib.suppress(KeyError):
                del new_req.headers["authorization"]
        return new_req
