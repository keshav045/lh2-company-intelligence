"""SSRF protection for fetching user-supplied public URLs."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse


class UnsafeURLError(ValueError):
    """Raised when a URL fails public-network safety validation."""


_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata",
}


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_public_url(url: str, allow_private: bool = False) -> str:
    """Ensure a URL is http(s) and does not target private/loopback/metadata addresses."""
    try:
        parsed = urlparse(url.strip())
        port = parsed.port
    except ValueError as exc:
        raise UnsafeURLError("Invalid URL or port") from exc
    if parsed.username is not None or "\\" in url or "%" in (parsed.hostname or "") or port == 0:
        raise UnsafeURLError("Invalid public URL")
    if parsed.scheme.lower() not in {"http", "https"}:
        raise UnsafeURLError(f"Unsupported URL scheme: {parsed.scheme!r}")
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise UnsafeURLError("URL is missing a hostname")

    if allow_private:
        return url

    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(".local") or hostname.endswith(".internal"):
        raise UnsafeURLError(f"Disallowed internal hostname: {hostname}")

    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if _is_disallowed_ip(hostname):
            raise UnsafeURLError(f"Disallowed IP address: {hostname}")
        return url

    try:
        infos = socket.getaddrinfo(hostname, port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError) as exc:
        raise UnsafeURLError("Could not resolve public hostname") from exc
    if not infos:
        raise UnsafeURLError("No public IP addresses found")
    for info in infos:
        ip_str = info[4][0]
        if _is_disallowed_ip(ip_str):
            raise UnsafeURLError(f"Hostname {hostname} resolves to disallowed IP {ip_str}")

    return url
