"""SSRF-resistant URL and download validation for browser automation."""
from __future__ import annotations
import ipaddress, socket
from urllib.parse import urlsplit

class BrowserSecurityError(ValueError): pass

def validate_url(url: str, *, allow_private: bool = False) -> str:
    parsed=urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise BrowserSecurityError("Only absolute HTTP(S) URLs are allowed")
    if parsed.username or parsed.password:
        raise BrowserSecurityError("URLs containing embedded credentials are blocked")
    host=parsed.hostname.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} and not allow_private:
        raise BrowserSecurityError("Local network destinations are blocked")
    try:
        addresses=[ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses=[ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme=="https" else 80), type=socket.SOCK_STREAM)]
        except socket.gaierror as exc:
            raise BrowserSecurityError(f"Could not resolve destination host: {host}") from exc
    if not allow_private and any(not (ip.is_global and not ip.is_multicast and not ip.is_reserved) for ip in addresses):
        raise BrowserSecurityError("Private, loopback, link-local, and reserved network destinations are blocked")
    return url

def safe_filename(name: str) -> str:
    cleaned="".join(c for c in name if c.isalnum() or c in "._-").strip(".")
    if not cleaned or cleaned in {".", ".."}: raise BrowserSecurityError("Invalid download filename")
    return cleaned[:180]
