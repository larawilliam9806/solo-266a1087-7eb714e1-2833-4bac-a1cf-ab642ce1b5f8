"""Reverse-DNS (ip6.arpa) delegation for leases.

A station that holds an IPv6 segment may split the reverse zone of that segment
between several authoritative name servers.  Every delegation is attached to a
single *lease row* (lease number), never to a bare prefix:

* an in-place renewal keeps the row, so its delegation stays in force;
* a lease that migrated to a new segment keeps its old delegation until the
  old row expires, and the new row starts without one;
* a lease that expired and a lease that was re-acquired - even for the very
  same prefix - are different rows, so a delegation has to be configured
  again.

Only nibble-aligned prefixes (length divisible by 4) exist in the
``ip6.arpa`` tree.  The explicit sub-zones must therefore be nibble-aligned,
inside the lease and pairwise non-overlapping.  They are cut out of the lease
and every remaining address block is handed to the default server, so the
returned NS records are non-overlapping and their union is exactly the lease.
"""
from __future__ import annotations

import ipaddress
import sqlite3
from typing import Any, Iterable, NamedTuple

from .models import (
    DelegationView,
    DelegationZoneView,
    LeaseView,
    NSRecord,
    normalize_dns_name,
)

IPv6Network = ipaddress.IPv6Network

# Accepted spellings of the request-body keys.  This keeps the API friendly to
# different clients while the canonical form stays documented in the README.
_DEFAULT_NS_KEYS = (
    "default_ns",
    "default_nameserver",
    "default_name_server",
    "default_server",
    "default_authoritative_server",
    "authoritative_server",
    "default",
)
_ZONE_KEYS = (
    "zones",
    "subzones",
    "sub_zones",
    "sub_prefixes",
    "subprefixes",
    "subnets",
    "sub_delegations",
    "delegations",
    "prefixes",
)
_ZONE_CIDR_KEYS = ("cidr", "prefix", "subnet", "network", "prefix_cidr", "sub_prefix")
_ZONE_NS_KEYS = (
    "ns",
    "nameserver",
    "name_server",
    "server",
    "authoritative_server",
    "default_ns",
)
_LEASE_ID_KEYS = ("lease_id", "lease_number", "lease", "id")

_MISSING = object()


class Zone(NamedTuple):
    network: IPv6Network
    ns: str


class DelegationError(ValueError):
    """Invalid delegation configuration (maps to HTTP 400)."""


class LeaseNotFound(LookupError):
    """Lease number unknown or lease no longer valid (maps to HTTP 404)."""


# --------------------------------------------------------------------------- #
# Reverse-zone helpers (pure)
# --------------------------------------------------------------------------- #
def reverse_zone_name(network: IPv6Network) -> str:
    """Return the ``ip6.arpa`` zone name of a nibble-aligned IPv6 prefix.

    ``2001:db8::/32`` -> ``8.b.d.0.1.0.0.2.ip6.arpa``
    """
    if network.prefixlen % 4 != 0:
        raise DelegationError(
            f"prefix {network} is not nibble aligned: /{network.prefixlen} is "
            "not a multiple of 4 and cannot be represented in ip6.arpa"
        )
    nibbles = f"{int(network.network_address):032x}"[: network.prefixlen // 4]
    return ".".join(reversed(nibbles)) + ".ip6.arpa"


def _normalised_ns(value: Any) -> str:
    try:
        return normalize_dns_name(value)
    except ValueError as exc:
        raise DelegationError(str(exc)) from exc


def parse_zone_cidr(raw: Any) -> IPv6Network:
    """Parse one strict IPv6 CIDR from client input."""
    if not isinstance(raw, str):
        raise DelegationError(f"invalid sub-zone CIDR: {raw!r}")
    try:
        network = ipaddress.ip_network(raw.strip(), strict=True)
    except ValueError as exc:
        raise DelegationError(f"invalid sub-zone CIDR {raw!r}: {exc}") from exc
    if network.version != 6:
        raise DelegationError(f"only IPv6 sub-zones are supported: {raw}")
    return network


def _pick(mapping: dict[str, Any], keys: Iterable[str], default: Any = _MISSING) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def parse_payload(payload: Any) -> tuple[Any, list[Any], Any]:
    """Extract ``(default_ns, zones, lease_id)`` from a JSON object.

    The raw values are only shape-checked here; semantic validation happens in
    :func:`validate_config` once the lease is known.
    """
    if not isinstance(payload, dict):
        raise DelegationError("request body must be a JSON object")
    default_ns = _pick(payload, _DEFAULT_NS_KEYS)
    if default_ns is _MISSING:
        raise DelegationError(
            "a default authoritative server domain (default_ns) is required"
        )
    if default_ns is None or (isinstance(default_ns, str) and not default_ns.strip()):
        raise DelegationError("default_ns must not be empty")

    zones = _pick(payload, _ZONE_KEYS, [])
    if zones is None:
        zones = []
    if isinstance(zones, dict):
        # Also accept a {"<cidr>": "<ns>", ...} mapping.
        zones = [{"cidr": cidr, "ns": ns} for cidr, ns in zones.items()]
    if not isinstance(zones, list):
        raise DelegationError("zones must be a list or a CIDR -> NS mapping")
    return default_ns, zones, _pick(payload, _LEASE_ID_KEYS, None)


def _coerce_zone(raw: Any) -> tuple[Any, Any]:
    """Normalise one entry of the ``zones`` list into ``(cidr, ns)``."""
    if isinstance(raw, dict):
        cidr = _pick(raw, _ZONE_CIDR_KEYS)
        ns = _pick(raw, _ZONE_NS_KEYS)
        if cidr is _MISSING or ns is _MISSING:
            # Also accept a single-entry mapping {"<cidr>": "<ns>"}.
            if len(raw) == 1:
                cidr, ns = next(iter(raw.items()))
            else:
                raise DelegationError(
                    "each zone needs a sub-prefix CIDR and a nameserver"
                )
        return cidr, ns
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        return raw[0], raw[1]
    raise DelegationError(f"invalid zone entry: {raw!r}")


def validate_config(
    lease_net: IPv6Network,
    default_ns: Any,
    raw_zones: Iterable[Any],
) -> tuple[str, list[Zone]]:
    """Validate the full desired configuration, returning the normalised zones.

    All checks run before anything is written, so a rejected request leaves
    the previously stored delegation untouched.  The lease itself may have any
    prefix length; its remainder is split down to the next multiple of 4 bits
    when the NS records are generated.
    """
    default = _normalised_ns(default_ns)

    parsed: list[Zone] = []
    for raw in raw_zones:
        cidr, ns = _coerce_zone(raw)
        network = parse_zone_cidr(cidr)
        if network.prefixlen % 4 != 0:
            raise DelegationError(
                f"sub-zone {network} must have a prefix length that is a "
                f"multiple of 4 (got /{network.prefixlen})"
            )
        if not network.subnet_of(lease_net):
            raise DelegationError(f"sub-zone {network} is outside lease {lease_net}")
        parsed.append(Zone(network, _normalised_ns(ns)))

    parsed.sort(key=lambda z: (z.network.prefixlen, int(z.network.network_address)))
    for index, first in enumerate(parsed):
        for second in parsed[index + 1 :]:
            if first.network.overlaps(second.network):
                raise DelegationError(
                    f"sub-zones overlap: {first.network} and {second.network}"
                )
    return default, parsed


def _split_to_nibbles(network: IPv6Network) -> list[IPv6Network]:
    if network.prefixlen % 4 == 0:
        return [network]
    children: list[IPv6Network] = []
    for child in network.subnets(new_prefix=network.prefixlen + 1):
        children.extend(_split_to_nibbles(child))
    return children


def remainder_networks(
    lease_net: IPv6Network, zones: list[IPv6Network]
) -> list[IPv6Network]:
    """Nibble-aligned blocks of ``lease_net`` not covered by any zone.

    ``zones`` must be nibble-aligned, non-overlapping and inside the lease
    (enforced by :func:`validate_config`).  A ``/56`` lease minus one ``/64``
    therefore yields fifteen ``/60`` plus fifteen ``/64`` blocks rather than
    arbitrary-length CIDRs.
    """
    remaining = [lease_net]
    for zone in zones:
        next_remaining: list[IPv6Network] = []
        for part in remaining:
            if zone.subnet_of(part):
                next_remaining.extend(part.address_exclude(zone))
            elif part.subnet_of(zone):
                continue  # fully covered by the zone
            else:
                next_remaining.append(part)
        remaining = next_remaining

    result: list[IPv6Network] = []
    for block in remaining:
        result.extend(_split_to_nibbles(block))
    return sorted(result, key=lambda n: (int(n.network_address), n.prefixlen))


def _make_record(network: IPv6Network, ns: str) -> NSRecord:
    zone = reverse_zone_name(network)
    target = ns if ns.endswith(".") else f"{ns}."
    return NSRecord(
        name=zone,
        ns=ns,
        cidr=str(network),
        prefix_len=network.prefixlen,
        record=f"{zone}. IN NS {target}",
    )


def build_ns_records(
    lease_net: IPv6Network,
    default_ns: str,
    zones: list[Zone],
) -> list[NSRecord]:
    """Build the NS records an upstream resolver/zone needs.

    Each explicit sub-zone is delegated to its own server; every remaining
    block of the lease is delegated to the default server.  The records are
    pairwise non-overlapping and their union is exactly the lease.
    """
    plan: list[tuple[IPv6Network, str]] = [(zone.network, zone.ns) for zone in zones]
    plan.extend(
        (part, default_ns)
        for part in remainder_networks(lease_net, [z.network for z in zones])
    )
    plan.sort(key=lambda entry: (int(entry[0].network_address), entry[0].prefixlen))
    return [_make_record(network, ns) for network, ns in plan]


def zone_file(records: list[NSRecord]) -> str:
    return "".join(f"{record.record}\n" for record in records)


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
def _stored_zones(conn: sqlite3.Connection, lease_id: int) -> list[Zone]:
    rows = conn.execute(
        "SELECT cidr, ns FROM lease_delegation_zones"
        " WHERE lease_id=? ORDER BY prefix_len, cidr",
        (lease_id,),
    ).fetchall()
    return [Zone(ipaddress.ip_network(row["cidr"]), row["ns"]) for row in rows]


def _render(lease_row: Any, head: Any, zones: list[Zone]) -> DelegationView:
    lease_net = ipaddress.ip_network(lease_row["cidr"])
    records = build_ns_records(lease_net, head["default_ns"], zones)
    return DelegationView(
        lease_id=lease_row["id"],
        site_id=lease_row["site_id"],
        lease_cidr=lease_row["cidr"],
        lease_prefix_len=lease_row["prefix_len"],
        default_ns=head["default_ns"],
        zones=[
            DelegationZoneView(
                cidr=str(zone.network),
                prefix_len=zone.network.prefixlen,
                zone=reverse_zone_name(zone.network),
                ns=zone.ns,
            )
            for zone in zones
        ],
        records=records,
        ns_records=records,
        zone_file=zone_file(records),
        created_at=head["created_at"],
        updated_at=head["updated_at"],
    )


def delegation_for_lease(
    conn: sqlite3.Connection, lease_row: Any
) -> DelegationView | None:
    """Load the stored delegation of one lease row, or ``None``."""
    head = conn.execute(
        "SELECT * FROM lease_delegations WHERE lease_id=?", (lease_row["id"],)
    ).fetchone()
    if head is None:
        return None
    return _render(lease_row, head, _stored_zones(conn, lease_row["id"]))


def get_valid_lease(
    conn: sqlite3.Connection,
    lease_id: int,
    now: str,
    *,
    site_id: str | None = None,
) -> sqlite3.Row:
    """Return a still-valid lease by number; expired leases count as missing."""
    row = conn.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
    if row is None or row["expires_at"] <= now:
        raise LeaseNotFound(f"no valid lease with id {lease_id}")
    if site_id is not None and row["site_id"] != site_id:
        raise LeaseNotFound(f"lease {lease_id} does not belong to site {site_id!r}")
    return row


def replace_delegation(
    conn: sqlite3.Connection,
    lease_row: Any,
    default_ns: str,
    zones: list[Zone],
    now: str,
) -> DelegationView:
    """Insert or atomically replace the delegation of a lease row.

    Must run inside a write transaction; the caller has already validated the
    request, so a failure here rolls back and leaves the old configuration
    intact.
    """
    conn.execute(
        "INSERT INTO lease_delegations(lease_id, default_ns, created_at, updated_at)"
        " VALUES(?,?,?,?)"
        " ON CONFLICT(lease_id) DO UPDATE SET"
        "   default_ns=excluded.default_ns, updated_at=excluded.updated_at",
        (lease_row["id"], default_ns, now, now),
    )
    conn.execute(
        "DELETE FROM lease_delegation_zones WHERE lease_id=?", (lease_row["id"],)
    )
    conn.executemany(
        "INSERT INTO lease_delegation_zones(lease_id, cidr, prefix_len, ns)"
        " VALUES(?,?,?,?)",
        [
            (lease_row["id"], str(zone.network), zone.network.prefixlen, zone.ns)
            for zone in zones
        ],
    )
    head = conn.execute(
        "SELECT * FROM lease_delegations WHERE lease_id=?", (lease_row["id"],)
    ).fetchone()
    return _render(lease_row, head, _stored_zones(conn, lease_row["id"]))


def delete_delegation(conn: sqlite3.Connection, lease_id: int) -> bool:
    """Remove a delegation; returns whether one existed."""
    cur = conn.execute("DELETE FROM lease_delegations WHERE lease_id=?", (lease_id,))
    conn.execute("DELETE FROM lease_delegation_zones WHERE lease_id=?", (lease_id,))
    return cur.rowcount > 0


def valid_delegations(
    conn: sqlite3.Connection, now: str
) -> list[DelegationView]:
    """Every delegation whose lease is still valid, ordered by lease id.

    Expired leases drop out of this listing even though their rows (and the
    stored delegation) are kept in the database.
    """
    rows = conn.execute(
        "SELECT l.* FROM leases l JOIN lease_delegations d ON d.lease_id = l.id"
        " WHERE l.expires_at > ? ORDER BY l.id",
        (now,),
    ).fetchall()
    views: list[DelegationView] = []
    for row in rows:
        view = delegation_for_lease(conn, row)
        if view is not None:
            views.append(view)
    return views


def lease_view(
    conn: sqlite3.Connection,
    row: Any,
    *,
    current: bool,
) -> LeaseView:
    """Serialise a lease row, including its lease number and delegation."""
    return LeaseView(
        id=row["id"],
        lease_id=row["id"],
        number=row["id"],
        cidr=row["cidr"],
        prefix_len=row["prefix_len"],
        pool_id=row["pool_id"],
        expires_at=row["expires_at"],
        current=current,
        delegation=delegation_for_lease(conn, row),
    )
