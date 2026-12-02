"""Read bounded IPv4 candidates from the shared Linux neighbor table."""

from pathlib import Path

from .client import normalize_host, normalize_mac

ARP_PATH = "/proc/net/arp"
MAX_BYTES = 256 * 1024
MAX_LINES = 4096
MAX_CANDIDATES = 3


def _device_mac(value):
    try:
        mac = normalize_mac(value)
    except (AttributeError, TypeError, ValueError):
        return None
    return None if int(mac[:2], 16) & 1 else mac


def parse_arp_table(text: str, mac: str) -> tuple[str, ...]:
    """Return exact-MAC, completed Ethernet candidates, never authenticated identities."""
    target = _device_mac(mac)
    if target is None or not isinstance(text, str) or len(text) > MAX_BYTES:
        return ()
    try:
        text.encode("ascii")
    except UnicodeEncodeError:
        return ()
    lines = text.splitlines()
    if len(lines) > MAX_LINES:
        return ()
    candidates = set()
    for line in lines:
        fields = line.split()
        if len(fields) != 6 or _device_mac(fields[3]) != target:
            continue
        try:
            hardware_type, flags = int(fields[1], 16), int(fields[2], 16)
            if hardware_type != 1 or not 0 <= flags <= 0xFFFF or not flags & 0x2:
                continue
            address = normalize_host(fields[0])
        except (TypeError, ValueError):
            continue
        candidates.add(address)
        if len(candidates) > MAX_CANDIDATES:
            return ()
    return tuple(sorted(candidates))


def resolve_addresses(mac: str, *, path=ARP_PATH) -> tuple[str, ...]:
    """Read local neighbor candidates without network requests, writes or logging."""
    if _device_mac(mac) is None:
        return ()
    try:
        with Path(path).open("rb") as source:
            raw = source.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return ()
        text = raw.decode("ascii")
    except (OSError, TypeError, ValueError, UnicodeDecodeError):
        return ()
    return parse_arp_table(text, mac)
