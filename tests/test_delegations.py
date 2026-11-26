"""Tests for reverse-DNS (ip6.arpa) delegation."""
from __future__ import annotations

import ipaddress

POOL_A = ["2001:db8:1::/48"]
POOL_B = ["2001:db8:2::/48"]


def _swap(client, blocks):
    resp = client.post("/admin/pools", json={"blocks": blocks})
    assert resp.status_code == 201, resp.text


def _acquire(client, site_id, prefix_len):
    resp = client.post(
        "/leases/acquire", json={"site_id": site_id, "prefix_len": prefix_len}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _leases(client, site_id):
    resp = client.get(f"/sites/{site_id}/leases")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _put_delegation(client, lease_id, body):
    return client.put(f"/leases/{lease_id}/delegation", json=body)


def _assert_exact_cover(lease_cidr: str, records: list[dict]) -> None:
    """Records must be nibble-aligned, non-overlapping and cover the lease."""
    lease = ipaddress.ip_network(lease_cidr)
    networks = [ipaddress.ip_network(r["cidr"]) for r in records]
    assert networks, "at least one record is required"
    for network in networks:
        assert network.prefixlen % 4 == 0, network
        assert network.subnet_of(lease), network
    for index, first in enumerate(networks):
        for second in networks[index + 1 :]:
            assert not first.overlaps(second), (first, second)
    assert sum(n.num_addresses for n in networks) == lease.num_addresses


def _reverse_name(cidr: str) -> str:
    network = ipaddress.ip_network(cidr)
    nibbles = f"{int(network.network_address):032x}"[: network.prefixlen // 4]
    return ".".join(reversed(nibbles)) + ".ip6.arpa"


# --------------------------------------------------------------------------- #
# Listing lease numbers
# --------------------------------------------------------------------------- #
def test_site_lease_listing_shows_every_lease_number(client):
    c, _, _ = client
    _swap(c, POOL_A)
    first = _acquire(c, "SH-01", 56)
    assert first["allocated"]["id"] == 1
    assert first["leaves" if False else "allocated"]["lease_id"] == 1
    assert first["allocated"]["number"] == 1

    _swap(c, POOL_B)
    renewed = c.post("/leases/renew", json={"site_id": "SH-01"}).json()
    new_id = renewed["allocated"]["id"]
    assert new_id == 2

    listing = _leases(c, "SH-01")
    assert listing["allocated"]["id"] == new_id
    assert [(v["id"], v["current"]) for v in listing["leases"]] == [
        (new_id, True),
        (1, False),
    ]
    assert [v["cidr"] for v in listing["leases"]] == ["2001:db8:2::/56", "2001:db8:1::/56"]


# --------------------------------------------------------------------------- #
# Setting / reading delegations
# --------------------------------------------------------------------------- #
def test_set_default_name_server_only(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]

    resp = _put_delegation(c, lease_id, {"default_ns": "ns1.example.net"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["lease_id"] == lease_id
    assert body["default_ns"] == "ns1.example.net"
    assert body["zones"] == []
    assert body["lease_cidr"] == "2001:db8:1::/56"
    assert body["records"] == [
        {
            "name": _reverse_name("2001:db8:1::/56"),
            "type": "NS",
            "ns": "ns1.example.net",
            "cidr": "2001:db8:1::/56",
            "prefix_len": 56,
            "record": f"{_reverse_name('2001:db8:1::/56')}. IN NS ns1.example.net.",
        }
    ]
    _assert_exact_cover(body["lease_cidr"], body["records"])

    # Reading back gives the same configuration and the delegation is
    # visible in the site listing for that lease number.
    assert c.get(f"/leases/{lease_id}/delegation").json() == body
    listing = _leases(c, "SH-01")
    assert listing["allocated"]["delegation"]["default_ns"] == "ns1.example.net"


def test_sub_prefixes_go_to_their_servers_and_rest_to_default(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]

    body = {
        "default_ns": "ns.default.example",
        "zones": [
            {"cidr": "2001:db8:1:10::/64", "ns": "ns.rack-a.example"},
            {"cidr": "2001:db8:1:20::/60", "ns": "ns.rack-b.example"},
        ],
    }
    resp = _put_delegation(c, lease_id, body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    _assert_exact_cover(data["lease_cidr"], data["records"])

    by_cidr = {r["cidr"]: r["ns"] for r in data["records"]}
    assert by_cidr["2001:db8:1:10::/64"] == "ns.rack-a.example"
    assert by_cidr["2001:db8:1:20::/60"] == "ns.rack-b.example"
    # Everything else is handed to the default server.
    assert all(
        ns == "ns.default.example"
        for cidr, ns in by_cidr.items()
        if cidr not in {"2001:db8:1:10::/64", "2001:db8:1:20::/60"}
    )
    # Records use correct ip6.arpa owner names.
    assert {r["name"] for r in data["records"]} == {
        _reverse_name(r["cidr"]) for r in data["records"]
    }
    # Zone file lines match the individual records.
    assert data["zone_file"].splitlines() == [r["record"] for r in data["records"]]


def test_full_cover_split_of_whole_lease(client):
    """Sub-zones may tile the whole lease; then every record is explicit."""
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]

    zones = [
        {"cidr": f"2001:db8:1:{i * 16:x}::/60", "ns": f"ns{i}.example"}
        for i in range(16)
    ]
    resp = _put_delegation(c, lease_id, {"default_ns": "fallback.example", "zones": zones})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    _assert_exact_cover(data["lease_cidr"], data["records"])
    assert len(data["records"]) == 16
    assert {r["ns"] for r in data["records"]} == {f"ns{i}.example" for i in range(16)}


def test_reading_records_endpoint(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]
    _put_delegation(c, lease_id, {"default_ns": "ns1.example"})

    records = c.get(f"/leases/{lease_id}/ns-records")
    assert records.status_code == 200
    assert records.json()["lease_cidr"] == "2001:db8:1::/56"
    assert records.json()["records"][0]["ns"] == "ns1.example"

    listed = c.get("/delegations")
    assert listed.status_code == 200
    assert [d["lease_id"] for d in listed.json()["delegations"]] == [lease_id]


# --------------------------------------------------------------------------- #
# Rejected configurations leave the old one untouched
# --------------------------------------------------------------------------- #
def _assert_rejected_and_unchanged(client, lease_id, body, *, status=400):
    before = client.get(f"/leases/{lease_id}/delegation")
    assert before.status_code == 200
    resp = _put_delegation(client, lease_id, body)
    assert resp.status_code == status, resp.text
    assert client.get(f"/leases/{lease_id}/delegation").json() == before.json()


def test_reject_sub_prefix_not_multiple_of_four(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]
    _put_delegation(c, lease_id, {"default_ns": "ns1.example"})

    _assert_rejected_and_unchanged(
        c,
        lease_id,
        {
            "default_ns": "ns2.example",
            "zones": [{"cidr": "2001:db8:1:10::/62", "ns": "ns.a.example"}],
        },
    )
    _assert_rejected_and_unchanged(
        c,
        lease_id,
        {"default_ns": "ns2.example", "zones": [{"cidr": "2001:db8:1:10::/65", "ns": "a.example"}]},
    )


def test_reject_overlapping_sub_prefixes(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]
    _put_delegation(c, lease_id, {"default_ns": "ns1.example"})

    _assert_rejected_and_unchanged(
        c,
        lease_id,
        {
            "default_ns": "ns2.example",
            "zones": [
                {"cidr": "2001:db8:1:10::/60", "ns": "a.example"},
                {"cidr": "2001:db8:1:10:0:0:0:0/64", "ns": "b.example"},
            ],
        },
    )
    _assert_rejected_and_unchanged(
        c,
        lease_id,
        {
            "default_ns": "ns2.example",
            "zones": [
                {"cidr": "2001:db8:1:10::/64", "ns": "a.example"},
                {"cidr": "2001:db8:1:10::/64", "ns": "a.example"},
            ],
        },
    )


def test_reject_sub_prefix_outside_lease(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]
    _put_delegation(c, lease_id, {"default_ns": "ns1.example"})

    _assert_rejected_and_unchanged(
        c,
        lease_id,
        {
            "default_ns": "ns2.example",
            "zones": [{"cidr": "2001:db8:1:100::/64", "ns": "a.example"}],
        },
    )
    _assert_rejected_and_unchanged(
        c,
        lease_id,
        {
            "default_ns": "ns2.example",
            "zones": [{"cidr": "2001:db8:2:0::/64", "ns": "a.example"}],
        },
    )


def test_reject_invalid_nameserver_and_bad_cidr(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]
    _put_delegation(c, lease_id, {"default_ns": "ns1.example"})

    _assert_rejected_and_unchanged(c, lease_id, {"default_ns": "not a domain"})
    _assert_rejected_and_unchanged(c, lease_id, {"default_ns": "2001:db8::1"})
    _assert_rejected_and_unchanged(
        c,
        lease_id,
        {"default_ns": "ns2.example", "zones": [{"cidr": "2001:db8::1", "ns": "a.example"}]},
    )
    _assert_rejected_and_unchanged(c, lease_id, {"default_ns": "ns2.example", "zones": [{"cidr": "10.0.0.0/24", "ns": "a.example"}]})
    _assert_rejected_and_unchanged(c, lease_id, {"zones": []})


def test_unknown_lease_and_missing_delegation(client):
    c, _, _ = client
    _swap(c, POOL_A)
    _acquire(c, "SH-01", 56)
    assert _put_delegation(c, 999, {"default_ns": "ns1.example"}).status_code == 404
    assert c.get("/leases/999/delegation").status_code == 404
    assert _put_delegation(c, 1, {"default_ns": "ns1.example"}).status_code == 200
    # A lease without a delegation set: read returns 404.
    second = _acquire(c, "SH-02", 56)["allocated"]["id"]
    assert c.get(f"/leases/{second}/delegation").status_code == 404


# --------------------------------------------------------------------------- #
# Interaction with lease lifecycle
# --------------------------------------------------------------------------- #
def test_in_place_renewal_keeps_delegation(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]
    body = {"default_ns": "ns1.example", "zones": [{"cidr": "2001:db8:1:10::/64", "ns": "a.example"}]}
    before = _put_delegation(c, lease_id, body).json()

    frozen_clock.advance(60)
    renewed = c.post("/leases/renew", json={"site_id": "SH-01"}).json()
    assert renewed["renewed_in_place"] is True
    assert renewed["allocated"]["id"] == lease_id

    after = c.get(f"/leases/{lease_id}/delegation").json()
    assert after["default_ns"] == before["default_ns"]
    assert after["zones"] == before["zones"]
    # Renewal must not alter the delegation timestamp either.
    assert after["updated_at"] == before["updated_at"]


def test_migrated_old_lease_keeps_delegation_until_expiry(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    old_id = _acquire(c, "SH-01", 56)["allocated"]["id"]
    _put_delegation(c, old_id, {"default_ns": "ns-old.example"})

    frozen_clock.advance(60)
    _swap(c, POOL_B)
    renewed = c.post("/leases/renew", json={"site_id": "SH-01"}).json()
    new_id = renewed["allocated"]["id"]
    assert new_id != old_id
    assert renewed["allocated"]["delegation"] is None

    listing = _leases(c, "SH-01")
    assert [v["id"] for v in listing["leases"]] == [new_id, old_id]
    old_delegation = c.get(f"/leases/{old_id}/delegation")
    assert old_delegation.status_code == 200
    assert old_delegation.json()["default_ns"] == "ns-old.example"
    # The new segment starts without a delegation.
    assert c.get(f"/leases/{new_id}/delegation").status_code == 404

    frozen_clock.advance(3600)  # old lease expires (TTL 3600s)
    assert c.get(f"/leases/{old_id}/delegation").status_code == 404
    assert [
        d["lease_id"] for d in c.get("/delegations").json()["delegations"]
    ] == []


def test_expired_lease_rejected_and_dropped_from_listing(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]
    _put_delegation(c, lease_id, {"default_ns": "ns1.example"})
    assert len(c.get("/delegations").json()["delegations"]) == 1

    frozen_clock.advance(3601)
    assert c.get(f"/leases/{lease_id}/delegation").status_code == 404
    assert c.get("/delegations").json()["delegations"] == []
    assert _put_delegation(c, lease_id, {"default_ns": "ns2.example"}).status_code == 404
    # The stored configuration is not silently resurrected or changed.
    with __import__("app.db", fromlist=["connect"]).connect() as raw:
        row = raw.execute(
            "SELECT default_ns FROM lease_delegations WHERE lease_id=?", (lease_id,)
        ).fetchone()
    assert row["default_ns"] == "ns1.example"


def test_same_prefix_reacquired_needs_new_delegation(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, ["2001:db8:3::/63"])
    old_id = _acquire(c, "SH-01", 64)["allocated"]["id"]
    old_cidr = _leases(c, "SH-01")["allocated"]["cidr"]
    _put_delegation(c, old_id, {"default_ns": "ns1.example"})

    frozen_clock.advance(3601)
    # Another site takes the prefix in between, then releases it by expiring;
    # simplest deterministic path: SH-01 acquires the same first free prefix
    # again after its own expiry.
    fresh = _acquire(c, "SH-01", 64)
    new_id = fresh["allocated"]["id"]
    assert new_id != old_id
    assert fresh["allocated"]["cidr"] == old_cidr
    assert fresh["allocated"]["delegation"] is None
    assert c.get(f"/leases/{new_id}/delegation").status_code == 404
    # Configuring it again works and is independent of the old row.
    assert _put_delegation(c, new_id, {"default_ns": "ns2.example"}).status_code == 200
    assert c.get(f"/leases/{new_id}/delegation").json()["default_ns"] == "ns2.example"
    assert c.get("/delegations").json()["delegations"][0]["lease_id"] == new_id


def test_replacement_is_atomic_per_request(client):
    """A later valid request fully replaces the earlier configuration."""
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]
    _put_delegation(
        c,
        lease_id,
        {
            "default_ns": "ns1.example",
            "zones": [{"cidr": "2001:db8:1:10::/64", "ns": "a.example"}],
        },
    )
    replaced = _put_delegation(
        c,
        lease_id,
        {
            "default_ns": "ns2.example",
            "zones": [{"cidr": "2001:db8:1:20::/60", "ns": "b.example"}],
        },
    )
    assert replaced.status_code == 200
    data = replaced.json()
    assert data["default_ns"] == "ns2.example"
    assert [z["cidr"] for z in data["zones"]] == ["2001:db8:1:20::/60"]
    _assert_exact_cover(data["lease_cidr"], data["records"])


def test_delegation_survives_restart(client, tmp_path):
    """Configuration is persisted in SQLite and reloaded by a new process."""
    c, main_module, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]
    _put_delegation(
        c,
        lease_id,
        {
            "default_ns": "ns1.example",
            "zones": [{"cidr": "2001:db8:1:10::/64", "ns": "a.example"}],
        },
    )
    before = c.get(f"/leases/{lease_id}/delegation").json()

    # Build a brand-new app/connection object against the same database file.
    import importlib

    import app.config as config_module
    import app.db as db_module
    import app.main as main_module_fresh

    importlib.reload(config_module)
    importlib.reload(db_module)
    importlib.reload(main_module_fresh)

    from fastapi.testclient import TestClient

    with TestClient(main_module_fresh.app) as fresh:
        after = fresh.get(f"/leases/{lease_id}/delegation")
        assert after.status_code == 200
        assert after.json() == before
        assert fresh.get("/delegations").json()["delegations"] == [before]


def test_concurrent_delegation_updates_stay_consistent(client):
    """Concurrent writes for one lease serialize; one full config wins."""
    import threading

    c, main_module, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "SH-01", 56)["allocated"]["id"]

    errors: list[Exception] = []

    def worker(name: str) -> None:
        try:
            from fastapi.testclient import TestClient

            local = TestClient(main_module.app)
            resp = local.put(
                f"/leases/{lease_id}/delegation",
                json={
                    "default_ns": f"{name}.example",
                    "zones": [{"cidr": "2001:db8:1:10::/64", "ns": f"{name}.z.example"}],
                },
            )
            if resp.status_code != 200:
                errors.append(AssertionError(resp.text))
        except Exception as exc:  # pragma: no cover - diagnostic path
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(f"ns{i}",)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    final = c.get(f"/leases/{lease_id}/delegation").json()
    assert len(final["zones"]) == 1
    assert final["default_ns"] == final["zones"][0]["ns"].replace(".z.example", ".example")
    _assert_exact_cover(final["lease_cidr"], final["records"])
