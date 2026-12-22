"""The address of a client as a limit counts it: limits of attempts (bin/admin.py), sign-ins in progress
(bin/oauth.py), wrong passwords (the users plugin)."""
from __future__ import annotations

import ipaddress


def without_port(address: str) -> str:
    """`192.0.2.1:5011` and `[2001:db8::1]:4711`, as some proxies write an address in X-Forwarded-For, without the
    port. A port changes with every connection. Text that is no address with a port stays as it is."""
    host, _, port = address.rpartition(":")
    if address.endswith("]"):
        host, port = address, "0"
    try:
        ip = ipaddress.IPv6Address(host[1:-1]) if host[:1] + host[-1:] == "[]" else ipaddress.IPv4Address(host)
    except ValueError:
        return address
    return str(ip) if port.isdecimal() else address


def limit_key(address: str) -> str:
    """One client, one key. An IPv6 client owns at least a /64 and may take a new address of it for every request, so
    its key is the /64. An IPv4 address written as IPv6 (`::ffff:192.0.2.1`, what a dual-stack socket reports) is that
    IPv4 address. Anything else (IPv4, a user name, "") is its own key."""
    if ":" not in address:
        return address
    try:
        ip = ipaddress.IPv6Address(address.strip().strip("[]"))
    except ValueError:
        return address
    if ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return f"{ipaddress.IPv6Address(int(ip) >> 64 << 64)}/64"
