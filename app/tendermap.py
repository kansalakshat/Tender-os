"""The small map on a tender's page: the India map zoomed onto the tender's
state, the state filled, its neighbours named, and a pin on the district when
the tender names one we can place.

Drawn from the same state outlines as the home page's map
(templates/_india_map.html), read once from that file, so there is one copy
of the shapes. Positions come from app/mapdata.py. Nothing is fetched from
anywhere: no tiles, no geocoder, no key.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from .mapdata import DISTRICT_XY, STATE_BOX, STATE_LABEL

_MAP = Path(__file__).resolve().parent.parent / "templates" / "_india_map.html"

# The picture's shape, the same as the drawing it replaces (320 x 220).
ASPECT = 320 / 220
# A small state (Delhi, Goa) is still shown with some country around it.
MIN_SPAN = 70.0


@lru_cache(maxsize=1)
def _paths() -> dict[str, str]:
    """State name -> its outline, as drawn on the home page's map. If the file
    cannot be read the map is simply left out: the page keeps its drawing."""
    try:
        text = _MAP.read_text(encoding="utf-8")
    except OSError:
        return {}
    return dict(re.findall(r'data-state="([^"]+)"><path d="([^"]+)"', text))


def _view(box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """The state's box with room around it, at the picture's shape."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    pad = max(w, h) * 0.18
    w, h = max(w + 2 * pad, MIN_SPAN), max(h + 2 * pad, MIN_SPAN / ASPECT)
    if w / h < ASPECT:
        w = h * ASPECT
    else:
        h = w / ASPECT
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    return cx - w / 2, cy - h / 2, w, h


def _overlaps(a, b) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def tender_map(state: str, city: str = "") -> dict | None:
    """What the template needs to draw the map, or None when the state is
    unknown or not on the map (the page then keeps its drawing)."""
    paths = _paths()
    if not state or state not in paths or state not in STATE_BOX:
        return None
    vx, vy, vw, vh = _view(STATE_BOX[state])
    view = (vx, vy, vx + vw, vy + vh)
    # Only the states that show in the picture are sent.
    shown = [s for s, b in STATE_BOX.items() if s in paths and _overlaps(b, view)]
    shapes = [(s, paths[s], s == state) for s in shown if s != state] + [(state, paths[state], True)]

    font = vw / 24
    # The place name sits over the top-right corner of the picture: keep
    # state names out from under it.
    labels, taken = [], [(vx + vw * 0.48, vy, vx + vw, vy + vh * 0.2)]
    # The tender's state is named first; a neighbour is named only if its name
    # point is in the picture, it is not a sliver here, and the name does not
    # run into one already placed.
    for s in [state] + sorted(shown, key=lambda s: -(STATE_BOX[s][2] - STATE_BOX[s][0])):
        if s in {lb[0] for lb in labels}:
            continue
        x, y = STATE_LABEL[s]
        bx0, _by0, bx1, _by1 = STATE_BOX[s]
        if s != state and (bx1 - bx0 < vw * 0.08):
            continue
        half = len(s) * font * 0.29
        rect = (x - half, y - font * 0.8, x + half, y + font * 0.4)
        inside = rect[0] > vx and rect[2] < vx + vw and rect[1] > vy and rect[3] < vy + vh
        if not inside or any(_overlaps(rect, t) for t in taken):
            continue
        taken.append(rect)
        labels.append((s, round(x, 1), round(y, 1), s == state))

    pin = None
    xy = DISTRICT_XY.get(state, {}).get(city) if city else None
    marked = city if xy else ""          # the district the pin stands on, if any
    bx0, by0, bx1, by1 = STATE_BOX[state]
    if not xy and max(bx1 - bx0, by1 - by0) < vw * 0.2:
        # A state this small (Chandigarh, Delhi, Goa) is hard to see filled
        # in, so it gets the pin, on the state itself.
        xy = STATE_LABEL[state]
    if xy:
        # The pin is drawn 24 units tall around its tip; scale it to ~1/9 of the view.
        pin = (xy[0], xy[1], round(vw / 9 / 24, 3))
        # The pin stands in for the name of the state at that spot.
        labels = [lb for lb in labels
                  if not (lb[3] and abs(lb[1] - xy[0]) < font * 3 and abs(lb[2] - xy[1]) < font * 2.2)]
    return {
        "view": f"{vx:.1f} {vy:.1f} {vw:.1f} {vh:.1f}",
        "frame": (round(vx, 1), round(vy, 1), round(vw, 1), round(vh, 1)),
        "shapes": shapes, "labels": labels, "font": round(font, 2), "pin": pin,
        "state": state, "city": marked,
    }
