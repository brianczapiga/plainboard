"""Who sent a request: the address of the other end of the connection, or, when that is a proxy of
ours (``trusted_proxies``, e.g. Caddy in front), the address the proxy names in ``CF-Connecting-IP``
or ``X-Forwarded-For``. Anybody else may write anything into those headers."""

from __future__ import annotations

import ipaddress
from functools import lru_cache

from starlette.requests import HTTPConnection

from ..config import get_config

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
OWN_NETWORKS = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"  # a proxy on this host or in a private network


@lru_cache(maxsize=8)
def _networks(value: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    networks = []
    for item in value.split(","):
        try:
            networks.append(ipaddress.ip_network(item.strip(), strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _ip(value: str | None) -> Address | None:
    try:
        ip = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None
    return ip.ipv4_mapped or ip if isinstance(ip, ipaddress.IPv6Address) else ip


def trusted(ip: Address | None) -> bool:
    return ip is not None and any(ip in network for network in _networks(get_config().trusted_proxies.strip() or OWN_NETWORKS))


def client_address(conn: HTTPConnection) -> str:
    peer = conn.client.host if conn.client else ""
    if not trusted(_ip(peer)):
        return peer or "?"
    if (named := _ip(conn.headers.get("cf-connecting-ip"))) is not None:
        return str(named)
    # Each proxy appends who it got the request from: the last one that is not ours is the client.
    found = None
    for hop in reversed(conn.headers.get("x-forwarded-for", "").split(",")):
        if (ip := _ip(hop)) is None:
            break
        found = ip
        if not trusted(ip):
            break
    return str(found) if found is not None else peer
