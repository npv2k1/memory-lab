"""HTTP GET for URLs that users type in: it must not reach the private network.

Every hop is resolved here, refused unless all its addresses are public, and then requested at that
exact address, so a second DNS answer cannot point the connection somewhere else. Proxy variables
are ignored, because a proxy would resolve the name again.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from memory_lab.core.config import Settings
from memory_lab.documents.web.sources import normalize_url
from memory_lab.observability import action_log

ALLOWED_TYPES = ("text/html", "application/pdf", "text/markdown", "text/plain")
MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_ROBOTS_BYTES = 512 * 1024
MAX_REDIRECTS = 5
MAX_CRAWL_DELAY_S = 10.0
TIMEOUT_S = 20.0
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class FetchError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class BlockedAddress(FetchError):
    """The host is, or resolves to, an address that is not public."""


@dataclass
class FetchResult:
    url: str  # after redirects, normalized
    status: int
    content_type: str = ""
    charset: str | None = None
    content: bytes = b""
    etag: str | None = None
    last_modified: str | None = None

    @property
    def not_modified(self) -> bool:
        return self.status == 304


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo and ip.teredo[1])
        if ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded:
            return _is_public(str(embedded))
    return ip.is_global and not ip.is_multicast


def _resolve(host: str, port: int) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


class SafeFetcher:
    def __init__(
        self,
        *,
        allow_private: bool = False,
        user_agent: str = "memory-lab-crawler/1.0",
        transport: httpx.BaseTransport | None = None,
        resolver: Callable[[str, int], list[str]] = _resolve,
        min_interval_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        max_bytes: int = MAX_PAGE_BYTES,
    ):
        self.allow_private = allow_private
        self.user_agent = user_agent
        self.max_bytes = max_bytes
        self._resolver = resolver
        self._min_interval_s = min_interval_s
        self._sleep = sleep
        self._next_request: dict[str, float] = {}
        self._rate_lock = threading.Lock()
        self._robots: dict[str, RobotFileParser] = {}
        self._client = httpx.Client(
            timeout=TIMEOUT_S,
            follow_redirects=False,
            # Pinned connections are keyed by IP address: reusing one could answer for another host name.
            transport=transport or httpx.HTTPTransport(limits=httpx.Limits(max_keepalive_connections=0)),
            trust_env=False,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),  # never stored, never sent
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> SafeFetcher:
        return cls(allow_private=settings.web_allow_private, user_agent=settings.web_user_agent)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> SafeFetcher:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def check(self, url: str) -> str:
        """The address to connect to. Raises ``BlockedAddress`` when the host is not public."""
        parts = urlsplit(url)
        host = parts.hostname or ""
        try:
            addresses = self._resolver(host, parts.port or (443 if parts.scheme == "https" else 80))
        except (OSError, UnicodeError) as exc:
            raise FetchError(f"Cannot resolve host {host}") from exc
        if not addresses:
            raise FetchError(f"Cannot resolve host {host}")
        if not self.allow_private and not all(_is_public(a) for a in addresses):
            raise BlockedAddress(f"{host} is not a public address")
        return addresses[0]

    def _wait_turn(self, host: str, interval: float) -> None:
        with self._rate_lock:
            now = time.monotonic()
            at = max(now, self._next_request.get(host, 0.0))
            self._next_request[host] = at + interval
        if at > now:
            self._sleep(at - now)

    def _request(self, url: str, headers: dict[str, str], max_bytes: int, interval: float) -> tuple[httpx.Response, bytes]:
        """One hop: no redirect is followed here."""
        parts = urlsplit(url)
        address = self.check(url)
        self._wait_turn(parts.netloc, interval)
        request = self._client.build_request(
            "GET",
            httpx.URL(url).copy_with(host=address),
            headers={"Host": parts.netloc, "User-Agent": self.user_agent, "Accept-Encoding": "gzip, deflate", **headers},
            extensions={"sni_hostname": parts.hostname},  # also the name the certificate must match
        )
        deadline = time.monotonic() + TIMEOUT_S
        with action_log.span("web", f"GET {parts.netloc}", url=url) as span:
            try:
                response = self._client.send(request, stream=True)
                try:
                    span["http_status"] = response.status_code
                    body = bytearray()
                    if response.is_success:
                        for part in response.iter_bytes(64 * 1024):
                            body += part
                            if len(body) > max_bytes:
                                raise FetchError(f"Page is larger than {max_bytes // 1024} KB")
                            if time.monotonic() > deadline:
                                raise FetchError(f"Page took longer than {TIMEOUT_S:.0f} s")
                    return response, bytes(body)
                finally:
                    response.close()
            except httpx.HTTPError as exc:
                raise FetchError(f"Request failed: {type(exc).__name__}") from exc

    def _follow(
        self, url: str, headers: dict[str, str], *, max_bytes: int, robots: bool
    ) -> tuple[str, httpx.Response, bytes]:
        for _hop in range(MAX_REDIRECTS + 1):
            interval = self._min_interval_s
            if robots:
                interval = self._allowed_interval(url)
            response, body = self._request(url, headers, max_bytes, interval)
            if response.status_code not in (301, 302, 303, 307, 308):
                return url, response, body
            location = response.headers.get("location")
            if not location:
                raise FetchError("Redirect without a location", response.status_code)
            try:
                url = normalize_url(urljoin(url, location))
            except ValueError as exc:
                raise FetchError(f"Redirect refused: {exc}") from exc
            # The validators belong to the URL asked for, not to where it points now.
            headers = {k: v for k, v in headers.items() if not k.startswith("If-")}
        raise FetchError(f"More than {MAX_REDIRECTS} redirects")

    def _allowed_interval(self, url: str) -> float:
        """Seconds between requests to this host, or an error when robots.txt forbids the URL."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        rules = self._robots.get(origin)
        if rules is None:
            rules = RobotFileParser()
            _url, response, body = self._follow(f"{origin}/robots.txt", {}, max_bytes=MAX_ROBOTS_BYTES, robots=False)
            if response.status_code >= 500:
                raise FetchError(f"robots.txt is unavailable (HTTP {response.status_code})")
            # Any other failure, such as 404, means there are no rules.
            rules.parse(body.decode("utf-8", "replace").splitlines() if response.is_success else [])
            self._robots[origin] = rules
        if not rules.can_fetch(self.user_agent, url):
            raise FetchError("robots.txt does not allow this page")
        delay = rules.crawl_delay(self.user_agent)
        return max(self._min_interval_s, min(float(delay or 0), MAX_CRAWL_DELAY_S))

    def fetch(self, url: str, *, etag: str | None = None, last_modified: str | None = None) -> FetchResult:
        """GET a page. With ``etag`` or ``last_modified`` the result can be ``not_modified``."""
        headers = {"Accept": ", ".join(ALLOWED_TYPES)}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        final, response, body = self._follow(normalize_url(url), headers, max_bytes=self.max_bytes, robots=True)
        if response.status_code == 304 and (etag or last_modified):
            return FetchResult(final, 304)
        if not response.is_success:
            raise FetchError(f"HTTP {response.status_code}", response.status_code)
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type not in ALLOWED_TYPES:
            raise FetchError(f"Unsupported content type: {content_type or 'none'}")
        return FetchResult(
            final,
            response.status_code,
            content_type,
            response.charset_encoding,
            body,
            response.headers.get("etag"),
            response.headers.get("last-modified"),
        )
