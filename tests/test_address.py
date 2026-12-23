import pytest

from shared import address, listings
from shared.geocode import _same_house, geocode

# Task 6: 20 addresses in mixed formats -> 7 houses.
MIXED = [
    ("1412 Glenwood Ave, Raleigh, NC 27608", "1412 GLENWOOD AVE RALEIGH NC", 1),
    ("1412 glenwood avenue raleigh nc", "1412 GLENWOOD AVE RALEIGH NC", 1),
    ("1412 Glenwood Ave., Raleigh, North Carolina", "1412 GLENWOOD AVE RALEIGH NC", 1),
    ("1412  GLENWOOD   AV, Raleigh NC", "1412 GLENWOOD AVE RALEIGH NC", 1),
    ("1412 Glenwood Ave Apt 3, Raleigh, NC", "1412 GLENWOOD AVE RALEIGH NC", 1),
    ("1512 Glenwood Ave, Raleigh, NC", "1512 GLENWOOD AVE RALEIGH NC", 2),
    ("1512 Glenwood Avenue, Raleigh, NC 27608-1234", "1512 GLENWOOD AVE RALEIGH NC", 2),
    ("120 North Main Street, Wake Forest, NC", "120 N MAIN ST WAKE FOREST NC", 3),
    ("120 N. Main St., Wake Forest, NC", "120 N MAIN ST WAKE FOREST NC", 3),
    ("120 N Main St Wake Forest NC 27587", "120 N MAIN ST WAKE FOREST NC", 3),
    ("120 South Main Street, Wake Forest, NC", "120 S MAIN ST WAKE FOREST NC", 4),
    ("120 S Main St, Wake Forest, NC", "120 S MAIN ST WAKE FOREST NC", 4),
    ("610 Saint Mary's Street, Raleigh, NC", "610 ST MARYS ST RALEIGH NC", 5),
    ("610 St. Marys St, Raleigh, NC", "610 ST MARYS ST RALEIGH NC", 5),
    ("12 Fifth Street, Wake Forest, NC", "12 5TH ST WAKE FOREST NC", 6),
    ("12 5th St, Wake Forest, NC", "12 5TH ST WAKE FOREST NC", 6),
    ("240 Oak Ridge Drive, Cary, NC", "240 OAK RIDGE DR CARY NC", 7),
    ("240 Oak Ridge Dr, Cary, N.C.", "240 OAK RIDGE DR CARY NC", 7),
    ("240 oak ridge dr. cary nc 27511", "240 OAK RIDGE DR CARY NC", 7),
    ("240 Oak Ridge Dr Unit B, Cary, NC", "240 OAK RIDGE DR CARY NC", 7),
]


@pytest.mark.parametrize("known,tlids", [(True, True), (True, False), (False, False)],
                         ids=["tiger-line-id", "name-and-number", "geocoder-has-no-match"])
def test_20_mixed_addresses_dedupe_to_the_right_places_and_blocks(conn, census, known, tlids):
    census.known, census.tlids = known, tlids
    resolved = geocode([address.parse(raw, state="NC") for raw, _, _ in MIXED])
    for (raw, key, tlid), r in zip(MIXED, resolved, strict=True):
        assert r.key == key, raw
        place = listings.upsert_place(conn, "house", raw, r)
        row = conn.execute("SELECT b.tlid FROM places p JOIN street_blocks b ON b.id = p.block_id WHERE p.id = %s", (place,)).fetchone()
        assert row["tlid"] == tlid, raw
    assert conn.execute("SELECT count(*) AS n FROM places").fetchone()["n"] == 7


@pytest.mark.parametrize("raw", ["Glenwood Ave, Raleigh, NC", "1412 Glenwood Ave", "", "Raleigh", "the house with the lights"])
def test_incomplete_addresses_are_refused(raw):
    assert address.parse(raw, state="NC") is None


def test_a_blocklist_key_parses_back_to_itself():
    """retry_opt_outs geocodes stored keys."""
    for _, key, _ in MIXED:
        assert address.parse(key).key == key


def test_a_geocoder_answer_on_the_other_side_of_town_is_not_a_match():
    """Seen live: Census answers '1 E Edenton St' with '1 W Edenton St'."""
    typed = address.parse("1 E Edenton St, Raleigh, NC")
    assert not _same_house(typed, address.from_matched("1 W EDENTON ST, RALEIGH, NC, 27601"))
    assert _same_house(typed, address.from_matched("1 E EDENTON ST, RALEIGH, NC, 27601"))
    assert _same_house(typed, address.from_matched("1 EDENTON ST, RALEIGH, NC, 27601"))
