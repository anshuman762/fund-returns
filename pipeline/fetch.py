"""Download AMFI files with the standard library only.

GET (or POST, when a body is given) with a timeout, at most 5 attempts with exponential backoff, then raise
FetchError (the job fails loudly and Sentry alerts). Redirects are followed only to https://*.amfiindia.com
(www.amfiindia.com redirects to portal.amfiindia.com); a POST follows only 307/308, keeping its body.
"""

from __future__ import annotations

import http.client
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from datetime import date

from pipeline.amfi import format_amfi_date

log = logging.getLogger(__name__)

DAILY_URL = "https://www.amfiindia.com/spages/NAVAll.txt"
HISTORY_URL = "https://portal.amfiindia.com/DownloadNAVHistoryReport_Po.aspx?frmdt={start}&todt={end}"
USER_AGENT = "fund-returns-pipeline/0.1 (+python-urllib)"
MAX_ATTEMPTS = 5
MAX_BYTES = 200 * 1024 * 1024


class FetchError(RuntimeError):
    """The download failed after all attempts, or failed in a way retrying cannot fix."""


def history_url(start: date, end: date) -> str:
    return HISTORY_URL.format(start=format_amfi_date(start), end=format_amfi_date(end))


def _host_allowed(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "amfiindia.com" or host.endswith(".amfiindia.com"))


class _AmfiOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201 (stdlib signature)
        if not _host_allowed(newurl):
            raise FetchError(f"refusing redirect from {req.full_url} to {newurl} (not https://*.amfiindia.com)")
        log.info("following %s redirect to %s", code, newurl)
        if req.data is not None:
            # urllib would turn a redirected POST into a bodiless GET (301/302/303) or refuse it (307/308). Keep the
            # method and body for 307/308; refuse the others so a POST never silently becomes a different request.
            if code not in (307, 308):
                raise FetchError(f"refusing {code} redirect of a POST from {req.full_url} to {newurl}")
            hdrs = {k: v for k, v in req.header_items() if k.lower() not in ("host", "content-length")}
            return urllib.request.Request(newurl, data=req.data, headers=hdrs, method="POST")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_AmfiOnlyRedirects)


def _retryable_http(code: int) -> bool:
    return code >= 500 or code in (408, 425, 429)


def fetch(
    url: str,
    *,
    timeout: float = 60.0,
    attempts: int = MAX_ATTEMPTS,
    base_delay: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
) -> bytes:
    """GET ``url`` (POST ``data`` when given) and return the body. ``headers`` are added to (and may replace) the
    default User-Agent and Accept. Backoff between attempts: base_delay * 2**(n-1) seconds (2, 4, 8, 16)."""
    if not _host_allowed(url):
        raise FetchError(f"refusing to fetch {url}: only https://*.amfiindia.com is allowed")
    attempts = max(1, min(attempts, MAX_ATTEMPTS))
    last_error: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            hdrs = {"User-Agent": USER_AGENT, "Accept": "text/plain,*/*", **(headers or {})}
            req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data is not None else "GET")
            with _opener.open(req, timeout=timeout) as resp:
                body = resp.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise FetchError(f"{url} returned more than {MAX_BYTES} bytes")
            if not body.strip():
                raise _EmptyBody(f"{url} returned an empty body")
            log.info("fetched %s: %d bytes (attempt %d)", url, len(body), attempt)
            return body
        except urllib.error.HTTPError as e:
            if not _retryable_http(e.code):
                raise FetchError(f"{url} returned HTTP {e.code} {e.reason}") from e
            last_error = e
        except FetchError:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, _EmptyBody) as e:
            last_error = e
        if attempt < attempts:
            delay = base_delay * 2 ** (attempt - 1)
            log.warning(
                "fetch %s failed (attempt %d/%d): %s; retrying in %.0fs", url, attempt, attempts, last_error, delay
            )
            sleep(delay)
    raise FetchError(f"{url} failed after {attempts} attempts: {last_error!r}")


class _EmptyBody(Exception):
    pass
