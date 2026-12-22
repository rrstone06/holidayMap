"""Address parsing and normalization. Blocklist matching depends on these keys: change them only with a data fix."""
import re
from dataclasses import dataclass

import usaddress

DIRECTIONS = {"NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W", "NORTHEAST": "NE", "NORTHWEST": "NW",
              "SOUTHEAST": "SE", "SOUTHWEST": "SW"}
SUFFIXES = {
    "ALLEY": "ALY", "AVENUE": "AVE", "AV": "AVE", "BEND": "BND", "BOULEVARD": "BLVD", "BLUFF": "BLF",
    "BRANCH": "BR", "CENTER": "CTR", "CIRCLE": "CIR", "CIRC": "CIR", "COMMONS": "CMNS", "COURT": "CT", "COVE": "CV",
    "CREEK": "CRK", "CRESCENT": "CRES", "CROSSING": "XING", "DRIVE": "DR", "DRV": "DR", "ESTATES": "ESTS",
    "EXTENSION": "EXT", "EXPRESSWAY": "EXPY", "FREEWAY": "FWY", "GARDENS": "GDNS", "GLEN": "GLN", "GREEN": "GRN",
    "GROVE": "GRV", "HEIGHTS": "HTS", "HIGHWAY": "HWY", "HILL": "HL", "HILLS": "HLS", "HOLLOW": "HOLW",
    "JUNCTION": "JCT", "KNOLL": "KNL", "LAKE": "LK", "LANDING": "LNDG", "LANE": "LN", "MANOR": "MNR",
    "MEADOW": "MDW", "MEADOWS": "MDWS", "MILL": "ML", "PARKWAY": "PKWY", "PKY": "PKWY", "PLACE": "PL",
    "PLAZA": "PLZ", "POINT": "PT", "POINTE": "PT", "RIDGE": "RDG", "ROAD": "RD", "ROUTE": "RTE", "SHORES": "SHRS",
    "SPRING": "SPG", "SPRINGS": "SPGS", "SQUARE": "SQ", "STATION": "STA", "STREET": "ST", "STR": "ST",
    "TERRACE": "TER", "TERR": "TER", "TRACE": "TRCE", "TRAIL": "TRL", "TURNPIKE": "TPKE", "VALLEY": "VLY",
    "VIEW": "VW", "VILLAGE": "VLG", "VISTA": "VIS",
}
SUFFIX_CODES = set(SUFFIXES.values()) | {"WAY", "RUN", "PATH", "PASS", "LOOP", "PIKE", "ROW", "WALK", "PARK"}
ORDINALS = {"FIRST": "1ST", "SECOND": "2ND", "THIRD": "3RD", "FOURTH": "4TH", "FIFTH": "5TH", "SIXTH": "6TH",
            "SEVENTH": "7TH", "EIGHTH": "8TH", "NINTH": "9TH", "TENTH": "10TH"}
LEADING = {"SAINT": "ST", "MOUNT": "MT", "FORT": "FT"}
ANYWHERE = {"HIGHWAY": "HWY", "ROUTE": "RTE"}
STATES = {"NORTH CAROLINA": "NC", "N C": "NC", "SOUTH CAROLINA": "SC", "VIRGINIA": "VA", "TENNESSEE": "TN",
          "GEORGIA": "GA"}


def _tokens(text: str) -> list[str]:
    text = re.sub(r"[.'’]", "", (text or "").upper())
    return re.sub(r"[^A-Z0-9]+", " ", text).split()


def norm_street(text: str) -> str:
    """'North Main Street' -> 'N MAIN ST'. Used for TIGER names and addresses alike, so both sides agree."""
    t = [ANYWHERE.get(x, x) for x in _tokens(text)]
    t = [ORDINALS.get(x, x) for x in t]
    post = ""
    # 'North St' keeps its name; 'North Main St' has a directional.
    if len(t) > 2 and t[0] in DIRECTIONS:
        t[0] = DIRECTIONS[t[0]]
    if len(t) > 2 and (t[-1] in DIRECTIONS or t[-1] in DIRECTIONS.values()):
        tail = SUFFIXES.get(t[-2], t[-2])
        if tail in SUFFIX_CODES:
            post = DIRECTIONS.get(t[-1], t[-1])
            t = t[:-1]
    if len(t) > 1:
        t[-1] = SUFFIXES.get(t[-1], t[-1])
    first = 1 if len(t) > 2 and t[0] in DIRECTIONS.values() else 0
    if len(t) > first + 1:
        t[first] = LEADING.get(t[first], t[first])
    return " ".join(t + ([post] if post else []))


def directions(street: str) -> set[str]:
    """N/S/E/W parts at either end of a normalized street name."""
    t = street.split()
    return {x for x in (t[0], t[-1]) if x in DIRECTIONS.values()} if len(t) > 1 else set()


def norm_city(text: str | None) -> str:
    t = _tokens(text or "")
    if len(t) > 1:
        t[0] = LEADING.get(t[0], t[0])
    return " ".join(t)


def norm_state(text: str | None) -> str:
    joined = " ".join(_tokens(text or ""))
    return STATES.get(joined, joined)


@dataclass(frozen=True)
class Address:
    number: str
    street: str       # normalized
    city: str         # normalized, may be ''
    state: str
    zip: str

    @property
    def key(self) -> str:
        return f"{self.number} {self.street} {self.city or self.zip} {self.state}".strip()

    @property
    def number_int(self) -> int:
        return int(re.match(r"\d+", self.number).group())

    @property
    def line(self) -> str:
        return f"{self.number} {self.street}"


def parse(raw: str, city: str | None = None, state: str | None = None) -> Address | None:
    """None unless there is a house number, a street, and a city or ZIP. Unit numbers are dropped."""
    raw = re.sub(r"\s+", " ", (raw or "").strip())[:200]
    try:
        tags, _ = usaddress.tag(raw)
    except usaddress.RepeatedLabelError as e:
        tags = {}
        for value, label in e.parsed_string:
            tags.setdefault(label, value.strip(" ,"))
    number = "".join(_tokens(tags.get("AddressNumber", "") + tags.get("AddressNumberSuffix", "")))
    street = norm_street(" ".join(v for k, v in tags.items() if k.startswith("StreetName")))
    if not re.match(r"\d", number) or not street:
        return None
    found_city = norm_city(tags.get("PlaceName") or city)
    zip5 = (re.match(r"\d{5}", tags.get("ZipCode", "")) or [""])[0]
    if not found_city and not zip5:
        return None
    return Address(number, street, found_city, norm_state(tags.get("StateName") or state), zip5)


def from_matched(matched: str) -> Address | None:
    """Census form: '1412 GLENWOOD AVE, RALEIGH, NC, 27608'."""
    parts = [p.strip() for p in matched.split(",")]
    if len(parts) != 4 or " " not in parts[0]:
        return None
    number, street = parts[0].split(" ", 1)
    return Address(number, norm_street(street), norm_city(parts[1]), norm_state(parts[2]), parts[3])
