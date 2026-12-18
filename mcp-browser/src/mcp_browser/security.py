"""SSRF-resistant URL, download, and untrusted-content validation for browser automation."""
from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlsplit

_INVISIBLE_CONTROL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)
_BLOCKED_SUFFIXES = (".local", ".localhost", ".internal", ".home.arpa")


class BrowserSecurityError(ValueError):
    pass


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _is_disallowed_ip(ip.ipv4_mapped):
            return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def validate_url(url: str, *, allow_private: bool = False) -> str:
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise BrowserSecurityError("Only absolute HTTP(S) URLs are allowed")
    if parsed.username or parsed.password:
        raise BrowserSecurityError("URLs containing embedded credentials are blocked")
    host = parsed.hostname.rstrip(".").lower()
    if not allow_private and (
        host in {"localhost", "localhost.localdomain", "metadata.google.internal"}
        or host.endswith(_BLOCKED_SUFFIXES)
    ):
        raise BrowserSecurityError("Local network destinations are blocked")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            addresses = [
                ipaddress.ip_address(item[4][0])
                for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            ]
        except socket.gaierror as exc:
            raise BrowserSecurityError(f"Could not resolve destination host: {host}") from exc
    if not allow_private and any(_is_disallowed_ip(ip) for ip in addresses):
        raise BrowserSecurityError(
            "Private, loopback, link-local, and reserved network destinations are blocked"
        )
    return url


def safe_filename(name: str) -> str:
    cleaned = "".join(c for c in name if c.isalnum() or c in "._-").strip(".")
    if not cleaned or cleaned in {".", ".."}:
        raise BrowserSecurityError("Invalid download filename")
    return cleaned[:180]


def sanitize_untrusted_text(text: str, *, max_chars: int = 12000) -> str:
    """Strip hidden/control characters often abused in web prompt-injection payloads."""
    bounded = max(1, min(int(max_chars), 30000))
    return _INVISIBLE_CONTROL_RE.sub("", text or "")[:bounded]
