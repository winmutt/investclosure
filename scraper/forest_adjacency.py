"""Forest adjacency: is a listing next to government forest land?

Two independent tests, in the order the product asks for them:

1. **The listing description.**  A sentence that names public forest land
   *and* asserts contact ("borders Pisgah National Forest", "adjacent to
   the national forest") is adjacency evidence.  Proximity marketing
   ("10 minutes from Pisgah") and denials are recorded, never accepted.

2. **The GIS neighbour check.**  NC OneMap's parcel layer carries the
   federal and state holdings themselves (``USDA FOREST SERVICE``,
   ``US FOREST SERVICE``, ``USFS``, ``UNITED STATES OF AMERICA``,
   ``STATE OF NORTH CAROLINA``, ``GREAT SMOKY MTN NATI`` …), so adjacency
   is measured against their polygons.  Only holdings over
   ``MIN_PUBLIC_ACRES`` count, per the product rule — measured on the larger
   of the acreage the county prints and the polygon's own area, because the
   printed field lies in both directions (see
   :func:`fetch_county_public_parcels`).  The listing's own side of that
   measurement is a parcel polygon **only when the roll offers one at a
   plausible acreage** (within 40% of the listing, one parcel or an ownership
   group); otherwise the pin is measured for triage but no GIS adjacency is
   claimed — see :func:`resolve_subject_parcel`.

Why the distance is computed here instead of by the service: the layer's
``esriSpatialRelIndexIntersects`` / ``EnvelopeIntersects`` relations test
**bounding boxes**, and a 214,000-acre Great Smoky Mountains polygon
"intersects" most of Jackson County under them.  Strict ``Intersects`` is
topologically honest but misses forest edges where the county roll leaves a
sliver between polygons.  So the index fetches each county's public parcels
once, and :meth:`ForestIndex.nearest` measures the real polygon-to-polygon
gap client-side (densified boundary points in a small spatial grid, then a
fine refinement on the winning parcel).

Measured owner strings (2026-11-18, NC OneMap layer 1), including the typos
the counties actually publish, are matched by :func:`classify_public_owner`.
Coverage is not uniform and :func:`coverage_note` says so per county: Clay
publishes no parcel over 200 acres at all, and Transylvania publishes 28 of
them with **no owner name**, so a GIS "no" in either county means *no data*,
not *no forest*.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------

MIN_PUBLIC_ACRES = 200.0
ADJACENCY_TOLERANCE_FT = 150.0
FOOT_PER_DEG_LAT = 364_000.0

# Boundary sampling.  Public rings at 80 ft keep the index small; the
# winning parcel is re-sampled at 10 ft so the number in the report is not
# inflated by sampling.  Subject parcels at 40 ft are plenty for a 150 ft
# verdict.
PUBLIC_STEP_FT = 80.0
SUBJECT_STEP_FT = 40.0
REFINE_STEP_FT = 10.0
PUBLIC_POINTS_CAP = 8_000
SUBJECT_POINTS_CAP = 4_000

CELL_DEG = 0.003            # ~900 ft E/W, ~1,090 ft N/S at NC latitudes
NEIGHBOUR_CELLS = 1         # 3x3 cells ≈ ±1,000 ft, far past the tolerance

# A polygon this much smaller than the acreage printed on its record is a
# FRAGMENT: the county copied a whole tract's acreage onto one of its pieces
# (see ``PublicParcel.fragment``).  The acreage is still the holding's size,
# but the report says which number is which.
FRAGMENT_RATIO = 0.25

# Index caches rebuilt when the fetch contract or acreage semantics change.
# v2: ``gisacres`` alone cannot screen public land — Buncombe publishes 0.0 on
# its 22,113-acre Pisgah polygons — so the polygon's own area joined the test.
INDEX_VERSION = 2
INDEX_MAX_AGE_S = 30 * 24 * 3600
INDEX_DIR = os.path.join(os.path.dirname(__file__), "tmp", "forest_index")

# NC county FIPS for the 15 in-scope mountain counties (config.py's
# NC_MOUNTAIN_COUNTIES).  Rutherford (161) and Union (177) are deliberately
# absent: both were ruled out of the mountain scope (foothills / radius).
NC_COUNTY_FIPS: dict[str, str] = {
    "021": "Buncombe", "039": "Cherokee", "043": "Clay", "075": "Graham",
    "087": "Haywood", "089": "Henderson", "099": "Jackson", "111": "McDowell",
    "113": "Macon", "115": "Madison", "121": "Mitchell", "149": "Polk",
    "173": "Swain", "175": "Transylvania", "199": "Yancey",
}

PUBLIC_OWNER_SQL = (
    "ownname LIKE '%FOREST%' OR ownname LIKE '%USFS%' "
    "OR ownname LIKE '%AMERICA%' OR ownname LIKE '%UNITED STATES%' "
    "OR ownname LIKE '%STATE OF%' OR ownname LIKE '%NORTH CAROLINA%' "
    "OR ownname LIKE '%NC STATE%' OR ownname LIKE '%N.C.%' "
    "OR ownname LIKE '%STATE PARK%' OR ownname LIKE '%COUNTY%' "
    "OR ownname LIKE '%PARKWAY%' OR ownname LIKE '%GAME LAND%' "
    "OR ownname LIKE '%WILDLIFE%' OR ownname LIKE '%NATIONAL%'"
)


# ---------------------------------------------------------------------------
# Owner classification
# ---------------------------------------------------------------------------

# Corporate forms: private owners whose names contain a public-sounding word.
# Measured in the 2026-11-22 owner audit of the >200-acre public index:
# "JWJ OF CLAY COUNTY LLC" and "CLAY COUNTY CHAMBER OF COMMERCE INC" both
# matched the county rule, and "PALMETTO AREA COUNCIL & BOY SCOUTS OF AMERICA"
# matched "OF AMERICA".  Word-boundary matching on purpose: a substring test
# would also reject the surname "HINCKLEY" for containing "INC".
_PRIVATE_OWNER_RE = re.compile(
    r"\b(?:LLC|L\.L\.C\.?|INC(?:ORPORATED)?|CORP(?:ORATION)?|COMPANY"
    r"|CHAMBER|ASSOCIATION|PARTNERSHIP|ENTERPRISES?|HOLDINGS?"
    r"|PROPERTIES|DEVELOPMENT|GOLF|SCOUTS?)\b")


def classify_public_owner(owner: Optional[str],
                          county: Optional[str] = None) -> Optional[str]:
    """Kind of public ownership for an NC OneMap ``ownname``, or None.

    Returns ``federal_forest`` / ``federal_park`` / ``federal`` /
    ``state`` / ``county``.  Strings are matched case-insensitively and
    tolerate the punctuation and typos the rolls carry ("U S  OF AMERICA
    FOREST SERVICE", "THE UNITED STATES OF AMERICIA", "N.C. STATE
    PARK-MEDOC MOUNTAIN").
    """
    if not owner:
        return None
    u = re.sub(r"\s+", " ", owner.upper()).strip().strip("'\"")
    if not u:
        return None
    # Tribal trust land is not public forest for this rule.
    if "EASTERN BAND" in u or "CHEROKEE INDIAN" in u:
        return None
    # Private owners whose names merely contain a public-sounding token —
    # see _PRIVATE_OWNER_RE.  One bad owner string buys adjacency for
    # whatever parcel sits next to it, so this veto runs before the tests.
    if _PRIVATE_OWNER_RE.search(u):
        return None
    if any(t in u for t in ("FOREST SERVICE", "FOREST SVC", "USFS",
                            "NATIONAL FOREST", "US FOREST")):
        return "federal_forest"
    if any(t in u for t in ("NATIONAL PARK", "GREAT SMOKY", "PARKWAY",
                            "NATIONAL SEASHORE")):
        return "federal_park"
    if any(t in u for t in ("OF AMERICA", "UNITED STATES", "U S A",
                            "U.S.A", "USA ")):
        return "federal"
    if any(t in u for t in ("STATE OF NORTH CAROLINA", "STATE OF NC",
                            "NORTH CAROLINA STATE", "N.C. STATE",
                            "NC STATE", "STATE FOREST", "STATE PARK",
                            "GAME LAND", "WILDLIFE RESOURCES",
                            "STATE OF N C")):
        return "state"
    if county:
        c = re.sub(r"[^A-Z ]", "", county.upper()).strip()
        if c and (f"COUNTY OF {c}" in u or re.search(rf"\b{c}\s+COUNTY\b", u)
                  or f"{c} COUNTY" in u):
            return "county"
    if "COUNTY STATE OF" in u:      # "HALIFAX COUNTY STATE OF NO…"
        return "county"
    if u.startswith("COUNTY OF "):
        return "county"
    return None


# ---------------------------------------------------------------------------
# Description screening
# ---------------------------------------------------------------------------

# Named public land in and around the NC mountains.  A named unit is strong
# evidence; the generic terms work too but are more often marketing copy.
FOREST_UNITS = (
    "pisgah national forest", "nantahala national forest",
    "cherokee national forest", "sumter national forest",
    "chattahoochee national forest", "jefferson national forest",
    "great smoky mountains national park", "great smoky mountain national park",
    "blue ridge parkway", "appalachian trail",
    "dupont state forest", "pisgah state forest", "tuttle state forest",
    "mount mitchell state park", "grandfather mountain state park",
    "chimney rock state park", "south mountains state park",
    "lake james state park", "elk knob state park", "new river state park",
    "stone mountain state park", "pilot mountain state park",
    "gorges state park", "hanging rock state park", "jones lake state park",
    "panthertown wilderness", "shining rock wilderness",
    "middle prong wilderness", "joyce kilmer wilderness",
    "linville gorge wilderness", "southern nantahala wilderness",
    "ellicott rock wilderness", "cranberry wilderness",
)

FOREST_TERMS = (
    "national forest", "state forest", "county forest", "national park",
    "state park", "national recreation area", "game land", "game lands",
    "wildlife management area", "wildlife refuge", "conservation area",
    "public land", "public lands", "forest service", "u.s. forest service",
    "us forest service", "usfs", "forestry service", "watershed land",
)

ADJACENCY_TERMS = (
    "adjacent", "adjacent to", "adjoins", "adjoining", "adjoin",
    "borders", "bordering", "bordered", "border", "abuts", "abutting", "abut",
    "backs up to", "backing up to", "backs onto", "backing onto",
    "bounded by", "surrounded by", "shares a border", "shares a boundary",
    "property line with", "property line borders", "neighboring",
    "neighbouring", "inholding", "in the heart of", "within the boundaries",
    "inside the boundaries", "gateway to", "access directly into",
    "direct access to", "trail access",
)

# Boundary verbs prove contact no matter which side the forest is named on.
# The rest ("direct access to", "surrounded by", "in the heart of") are
# marketing-legs of the sentence: they only count when the forest itself
# follows them ("direct access to Pisgah National Forest"), never when they
# trail off into scenery ("direct access to nature").
STRONG_ADJACENCY = frozenset((
    "adjacent", "adjacent to", "adjoins", "adjoining", "adjoin",
    "borders", "bordering", "bordered", "border", "abuts", "abutting", "abut",
    "backs up to", "backing up to", "backs onto", "backing onto",
    "bounded by", "shares a border", "shares a boundary",
    "property line with", "property line borders", "neighboring",
    "neighbouring", "inholding",
))
WEAK_ADJACENCY_WINDOW = 70

# Proximity / drive-time marketing: a forest mention, not adjacency.
DISTANCE_TERMS = (
    "minutes from", "minute drive", "minutes to", "miles from", "miles to",
    "close to", "nearby", "near the", "proximity to", "short drive",
    "easy drive", "easy access", "convenient to", "access to the",
    "gateway", "surrounded by nature", "views of", "view of",
)

NEGATIONS = (
    "not adjacent", "not adjoining", "does not border", "doesn't border",
    "no national forest", "no state forest", "not bordering",
    "not surrounded by", "isn't adjacent", "not near",
)

# Scenery about the lake / the region is not a statement about the parcel.
# "Lake Hiwassee … 165 miles of shoreline, much of it surrounded by national
# forest" says nothing about what this lot touches, and the same sentence
# shape shows up for marinas, valleys and whole communities.
INDIRECT_SUBJECTS = (
    "much of it", "much of the", "much of this", "parts of", "portions of",
    "some of", "areas of", "shoreline", "surrounding area",
    "surrounding mountains", "the area is", "the region", "the community is",
)
INDIRECT_SUBJECT_PATTERNS = (
    # "a small gated community surrounded by national forest" — the gate,
    # not the lot, touches the forest.
    re.compile(r"\b(?:community|subdivision|neighborhood|neighbourhood|"
               r"resort|development)\b[^.;]{0,30}\b(?:surrounded|bordered|"
               r"ringed|adjoins|borders)\b"),
)
# Abbreviations whose full stop is not a sentence boundary.  "U.S. Forest
# Service" used to be split into "… by U.S." + "Forest Service land", which
# threw away the "bordered" half of the sentence and lost real adjacency.
_ABBREV_RE = re.compile(r"\b(?:u\.s\.a?|n\.c\.)", re.I)
_ABBREV_DOT = "\u2024"

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+|\n+")
_WS_RE = re.compile(r"\s+")


def split_sentences(text: str) -> list[str]:
    """Sentence split that keeps ``U.S.`` / ``N.C.`` abbreviations intact."""
    protected = _ABBREV_RE.sub(lambda m: m.group(0).replace(".", _ABBREV_DOT),
                               text)
    return [part.replace(_ABBREV_DOT, ".")
            for part in _SENTENCE_SPLIT_RE.split(protected)]


def _forest_named(text: str) -> bool:
    return (_named_unit(text) is not None
            or any(term in text for term in FOREST_TERMS))


def _has_adjacency_term(sentence: str) -> bool:
    """Does the sentence assert contact with public land?

    Strong boundary verbs count on their own; the weak, marketing-shaped
    ones only when the forest name follows within a short window.
    """
    for term in ADJACENCY_TERMS:
        for match in re.finditer(rf"(?<![a-z]){re.escape(term)}(?![a-z])",
                                 sentence):
            if term in STRONG_ADJACENCY:
                return True
            tail = sentence[match.end():match.end() + WEAK_ADJACENCY_WINDOW]
            if _forest_named(tail):
                return True
    return False


@dataclass
class DescriptionEvidence:
    verdict: Optional[str] = None      # "adjacent" | "mention" | None
    kind: Optional[str] = None         # federal_forest / state / …
    unit: Optional[str] = None         # named public land, when given
    quote: Optional[str] = None

    def as_dict(self) -> dict:
        return {"verdict": self.verdict, "kind": self.kind,
                "unit": self.unit, "quote": self.quote}


def _kind_for_terms(text: str) -> Optional[str]:
    if any(t in text for t in ("national forest", "forest service",
                               "usfs", "u.s. forest service")):
        return "federal_forest"
    if any(t in text for t in ("national park", "national recreation area")):
        return "federal_park"
    if any(t in text for t in ("state forest", "state park", "game land",
                               "game lands", "wildlife management area",
                               "wildlife refuge")):
        return "state"
    if "county forest" in text:
        return "county"
    return "public"


def _named_unit(text: str) -> Optional[str]:
    for unit in FOREST_UNITS:
        if unit in text:
            return unit.title()
    return None


def description_evidence(text: Optional[str]) -> DescriptionEvidence:
    """Adjacency evidence from one listing description.

    Every sentence is judged on its own: a forest name in the amenities
    paragraph must not borrow "borders" from the survey paragraph.  Denials
    veto the sentence, and distance marketing downgrades it to a mention.
    """
    if not text or not text.strip():
        return DescriptionEvidence()
    low = _WS_RE.sub(" ", text.lower())
    mention: Optional[DescriptionEvidence] = None
    adjacent_hits: list[DescriptionEvidence] = []
    for sentence in split_sentences(low):
        sentence = sentence.strip()
        if not sentence:
            continue
        unit = _named_unit(sentence)
        has_forest = unit is not None or any(t in sentence for t in FOREST_TERMS)
        if not has_forest:
            continue
        if any(n in sentence for n in NEGATIONS):
            continue
        adjacent = _has_adjacency_term(sentence)
        distant = any(t in sentence for t in DISTANCE_TERMS)
        indirect = (any(t in sentence for t in INDIRECT_SUBJECTS)
                    or any(p.search(sentence)
                           for p in INDIRECT_SUBJECT_PATTERNS))
        kind = _kind_for_terms(sentence) if not unit else (
            "federal_forest" if "national forest" in unit.lower() else
            "federal_park" if "national park" in unit.lower() else
            "state" if any(w in unit.lower() for w in
                           ("state forest", "state park"))
            else "public")
        evidence = DescriptionEvidence(None, kind, unit, sentence[:300])
        if adjacent and not distant and not indirect:
            adjacent_hits.append(evidence)
        elif adjacent and (distant or indirect) and mention is None:
            # "borders the forest, minutes from town" is still adjacency;
            # "minutes from the forest" alone is not.  adjacency + distance
            # in one sentence is ambiguous → keep as a mention.  A sentence
            # whose subject is the lake/region is scenery, never the parcel.
            mention = DescriptionEvidence("mention", kind, unit,
                                          sentence[:300])
        elif mention is None:
            mention = DescriptionEvidence("mention", kind, unit,
                                          sentence[:300])
    if adjacent_hits:
        # Prefer a sentence that names the forest, so the report can say
        # which public land the listing touches.
        adjacent_hits.sort(key=lambda e: e.unit is None)
        best = adjacent_hits[0]
        best.verdict = "adjacent"
        return best
    return mention or DescriptionEvidence()


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def _periodic(points: list[tuple[float, float]], step_ft: float,
              cap: int) -> list[tuple[float, float]]:
    """Densify a ring/rings to roughly *step_ft* spacing, capped by stride.

    The stride cap matters for federal tracts: a 156,000-acre parcel's
    boundary would otherwise contribute tens of thousands of points.
    """
    step = step_ft / FOOT_PER_DEG_LAT
    out: list[tuple[float, float]] = []
    for ring in points:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            out.append((x1, y1))
            n = int(max(abs(x2 - x1), abs(y2 - y1)) / step)
            for i in range(1, n):
                f = i / n
                out.append((x1 + (x2 - x1) * f, y1 + (y2 - y1) * f))
        if ring:
            out.append(ring[-1])
    if len(out) > cap:
        stride = -(-len(out) // cap)
        out = out[::stride]
    return out


def _bbox(rings: list[list[tuple[float, float]]]) -> tuple[float, float,
                                                           float, float]:
    xs = [p[0] for r in rings for p in r]
    ys = [p[1] for r in rings for p in r]
    return min(xs), min(ys), max(xs), max(ys)


def point_in_rings(lon: float, lat: float,
                   rings: list[list[tuple[float, float]]]) -> bool:
    """Ray-cast containment across every ring (holes not distinguished)."""
    inside = False
    for ring in rings:
        n = len(ring)
        for i in range(n - 1):
            x1, y1 = ring[i]
            x2, y2 = ring[i + 1]
            if (y1 > lat) != (y2 > lat):
                x_at = x1 + (lat - y1) * (x2 - x1) / (y2 - y1)
                if lon < x_at:
                    inside = not inside
    return inside


def _distance_ft(x1: float, y1: float, x2: float, y2: float,
                 kx: float) -> float:
    dx = (x2 - x1) * kx
    dy = y2 - y1
    return math.hypot(dx, dy) * FOOT_PER_DEG_LAT


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------

@dataclass
class PublicParcel:
    parno: Optional[str]
    owner: str
    kind: str
    acres: float
    county_fips: str
    county: str
    siteadd: Optional[str] = None
    rings: list[list[tuple[float, float]]] = field(default_factory=list)
    #: The polygon's own area, measured (see :func:`polygon_area_acres`).
    measured_acres: float = 0.0

    def __post_init__(self) -> None:
        if not self.measured_acres and self.rings:
            self.measured_acres = polygon_area_acres(self.rings)

    @property
    def holding_acres(self) -> float:
        """The holding's size — the larger of what the roll prints and what
        the polygon covers.  Either one alone lies: Buncombe prints 0.0 for
        22,000 acres of Pisgah, Cherokee prints one tract's 130,388 acres on a
        30-foot sliver of that same tract."""
        return max(float(self.acres or 0.0), float(self.measured_acres or 0.0))

    @property
    def fragment(self) -> bool:
        """True when the polygon is far smaller than its printed acreage —
        a piece of a larger holding, not the whole of it."""
        stated = float(self.acres or 0.0)
        return stated > 0 and float(self.measured_acres or 0.0) < \
            stated * FRAGMENT_RATIO

    def acres_label(self) -> str:
        """How to write this holding's size in the report."""
        if self.fragment:
            return (f"{self.acres:,.0f} ac tract "
                    f"({self.measured_acres:,.1f} ac polygon here)")
        if (self.acres or 0) <= 0:
            return f"{self.measured_acres:,.1f} ac"
        return f"{self.acres:,.1f} ac"

    def as_dict(self) -> dict:
        return {"parno": self.parno, "owner": self.owner, "kind": self.kind,
                "acres": self.acres, "county_fips": self.county_fips,
                "county": self.county, "siteadd": self.siteadd,
                "measured_acres": round(self.measured_acres, 3),
                "rings": [[[round(x, 6), round(y, 6)] for x, y in r]
                          for r in self.rings]}

    @classmethod
    def from_dict(cls, d: dict) -> "PublicParcel":
        rings = [[(p[0], p[1]) for p in r] for r in d.get("rings") or []]
        return cls(d.get("parno"), d.get("owner") or "", d.get("kind") or "",
                   float(d.get("acres") or 0), d.get("county_fips") or "",
                   d.get("county") or "", d.get("siteadd"), rings,
                   float(d.get("measured_acres") or 0))


class ForestIndex:
    """In-memory spatial index of one or more counties' public parcels."""

    def __init__(self) -> None:
        self.parcels: list[PublicParcel] = []
        self._cells: dict[tuple[int, int], list[tuple[float, float, int]]] = {}
        self._bboxes: list[tuple[float, float, float, float]] = []

    # -- construction ------------------------------------------------------
    def add(self, parcel: PublicParcel) -> None:
        if not parcel.rings:
            return
        idx = len(self.parcels)
        self.parcels.append(parcel)
        self._bboxes.append(_bbox(parcel.rings))
        for x, y in _periodic(parcel.rings, PUBLIC_STEP_FT,
                              PUBLIC_POINTS_CAP):
            key = (int(math.floor(x / CELL_DEG)), int(math.floor(y / CELL_DEG)))
            self._cells.setdefault(key, []).append((x, y, idx))

    def extend(self, parcels: Iterable[PublicParcel]) -> None:
        for parcel in parcels:
            self.add(parcel)

    def __len__(self) -> int:
        return len(self.parcels)

    # -- query -------------------------------------------------------------
    def nearest(self, rings: Optional[list[list[tuple[float, float]]]],
                lat: Optional[float] = None, lon: Optional[float] = None,
                tolerance_ft: float = ADJACENCY_TOLERANCE_FT
                ) -> Optional[dict]:
        """Nearest public parcel > ``MIN_PUBLIC_ACRES`` to the subject.

        ``rings`` is the subject parcel polygon (preferred — a 20-acre
        parcel's centroid can be 1,000 ft from its own boundary).  When
        only a point is known the point is used and the result is marked
        ``geometry="point"`` so the report can say the test was weaker.

        Returns None when the index is empty; otherwise a dict with
        ``parcel``, ``gap_ft``, ``adjacent``, ``geometry``.  ``gap_ft`` may
        exceed the tolerance (the caller decides what to print).
        """
        if not self._cells:
            return None
        if rings:
            subject = _periodic(rings, SUBJECT_STEP_FT, SUBJECT_POINTS_CAP)
            geom = "parcel"
        elif lat is not None and lon is not None:
            subject = [(lon, lat)]
            geom = "point"
        else:
            return None
        if not subject:
            return None
        if lat is None:
            lat = sum(y for _, y in subject) / len(subject)
        kx = 1.0 / max(math.cos(math.radians(lat)), 1e-6)

        best: tuple[float, Optional[int]] = (float("inf"), None)
        best_xy: Optional[tuple[float, float]] = None
        # Widen the search when nothing is nearby: the report should say
        # "nearest public land 2,400 ft away", not "unknown".  (A point-only
        # subject has no polygon, so its nearest boundary may be further.)
        # Verdicts are unaffected — the tolerance test is unchanged.
        max_ring = 8 if not rings else 4
        ring = NEIGHBOUR_CELLS
        while True:
            for x, y in subject:
                cx = int(math.floor(x / CELL_DEG))
                cy = int(math.floor(y / CELL_DEG))
                for dx in range(-ring, ring + 1):
                    for dy in range(-ring, ring + 1):
                        for px, py, idx in self._cells.get((cx + dx, cy + dy),
                                                          ()):
                            d = _distance_ft(x, y, px, py, kx)
                            if d < best[0]:
                                best = (d, idx)
                                best_xy = (x, y)
            if best[1] is not None or ring >= max_ring:
                break
            ring += 1
        if best[1] is None:
            return {"parcel": None, "gap_ft": None, "adjacent": False,
                    "geometry": geom}
        parcel = self.parcels[best[1]]

        # Refine on the winning parcel with a fine boundary sample so the
        # reported gap is not inflated by the 80 ft index sampling.  Refining
        # from the single winning subject point keeps this O(60k) rather than
        # O(subject points x 60k), which for a 4,000-point subject would be
        # 240M distance computations per listing.
        gap = best[0]
        fine = _periodic(parcel.rings, REFINE_STEP_FT, 60_000)
        if fine and best_xy is not None:
            sx, sy = best_xy
            gap = min(_distance_ft(sx, sy, px, py, kx) for px, py in fine)

        # A point that falls INSIDE a public parcel is not "N hundred feet
        # from its edge" — a pin inside the boundary is contact.
        if geom == "point" and point_in_rings(subject[0][0], subject[0][1],
                                              parcel.rings):
            gap = 0.0
        return {"parcel": parcel, "gap_ft": round(gap, 1),
                "adjacent": gap <= tolerance_ft, "geometry": geom}


# ---------------------------------------------------------------------------
# Index build / cache
# ---------------------------------------------------------------------------

def _cache_path(fips: str) -> str:
    return os.path.join(INDEX_DIR, f"{fips}.json")


def load_cached_county(fips: str, max_age_s: float = INDEX_MAX_AGE_S
                       ) -> Optional[list[PublicParcel]]:
    path = _cache_path(fips)
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if time.time() - stat.st_mtime > max_age_s:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            blob = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Forest index cache unreadable (%s): %s", path, exc)
        return None
    if blob.get("version") != INDEX_VERSION:
        return None
    return [PublicParcel.from_dict(d) for d in blob.get("parcels") or []]


def save_cached_county(fips: str, parcels: list[PublicParcel]) -> None:
    try:
        os.makedirs(INDEX_DIR, exist_ok=True)
        with open(_cache_path(fips), "w", encoding="utf-8") as fh:
            json.dump({"version": INDEX_VERSION, "fips": fips,
                       "fetched_at": int(time.time()),
                       "parcels": [p.as_dict() for p in parcels]}, fh)
    except OSError as exc:
        logger.warning("Could not write forest index cache for %s: %s",
                       fips, exc)


def _numeric(value) -> Optional[float]:
    """A county's acreage field as a float (some rolls store it as text)."""
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def fetch_county_public_parcels(fips: str, county: str,
                                min_acres: float = MIN_PUBLIC_ACRES,
                                timeout: int = 180,
                                page_size: int = 2_000) -> list[PublicParcel]:
    """Every public holding over *min_acres* in one county, with geometry.

    **The acreage screen cannot be a SQL predicate on** ``gisacres``.
    Buncombe publishes ``gisacres = 0.0`` on its Forest Service polygons —
    including 22,113-acre tracts of Pisgah — so ``gisacres > 200`` answered
    nothing for that county and the report said "Buncombe publishes no public
    land over 200 acres": an artefact of the query, not a fact about the
    county.  Every public-owned record is therefore fetched and judged on the
    larger of its printed acreage and its own polygon area.
    """
    from .nc_gis_lookup import _nc1map_query

    where = f"cntyfips='{fips}' AND ({PUBLIC_OWNER_SQL})"
    out: list[PublicParcel] = []
    seen: set[str] = set()
    too_small = 0
    offset = 0
    while True:
        feats = _nc1map_query({
            "where": where,
            "outFields": ("parno,cntyname,cntyfips,ownname,gisacres,"
                          "recareano,siteadd"),
            "returnGeometry": "true",
            "outSR": "4326",
            "orderByFields": "parno ASC",
            "resultOffset": str(offset),
            "resultRecordCount": str(page_size),
            "f": "json",
        }, timeout=timeout)
        if feats is None:
            logger.warning("Public-parcel query failed for %s (%s) offset %d",
                           county, fips, offset)
            break
        before = len(out)
        for feat in feats:
            a = {k.lower(): v
                 for k, v in (feat.get("attributes") or {}).items()}
            kind = classify_public_owner(a.get("ownname"), county)
            if not kind:
                continue
            geom = feat.get("geometry") or {}
            rings = [[(float(p[0]), float(p[1])) for p in r]
                     for r in (geom.get("rings") or []) if len(r) >= 4]
            if not rings:
                continue
            stated = _numeric(a.get("gisacres")) or _numeric(a.get("recareano"))
            parcel = PublicParcel(
                parno=(a.get("parno") or "").strip() or None,
                owner=str(a.get("ownname") or "").strip(),
                kind=kind, acres=stated or 0.0, county_fips=fips,
                county=county, siteadd=a.get("siteadd"), rings=rings)
            if parcel.holding_acres <= min_acres:
                too_small += 1
                continue
            # Dedupe on identity INCLUDING geometry: Cherokee publishes 104
            # public records under only 8 distinct parcel numbers (one PIN
            # split into many huge USFS blocks), so keying on parno alone
            # collapsed the county's entire national forest to a polygon.
            key = (f"{parcel.parno or ''}|{parcel.owner}|{parcel.acres}|"
                   f"{rings[0][0][0]:.6f},{rings[0][0][1]:.6f}")
            if key in seen:
                continue
            seen.add(key)
            out.append(parcel)
        if len(feats) < page_size:
            break
        if len(out) == before:
            # A page that adds nothing new: the service is not honouring
            # resultOffset, or every record on it is a duplicate.  Repeating
            # the same request forever would be worse than under-screening.
            logger.warning("Public-parcel fetch for %s stopped at offset %d: "
                           "the page added nothing new", county, offset)
            break
        offset += page_size
        if offset > 20_000:
            logger.warning("Public-parcel fetch for %s stopped at 20,000 "
                           "records — the county may be under-screened",
                           county)
            break
    fragments = sum(1 for p in out if p.fragment)
    logger.info("Public-parcel fetch %s: %d holding(s) >%.0f ac "
                "(%d printed-acreage fragments, %d public records too small)",
                county, len(out), min_acres, fragments, too_small)
    return out


def build_index(counties: Optional[dict[str, str]] = None,
                refresh: bool = False, min_acres: float = MIN_PUBLIC_ACRES
                ) -> tuple[ForestIndex, dict[str, dict]]:
    """Load (or fetch and cache) the public-parcel index.

    Returns the index and a per-county coverage dict
    ``{fips: {"county", "parcels", "acres", "cached"}}`` so the report can
    state where a GIS "no" is a data gap rather than a real absence.
    """
    counties = counties or NC_COUNTY_FIPS
    index = ForestIndex()
    coverage: dict[str, dict] = {}
    for fips, county in counties.items():
        parcels = None if refresh else load_cached_county(fips)
        cached = parcels is not None
        if parcels is None:
            parcels = fetch_county_public_parcels(fips, county, min_acres)
            save_cached_county(fips, parcels)
            time.sleep(0.6)
        index.extend(parcels)
        coverage[fips] = {"county": county, "parcels": len(parcels),
                          "largest_acres": round(max((p.holding_acres for p in
                                                      parcels), default=0), 1),
                          "fragments": sum(1 for p in parcels if p.fragment),
                          "cached": cached}
        if not parcels:
            # Why is the county empty? Big tracts with a BLANK owner name are
            # the difference between "no public forest" and "no owner name" —
            # one cheap count query says which.
            coverage[fips]["unnamed_large"] = unnamed_large_tracts(fips)
        logger.info("Forest index %s: %d public holding(s) >%.0f ac%s",
                    county, len(parcels), min_acres,
                    " (cached)" if cached else "")
    return index, coverage


# ---------------------------------------------------------------------------
# Subject parcel resolution
# ---------------------------------------------------------------------------

PARCEL_FIELDS = ("parno,altparno,cntyname,cntyfips,ownname,gisacres,"
                 "recareano,siteadd")


def _parcel_from_feat(feat: dict, county: Optional[str] = None
                      ) -> Optional[dict]:
    a = {k.lower(): v for k, v in (feat.get("attributes") or {}).items()}
    geom = feat.get("geometry") or {}
    rings = [[(float(p[0]), float(p[1])) for p in r]
             for r in (geom.get("rings") or []) if len(r) >= 4]
    if not rings:
        return None
    # Buncombe publishes ``gisacres = 0.0`` on EVERY parcel and keeps the
    # acreage in ``recareano``, so a zero must not be read as "this lot has no
    # acreage" — that would disable the acreage guard for the county's whole
    # inventory (the guard treats an unknown acreage as "skip").
    acres = _numeric(a.get("gisacres")) or _numeric(a.get("recareano"))
    return {"parno": (a.get("parno") or "").strip() or None,
            "owner": (a.get("ownname") or "").strip() or None,
            "acres": acres, "siteadd": a.get("siteadd"),
            "county": a.get("cntyname") or county,
            "measured_acres": polygon_area_acres(rings),
            "rings": rings}


def polygon_area_acres(rings: list[list[tuple[float, float]]]) -> float:
    """Area of a ring set in acres (shoelace, signed so holes cancel).

    Distances are planar at the rings' mean latitude — the same approximation
    the gap measurement uses, good to well under 1% at county scale.  A
    county's acreage field is not usable for this: Buncombe publishes 0.0 on
    every parcel and Cherokee copies a 130,000-acre tract total onto polygons
    that are a few hundred feet across, so the geometry has to speak for
    itself.
    """
    pts = [p for ring in rings for p in ring]
    if len(pts) < 3:
        return 0.0
    lat = sum(p[1] for p in pts) / len(pts)
    kx = 1.0 / max(math.cos(math.radians(lat)), 1e-6)
    total = 0.0
    for ring in rings:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            total += (x2 * kx - x1 * kx) * (y2 + y1)
    return abs(total) / 2.0 * FOOT_PER_DEG_LAT ** 2 / 43_560.0


def _acreage_close(hit: Optional[dict], expected: Optional[float],
                   tolerance: float = 0.4) -> bool:
    """Is the resolved parcel's acreage plausible for the listing?

    The printed acreage wins when the county publishes one; where it does not
    (Buncombe's ``gisacres`` is 0.0 on every parcel and ``recareano`` is empty
    for some) the polygon's own measured area is used, so the guard cannot be
    switched off by a county that publishes no acreage at all.
    """
    if not hit or expected is None:
        return bool(hit)
    got = hit.get("acres")
    if not isinstance(got, (int, float)) or got <= 0:
        got = hit.get("measured_acres")
    if not isinstance(got, (int, float)) or got <= 0:
        return True
    return abs(float(got) - expected) <= max(expected * tolerance, 0.5)


# Resolution methods that yield a POLYGON for the listing itself.  "point-only"
# is deliberately absent: it means no acreage-plausible parcel was found, so
# the GIS test measured the pin and the checkpoint records what was rejected.
POLYGON_METHODS = frozenset({"parcel", "address", "point", "point-near",
                             "parcel-group"})


def subject_is_public(subject: Optional[dict],
                      county: Optional[str] = None) -> bool:
    """Is the resolved "subject" parcel itself a government holding?

    A Zillow listing is private land, so a subject whose ``ownname`` reads
    ``USFS`` / ``STATE OF …`` / ``COUNTY OF …`` is not the listing: the pin
    landed on the forest next door.  Live case — a 24.69 ac listing on Hwy
    19/74 matched the 25.47 ac **USFS** parcel beside it, and was then found
    "adjacent" to USFS land by measuring forest against forest.
    """
    if not subject:
        return False
    return classify_public_owner(subject.get("owner"),
                                 county or subject.get("county")) is not None


def subject_is_plausible(subject: Optional[dict],
                         expected_acres: Optional[float]) -> bool:
    """Does a resolved subject cover a plausible acreage for the listing?

    A point-only marker is plausible by construction — it carries no polygon
    that could belong to a neighbour.  A polygon grossly the wrong size is a
    neighbour's lot (or the parent parcel a new lot was carved from), and
    judging adjacency against it would credit the listing with somebody
    else's forest line.  A **government-owned** polygon is not the listing
    either (see :func:`subject_is_public`).
    """
    if not subject:
        return False
    if subject.get("method") == "point-only":
        return True
    if subject.get("method") not in POLYGON_METHODS:
        return False
    if subject_is_public(subject):
        return False
    return _acreage_close(subject, expected_acres)


def resolve_subject_parcel(lat: Optional[float], lon: Optional[float],
                           address: Optional[str] = None,
                           county: Optional[str] = None,
                           parcel: Optional[str] = None,
                           expected_acres: Optional[float] = None
                           ) -> Optional[dict]:
    """Find the listing's own parcel polygon in NC OneMap.

    Order: known parcel number → the parcel containing the coordinate → the
    ownership group at the address (a tract split across several tax parcels)
    → a single address match.

    **An accepted polygon must be privately held and acreage-plausible.**
    The roll cheerfully returns a neighbour's lot when the address is vague
    or the Zillow pin drifts (live QA: a 10.66 ac listing bound to a 4.53 ac
    parcel, a 2.0 ac listing to the 214,157 ac Great Smoky polygon, a 24.69 ac
    listing to the 25.47 ac USFS parcel next door), and a wrong polygon
    attributes a neighbour's forest line to this listing.  When
    nothing is plausible the pin is measured alone and the rejected polygons
    are recorded (``acreage_mismatch``) — a verdict then rests on a point,
    never on somebody else's boundary.

    Returns ``{parno, owner, acres, siteadd, county, rings, method}``, a
    point-only marker (``rings=None, method="point-only"``), or None.
    """
    from .nc_gis_lookup import (_nc1map_query, _parcel_variants,
                                search_address_in_nc1map,
                                search_owner_parcels_in_nc1map)

    county_key = (county or "").strip().lower().replace(" ", "_")
    fips = NC_COUNTY_FIPS_BY_NAME.get(county_key)
    expected = float(expected_acres) if expected_acres else None
    rejected: list[dict] = []

    def close(hit: Optional[dict]) -> bool:
        """A privately held parcel of a plausible acreage, in this county?

        Rejections are kept for the checkpoint: the report should say what was
        refused, not just that nothing matched.
        """
        if hit is None:
            return False
        if subject_is_public(hit, county):
            rejected.append({"parno": hit.get("parno"),
                             "acres": hit.get("acres"),
                             "owner": hit.get("owner"),
                             "method": hit.get("method"),
                             "reason": "government-owned parcel"})
            return False
        # PINs are only unique WITHIN a county, and `by_pin` queries the
        # statewide service, so a match must be checked against the county the
        # listing is actually in — otherwise a same-numbered lot 200 miles
        # away becomes the listing's own polygon.
        got_county = (hit.get("county") or "").strip()
        if county and got_county and got_county.lower() != \
                str(county).strip().lower():
            rejected.append({"parno": hit.get("parno"),
                             "acres": hit.get("acres"),
                             "owner": hit.get("owner"),
                             "method": hit.get("method"),
                             "reason": f"parcel is in {got_county}"})
            return False
        if _acreage_close(hit, expected):
            return True
        rejected.append({"parno": hit.get("parno"), "acres": hit.get("acres"),
                         "owner": hit.get("owner"),
                         "method": hit.get("method"),
                         "expected_acres": expected})
        return False

    def by_pin(pin: str, method: str) -> Optional[dict]:
        for variant in _parcel_variants(pin)[:6]:
            feats = _nc1map_query({
                "where": f"parno='{variant}'",
                "outFields": PARCEL_FIELDS,
                "returnGeometry": "true", "outSR": "4326",
                "resultRecordCount": "5", "f": "json",
            }, timeout=30)
            for feat in feats or []:
                got = _parcel_from_feat(feat, county)
                if got:
                    got["method"] = method
                    return got
        return None

    def by_point() -> Optional[dict]:
        if lat is None or lon is None:
            return None
        pad = 0.0015  # ~550 ft: catches the parcel without a county-wide scan
        feats = _nc1map_query({
            "geometry": json.dumps({"xmin": lon - pad, "ymin": lat - pad,
                                    "xmax": lon + pad, "ymax": lat + pad,
                                    "spatialReference": {"wkid": 4326}}),
            "geometryType": "esriGeometryEnvelope",
            "spatialRel": "esriSpatialRelIntersects",
            "inSR": "4326", "outSR": "4326",
            "outFields": PARCEL_FIELDS,
            "returnGeometry": "true",
            "resultRecordCount": "40", "f": "json",
        }, timeout=30)
        hits = [p for p in (_parcel_from_feat(f, county) for f in feats or [])
                if p]
        inside = [p for p in hits if point_in_rings(lon, lat, p["rings"])]

        def _rank(p: dict) -> tuple:
            """Private first, then the acreage nearest the listing's.

            A pin can sit inside OVERLAPPING records — a road right-of-way or
            the forest drawn over the lot — and the largest acreage is not
            then the best answer (live: a 24.69 ac listing whose pin fell in
            the 25.47 ac USFS parcel beside it).
            """
            if expected is None:
                return (subject_is_public(p, county), -(p.get("acres") or 0))
            return (subject_is_public(p, county),
                    abs((p.get("acres") or 0) - expected))

        inside.sort(key=_rank)
        pick = inside[0] if inside else None
        if pick:
            pick["method"] = "point"
            return pick
        if hits:
            # The pin sits outside every parcel — a road right-of-way, or a
            # hole in the roll.  Use a hit only when its acreage matches the
            # listing: otherwise the polygon belongs to a neighbour, and its
            # forest line would be reported as this listing's.
            if expected is None:
                return None
            hits.sort(key=_rank)
            hits[0]["method"] = "point-near"
            if close(hits[0]):
                return hits[0]
            return None
        return None

    if parcel:
        got = by_pin(parcel, "parcel")
        if close(got):
            return got

    point_hit = by_point()
    if close(point_hit):
        return point_hit

    def by_group() -> Optional[dict]:
        """Merge a tract split across several tax parcels (same owner)."""
        if not (address and expected and fips):
            return None
        group = search_owner_parcels_in_nc1map(address, county, expected)
        wanted = (group or {}).get("parcels") or []
        if not wanted:
            return None
        parts = []
        for one in wanted:
            got = by_pin(str(one.get("parno")), "parcel-group")
            if got:
                parts.append(got)
        if len(parts) < len(wanted):
            # Geometry for EVERY parcel is required — a partial merge would
            # measure a forest line this listing only partly owns.
            return None
        if not parts:
            return None
        if len(parts) == 1:
            parts[0]["method"] = "parcel-group"
            return parts[0]
        return {"parno": parts[0].get("parno"),
                "owner": parts[0].get("owner"),
                "acres": round(sum(float(p.get("acres") or 0)
                                   for p in parts), 2),
                "siteadd": parts[0].get("siteadd"),
                "county": parts[0].get("county") or county,
                "rings": [ring for part in parts for ring in part["rings"]],
                "method": "parcel-group",
                "parcels": [{"parno": p.get("parno"), "acres": p.get("acres")}
                            for p in parts]}

    group = by_group()
    if close(group):
        return group

    if address and fips:
        hit = search_address_in_nc1map(address, county)
        if hit and hit.get("parno"):
            addr_hit = by_pin(str(hit["parno"]), "address")
            if close(addr_hit):
                return addr_hit

    # Nothing acreage-plausible: measure from the pin alone and record what
    # was rejected, so a neighbour's polygon can never produce adjacency.
    if lat is not None and lon is not None:
        return {"parno": None, "owner": None, "acres": None,
                "siteadd": None, "county": county, "rings": None,
                "method": "point-only",
                "acreage_mismatch": rejected or None}
    return None


# County name (as the app spells it) → FIPS.  config uses "van_buren" etc.,
# but the 15 in-scope NC counties are all single-word.
NC_COUNTY_FIPS_BY_NAME = {
    v.lower().replace(" ", "_"): k for k, v in NC_COUNTY_FIPS.items()
}


# ---------------------------------------------------------------------------
# Public-land coverage note
# ---------------------------------------------------------------------------

def unnamed_large_tracts(fips: str, min_acres: float = MIN_PUBLIC_ACRES,
                         timeout: int = 90) -> int:
    """Records over *min_acres* whose ``ownname`` the county left blank.

    Transylvania publishes 28 of them — including 21,600- and 20,923-acre
    tracts that sit exactly where the Pisgah and state lands are.  A blank
    owner cannot be classified as public, so the GIS test is blind there; the
    report must say "the county publishes no owner name" rather than imply the
    county holds no public forest.
    """
    from .nc_gis_lookup import _nc1map_query

    feats = _nc1map_query({
        "where": (f"cntyfips='{fips}' AND gisacres > {min_acres:.0f} "
                  "AND (ownname IS NULL OR ownname = '')"),
        "outFields": "parno,gisacres",
        "resultRecordCount": "500", "f": "json",
    }, timeout=timeout)
    return len(feats or [])


def coverage_note(coverage: dict[str, dict], min_parcels: int = 1,
                  sparse_below: int = 3) -> list[str]:
    """Markdown lines stating where the GIS test lacks public-parcel data."""
    lines: list[str] = []
    unnamed = {v["county"]: v.get("unnamed_large") or 0
               for v in coverage.values() if v.get("unnamed_large")}
    empty = [v["county"] for v in coverage.values()
             if v["parcels"] < min_parcels]
    if empty:
        blind = sorted(c for c in empty if unnamed.get(c))
        quiet = sorted(c for c in empty if not unnamed.get(c))
        if blind:
            lines.append(
                "**GIS coverage gap** — these counties publish land over 200 "
                "acres with **no owner name** ("
                + ", ".join(f"{c} ({unnamed[c]} record(s))" for c in blind)
                + "), so it cannot be identified as public land in the roll: "
                "a GIS \"no\" there means *no data*, not *no forest*.")
        if quiet:
            lines.append(
                "**No public parcel published** — these counties hold no "
                "government-owned parcel over 200 acres in NC OneMap at all "
                "(named or unnamed): " + ", ".join(quiet) + ". A GIS \"no\" "
                "there means the roll says so, which for a national-forest "
                "county is itself unlikely.")
    sparse = [f"{v['county']} ({v['parcels']})" for v in coverage.values()
              if min_parcels <= v["parcels"] < sparse_below]
    if sparse:
        lines.append(
            "**Sparse public-parcel coverage** — one or two public parcels "
            "over 200 acres are published in: " + ", ".join(sorted(sparse))
            + "; GIS adjacency there rests on very few polygons.")
    return lines
