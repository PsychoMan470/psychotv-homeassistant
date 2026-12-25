"""Addresses that come from the network or from a user, and where they lead."""

from ipaddress import IPv4Address, IPv6Address, ip_address
import re

from yarl import URL

type IPAddress = IPv4Address | IPv6Address

# "127.1", "2130706433" and "0x7f000001" are 127.0.0.1 for many programs.
_RE_NUMBER = re.compile(r"\d+|0x[0-9a-f]*", re.ASCII)


def normal_host(host: str) -> str:
    """Return a host the way it can be compared."""
    host = host.rstrip(".").lower()
    ip = parse_ip(host)
    return host if ip is None else str(ip)


def parse_ip(host: str) -> IPAddress | None:
    """Return the IP address, or None for a name. IPv4 inside IPv6 is unpacked."""
    try:
        ip = ip_address(host)
    except ValueError:
        return None
    return (ip.ipv4_mapped if isinstance(ip, IPv6Address) else None) or ip


def is_home_network(ip: IPAddress) -> bool:
    """Tell if a device on the home network can have this address."""
    return ip.is_private and not (
        ip.is_loopback or ip.is_multicast or ip.is_reserved or ip.is_unspecified
    )


def is_usable_host(host: str) -> bool:
    """Tell if a host, from `normal_host`, is another machine.

    Refused is every host that leads to whoever asks for it, however it is written.
    """
    if "%" in host:
        # Escaped characters, or the network card for an IPv6 address.
        return False
    if (ip := parse_ip(host)) is not None:
        return not (ip.is_loopback or ip.is_multicast or ip.is_unspecified)
    last = host.rpartition(".")[2]
    return bool(host) and last != "localhost" and not _RE_NUMBER.fullmatch(last)


def web_host(address: str | URL) -> str | None:
    """Return the host of a web address, or None when it must not be used."""
    try:
        url = URL(address)
        host = normal_host(url.host or "")
    except ValueError:
        return None
    return host if url.scheme in ("http", "https") and is_usable_host(host) else None
