"""
AI Companion – Shared SSRF Protection & Safe Fetch Utilities
=============================================================
Validates outbound HTTP(S) URLs against private, loopback, link-local,
CGNAT, multicast, reserved, and internal hostnames (including DNS resolution
and redirect hops).
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from typing import Optional
from urllib.parse import urljoin, urlsplit, urlunsplit
import zlib

import httpx

_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal")
_PROXY_CREDS_RE = re.compile(r"(://)([^/?#]+@)")
_DNS_TIMEOUT_SECONDS = 5.0


def redact_proxy_url(proxy_url: str) -> str:
    """Mask embedded credentials in proxy URLs before logging."""
    return _PROXY_CREDS_RE.sub(r"\1***:***@", proxy_url)


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True only if *ip* is globally routable unicast public space."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not ip.is_multicast
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _check_literal_ip(host: str) -> None:
    """Reject non-public IP literals including alternate IPv4 encodings."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if not _is_public_ip(ip):
            raise ValueError(f"Blocked non-public IP address: {host}")
        return

    # Catch decimal (2130706433), hex (0x7f000001), octal (0177.0.0.1), shorthand (127.1)
    try:
        packed = socket.inet_aton(host)
    except OSError:
        return

    ipv4 = ipaddress.IPv4Address(packed)
    if not _is_public_ip(ipv4):
        raise ValueError(f"Blocked non-public IP address: {host}")


def validate_url_lexical(url: str, *, require_https: bool = False) -> tuple[str, str, int]:
    """Synchronously validate URL syntax, scheme, hostname, and literal IPs.

    Returns ``(cleaned_url, normalized_host, port)`` or raises ``ValueError``.
    """
    if not isinstance(url, str):
        raise ValueError("URL must be a string.")
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("URL cannot be empty.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError("URL contains invalid control characters.")
    if "\\" in cleaned.split("?", 1)[0].split("#", 1)[0]:
        raise ValueError("URL contains disallowed backslash characters.")

    parsed = urlsplit(cleaned)
    allowed_schemes = ("https",) if require_https else ("http", "https")
    if parsed.scheme.lower() not in allowed_schemes:
        raise ValueError(f"Disallowed URL scheme: {parsed.scheme!r}")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs with embedded credentials are not allowed.")

    raw_host = parsed.hostname
    if not raw_host:
        raise ValueError("URL is missing a valid hostname.")

    try:
        host = raw_host.rstrip(".").encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise ValueError(f"Invalid IDNA hostname: {raw_host!r}") from exc
    if not host or host == "localhost" or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise ValueError(f"Blocked internal hostname: {host}")

    _check_literal_ip(host)

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    return cleaned, host, port


def is_private_url_sync(url: str, *, require_https: bool = False) -> bool:
    """Return True if *url* fails synchronous lexical/IP-literal SSRF checks."""
    try:
        validate_url_lexical(url, require_https=require_https)
        return False
    except ValueError:
        return True


async def resolve_public_url(
    url: str, *, require_https: bool = False
) -> tuple[str, str, int, list[str]]:
    """Validate *url* and return ``(cleaned_url, host, port, pinned_ips)``.

    Raises ``ValueError`` if syntax, scheme, literal IP, or any resolved DNS
    address is non-public. Validated IPv4 addresses are ordered ahead of IPv6
    so dual-stack domains connect cleanly on IPv4-only Docker bridge networks
    while retaining IPv6 fallback.
    """
    cleaned, host, port = validate_url_lexical(url, require_https=require_https)

    loop = asyncio.get_running_loop()
    try:
        addr_infos = await asyncio.wait_for(
            loop.getaddrinfo(
                host,
                port,
                family=socket.AF_UNSPEC,
                type=socket.SOCK_STREAM,
            ),
            timeout=_DNS_TIMEOUT_SECONDS,
        )
    except (asyncio.TimeoutError, TimeoutError) as exc:
        raise ValueError(f"DNS resolution timed out for hostname {host!r}.") from exc
    except OSError as exc:
        raise ValueError(f"Could not resolve hostname {host!r}: {exc}") from exc

    if not addr_infos:
        raise ValueError(f"Hostname {host!r} resolved to no addresses.")

    ipv4_ips: list[str] = []
    ipv6_ips: list[str] = []
    seen: set[str] = set()
    for _family, _type, _proto, _canonname, sockaddr in addr_infos:
        ip_str = sockaddr[0].split("%")[0]
        ip = ipaddress.ip_address(ip_str)
        if not _is_public_ip(ip):
            raise ValueError(f"Hostname {host!r} resolves to non-public IP {ip}")
        canonical = str(ip)
        if canonical in seen:
            continue
        seen.add(canonical)
        if isinstance(ip, ipaddress.IPv4Address):
            ipv4_ips.append(canonical)
        else:
            ipv6_ips.append(canonical)

    return cleaned, host, port, ipv4_ips + ipv6_ips


async def validate_public_url(url: str, *, require_https: bool = False) -> str:
    """Validate that *url* is a public HTTP(S) URL with no private DNS targets.

    Returns the stripped URL on success, or raises ``ValueError``.
    """
    cleaned, _host, _port, _pinned_ips = await resolve_public_url(
        url, require_https=require_https
    )
    return cleaned


def _build_pinned_request(
    url: str,
    host: str,
    resolved_ip: str,
    base_headers: dict[str, str],
) -> tuple[str, dict[str, str], dict[str, str]]:
    """Build an IP-pinned URL with matching Host header and TLS SNI hostname."""
    parsed = urlsplit(url)
    ip_host = f"[{resolved_ip}]" if ":" in resolved_ip else resolved_ip
    pinned_netloc = f"{ip_host}:{parsed.port}" if parsed.port is not None else ip_host
    pinned_url = urlunsplit((parsed.scheme, pinned_netloc, parsed.path, parsed.query, ""))
    host_for_hdr = f"[{host}]" if ":" in host else host
    host_header = f"{host_for_hdr}:{parsed.port}" if parsed.port is not None else host_for_hdr
    headers = {**base_headers, "Host": host_header, "Connection": "close"}
    extensions = {"sni_hostname": host} if parsed.scheme.lower() == "https" else {}
    return pinned_url, headers, extensions


def _append_bounded_bytes(
    chunks: list[bytes],
    total: int,
    data: bytes,
    max_bytes: int,
    truncate: bool,
) -> tuple[int, bool]:
    """Append *data* to *chunks* within *max_bytes*. Returns ``(new_total, stop)``."""
    if not data:
        return total, False
    remaining = max_bytes - total
    if len(data) > remaining:
        if truncate:
            if remaining > 0:
                chunks.append(data[:remaining])
                total += remaining
            return total, True
        raise ValueError(f"Response body exceeded {max_bytes} bytes.")
    chunks.append(data)
    return total + len(data), False


async def _read_response_bounded(
    resp: httpx.Response,
    *,
    max_bytes: int,
    truncate: bool,
) -> bytes:
    """Stream-read *resp* with a strict byte cap, safely decompressing gzip/deflate if sent."""
    raw_enc = (resp.headers.get("content-encoding") or "").strip().lower()
    encodings = [e.strip() for e in raw_enc.split(",") if e.strip() and e.strip() != "identity"]

    if not encodings:
        chunks: list[bytes] = []
        total = 0
        async for chunk in resp.aiter_raw():
            total, stop = _append_bounded_bytes(chunks, total, chunk, max_bytes, truncate)
            if stop:
                break
        return b"".join(chunks)

    if len(encodings) != 1 or encodings[0] not in ("gzip", "x-gzip", "deflate"):
        raise ValueError(f"Unsupported Content-Encoding: {raw_enc!r}")

    encoding = encodings[0]
    wbits = 16 + zlib.MAX_WBITS if encoding in ("gzip", "x-gzip") else zlib.MAX_WBITS
    decompressor = zlib.decompressobj(wbits)
    fallback_raw_deflate = encoding == "deflate"
    raw_cap = max_bytes + 65_536
    raw_total = 0

    chunks = []
    total = 0
    try:
        async for raw_chunk in resp.aiter_raw():
            if not raw_chunk:
                continue
            raw_total += len(raw_chunk)
            if raw_total > raw_cap:
                if truncate:
                    break
                raise ValueError(f"Compressed response exceeded raw cap of {raw_cap} bytes.")
            if decompressor.eof:
                if truncate:
                    break
                raise ValueError("Unexpected trailing data after compressed stream EOF.")
            remaining = max_bytes - total
            read_limit = remaining if truncate else remaining + 1
            if read_limit <= 0:
                if truncate:
                    break
                raise ValueError(f"Response body exceeded {max_bytes} bytes.")
            try:
                out = decompressor.decompress(raw_chunk, read_limit)
            except zlib.error:
                if fallback_raw_deflate and total == 0:
                    fallback_raw_deflate = False
                    decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                    out = decompressor.decompress(raw_chunk, read_limit)
                else:
                    raise
            total, stop = _append_bounded_bytes(chunks, total, out, max_bytes, truncate)
            if stop:
                return b"".join(chunks)
            if decompressor.unconsumed_tail:
                if truncate:
                    return b"".join(chunks)
                raise ValueError(f"Response body exceeded {max_bytes} bytes.")
            if decompressor.eof:
                break

        remaining = max_bytes - total
        flush_limit = remaining if truncate else remaining + 1
        flushed = decompressor.flush(max(1, flush_limit))
        total, _stop = _append_bounded_bytes(chunks, total, flushed, max_bytes, truncate)
        return b"".join(chunks)
    except zlib.error as exc:
        raise ValueError(f"Malformed {encoding} response payload.") from exc


async def _safe_fetch_raw(
    url: str,
    *,
    max_bytes: int,
    max_redirects: int,
    timeout: float,
    headers: Optional[dict[str, str]],
    client: Optional[httpx.AsyncClient],
    truncate: bool,
    require_https: bool = False,
) -> tuple[str, bytes, Optional[str]]:
    """Fetch bounded raw bytes with per-hop SSRF validation, DNS pinning, and total deadline."""
    current_url = url
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
            limits=httpx.Limits(max_keepalive_connections=0),
        )

    req_headers = {"User-Agent": "AI-Companion/1.0"}
    if headers:
        req_headers.update(headers)
    # Disable transparent decompression to prevent gzip-bomb memory amplification.
    req_headers.setdefault("Accept-Encoding", "identity")

    assert client is not None
    try:
        async with asyncio.timeout(timeout):
            for _ in range(max_redirects + 1):
                current_url, host, _port, resolved_ips = await resolve_public_url(
                    current_url, require_https=require_https
                )

                candidates: list[tuple[str, dict[str, str], dict[str, str]]]
                if owns_client:
                    candidates = [
                        _build_pinned_request(current_url, host, ip, req_headers)
                        for ip in resolved_ips
                    ]
                else:
                    candidates = [(current_url, req_headers, {})]

                redirect_target: Optional[str] = None
                last_connect_err: Optional[Exception] = None
                for idx, (fetch_url, hop_headers, extensions) in enumerate(candidates):
                    try:
                        async with client.stream(
                            "GET",
                            fetch_url,
                            headers=hop_headers,
                            extensions=extensions or None,
                            follow_redirects=False,
                        ) as resp:
                            if resp.status_code in (301, 302, 303, 307, 308) or (
                                resp.status_code == 300 and resp.headers.get("location")
                            ):
                                location = resp.headers.get("location")
                                if not location or "\\" in location.split("?", 1)[0].split("#", 1)[0]:
                                    raise ValueError("Redirect response missing or invalid Location header.")
                                redirect_target = urljoin(current_url, location)
                                break

                            resp.raise_for_status()

                            content_length = resp.headers.get("content-length")
                            if content_length is not None and not truncate:
                                try:
                                    if int(content_length) > max_bytes:
                                        raise ValueError(
                                            f"Response Content-Length ({content_length}) exceeds {max_bytes} bytes."
                                        )
                                except ValueError as exc:
                                    if "exceeds" in str(exc):
                                        raise

                            body_bytes = await _read_response_bounded(
                                resp, max_bytes=max_bytes, truncate=truncate
                            )
                            return current_url, body_bytes, resp.encoding
                    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
                        last_connect_err = exc
                        if idx + 1 < len(candidates):
                            continue
                        raise

                if redirect_target is not None:
                    current_url = redirect_target
                    continue
                if last_connect_err is not None:  # pragma: no cover - defensive
                    raise last_connect_err

        raise ValueError(f"Exceeded maximum redirects ({max_redirects}).")
    finally:
        if owns_client:
            await client.aclose()


async def safe_fetch_bytes(
    url: str,
    *,
    max_bytes: int = 10_000_000,
    max_redirects: int = 5,
    timeout: float = 20.0,
    headers: Optional[dict[str, str]] = None,
    client: Optional[httpx.AsyncClient] = None,
    require_https: bool = False,
) -> tuple[str, bytes]:
    """Fetch bounded binary content from a public URL with per-hop SSRF checks."""
    final_url, raw, _enc = await _safe_fetch_raw(
        url,
        max_bytes=max_bytes,
        max_redirects=max_redirects,
        timeout=timeout,
        headers=headers,
        client=client,
        truncate=False,
        require_https=require_https,
    )
    return final_url, raw


async def safe_fetch_text(
    url: str,
    *,
    max_bytes: int = 2_000_000,
    max_redirects: int = 5,
    timeout: float = 15.0,
    headers: Optional[dict[str, str]] = None,
    client: Optional[httpx.AsyncClient] = None,
    truncate: bool = False,
) -> tuple[str, str]:
    """Fetch text from a public URL with per-hop SSRF checks and a byte cap.

    Returns ``(final_url, text)``.
    """
    final_url, raw, encoding = await _safe_fetch_raw(
        url,
        max_bytes=max_bytes,
        max_redirects=max_redirects,
        timeout=timeout,
        headers=headers,
        client=client,
        truncate=truncate,
    )
    return final_url, raw.decode(encoding or "utf-8", errors="replace")
