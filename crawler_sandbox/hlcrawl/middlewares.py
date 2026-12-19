"""Refuse requests to private, loopback or link-local addresses (SSRF guard).

Even though the sandbox network can only reach Redis internally, a user-supplied receipt link
must never be able to probe anything but the public internet.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

from scrapy.exceptions import IgnoreRequest


def is_public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    return True


class PublicOnlyMiddleware:
    def process_request(self, request, spider):
        parts = urlsplit(request.url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise IgnoreRequest(f"blocked scheme: {request.url}")
        if parts.hostname in ("redis", "localhost") or not is_public_host(parts.hostname):
            raise IgnoreRequest(f"blocked non-public host: {parts.hostname}")
        return None
