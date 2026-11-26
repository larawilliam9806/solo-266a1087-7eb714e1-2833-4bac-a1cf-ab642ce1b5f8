"""Pydantic request / response models."""
from __future__ import annotations

import re

from pydantic import BaseModel, Field, field_validator

# A DNS name usable as an NS target: dot-separated labels, letters/digits/
# hyphen, no empty label, no leading/trailing hyphen.  A trailing dot is
# accepted.
_LABEL = r"(?!-)[A-Za-z0-9-]{1,63}(?<!-)"
_DNS_NAME_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*\.?$")


def normalize_dns_name(value: str) -> str:
    """Validate an NS target; raises ``ValueError`` if invalid.

    Surrounding whitespace is stripped, everything else is preserved (DNS is
    case-insensitive, but echoing the operator's input back is friendlier).
    """
    if not isinstance(value, str):
        raise ValueError(f"invalid DNS name: {value!r}")
    name = value.strip()
    if not name or len(name) > 253 or not _DNS_NAME_RE.match(name):
        raise ValueError(f"invalid DNS name: {value!r}")
    return name


class PoolSwapRequest(BaseModel):
    blocks: list[str] = Field(..., min_length=1, description="IPv6 CIDRs of the new pool")
    note: str | None = None

    @field_validator("blocks")
    @classmethod
    def _strip(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item and item.strip()]


class LeaseRequest(BaseModel):
    site_id: str = Field(..., min_length=1, max_length=128)
    # Only meaningful on first allocation ("领用"); renewals keep the length
    # recorded on the existing lease and ignore this field.
    prefix_len: int | None = Field(default=None, ge=0, le=128)


class DelegationZoneView(BaseModel):
    """One explicit sub-prefix and the server that answers for it."""

    cidr: str
    prefix_len: int
    # Zone name inside ip6.arpa (no trailing dot).
    zone: str
    ns: str


class NSRecord(BaseModel):
    """One ``<name> NS <ns>`` record for the upstream reverse zone.

    ``name`` is the owner name inside ``ip6.arpa`` (without a trailing dot);
    ``record`` is the ready-to-paste zone-file line.
    """

    name: str
    type: str = "NS"
    ns: str
    cidr: str
    prefix_len: int
    record: str


class DelegationView(BaseModel):
    lease_id: int
    site_id: str
    lease_cidr: str
    lease_prefix_len: int
    default_ns: str
    # Explicit sub-zones as configured; the default server covers the rest.
    zones: list[DelegationZoneView]
    # Complete, pairwise non-overlapping cover of the lease: one record per
    # explicit zone and per remaining nibble-aligned block.
    records: list[NSRecord]
    # Same list as ``records`` under the name of the record type it contains.
    ns_records: list[NSRecord]
    zone_file: str
    created_at: str
    updated_at: str


class NSRecordListResponse(BaseModel):
    lease_id: int
    lease_cidr: str
    lease_prefix_len: int
    default_ns: str
    records: list[NSRecord]
    ns_records: list[NSRecord]
    zone_file: str


class DelegationListResponse(BaseModel):
    delegations: list[DelegationView]


class LeaseView(BaseModel):
    # ``id`` is the lease number shown by the site lease listing; ``lease_id``
    # and ``number`` are aliases of the same value.
    id: int
    lease_id: int
    number: int
    cidr: str
    prefix_len: int
    pool_id: int
    expires_at: str
    current: bool
    delegation: DelegationView | None = None


class LeaseResponse(BaseModel):
    site_id: str
    allocated: LeaseView | None = None
    legacy: list[LeaseView]
    # Every still-valid lease of the site (allocated first, then legacy) so a
    # caller sees each lease number in one place.
    leases: list[LeaseView] = Field(default_factory=list)
    renewed_in_place: bool
    note: str | None = None


class PoolView(BaseModel):
    pool_id: int
    created_at: str
    note: str | None
    blocks: list[str]
    active: bool


class ErrorResponse(BaseModel):
    detail: str
