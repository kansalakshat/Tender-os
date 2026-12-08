"""The map on a tender's page: the state zoomed in on the India map, its
neighbours named, a pin on the district. The positions are generated data
(app/mapdata.py), so these check the data against the drawn map as well as
the page."""
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import tendermap
from app.api import app, get_db
from app.districts import DISTRICTS
from app.mapdata import DISTRICT_XY, STATE_BOX, STATE_LABEL
from app.models import Source, Tender
from app.tendermap import tender_map


def _rings(d):
    out = []
    for part in d.split("M")[1:]:
        nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", part)]
        pts = list(zip(nums[0::2], nums[1::2]))
        if len(pts) >= 3:
            out.append(pts)
    return out


def _inside(x, y, rings):
    hit = False
    for pts in rings:                       # even-odd, the way the map is filled
        for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
            if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                hit = not hit
    return hit


def _near(x, y, rings, tol=2.5):
    """Inside, or within tol of the edge (the drawn outline is simplified)."""
    return any(_inside(x + dx, y + dy, rings)
               for dx in (-tol, 0, tol) for dy in (-tol, 0, tol))


SHAPES = {s: _rings(d) for s, d in tendermap._paths().items()}


def test_the_map_has_every_state_and_the_data_matches_it():
    assert len(SHAPES) == 34
    assert set(STATE_BOX) == set(STATE_LABEL) == set(SHAPES) == set(DISTRICTS)
    for s, (x0, y0, x1, y1) in STATE_BOX.items():
        xs = [x for r in SHAPES[s] for x, _ in r]
        ys = [y for r in SHAPES[s] for _, y in r]
        assert abs(min(xs) - x0) < 0.2 and abs(max(ys) - y1) < 0.2, s
        assert _inside(*STATE_LABEL[s], SHAPES[s]), s


def test_every_district_pin_is_a_real_district_inside_its_own_state():
    n = 0
    for state, points in DISTRICT_XY.items():
        for district, (x, y) in points.items():
            assert district in DISTRICTS[state], (state, district)
            assert _near(x, y, SHAPES[state]), (state, district)
            n += 1
    assert n >= 600                       # 623 of 774 when this was written


def test_a_district_gets_a_pin_and_a_zoom_on_its_state():
    m = tender_map("Rajasthan", "Alwar")
    vx, vy, vw, vh = m["frame"]
    assert abs(vw / vh - 320 / 220) < 0.01
    x, y, scale = m["pin"]
    assert vx < x < vx + vw and vy < y < vy + vh and scale > 0
    assert m["city"] == "Alwar" and m["state"] == "Rajasthan"
    shown = [s for s, _d, _on in m["shapes"]]
    assert shown[-1] == "Rajasthan" and "Kerala" not in shown     # drawn last, on top
    assert [on for s, _d, on in m["shapes"] if s != "Rajasthan"] == [False] * (len(shown) - 1)
    # no state name under the place name in the top-right corner
    for name, lx, ly, _main in m["labels"]:
        assert not (lx > vx + vw * 0.48 and ly < vy + vh * 0.2 + m["font"]), name


def test_without_a_known_district_the_state_is_shown_alone():
    m = tender_map("Rajasthan", "Balotra")          # made in 2023: no point yet
    assert m["pin"] is None and m["city"] == ""
    m = tender_map("Odisha", "")
    assert m["pin"] is None and ("Odisha", m["labels"][0][1], m["labels"][0][2], True) == m["labels"][0]


def test_a_tiny_state_gets_the_pin_on_itself():
    for s in ("Chandigarh", "Delhi"):
        m = tender_map(s, "")
        assert m["pin"] and m["city"] == ""
        assert _near(m["pin"][0], m["pin"][1], SHAPES[s])


def test_no_state_no_map():
    assert tender_map("", "") is None
    assert tender_map("Atlantis", "Alwar") is None


def test_an_unreadable_map_file_leaves_the_drawing_not_an_error(client, monkeypatch, tmp_path):
    c, ids = client
    tendermap._paths.cache_clear()
    monkeypatch.setattr(tendermap, "_MAP", tmp_path / "gone.html")
    try:
        assert tender_map("Rajasthan", "Alwar") is None
        r = c.get(f"/t/{ids['alwar']}")
        assert r.status_code == 200 and "class=txart" in r.text and "<figure class=txmap>" not in r.text
    finally:
        tendermap._paths.cache_clear()


@pytest.fixture
def client(session_factory):
    with session_factory() as db:
        src = Source(name="CPPP", base_url="https://eprocure.gov.in",
                     license="public-published", robots_txt_allowed=True)
        db.add(src)
        db.flush()
        soon = date.today() + timedelta(days=9)
        db.add_all([
            Tender(source_id=src.id, external_ref="alwar", source_url="u1", deadline=soon, status="open",
                   title="Road repair works in Alwar district, Rajasthan", organization="PWD Alwar"),
            Tender(source_id=src.id, external_ref="state", source_url="u2", deadline=soon, status="open",
                   title="Supply of desks for schools in Odisha", organization="School Board"),
            Tender(source_id=src.id, external_ref="none", source_url="u3", deadline=soon, status="open",
                   title="Annual maintenance of lifts", organization="Some Office"),
        ])
        db.commit()
        ids = {t.external_ref: t.id for t in db.query(Tender)}
    app.dependency_overrides[get_db] = lambda: session_factory()
    yield TestClient(app), ids
    app.dependency_overrides.clear()


def _figure(html):
    i = html.find("<figure class=txmap>")
    return html[i:html.index("</figure>", i)] if i >= 0 else ""


def test_tender_page_shows_the_district_on_the_map(client):
    c, ids = client
    html = c.get(f"/t/{ids['alwar']}").text
    fig = _figure(html)
    assert 'aria-label="Map of Rajasthan, with Alwar district marked"' in fig
    assert "<b>Alwar,</b> Rajasthan" in fig and "class=pin" in fig
    assert "District marked from the tender text" in fig and "DataMeet" in fig
    assert " style=" not in fig                          # the CSP drops inline styles
    assert "class=txart" not in html                     # the map replaces the drawing


def test_tender_page_shows_the_state_alone(client):
    c, ids = client
    fig = _figure(c.get(f"/t/{ids['state']}").text)
    assert 'aria-label="Map of Odisha"' in fig and "class=pin" not in fig
    assert "State from the tender text" in fig


def test_tender_page_without_a_place_keeps_the_drawing(client):
    c, ids = client
    html = c.get(f"/t/{ids['none']}").text
    assert _figure(html) == "" and "class=txart" in html
