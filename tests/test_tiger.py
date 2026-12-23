import io
import zipfile

import httpx
import shapefile

from shared import areas


def zipped(name, fields, rows, kind) -> bytes:
    parts = {e: io.BytesIO() for e in ("shp", "shx", "dbf")}
    w = shapefile.Writer(**parts, shapeType=kind)
    for f in fields:
        w.field(f, "N" if f == "TLID" else "C", 20 if f == "TLID" else 40)
    for geom, rec in rows:
        (w.line if kind == shapefile.POLYLINE else w.poly)([geom])
        w.record(*rec)
    w.close()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for ext, buf in parts.items():
            z.writestr(f"{name}.{ext}", buf.getvalue())
    return out.getvalue()


def test_region_load(conn):
    """Task 3, with small files in the Census format."""
    line = [(-78.64, 35.78), (-78.64, 35.79)]
    feat = zipped("tl_2025_37183_addrfeat", ["TLID", "FULLNAME", "LFROMHN", "LTOHN", "RFROMHN", "RTOHN"], [
        (line, (500, "US Hwy 70", "199", "101", "", "")), (line, (500, "Fayetteville St", "", "", "100", "198")),
        ([(-78.0, 35.0), (-78.0, 35.1)], (501, "Rural Rd", "1", "99", "2", "98")),
        (line, (502, "", "1", "9", "2", "8"))], shapefile.POLYLINE)
    place = zipped("tl_2025_37_place", ["NAME"], [([(-78.7, 35.7), (-78.7, 35.9), (-78.5, 35.9), (-78.5, 35.7), (-78.7, 35.7)],
                                                  ("Raleigh",))], shapefile.POLYGON)

    def census(req):
        if req.url.path.endswith("addrfeat.zip"):
            return httpx.Response(200, content=feat)
        if req.url.path.endswith("place.zip"):
            return httpx.Response(200, content=place)
        return httpx.Response(404)

    conn.execute("UPDATE counties SET blocks_loaded_at = NULL, is_on = FALSE")
    areas.switch(conn, ["37183"], True)
    region = "SELECT is_active, county_fips FROM regions WHERE name = 'Triangle'"
    assert conn.execute(region).fetchone() == {"is_active": False, "county_fips": []}  # not before its streets are in
    client = httpx.Client(transport=httpx.MockTransport(census))
    for _ in range(2):  # repeatable
        conn.execute("UPDATE counties SET blocks_loaded_at = NULL")
        areas.load_pending(conn, client)
    rows = {r["tlid"]: r for r in conn.execute("SELECT * FROM street_blocks WHERE tlid >= 500")}
    assert (rows[500]["display_name"], rows[500]["city"], rows[500]["addr_from"], rows[500]["addr_to"]) == ("Fayetteville St", "Raleigh", 100, 199)
    assert rows[501]["city"] == "Wake County" and len(rows) == 2
    assert conn.execute(region).fetchone() == {"is_active": True, "county_fips": ["37183"]}

    # A county whose file is missing says so, and the others still load.
    areas.switch(conn, ["51059"], True)
    areas.load_pending(conn, httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404))))
    assert "404" in conn.execute("SELECT load_error FROM counties WHERE fips = '51059'").fetchone()["load_error"]
