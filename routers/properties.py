"""Properties endpoints.

The Database page hits /api/properties for the paginated filterable list.
Individual listings come from /api/properties/{id}.
"""
from __future__ import annotations

import contextvars
import json
import logging
from datetime import datetime, timedelta, timezone

import pandas as pd
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_serializer
from sqlalchemy import Integer, and_, case, desc, func, not_, or_
from sqlalchemy.orm import Session

import media
from db import get_db
from days_to_sell import observed_days_to_sell
from age_trends import age_selling_times
from ingest import sold_batch_ids as private_sold_batch_ids
from publication_scope import approved_sold_batch_ids
from external_estimates import homes_estimate
from propertyvalue import cross_check, gaps as pv_gaps_fn, missing_fills, pv_lookup
from models import (
    BUDGET_PRICE,
    AgentContact,
    BatchType,
    ImportBatch,
    PropertyForSale,
    PropertySold,
    User,
)
from pricing.pool import detect_pool
from pricing.valueadd import value_add
from pricing.glm import canonical_type
from periods import (
    future_sale,
    _months_range,
    _period,
    _shift_period,
    recent_sales,
    sold_year_month,
)
from pricing import assumptions as A

# How many months of history the suburb panel charts. Thirteen so the same month
# last year sits on the chart — seasonality in this market is strong enough that
# a 12-month window makes every December look like a crash.
log = logging.getLogger(__name__)

MONTH_WINDOW = 13
NZ_TZ = timezone(timedelta(hours=12))
from pricing.buyprice import _title_bucket
from prior_price import ADVERTISED_BASIS
from release import MARGIN_MAX_PCT
from security import admin_from_header, require_active, require_admin

def exclude_portal_drafts(request: Request, db: Session = Depends(get_db)):
    """An ID lookup must not bypass the public list's approval boundary."""
    value = request.path_params.get("property_id")
    if value is None:
        return
    try:
        property_id = int(value)
    except (ValueError, TypeError):
        return
    row = db.query(PropertyForSale, ImportBatch).join(ImportBatch,
        PropertyForSale.import_batch_id == ImportBatch.id).filter(PropertyForSale.id == property_id).first()
    if not row:
        return
    p, batch = row
    if batch.status == "portal_review":
        raise HTTPException(status_code=404, detail="Not found")
    if batch.status in ('published', 'archived') and not p.is_held:
        return
    preview = request.query_params.get('preview') == '1' or request.headers.get('x-apex-preview') == '1'
    if preview and admin_from_header(request.headers.get('authorization'), db):
        return
    raise HTTPException(status_code=404, detail="Not found")


router = APIRouter(prefix="/api/properties", tags=["properties"], dependencies=[Depends(exclude_portal_drafts)])

# NZ title types. Sold data stores numeric codes ("1"/"3"); for-sale stores text
# ("Freehold"/"Cross-Lease"). _title_bucket canonicalises both to FH/LH/CL/UT. We
# surface a readable label on each comp and prefer comps of the subject's title type
# (a cross-lease sells well below an equivalent freehold, so they can't be blended).
_TITLE_LABEL = {"FH": "Freehold", "LH": "Leasehold", "CL": "Cross-Lease", "UT": "Unit Title"}
_BUCKET_CODES = {"FH": ("1", "1.0"), "LH": ("2", "2.0"), "CL": ("3", "3.0"), "UT": ("4", "4.0")}


def _title_label(t) -> str | None:
    if t is None or str(t).strip() == "":
        return None
    return _TITLE_LABEL.get(_title_bucket(t))

# User-facing property categories → the canonical types they cover. The raw
# property_type is messy (English + Chinese), so we filter by canonicalising each
# distinct raw value with the same logic the pricing engine uses.
CATEGORY_MAP: dict[str, set[str]] = {
    "House": {"House", "Residence", "Home and Income"},
    "Townhouse": {"Townhouse"},
    "Apartment": {"Apartment"},
    "Unit": {"Unit"},
    "Section": {"Section"},
    "Lifestyle": {"Lifestyle Property", "Lifestyle Section"},
}


# ---------- Pydantic shapes ----------
class RelatedListing(BaseModel):
    id: int
    asking_price: float | None
    floor_area_m2: float | None
    days_on_market: float | None


class ForSaleRow(BaseModel):
    related_listings: list[RelatedListing] = Field(default_factory=list)
    id: int
    address: str | None
    suburb: str | None
    district: str | None
    region: str | None
    property_type: str | None
    type_of_title: str | None
    zoning: str | None
    land_slope_contour: str | None
    beds: int | None
    baths: int | None
    cars: int | None
    floor_area_m2: float | None
    land_area_m2: float | None
    cv_numeric: float | None
    land_value_numeric: float | None
    improvement_value_numeric: float | None
    asking_price: float | None
    # Where asking_price came from. "advertised" when the vendor named it;
    # otherwise a sentence naming the derivation. Sent on every listing so the
    # page can never show a derived figure as though a vendor had asked it.
    asking_basis: str | None = None
    # What the vendor last advertised, and the day we saw it — shown as
    # "was listed at $X on <date>" beside a listing that is now by negotiation.
    asking_price_change: dict | None = None
    prior_asking_price: float | None = None
    prior_asking_seen_at: datetime | None = None
    market_value: float | None
    predicted_list: float | None
    predicted_days: float | None
    comps_used: int | None
    confidence: str | None
    pred_vs_cv: float | None
    pred_vs_listing: float | None
    # v4 production AVM
    listing_type: str | None = None
    pricing_path: str | None = None
    range_low: float | None = None
    range_high: float | None = None
    subdivision_premium: float | None = None
    fair_value: float | None = None
    margin: float | None = None
    is_premium: bool | None = None
    buy_price: float | None = None
    area_value: float | None = None
    comp_tier: int | None = None
    comps_matched: int | None = None
    sections: int | None = None
    dwellings: int | None = None
    section_rate: float | None = None
    section_value_method: str | None = None  # bare_section_sales | council_land_value | fallback
    gross_sales: float | None = None
    subdivision_profit: float | None = None
    # THE MODEL'S OWN WORKINGS — pred_v35, pred_v38, z_weight, beta_tier,
    # cv_anchor, cv_ratio_tier, correction_used — are no longer sent here.
    #
    # Seven fields describing which branch of the valuation ran, what it was
    # anchored to, which correction was applied and how the two model versions
    # were blended: taken together, a description of how the thing works, on
    # every listing, to every logged-in customer. Not one of them was read by a
    # single page — checked across the whole frontend, admin included, before
    # removing them — so nothing on screen changes and nobody loses anything
    # except somebody reading the network tab to learn the method.
    #
    # They are still stored on the row and still on the ADMIN response
    # (StagedGridRow), where they are diagnostics for the operator, which is
    # what they were always for.
    min_lot_m2: float | None
    max_addl_lots: float | None
    total_subdivided_value: float | None
    uplift_vs_asking: float | None
    est_weekly_rent: float | None
    est_gross_yield: float | None
    annual_cashflow: float | None
    cash_on_cash: float | None
    breakeven_deposit_pct: float | None = None
    expected_sale: float | None = None
    expected_sale_path: str | None = None
    expected_sale_band: float | None = None
    opportunity_score: float | None
    opportunity_score_pct: float | None
    best_strategy: str | None
    best_net_gain: float | None
    # The advertisement has come off the portal. Lists already exclude these,
    # but a bookmark, a shared link or a wish list opens the detail page
    # directly — so the page has to be able to say so, and stop offering a
    # button through to a dead page.
    off_market: bool = False
    # The alternative plan is NOT here on purpose: it is not a stored column, so
    # a field here would be None on every row and read as "there is no other
    # option" rather than "we did not fetch it". The comparison comes from the
    # live scenario endpoint, which recomputes both. The headline itself already
    # arrives through best_strategy, which now says "Demolish…" where that wins.
    is_underpriced: bool
    is_cashflow_positive: bool
    is_subdividable: bool
    # Whether the site CAN be split, as against whether it is worth splitting.
    # The lot count is a fact about the land and does not need a price; without
    # this the page a listing reaches through the subdivision filter has no way
    # to say why it is there.
    #
    # OPTIONAL, and that is not tidiness. The column is added to an existing
    # table by ALTER TABLE, so every row already in the database reads NULL
    # until it is re-priced — and a plain `bool` here turns each of those into a
    # validation error, which is the whole listing endpoint answering 500 on the
    # first request after a deploy. None is the honest value for "not assessed"
    # and is falsy on the page.
    can_subdivide: bool | None = False
    # THE SUPPLIER'S OWN ADDRESS, and it used to be printed on every page.
    #
    # `url` pointed at the portal the listing came from and every photograph
    # loaded FROM that portal, so the browser named our data source on page
    # load — no click required, just the network tab. `image_urls` handed over
    # the whole gallery path for every listing in one field.
    #
    # Both are rewritten on the way out now (see the serialisers below): photos
    # become paths on our own domain, and the outbound link becomes a redirect
    # we own. Nothing downstream changes — the browser is handed a URL and
    # renders it, and it has no way to tell which host is behind it.
    url: str | None
    image_url: str | None
    image_count: int | None
    # Full gallery, newline-separated. Serialised as a list for the client.
    image_urls: str | None = None
    # Exposed for the Location map on the detail page. Present on 100% of rows.
    latitude: float | None = None
    longitude: float | None = None
    listing_date: str | None
    days_on_market: float | None

    # === New: scraper fields preserved ===
    key_facts: str | None = None
    key_time_on_market: str | None = None
    estate_description: str | None = None
    council_valuation_summary: str | None = None
    property_trend: str | None = None
    sale_status: str | None = None
    last_updated: str | None = None

    # === Third-party reference valuation ===
    third_party_valuation: float | None = None
    third_party_valuation_high: float | None = None
    third_party_valuation_low: float | None = None
    valuation_last_date: str | None = None

    # === OneRoof's own estimate, in its own columns ===
    # It used to be written over third_party_valuation, so a page labelled one
    # portal could be showing another's number with nothing to say so.
    # THE SUPPLIERS' NAMES WERE IN THE FIELD NAMES.
    #
    # A payload does not have to contain a URL to give the game away: every
    # listing carried keys reading oneroof_valuation, oneroof_url, tm_valuation
    # — a list of who we buy from, on every row, to every logged-in customer,
    # readable in the network tab without clicking anything. Caught by a test
    # that searched the serialised JSON for supplier names rather than checking
    # the fields I happened to think of.
    #
    # Deleting them was the wrong fix and a test said so: "write-only columns
    # are the same as no columns" — an estimate we fetch, store and never
    # publish is an estimate we wasted the lookup on. So the NUMBER stays and
    # the NAME goes. The database columns keep their names (no migration, and
    # internally it matters which portal said what); only the wire key is
    # neutral, and the screen labels the source from its own text.
    portal_a_valuation: float | None = Field(default=None,
                                             validation_alias="oneroof_valuation")
    portal_a_valuation_low: float | None = Field(default=None,
                                                 validation_alias="oneroof_valuation_low")
    portal_a_valuation_high: float | None = Field(default=None,
                                                  validation_alias="oneroof_valuation_high")
    portal_a_url: str | None = Field(default=None, validation_alias="oneroof_url")

    # === "Trade Me says" — for display only, never an input (see trademe.py) ===
    portal_b_valuation: float | None = Field(default=None,
                                             validation_alias="tm_valuation")
    portal_b_valuation_low: float | None = Field(default=None,
                                                 validation_alias="tm_valuation_low")
    portal_b_valuation_high: float | None = Field(default=None,
                                                  validation_alias="tm_valuation_high")
    portal_b_valuation_date: str | None = Field(default=None,
                                                validation_alias="tm_valuation_date")

    # === CV change tracking ===
    valuation_rateable_change_pct: float | None = None
    valuation_land_change_pct: float | None = None
    valuation_improvement_change_pct: float | None = None

    # === Last sale of this property ===
    valuation_last_sold_value: float | None = None
    valuation_last_sold_date: str | None = None
    sold_listing_date: str | None = None
    sold_listing_price_label: str | None = None

    # === Trend JSONs (raw — frontend parses) ===
    valuation_trend_yearly_json: str | None = None
    valuation_trend_monthly_json: str | None = None
    sale_history_json: str | None = None
    cv_history_json: str | None = None
    schools_json: str | None = None

    # === Agent contact ===
    agent1_name: str | None = None
    agent1_phone: str | None = None
    agent1_email: str | None = None
    agent1_job_title: str | None = None
    agent1_company_name: str | None = None
    agent2_name: str | None = None
    agent2_phone: str | None = None
    agent2_email: str | None = None
    agent2_company_name: str | None = None
    company_name: str | None = None

    # === Other features ===
    building_age: str | None = None
    has_swimming_pool: bool | None = None
    is_new_construction: bool | None = None
    is_coastal_waterfront: bool | None = None
    storey_count: int | None = None
    parking_covered: int | None = None
    parking_other: int | None = None
    other_features: str | None = None
    description: str | None = None
    listing_title: str | None = None
    listing_published_date: str | None = None

    # ---- nothing leaves here pointing at a supplier -------------------------
    @field_serializer("image_url")
    def _proxy_image(self, v: str | None) -> str | None:
        return media.tokenise(v) or None

    @field_serializer("image_urls")
    def _proxy_gallery(self, v: str | None) -> str | None:
        if not v:
            return v
        out = [media.tokenise(u.strip()) or "" for u in str(v).split("\n")]
        return "\n".join(u for u in out if u)

    @field_serializer("url")
    def _proxy_link(self, v: str | None) -> str | None:
        return media.link(v)

    # The neutral KEY is only half of it: the value is an address on the
    # portal's own domain, so publishing it raw names the supplier just as
    # loudly as the old field name did. Same redirect as the listing link.
    @field_serializer("portal_a_url")
    def _proxy_portal_a(self, v: str | None) -> str | None:
        return media.link(v)

    class Config:
        from_attributes = True
        populate_by_name = True


class ForSaleList(BaseModel):
    total: int
    page: int
    page_size: int
    rows: list[ForSaleRow]


class SoldRow(BaseModel):
    id: int
    address: str | None
    suburb: str | None
    property_type: str | None
    beds: int | None
    baths: int | None
    floor_area_m2: float | None
    land_area_m2: float | None
    cv_numeric: float | None
    sale_price: float | None
    sold_date: str | None
    sale_method: str | None
    days_on_market: float | None
    url: str | None

    class Config:
        from_attributes = True


class SoldList(BaseModel):
    total: int
    page: int
    page_size: int
    rows: list[SoldRow]


# Preview mode, held per request.
#
# "I need to be able to view the listings like they are Live but they're not
# Live because I need to see if we've got all the information right and pricing"
#
# The review grid cannot answer that. A grid shows you a batch; it does not show
# you what a customer will see, and the things that go wrong — a valuation that
# reads absurdly next to the asking price, a photo missing, a suburb panel built
# on four sales — are things you notice by LOOKING at the page.
#
# So the whole site can be pointed at the batch that is in preview. One switch,
# read here, and every list, panel and property page follows it: there is exactly
# one function that decides which batch a reader sees, and this is it.
#
# A ContextVar rather than a parameter threaded through thirteen call sites and
# their endpoint signatures. FastAPI runs each request in its own task, so the
# value cannot leak between two requests being served at once.
_PREVIEW = contextvars.ContextVar("apex_preview_mode", default=False)


async def preview_mode(preview: int = 0,
                       authorization: str | None = Header(None),
                       db: Session = Depends(get_db)) -> bool:
    """Turn preview on for this request, for an admin, on request.

    ASYNC, and it has to be. FastAPI runs a SYNC dependency in a threadpool with
    a COPY of the request context, so a ContextVar set inside one is discarded
    the moment it returns and the endpoint reads the default. Written `def`, this
    dependency ran, authorised correctly, set the flag — and every endpoint still
    saw preview as off, so the page came up empty with a 200 and nothing in the
    logs to suggest anything was wrong.

    Nothing catches that except running it. The unit tests below call this
    function directly, in one thread, where the set does survive; they all
    passed. It took an actual HTTP request to see it, which is why there is now
    one of those too.

    Refuses LOUDLY rather than falling back to live data. Someone checking a
    batch before it goes live, who is quietly shown the live batch instead, will
    sign off on the wrong thing — and the whole point of the step is that it is
    the last chance to catch something.
    """
    on = bool(preview) and admin_from_header(authorization, db) is not None
    if preview and not on:
        raise HTTPException(
            status_code=403,
            detail="Preview is for admins. Sign in as an admin to see the "
                   "batch before it goes live.")
    _PREVIEW.set(on)
    return on


# On the ROUTER, not on each endpoint. Thirteen call sites read _active_batch and
# a preview that works on twelve of them is worse than none — you would be
# checking a page that is half this week and half last.
#
# Appended here rather than passed to APIRouter() because the function has to
# exist first; FastAPI copies router.dependencies as each route is registered,
# and the first @router decorator in this file is far below.
router.dependencies.append(Depends(preview_mode))


def _active_batch(db: Session, batch_type: str, region: str) -> int | None:
    """The batch a reader sees: the previewed one in preview mode, else live."""
    if _PREVIEW.get():
        b = (db.query(ImportBatch)
             .filter(ImportBatch.batch_type == batch_type,
                     ImportBatch.region == region,
                     ImportBatch.status == "preview")
             .order_by(ImportBatch.id.desc()).first())
        # No preview batch of this type is not a reason to show the live one —
        # sold data in particular is cumulative and the live batch is correct.
        if b:
            return b.id
    b = (
        db.query(ImportBatch)
        .filter(ImportBatch.batch_type == batch_type, ImportBatch.region == region, ImportBatch.is_active.is_(True),
                ImportBatch.status == "published")
        .order_by(ImportBatch.id.desc())
        .first()
    )
    return b.id if b else None


# ---- suburb stats + "what moves value" (empirical, from sold data) ------------
def _median(xs: list[float]) -> float | None:
    """True median: on an even count, the mean of the two middle values.

    This used to return the upper of the two, which quietly biased every even-count
    median in the suburb panel upwards — and biased it hardest on the small samples
    where it mattered most.
    """
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


# ---- what one more room is worth --------------------------------------------
# Measured by regression across every sale in the suburb, not by comparing
# hand-matched groups.
#
# The matched-cell version this replaces split the suburb into cells that were
# alike on type, size band and the other room's count, then compared the medians
# inside each cell. It read well and it did not work. Splitting ~150 sales that
# many ways leaves two or three usable cells holding three sales each, so the
# answer was a difference between two three-sale medians — and in a suburb where
# the SITE is most of the money and site size was never controlled at all, the
# extra bedroom was standing in for a few hundred extra square metres of land.
#
# Checked against generated suburbs where the true value of a bedroom was fixed
# at $60,000: the matched version returned between -$119,000 and +$327,000
# depending only on which sales happened to land in the sample, and reported no
# error bar. The regression below returned $36,000-$115,000 on the same data,
# with a confidence interval that covered the truth nearly every time.

# A suburb needs this many clean sales before the model is worth fitting.
ROOM_MIN_SALES = 40
# An effect larger than this share of the local median is not a room. It is the
# model failing to separate the room from the house around it, and we say so
# rather than print it.
ROOM_MAX_SHARE = 0.35
# Estimates are rounded to this before display. The interval is tens of
# thousands wide; reporting "+$55,177" claims a precision we do not have.
ROOM_ROUND = 5_000


def _round_to(v: float | None, step: int = ROOM_ROUND) -> float | None:
    return None if v is None else round(v / step) * step


class RoomFit:
    """One fitted coefficient: the dollars, its 95% interval, and the sample."""

    __slots__ = ("dollars", "low", "high", "n", "note")

    def __init__(self, dollars=None, low=None, high=None, n=0, note=None):
        self.dollars, self.low, self.high, self.n, self.note = dollars, low, high, n, note


def _fit_rooms(rows: list, value: str = "sale_price") -> dict[str, RoomFit]:
    """Fit `value ~ floor + land + beds + baths` and return the room coefficients.

    Every sale with the four inputs contributes, so the bedroom coefficient is
    the part of the price that moves with bedroom count once floor area and land
    area are already accounted for — which is the question being asked. A cell
    comparison answers it only if a cell exists; this answers it from the whole
    suburb.

    Guards, in order:
      * modal property type only, so houses and apartments are not pooled
      * the top and bottom 2% of prices are dropped, so one trophy sale cannot
        set the slope
      * the design matrix must be full rank — if bedrooms and floor area move
        together perfectly here, the two cannot be separated and we say nothing
      * a coefficient inside its own 95% interval is reported as no measurable
        effect rather than as a number
    """
    import numpy as np

    keep = [r for r in rows
            if getattr(r, value, None) and r.floor_area_m2 and r.land_area_m2
            and r.beds is not None and r.baths is not None]
    typed = [r for r in keep if r.property_type]
    if typed:
        from collections import Counter
        modal = Counter(canonical_type(r.property_type) for r in typed).most_common(1)[0][0]
        typed = [r for r in typed if canonical_type(r.property_type) == modal]
        if len(typed) >= ROOM_MIN_SALES:
            keep = typed
    if len(keep) < ROOM_MIN_SALES:
        return {k: RoomFit(n=len(keep),
                           note=f"only {len(keep)} sales with the four inputs — "
                                f"{ROOM_MIN_SALES} needed to measure")
                for k in ("beds", "baths")}
    # Whether the modal-type guard above could run at all. It is the difference
    # between fitting houses against houses and pooling a 2-bed unit at $600k
    # with a 5-bed house at $3M — which widens the residuals until every
    # coefficient's interval swallows zero and the honest answer becomes "no
    # measurable effect". The newer sold export carries no property_type column,
    # so the guard silently does nothing, and the failure looks like a market
    # with no pattern in it rather than a missing field.
    mixed_types = not typed

    y = np.asarray([float(getattr(r, value)) for r in keep])
    X = np.column_stack([
        np.ones(len(keep)),
        [float(r.floor_area_m2) for r in keep],
        [float(r.land_area_m2) for r in keep],
        [float(r.beds) for r in keep],
        [float(r.baths) for r in keep],
    ])
    lo, hi = np.percentile(y, [2, 98])
    mask = (y >= lo) & (y <= hi)
    y, X = y[mask], X[mask]
    if len(y) < ROOM_MIN_SALES:
        return {k: RoomFit(n=int(len(y)), note="not enough sales to measure")
                for k in ("beds", "baths")}

    beta, _res, rank, _sv = np.linalg.lstsq(X, y, rcond=None)
    if rank < X.shape[1]:
        return {k: RoomFit(n=int(len(y)),
                           note="the homes sold here are too alike to separate this")
                for k in ("beds", "baths")}

    # Heteroskedasticity-robust (HC1) standard errors. Plain OLS errors assume
    # every sale is equally noisy, which is false here: a $4M sale misses by far
    # more dollars than an $800k one, so the plain version reports an interval
    # narrower than the data supports. Checked on generated suburbs, the plain
    # interval covered the true answer 11 times in 14; this one covers it at the
    # rate it claims.
    resid = y - X @ beta
    n_obs, k = X.shape
    xtx_inv = np.linalg.pinv(X.T @ X)
    meat = X.T @ (X * (resid ** 2)[:, None])
    cov = (n_obs / max(1, n_obs - k)) * (xtx_inv @ meat @ xtx_inv)

    out: dict[str, RoomFit] = {}
    for room, i in (("beds", 3), ("baths", 4)):
        d = float(beta[i])
        se = float(np.sqrt(max(cov[i, i], 0.0)))
        half = 1.96 * se
        if not (d == d) or se <= 0:
            out[room] = RoomFit(n=int(len(y)), note="not enough sales to measure")
        elif abs(d) <= half:
            # The interval straddles zero: on this suburb's sales the room does
            # not move the price by an amount we can distinguish from noise.
            #
            # Say WHICH sales, and say when the property-type guard could not
            # run. "No measurable effect here" on its own reads as a finding
            # about the suburb; most of the time it is a finding about the data,
            # and there was no way to tell the two apart from the screen.
            note = f"no measurable effect across {int(len(y))} sales"
            if mixed_types:
                note += " — property type not recorded, so all dwelling types are pooled"
            out[room] = RoomFit(n=int(len(y)), note=note)
        else:
            out[room] = RoomFit(dollars=d, low=d - half, high=d + half, n=int(len(y)))
    return out


# A cell needs this many sales before its median means anything. Below it one
# unusual sale sets the number for the whole comparison.
ROOM_CELL_MIN = 6


def _room_effect_by_cell(rows: list, room: str) -> RoomFit:
    """What a 3-bed sells for here against what a 4-bed sells for. That is all.

    This replaces a regression that held FLOOR AREA CONSTANT while varying the
    room count — which asks "what if this same house were chopped into more
    rooms", not "what if it had another bedroom". It is a different question with
    a different answer, and the answer to the one nobody asked came out at
    minus $210,000 a bedroom.

    A four-bedroom house IS bigger than a three-bedroom one. Letting size come
    with the room is the whole point: the buyer is not adding a wall, they are
    adding a room, and the market prices the result.

    Compared at the suburb's most common count, so the pair with the most sales
    behind it decides the figure, and both cells must clear ROOM_CELL_MIN.
    """
    import statistics

    attr = "beds" if room == "beds" else "baths"

    # For BATHROOMS, compare within one bedroom count.
    #
    # Left alone, 1-bath houses are simply the 2-beds and 2-bath houses are the
    # 4-beds, so the comparison measures the extra bedrooms and calls the result
    # a bathroom — $524k in testing, against a bedroom worth $400k. Holding beds
    # fixed asks the question people mean: this house, one more bathroom.
    #
    # Bedrooms need no such control. A 4-bed IS bigger than a 3-bed, and that
    # extra size is exactly what the buyer is paying for.
    held = None
    if attr == "baths":
        counts: dict[int, int] = {}
        for r in rows:
            b = getattr(r, "beds", None)
            if b is not None and getattr(r, "sale_price", None):
                counts[int(b)] = counts.get(int(b), 0) + 1
        if counts:
            held = max(counts, key=lambda k: counts[k])

    # ONE KIND OF HOME, or this measures the wrong thing.
    #
    # Without it a 3-bed apartment sits in the same cell as a 3-bed villa and a
    # 4-bed villa sits in the next, so the "bedroom" is really the difference
    # between an apartment and a house. Mount Eden published +$950k a bedroom on
    # a $1.79M median that way. The comparison is held to the suburb's most
    # common type — houses nearly everywhere — so it is like against like.
    type_counts: dict[str, int] = {}
    for r in rows:
        if getattr(r, "sale_price", None):
            t = canonical_type(getattr(r, "property_type", None))
            type_counts[t] = type_counts.get(t, 0) + 1
    modal_type = max(type_counts, key=lambda k: type_counts[k]) if type_counts else None

    cells: dict[int, list[float]] = {}
    for r in rows:
        n = getattr(r, attr, None)
        price = getattr(r, "sale_price", None)
        if n is None or not price:
            continue
        if modal_type and canonical_type(getattr(r, "property_type", None)) != modal_type:
            continue
        if held is not None:
            b = getattr(r, "beds", None)
            if b is None or int(b) != held:
                continue
        try:
            n = int(n)
        except (TypeError, ValueError):
            continue
        if 0 < n <= 10:
            cells.setdefault(n, []).append(float(price))

    usable = {n: v for n, v in cells.items() if len(v) >= ROOM_CELL_MIN}
    if len(usable) < 2:
        got = sum(len(v) for v in cells.values())
        return RoomFit(n=got, note=f"not enough sales at each {attr[:-1]} count to compare "
                                   f"(need {ROOM_CELL_MIN} either side)")

    # The pair with the most sales behind it, among counts that sit next to each
    # other. Adjacent only: comparing a 2-bed with a 5-bed measures a different
    # kind of house, not another bedroom.
    pairs = [(n, n + 1) for n in sorted(usable) if n + 1 in usable]
    if not pairs:
        return RoomFit(n=sum(len(v) for v in usable.values()),
                       note=f"no two neighbouring {attr[:-1]} counts both have "
                            f"{ROOM_CELL_MIN} sales")
    lo, hi = max(pairs, key=lambda p: len(usable[p[0]]) + len(usable[p[1]]))
    a, b = sorted(usable[lo]), sorted(usable[hi])
    diff = statistics.median(b) - statistics.median(a)
    where = f" in {held}-bedroom homes" if held is not None else ""
    kind = f", {modal_type.lower()}s only" if modal_type else ""
    return RoomFit(
        dollars=diff,
        n=len(a) + len(b),
        note=f"{lo}→{hi} {attr}{where}{kind}: {len(a)} vs {len(b)} sales",
    )


def _room_effect(fits: dict, room: str, median_sold: float | None) -> tuple:
    """Turn a fit into what the panel should show, or into why it shows nothing."""
    f = fits.get(room) or RoomFit()
    if f.dollars is None:
        return None, None, None, f.n, (f.note or "not enough sales to measure")
    if median_sold and abs(f.dollars) > ROOM_MAX_SHARE * median_sold:
        # A bedroom is not a third of a house. Something the model cannot see —
        # street, view, condition — is riding on the room count here.
        return None, None, None, f.n, "sales here are too varied to separate this from the house"
    return (_round_to(f.dollars), _round_to(f.low), _round_to(f.high), f.n, None)


class MarginalEffect(BaseModel):
    key: str
    dollars: float | None = None
    days: float | None = None
    note: str | None = None
    # The 95% interval around `dollars`. Published alongside it because on a
    # suburb's worth of sales the interval is tens of thousands wide, and a bare
    # point estimate invites the figure to be read as exact when it is not.
    low: float | None = None
    high: float | None = None
    # How many sales the estimate was fitted on, after cleaning.
    n_sales: int | None = None
    # How it was measured. "regression" is the only value now; kept as a field so
    # the panel can label the method rather than assuming it.
    basis: str | None = None


# How many sales a method needs before its number means anything. Below this a
# single unusual sale moves the median enough to invert the comparison.
MIN_METHOD_SALES = 5


def _method_bucket(raw: str | None) -> str | None:
    """Normalise the free-text sale method into the buckets people ask about.

    Word matches are tested before single-letter codes, so "advertised price"
    lands on fixed rather than being read as an "a" for auction.
    """
    v = (raw or "").strip().lower()
    if not v:
        # Absence is not evidence of private treaty.
        return None
    if "auction" in v:
        return "auction"
    # "treaty" and "private" matter as much as "negoti": the value this data
    # actually carries is "P - Private Treaty(Neg.)", which contains "neg." but
    # not "negoti", so it matched nothing and fell through to None. Every
    # private-treaty sale ever loaded was dropped from this panel — not because
    # the method was missing, but because the word for it was never listed.
    if ("negoti" in v or "treaty" in v or "private" in v or "pbn" in v
            or "enquir" in v or "eoi" in v or "offers over" in v):
        return "negotiation"
    if "tender" in v:
        return "tender"
    if "deadline" in v:
        return "deadline"
    if "price" in v or "asking" in v or "fixed" in v or "buy now" in v:
        return "fixed"
    if len(v) == 1:
        # "p" is Private Treaty in the source's own coding — the same letter
        # _METHOD_LABELS reads as Price by Negotiation. It was mapped to "fixed"
        # here, so one code meant two different things depending on which
        # function looked at it.
        return {"a": "auction", "n": "negotiation", "t": "tender",
                "d": "deadline", "p": "negotiation", "f": "fixed"}.get(v)
    # Unrecognised, but something was recorded. Private treaty is the safe
    # bucket: it is the default way a house sells when nothing scheduled it.
    return "negotiation"


# A sale outside this band of its council valuation is not a market transaction:
# a part share, a family transfer, a CV attached to the wrong property. Applied
# wherever sale-vs-CV is measured, because one such row can carry a whole method.
ARMS_LENGTH_LO, ARMS_LENGTH_HI = 0.3, 3.0


class MethodResult(BaseModel):
    """How one sale method performed in this suburb."""
    method: str
    sales: int
    median_price: float | None = None
    # The comparable figure. Median sale price is NOT comparable across methods:
    # auction stock is systematically different from negotiation stock, so a raw
    # gap mostly measures which houses go to auction, not what auction achieves.
    # Against CV, both are measured off the same council benchmark.
    median_vs_cv: float | None = None       # median (sale / CV) − 1
    median_days: float | None = None
    timing_sales: int = 0
    cv_sales: int = 0


class MonthPoint(BaseModel):
    """One calendar month of sold activity in this suburb."""
    month: str                            # YYYY-MM
    sales: int
    median_days: float | None = None
    sale_vs_cv: float | None = None       # median (sale / CV) − 1
    median_price: float | None = None
    window_start: str | None = None
    window_end: str | None = None
    pooled_sales: int = 0


# Bedroom counts are banded 1..6, where 6 means "6 or more". Above six the sales
# are too few in any one month to median, and a 7-bed and an 8-bed are the same
# market to anyone reading the chart.
MAX_BED_BAND = 6
# A month needs this many sales in a band before its median is drawn. One sale is
# not a median, and a single trophy 5-bed makes the line leap and then fall back,
# which reads as a market move that never happened.
MIN_BED_MONTH_SALES = 3
# Sales needed inside the pooled window before a point is drawn at all. The
# headline series used to default to ONE, so a month with a single sale plotted
# that house's price as the suburb's median.
MIN_MONTH_SALES = 6


def _bed_band(beds) -> int | None:
    try:
        n = int(beds)
    except (TypeError, ValueError):
        return None
    return min(n, MAX_BED_BAND) if n >= 1 else None


def _bed_label(band: int) -> str:
    if band >= MAX_BED_BAND:
        return f"{MAX_BED_BAND}+ bed"
    return f"{band} bed"


# Each point pools this month and the two before it.
#
# A suburb sells a handful of homes a month. A median of three sales — or, at
# the old default of one, a median of a single sale — is not a market level, it
# is whichever house happened to change hands. Plotted month by month that drew
# a 30% sawtooth and called it "where the market is heading", when a market does
# not do that; the mix of what sold does.
#
# Three months is what property reporting uses on suburb-level data for exactly
# this reason. It is a real median of real sales, over a window wide enough to
# hold still.
# How far back the SOLD map reaches by default.
#
# It reached back forever, which in Flat Bush is 2,950 dots on one map. That is
# not a picture of a market — every street is solid grey and the live listings
# you came to look at are lost inside it. Six months is what a buyer means by
# "what has been selling around here", and the map offers 3 / 6 / 12 / 24 / all
# on top of it.
SOLD_MAP_MONTHS = 6


def _recent_months(months: int, today: datetime | None = None) -> set[str]:
    """The last `months` calendar months as YYYY-MM, ending with this one.

    Anchored on TODAY rather than on the newest sale in the file. If the feed is
    a fortnight stale, "last 6 months" should show five and a half months of
    sales — quietly sliding the window back to wherever the data ends would hide
    exactly the gap worth noticing.
    """
    now = (today or datetime.now(timezone.utc).astimezone(NZ_TZ))
    end = f"{now.year:04d}-{now.month:02d}"
    return set(_months_range(_shift_period(end, months - 1), end))


def _in_months(sold_date, wanted: set[str]) -> bool:
    """Did this sale happen in one of those months? Format-agnostic."""
    ym = sold_year_month(sold_date)
    return bool(ym) and f"{ym[0]:04d}-{ym[1]:02d}" in wanted


MONTH_SMOOTHING = 3

# Sales a window aims to hold before its median is trusted, and how far back it
# may reach to find them.
#
# A fixed three months is not enough where a suburb sells three homes a month:
# measured on a market held deliberately FLAT all year, sampling alone still
# produced a 33% peak-to-trough swing. The window therefore widens itself —
# back one month at a time until it holds MONTH_TARGET_SALES — so a busy suburb
# keeps a responsive three-month line while a quiet one reaches back far enough
# to stop reporting its own mix as a market movement.
# Measured and rejected. Widening until a window held 25 sales did cut the noise
# in a flat market (33% -> 17%), and it flattened a REAL rise of 19% a year into
# -7% at three sales a month, because the early and late windows ended up pooling
# almost the same sales. Trading a visible trend for a smooth line is not a
# trade worth making, so the widening is off and the window is a plain three
# months. Kept as a parameter because the machinery is harmless and the
# measurement is worth not repeating.
MONTH_TARGET_SALES = 0
MONTH_MAX_WINDOW = 12


def _month_series(by_month: dict, months: list[str], *, min_sales: int = 1,
                  window: int = MONTH_SMOOTHING,
                  target: int = MONTH_TARGET_SALES,
                  max_window: int = MONTH_MAX_WINDOW) -> list[MonthPoint]:
    """One point per calendar month, each pooling the months behind it.

    The pool starts at `window` months and grows until it holds `target` sales
    or hits `max_window`. Every point is a real median of real sales; the only
    thing that varies is how much history it had to reach through to get a
    sample worth taking a median of.

    `sales` stays the count for THAT month — it answers "how busy was this
    month", a different question from "what were homes worth around then", and
    blending it would misreport activity.
    """
    index = {m: i for i, m in enumerate(months)}
    out: list[MonthPoint] = []
    for per in months:
        i = index[per]
        pooled: list = []
        span = 0
        while span < max_window:
            j = i - span
            if j < 0:
                break
            pooled.extend(by_month.get(months[j], []))
            span += 1
            if span >= window and len(pooled) >= target:
                break
        this_month = by_month.get(per, [])
        got = pooled
        enough = len(got) >= max(min_sales, 1)
        m_svc = _median([r.sale_price / r.cv_numeric for r in got
                         if r.sale_price and r.cv_numeric
                         and ARMS_LENGTH_LO <= r.sale_price / r.cv_numeric
                         <= ARMS_LENGTH_HI]) if enough else None
        out.append(MonthPoint(
            month=per,
            sales=len(this_month),
            window_start=months[max(0, i - span + 1)],
            window_end=per,
            pooled_sales=len(got),
            median_days=_median([r.days_on_market for r in got
                                 if r.days_on_market and r.days_on_market > 0]) if enough else None,
            sale_vs_cv=(m_svc - 1.0) if m_svc else None,
            median_price=_median([r.sale_price for r in got if r.sale_price]) if enough else None,
        ))
    return out


class BedSeries(BaseModel):
    """The same monthly series, restricted to homes of one bedroom count."""
    beds: int                             # 1..6, where 6 means "6 or more"
    label: str                            # "3 bed" | "6+ bed"
    sales: int                            # sales in the window, this band
    points: list[MonthPoint] = []


class SuburbStats(BaseModel):
    suburb: str
    active_listings: int
    median_asking: float | None
    sold_count: int
    median_sold: float | None
    median_ppm2: float | None            # $/m² of floor, from sold (kept for the API)
    sales_this_month: int = 0            # sales recorded so far in the current month
    latest_month: str | None = None      # newest month present in the data
    current_month: str | None = None     # the month "so far" refers to
    monthly: list[MonthPoint] = []       # trailing series, oldest first
    # The same window split by bedroom count, so the chart can answer "what is a
    # 3-bed doing here" rather than only "what is the suburb doing".
    by_beds: list[BedSeries] = []
    age_selling_times: dict | None = None
    median_days: float | None            # median days on market, from sold
    sale_vs_cv: float | None             # median (sold / CV) − 1
    effects: list[MarginalEffect]
    by_method: list[MethodResult] = []
    # Auction's advantage over price-by-negotiation, in percentage points of
    # sale-vs-CV. Positive = auctions achieve more here. None when either method
    # has too few sales to compare.
    auction_edge_pp: float | None = None
    # The method that achieves the most against CV here, among those with enough
    # sales to judge, and how far ahead of the runner-up it is in percentage
    # points. This is the question — which way of selling does best in this area.
    best_method: str | None = None
    best_edge_pp: float | None = None
    method_note: str | None = None
    # The window every sold figure above was computed over, and the full span
    # available to choose from. Without these a median is a number with no
    # stated basis — and the same suburb reads differently at one year than at
    # ten, for real reasons.
    from_year: int | None = None
    to_year: int | None = None
    years_available: list[int] = []
    analysis_window: str = "year"
    period_start: str | None = None
    period_end: str | None = None
    timing_sales: int = 0
    cv_sales: int = 0
    asking_count: int = 0
    method_unknown_sales: int = 0


@router.get("/suburb-stats", response_model=SuburbStats)
def suburb_stats(suburb: str, region: str = "Auckland",
                 from_year: int | None = Query(None, ge=1900, le=2100),
                 to_year: int | None = Query(None, ge=1900, le=2100),
                 ptype: str | None = Query(None, max_length=32),
                 db: Session = Depends(get_db),
                 analysis_window: str = Query("year", pattern="^(year|recent)$")) -> SuburbStats:
    """Suburb summary + empirical 'what moves value' effects, from sold data.

    `ptype` narrows every figure to one kind of home — House, Townhouse,
    Apartment, Unit. A suburb median across houses AND apartments moves when the
    MIX of what sold changes, not when the market does, and that mix effect is
    large: measured on generated sales, a median price line swung 74% in a market
    held deliberately flat. Holding the type still removes most of it.

    Matched through canonical_type() rather than on the raw string, because the
    source portal serves a Chinese-NZ audience and emits types in Chinese —
    独立屋, 独立别墅 and 独立式住宅 are all houses, and a filter comparing raw
    strings would quietly return a fraction of them.
    """
    name = suburb.strip()
    from_year = from_year if isinstance(from_year, int) else None
    to_year = to_year if isinstance(to_year, int) else None
    want = ptype.strip().lower() if isinstance(ptype, str) and ptype.strip() else None
    # Active listings + median asking (live feed only).
    fs_batch = _active_batch(db, "for_sale", region)
    active_listings = 0
    median_asking = None
    if fs_batch:
        fq = _hide_bad_data(db.query(PropertyForSale)
                            .filter(PropertyForSale.import_batch_id == fs_batch,
                                    PropertyForSale.suburb.in_(
                                        _area_values(db, PropertyForSale, fs_batch, "suburb", name))))
        live_rows = fq.all()
        if want:
            live_rows = [p for p in live_rows if canonical_type(p.property_type).lower() == want]
        from prior_price import ADVERTISED_BASIS, is_placeholder_price
        asks = [p.asking_price for p in live_rows if p.asking_price and p.asking_price > 0
                and p.asking_basis == ADVERTISED_BASIS
                and not is_placeholder_price(p.asking_price, p.cv_numeric, p.valuation_last_sold_value)]
        active_listings = len(live_rows)
        median_asking = _median(asks)

    # Sold data for the empirical stats + effects.
    sold_batch = _active_batch(db, "sold", region)
    if not sold_batch:
        return SuburbStats(suburb=name, active_listings=active_listings,
                           median_asking=median_asking, sold_count=0,
                           median_sold=None, median_ppm2=None, median_days=None,
                           sale_vs_cv=None, effects=[])
    # Every sold batch for the region — sold history accumulates, so keying this
    # to one batch reported a slice of the suburb as the suburb.
    sold_batch_ids = _public_sold_batches(db, region)
    rows = (db.query(PropertySold)
            .filter(PropertySold.import_batch_id.in_(sold_batch_ids),
                    PropertySold.suburb.in_(
                        _area_values(db, PropertySold, sold_batch_ids, "suburb", name)),
                    PropertySold.sale_price.isnot(None))
            .limit(6000).all())
    # isinstance, not truthiness: called straight as a function (which the tests
    # do) the default is FastAPI's Query object, which is truthy and has no
    # .strip() — so a bare `if ptype:` crashed every direct caller.
    want = ptype.strip().lower() if isinstance(ptype, str) and ptype.strip() else None
    if want:
        rows = [r for r in rows if canonical_type(r.property_type).lower() == want]
    # Which years these figures describe.
    #
    # Every figure below — the medians, the price per m2, the sale-vs-CV ratio,
    # the fitted room effects — treats a sale as evidence about the market. That
    # was safe while sold files covered a recent window. With decades of history
    # loaded it is not: a median across thirty years is meaningless, and the room
    # fit collapses outright because the same house recurs with identical rooms
    # against 1994 and 2026 prices.
    #
    # So the window is explicit and the caller picks it. Default is the newest
    # year present rather than the calendar year, so a dataset loaded in January
    # — or loaded late — shows the year it actually holds instead of an empty one.
    # Exclude future records before choosing the default year or computing any
    # medians. Otherwise one future row selects an empty/fictional market year.
    rows = [r for r in rows if sold_year_month(r.sold_date) and not future_sale(r.sold_date)]
    all_dated_rows = list(rows)
    years_available = sorted({ym[0] for r in rows
                              if (ym := sold_year_month(r.sold_date))}, reverse=True)
    newest_year = years_available[0] if years_available else None
    lo_year = from_year or to_year or newest_year
    hi_year = to_year or newest_year
    if lo_year and hi_year and lo_year > hi_year:
        lo_year, hi_year = hi_year, lo_year
    if lo_year and hi_year:
        rows = [r for r in rows
                if (ym := sold_year_month(r.sold_date)) is None
                or lo_year <= ym[0] <= hi_year]
    trend_rows = list(rows)
    period_start = f"{lo_year:04d}-01" if lo_year else None
    period_end = max((_period(r.sold_date) for r in rows), default=None)
    recent = analysis_window == "recent"
    if recent:
        # Choose one supported completed window for EVERY summary/method metric.
        # The chart keeps its wider history so its preceding comparison survives.
        from collections import defaultdict
        now = datetime.now(timezone.utc).astimezone(NZ_TZ)
        current = f"{now.year:04d}-{now.month:02d}"
        periods = _months_range(_shift_period(current, MONTH_WINDOW - 1), current)
        history = defaultdict(list)
        for r in all_dated_rows:
            if per := _period(r.sold_date):
                history[per].append(r)
        series = _month_series(history, periods, min_sales=MIN_MONTH_SALES)
        last_recorded = max(history, default="")
        supported = [p for p in series if p.month < current and p.month <= last_recorded and p.median_price is not None]
        period_end = supported[-1].window_end if supported else _shift_period(current, 1)
        period_start = supported[-1].window_start if supported else _shift_period(period_end, 2)
        rows = [r for r in all_dated_rows if period_start <= _period(r.sold_date) <= period_end]
        trend_rows = all_dated_rows
    prices = [r.sale_price for r in rows if r.sale_price]
    ppm2 = [r.sale_price / r.floor_area_m2 for r in rows if r.sale_price and r.floor_area_m2]
    days = [r.days_on_market for r in rows if r.days_on_market and r.days_on_market > 0]
    # Guarded like every other sale-vs-CV figure: a sale at 6% of its council
    # valuation is not a market transaction, and in a thin month it moves the
    # headline number on its own.
    svc = [r.sale_price / r.cv_numeric for r in rows
           if r.sale_price and r.cv_numeric
           and ARMS_LENGTH_LO <= r.sale_price / r.cv_numeric <= ARMS_LENGTH_HI]

    median_sold = _median(prices)
    effects: list[MarginalEffect] = []
    for key, room in (("bedroom", "beds"), ("bathroom", "baths")):
        # What a 3-bed sells for against what a 4-bed sells for. The regression
        # this replaces held floor area constant, so it answered "what if this
        # house were divided into more rooms" — a question nobody asked, whose
        # answer was minus $210,000 a bedroom.
        cell = _room_effect_by_cell(rows, room)
        # The guard that says "a bedroom is not a third of a house" lived in
        # _room_effect(), and when the method changed to this comparison nothing
        # called it any more. So a figure worth half the suburb's median printed
        # as fact: +$950k a bedroom and +$730k a bathroom on a $1.79M median,
        # where the ceiling is $626k. Above the bar something the comparison
        # cannot see — street, condition, a run of new builds — is riding on the
        # room count, and saying so is the honest answer.
        too_big = (cell.dollars is not None and median_sold
                   and abs(cell.dollars) > ROOM_MAX_SHARE * median_sold)
        d = None if too_big else _round_to(cell.dollars)
        eff = MarginalEffect(key=key, dollars=d, low=None, high=None,
                             n_sales=cell.n or None,
                             basis="cell" if d is not None else None,
                             note=("sales here are too varied to separate this "
                                   "from the house") if too_big else cell.note)
        if key == "bathroom" and days:
            # Same model, fitted on days-on-market instead of price. Only shown
            # when it clears the same significance bar the dollars do.
            dfit = _fit_rooms(rows, "days_on_market").get("baths")
            if dfit and dfit.dollars is not None:
                eff.days = round(dfit.dollars, 1)
        effects.append(eff)

    # ---- how the sale method performed ------------------------------------
    from collections import defaultdict
    buckets: dict[str, list[PropertySold]] = defaultdict(list)
    for r in rows:
        b = _method_bucket(r.sale_method) or "unknown"
        buckets[b].append(r)

    by_method: list[MethodResult] = []
    for m in ("auction", "negotiation", "tender", "deadline", "fixed", "unknown"):
        got = buckets.get(m) or []
        if not got:
            continue
        # Same arm's-length guard the property page applies. Without it a sale
        # at 6% of CV — a part share, a transfer between relatives, a bad record,
        # anything but a market transaction — counts as evidence about how a
        # method performs. With one tender sale in a suburb that single row IS
        # the median, and the panel reported tender at -93.4% vs CV and ranked
        # the methods on it.
        m_vs_cv = _median([r.sale_price / r.cv_numeric for r in got
                           if r.sale_price and r.cv_numeric
                           and ARMS_LENGTH_LO <= r.sale_price / r.cv_numeric <= ARMS_LENGTH_HI])
        by_method.append(MethodResult(
            method=m,
            sales=len(got),
            median_price=_median([r.sale_price for r in got if r.sale_price]),
            median_vs_cv=(m_vs_cv - 1.0) if m_vs_cv else None,
            median_days=_median([r.days_on_market for r in got
                                 if r.days_on_market and r.days_on_market > 0]),
            timing_sales=sum(bool(r.days_on_market and r.days_on_market > 0) for r in got),
            cv_sales=sum(bool(r.sale_price and r.cv_numeric and ARMS_LENGTH_LO <= r.sale_price / r.cv_numeric <= ARMS_LENGTH_HI) for r in got),
        ))

    auction_edge_pp = None
    method_note = None
    a = next((x for x in by_method if x.method == "auction"), None)
    n = next((x for x in by_method if x.method == "negotiation"), None)
    if a and n and a.sales >= MIN_METHOD_SALES and n.sales >= MIN_METHOD_SALES \
            and a.median_vs_cv is not None and n.median_vs_cv is not None:
        auction_edge_pp = (a.median_vs_cv - n.median_vs_cv) * 100
    else:
        have = [f"{x.sales} by {x.method}" for x in by_method if x.method in ("auction", "negotiation")]
        method_note = (f"not enough sales to compare ({', '.join(have)})" if have
                       else "no sale method recorded on these sales")

    # Which method actually does best here. Ranked on sale-vs-CV, not on price:
    # ranking on price would just crown whichever method the biggest houses use.
    judged = [x for x in by_method
              if x.method != 'unknown' and x.cv_sales >= MIN_METHOD_SALES and x.median_vs_cv is not None]
    judged.sort(key=lambda x: x.median_vs_cv, reverse=True)
    best_method = judged[0].method if len(judged) >= 2 else None
    best_edge_pp = ((judged[0].median_vs_cv - judged[1].median_vs_cv) * 100
                    if len(judged) >= 2 else None)
    if best_method is None and method_note is None:
        method_note = "not enough sales of any one method to judge"
    if len(judged) < 2:
        method_note = "Not enough recorded sales to compare at least two methods. Missing methods are not assumed."

    # ---- monthly series, so the direction of the market is visible ---------
    from collections import defaultdict
    by_month: dict[str, list] = defaultdict(list)
    for r in trend_rows:
        per = _period(r.sold_date)
        if per:
            by_month[per].append(r)

    now = datetime.now(timezone.utc).astimezone(NZ_TZ)
    current_month = f"{now.year:04d}-{now.month:02d}"
    latest_month = max(by_month) if by_month else None
    # The window ENDS THIS MONTH. Never later.
    #
    # It used to end at the later of "now" and the newest month in the data, so
    # that a quiet recent month showed as a genuine zero rather than vanishing —
    # a quiet month IS the signal when you are asking which way the market is
    # going. That half still holds, and taking "now" as the end keeps it.
    #
    # What it must not do is follow the data into the FUTURE. A sold file
    # carrying a date months ahead — a typo, a settlement date, a bad export —
    # stretched the window to that month, so the chart ran to "Dec 26 · part
    # month" in August and the three "most recent completed months" behind the
    # verdict were months that have not happened. A handful of stray rows then
    # decided whether the suburb read as improving or softening.
    window_end = current_month
    months = (_months_range(_shift_period(window_end, MONTH_WINDOW - 1), window_end)
              if by_month else [])
    # A pooled window still needs enough sales in it to be a median rather than
    # a coin toss. Six across three months is roughly two a month.
    monthly = _month_series(by_month, months, min_sales=MIN_MONTH_SALES)

    # Split the same series by bedroom count. A suburb's median is a mix — in
    # Remuera a 2-bed unit and a 5-bed villa are different markets that happen to
    # share a postcode, and the blended line moves when the MIX moves even if
    # neither market did. Asking "what is a 3-bed doing here" needs its own line.
    by_beds: list[BedSeries] = []
    beds_buckets: dict[int, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    beds_total: dict[int, int] = defaultdict(int)
    for per, got in by_month.items():
        for r in got:
            b = _bed_band(r.beds)
            if b is None:
                continue
            beds_buckets[b][per].append(r)
            beds_total[b] += 1
    for b in sorted(beds_buckets):
        by_beds.append(BedSeries(
            beds=b, label=_bed_label(b), sales=beds_total[b],
            points=_month_series(beds_buckets[b], months, min_sales=MIN_BED_MONTH_SALES),
        ))

    med_svc = _median(svc)
    # Delisting is not proof of a sale and cannot fill a sold-duration statistic.
    median_days = _median(days)
    return SuburbStats(
        suburb=name, active_listings=active_listings, median_asking=median_asking,
        sold_count=len(prices), median_sold=median_sold, median_ppm2=_median(ppm2),
        sales_this_month=len(by_month.get(current_month, [])),
        latest_month=latest_month, current_month=current_month, monthly=monthly,
        by_beds=by_beds,
        age_selling_times=age_selling_times(rows),
        median_days=median_days, sale_vs_cv=(med_svc - 1.0) if med_svc else None,
        effects=effects, by_method=by_method,
        auction_edge_pp=auction_edge_pp, best_method=best_method,
        best_edge_pp=best_edge_pp, method_note=method_note,
        from_year=lo_year, to_year=hi_year, years_available=years_available,
        analysis_window="recent" if recent else "year",
        period_start=period_start, period_end=period_end,
        timing_sales=len(days), cv_sales=len(svc), asking_count=len(asks) if fs_batch else 0,
        method_unknown_sales=sum(_method_bucket(r.sale_method) is None for r in rows),
    )


# ---- the list of suburbs there is anything to say about -----------------------
class SuburbOption(BaseModel):
    """One entry in the suburb picker."""
    suburb: str
    sold: int = 0            # sales in the live sold batch
    live: int = 0            # listings in the live for-sale batch


@router.get("/suburbs", response_model=list[SuburbOption])
def suburbs(region: str = "Auckland",
            dataset: str = Query("any", pattern="^(any|for_sale|sold)$"),
            district: str | None = None,
            db: Session = Depends(get_db)) -> list[SuburbOption]:
    """Every suburb the live batches actually cover, with its counts.

    The picker was a free-text box backed by type-ahead, which meant a typo, a
    spelling the feed does not use ("Mt Eden" for "Mount Eden"), or a real suburb
    that simply is not in this region's batch all produced the same thing: an
    empty panel with no explanation. A list built from the data cannot be typed
    wrong, and it doubles as the answer to "what is in here".

    Sold and live counts come back with each name so the picker can show how much
    there is to look at, and sort by it.
    """
    # Keyed case- and space-insensitively: the scraped values are not clean, and
    # "Remuera", "Remuera " and "REMUERA" listed as three options is both wrong
    # and unusable. The label shown is the spelling that appears on the most
    # listings, so the picker reads the way the data mostly reads.
    counts: dict[str, dict] = {}
    for kind, model, field in (("sold", PropertySold, "sold"),
                               ("for_sale", PropertyForSale, "live")):
        # Scope to what the calling screen can actually show. The sold archive
        # covers far more suburbs than any one week of listings, so a merged list
        # offers the properties page dozens of suburbs with nothing live in them
        # — pick one and the page goes blank, which reads as a broken filter.
        # The trends panel wants the merged list, because it reads sold data.
        if dataset != "any" and dataset != kind:
            continue
        # SOLD counts come from every live batch, not just the newest one.
        #
        # Sold history accumulates — each upload is a delivery, not the dataset —
        # so counting one batch reported a slice of the suburb as the suburb.
        # On screen that put "Mount Eden — 111 sold" in the picker beside a panel
        # reading "231 sold in 2026" and a room figure fitted on 143 sales: three
        # numbers for one thing, none of them agreeing, on the same page.
        # For-sale is different and stays on the active batch: that one IS a
        # weekly snapshot, and "live" means live now.
        if kind == "sold":
            batch_ids = _public_sold_batches(db, region)
            batch_id = batch_ids[0] if batch_ids else None
        else:
            batch_ids = [bid] if (bid := _active_batch(db, kind, region)) else []
            batch_id = batch_ids[0] if batch_ids else None
        if not batch_ids:
            continue
        q = (db.query(model.suburb, func.count(model.id))
             .filter(model.import_batch_id.in_(batch_ids)))
        # Narrow to the district in play. Choosing a district and then a suburb
        # outside it is two filters that cannot both be satisfied, and the screen
        # goes blank with nothing to say the two disagree. Offering only the
        # suburbs inside the chosen district makes that combination impossible to
        # build in the first place.
        if district:
            q = q.filter(model.district.in_(
                _area_values(db, model, batch_ids, "district", district)))
        if model is PropertyForSale:
            q = _hide_bad_data(q)
        for name, n in q.group_by(model.suburb).all():
            from suburbs import canonical_suburb
            clean = canonical_suburb(name or "")
            if not clean:
                continue
            key = clean.lower()
            e = counts.setdefault(key, {"sold": 0, "live": 0, "labels": {}})
            e[field] = e.get(field, 0) + int(n)
            e["labels"][clean] = e["labels"].get(clean, 0) + int(n)
    out = []
    for e in counts.values():
        label = max(e["labels"].items(), key=lambda kv: kv[1])[0]
        out.append(SuburbOption(suburb=label, sold=e["sold"], live=e["live"]))
    return sorted(out, key=lambda o: o.suburb.lower())


# ---- the zones a developer works in --------------------------------------------
class ZoneOption(BaseModel):
    """One entry in the zoning picker."""
    zoning: str
    live: int = 0                # listings in this zone right now
    can_subdivide: int = 0       # of those, sites that can take another lot


@router.get("/zones", response_model=list[ZoneOption])
def zones(region: str = "Auckland",
          db: Session = Depends(get_db)) -> list[ZoneOption]:
    """Every zone the live batch actually covers, with how much is in it.

    Built from the data rather than from the zone table, for the same reason the
    suburb picker is: a list you cannot type wrong, which doubles as the answer
    to "what is in here". Ordered by how many sites in the zone can take another
    lot, because that is what somebody opening this list is looking for.
    """
    batch_id = _active_batch(db, "for_sale", region)
    if batch_id is None:
        return []
    rows = (db.query(PropertyForSale.zoning,
                     func.count(PropertyForSale.id),
                     func.sum(func.cast(PropertyForSale.can_subdivide, Integer)))
            .filter(PropertyForSale.import_batch_id == batch_id,
                    PropertyForSale.zoning.isnot(None),
                    PropertyForSale.zoning != "")
            .group_by(PropertyForSale.zoning).all())
    out = [ZoneOption(zoning=z, live=int(n or 0), can_subdivide=int(c or 0))
           for z, n, c in rows]
    out.sort(key=lambda o: (-o.can_subdivide, -o.live, o.zoning))
    return out


# ---- type-ahead search suggestions --------------------------------------------
class Suggestion(BaseModel):
    kind: str            # "suburb" | "address"
    label: str
    sub: str | None = None   # e.g. the suburb under an address
    id: int | None = None    # for addresses → /property/{id}


@router.get("/suggest", response_model=list[Suggestion])
def suggest(q: str = Query(""), region: str = "Auckland",
            limit: int = Query(8, ge=1, le=20), db: Session = Depends(get_db)) -> list[Suggestion]:
    """Live suggestions for the top-bar search: matching suburbs first, then
    live for-sale addresses (held / fake listings excluded via _hide_bad_data)."""
    term = q.strip()
    if len(term) < 2:
        return []
    like = f"%{term}%"
    batch_id = _active_batch(db, "for_sale", region)
    if not batch_id:
        return []
    out: list[Suggestion] = []
    # Suburbs (distinct) — a broad "show me the whole suburb" jump.
    subs = (db.query(PropertyForSale.suburb)
            .filter(PropertyForSale.import_batch_id == batch_id,
                    PropertyForSale.suburb.ilike(like))
            .distinct().order_by(PropertyForSale.suburb).limit(4).all())
    for (s,) in subs:
        if s:
            out.append(Suggestion(kind="suburb", label=s))
    # Addresses — only live, publishable listings.
    addrs = (_hide_bad_data(
                db.query(PropertyForSale)
                  .filter(PropertyForSale.import_batch_id == batch_id,
                          PropertyForSale.address.ilike(like)))
             .order_by(PropertyForSale.address).limit(limit).all())
    for p in addrs:
        out.append(Suggestion(kind="address", label=p.address or "", sub=p.suburb, id=p.id))
    return out[:limit + 4]


@router.get("/export.xlsx")
def export_for_sale_xlsx(
    region: str = "Auckland",
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """The live data as a workbook, with the checks already run.

    A CSV of nine thousand rows is not an audit, it is nine thousand rows. This
    leads with a sheet of checks — each one a question, the answer beside it,
    and what the answer should look like — because every fault this system has
    shipped was visible in the data at the time and nobody could see it.

    Includes rows a customer CANNOT see, with a column saying why. Those are
    where a fault hides: held back at review, advertisement gone, a price the
    scraper invented. Filter on that column in Excel for either set.
    """
    from fastapi.responses import Response

    from audit_export import build

    data = build(db, region, batch_id=_active_batch(db, "for_sale", region),
                 preview=_PREVIEW.get())
    stamp = datetime.now(timezone.utc).strftime("%d-%m-%Y")
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f'attachment; filename="apex_live_data_{stamp}.xlsx"'},
    )


# ---------- For-sale list ----------
@router.get("/export.csv")
def export_for_sale_csv(
    region: str = "Auckland",
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """The live data as a CSV — the same rows and the same columns as the
    workbook, in the format a spreadsheet opens without thinking about it.

    THE COLUMNS COME FROM ONE PLACE. This export used to keep its own list, so
    the CSV and the workbook described the same batch with different fields and
    different headings, and adding a column to one silently left the other
    behind. They share audit_export.COLUMNS now, which is also what decides the
    order, so the two can no longer drift.

    Includes the listings a customer CANNOT see, with a column saying whether
    each row is visible and one saying why not — held at review, advertisement
    confirmed gone, a price the scraper invented. Filter on it in Excel and you
    have either set.
    """
    import csv
    import io

    from fastapi.responses import StreamingResponse

    from audit_export import COLUMNS, _aware, _visible_reason

    batch_id = _active_batch(db, "for_sale", region)
    if batch_id is None:
        return StreamingResponse(iter([""]), media_type="text/csv")

    def row_stream():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([h for h, _ in COLUMNS])
        yield buf.getvalue()
        buf.seek(0); buf.truncate(0)

        page_size, offset = 1000, 0
        while True:
            page = (db.query(PropertyForSale)
                    .filter(PropertyForSale.import_batch_id == batch_id)
                    .order_by(PropertyForSale.id.asc())
                    .offset(offset).limit(page_size).all())
            if not page:
                break
            for p in page:
                why = _visible_reason(p)
                p._why_hidden = why or ""
                p._visible = why is None
                line = []
                for _, attr in COLUMNS:
                    v = getattr(p, attr, None)
                    if isinstance(v, datetime):
                        v = _aware(v).strftime("%d/%m/%Y")
                    elif attr == "_visible":
                        v = "yes" if v else "NO"
                    elif isinstance(v, bool):
                        v = "yes" if v else ""
                    line.append("" if v is None else v)
                writer.writerow(line)
            yield buf.getvalue()
            buf.seek(0); buf.truncate(0)
            offset += page_size

    stamp = datetime.now(timezone.utc).strftime("%d-%m-%Y")
    return StreamingResponse(
        row_stream(),
        media_type="text/csv",
        headers={"Content-Disposition":
                 f'attachment; filename="apex_live_data_{stamp}.csv"'},
    )


# Property types that legitimately carry no building (bare land) — a missing floor
# area is expected. Any OTHER type with no floor area is an incomplete/bad record.
_SECTION_TYPES = ("建地", "乡村住宅建地", "土地", "地皮", "Section", "Vacant land", "Land")


# Placeholder ("fake") asking: the scraper copied the CV (asking == CV to the
# dollar) or the last sale (asking == last-sold, exact) into the price. Not a real
# list price, so the listing is fake and must never reach the feed — even if the
# pre-publish hold pass didn't run. Mirrors release._asking_is_placeholder /
# pipeline.asking_is_placeholder.
def _is_placeholder_asking():
    """A price the scraper invented rather than a vendor named.

    Never applied to a price we derived ourselves: asking_basis records where
    the number came from, so guessing at its provenance on top of that is both
    unnecessary and wrong. It matters because the carried-forward figure is
    rounded to the nearest $10,000 and lands on a round council valuation often
    enough to hide exactly the listings the carry-forward exists to rescue.
    """
    ask = PropertyForSale.asking_price
    cv = PropertyForSale.cv_numeric
    ls = PropertyForSale.valuation_last_sold_value
    ours = PropertyForSale.asking_basis
    derived = and_(ours.isnot(None), ours != ADVERTISED_BASIS)
    return and_(
        not_(derived),
        or_(
            and_(ask.isnot(None), cv.isnot(None), func.abs(ask - cv) < 0.005 * cv),
            and_(ask.isnot(None), ls.isnot(None), func.abs(ask - ls) < 1.0),
        ),
    )


def _hide_bad_data(q):
    """Hide rows that shouldn't be live: dwelling-type listings missing a floor
    area (incomplete data; bare-land/section types are kept), any row HELD back
    during the pre-publish review, any placeholder-asking ("fake") listing whose
    price was guessed off the CV or last sale, and any row claiming a margin
    above the believable ceiling — belt-and-suspenders so a fake listing can
    never surface even if it wasn't held.

    The margin ceiling is here as well as in the publish gate for two reasons:
    batches published before that gate existed are still live and still carry
    those rows, and the hero card on the deal page picks the single largest
    margin in the batch — so without it the most broken row in the data is the
    headline. (+206.70%, +2,296.9%: every one a council record that valued the
    land and not the house.)"""
    return q.filter(
        PropertyForSale.is_held.is_(False),
        # The advertisement is gone. Whatever happened to it — sold, withdrawn,
        # relisted elsewhere — sending somebody from our site to a page that is
        # not there is the one outcome we can definitely avoid, so the row comes
        # off every list the moment a check confirms the link is dead. Set by
        # portals/delisted.py and cleared by it the moment the link answers
        # again, so a portal's bad afternoon costs a listing one day, not its
        # place in the product.
        PropertyForSale.link_dead_at.is_(None),
        # The house is in the sold file with a sale newer than the listing.
        # Stronger evidence than a dead link and it arrives for the houses the
        # link check can never catch — a portal leaves a sold page up with a
        # banner on it, answering 200 for ever. Set by sold_sweep.py.
        PropertyForSale.sold_seen_at.is_(None),
        not_(_is_placeholder_asking()),
        or_(PropertyForSale.margin.is_(None),
            PropertyForSale.margin <= MARGIN_MAX_PCT),
        or_(
            PropertyForSale.floor_area_m2.isnot(None),
            PropertyForSale.property_type.in_(_SECTION_TYPES),
        ),
    )


def _public_sold_batches(db: Session, region: str) -> list[int]:
    return approved_sold_batch_ids(db, region)


def live_sold_batch_ids(db: Session, region: str) -> list[int]:
    # Preview mode is set only by the admin-authenticated router dependency.
    return (private_sold_batch_ids(db, region) if _PREVIEW.get()
            else approved_sold_batch_ids(db, region))


def _area_values(db: Session, model, batch_id: int | list[int], column: str, name: str) -> list[str]:
    """Every stored spelling of an area name that means the one asked for.

    Suburb and district are matched exactly, and the scraped values are not
    always clean: "Remuera " with a trailing space is a different string from
    "Remuera" to a database, so an exact filter returns nothing and the screen
    goes blank with no error. The suburb dropdown is built from TRIMMED names —
    it has to be, or the same suburb appears twice — so every one of its options
    could miss the rows it was built from.

    That is what happened. District kept working only because its list is
    hard-coded to the raw stored strings, which is luck rather than design.

    Resolving the name against the values actually present costs one cheap
    DISTINCT and keeps the comparison an indexed equality, rather than wrapping
    the column in trim()/lower() — which defeats the index and, for trim(), is
    not spelled the same on every database.
    """
    from suburbs import canonical_suburb
    want = canonical_suburb(name or "").lower() if column == "suburb" else (name or "").strip().lower()
    if not want:
        return []
    col = getattr(model, column)
    batch_ids = batch_id if isinstance(batch_id, list) else [batch_id]
    try:
        rows = [v for (v,) in db.query(col)
                .filter(model.import_batch_id.in_(batch_ids)).distinct().all() if v]
    except Exception:
        return [name]

    hits = [v for v in rows if (canonical_suburb(v).lower() if column == "suburb" else v.strip().lower()) == want]
    if hits:
        return hits

    # Still nothing. The two feeds may not spell an area the same way: a sold
    # archive that says "Remuera" against listings that say "Remuera, Auckland"
    # is one suburb written two ways, and an exact comparison calls them
    # different places. The picker is built from one vocabulary and the filter
    # runs against the other, so EVERY option matches nothing — which is not an
    # empty result, it is a control that appears dead.
    #
    # Compare only the part before the first comma, which is the suburb itself
    # with any region qualifier removed. Deliberately a FALLBACK: it can never
    # widen a filter that already matched, and it cannot confuse two suburbs,
    # because "Mount Eden" and "Mount Albert" still differ once the qualifier is
    # gone.
    head = want.split(",")[0].strip()
    hits = [v for v in rows if v.split(",")[0].strip().lower() == head]
    if hits:
        log.info("area %r matched %d stored value(s) only after dropping the "
                 "region qualifier — the feeds spell this differently", name, len(hits))
        return hits

    # Nothing matched at all — pass the original through so the filter still
    # excludes everything, rather than silently becoming "no filter".
    return [name]


def _filtered_query(
    db: Session,
    batch_id: int,
    *,
    suburb=None, type=None, category=None, underpriced=None,
    cashflow_positive=None, subdividable=None, min_margin=None, min_comps=None,
    max_breakeven_deposit=None, min_score=None, min_price=None, max_price=None,
    min_beds=None, district=None, search=None, zoning=None,
    vendor=None, exclude_leaky=None,
):
    """The shared filter chain for the listing list and its summary tiles.

    Kept in one place so the stat tiles above a deal-finder page can never
    describe a different population than the rows underneath them.
    """
    q = db.query(PropertyForSale).filter(PropertyForSale.import_batch_id == batch_id)
    q = _hide_bad_data(q)
    if suburb:
        q = q.filter(PropertyForSale.suburb.in_(
            _area_values(db, PropertyForSale, batch_id, "suburb", suburb)))
    if type:
        q = q.filter(PropertyForSale.property_type == type)
    if category and category in CATEGORY_MAP:
        wanted = CATEGORY_MAP[category]
        raw_types = [
            t for (t,) in db.query(PropertyForSale.property_type)
            .filter(PropertyForSale.import_batch_id == batch_id)
            .distinct().all() if t
        ]
        matching = [t for t in raw_types if canonical_type(t) in wanted]
        q = q.filter(PropertyForSale.property_type.in_(matching or ["__none__"]))
    if underpriced is not None:
        q = q.filter(PropertyForSale.is_underpriced.is_(underpriced))
    if cashflow_positive is not None:
        q = q.filter(PropertyForSale.is_cashflow_positive.is_(cashflow_positive))
    if subdividable is not None:
        # FEASIBILITY, not profitability. Finding development land is what this
        # product is for, and a 1,200 m2 freehold site in Mixed Housing Urban is
        # development land whether or not a vendor has named a price — four in
        # five have not. Filtering on the profit flag hid every one of them from
        # the people specifically looking for them.
        #
        # Worth subdividing is still its own answer: is_subdividable drives the
        # buy score and the deal badge, and subdivision_profit is right there to
        # sort on. What a developer decides is theirs to decide; what they
        # cannot do is judge a site we never showed them.
        q = q.filter(PropertyForSale.can_subdivide.is_(subdividable))
    if zoning:
        # Exact zone names, any of several — a developer works in the zones they
        # know, and "Mixed Housing Urban or Suburban" is one search, not two.
        wanted = [z.strip() for z in str(zoning).split(",") if z.strip()]
        if wanted:
            q = q.filter(PropertyForSale.zoning.in_(
                [v for w in wanted
                 for v in _area_values(db, PropertyForSale, batch_id, "zoning", w)]))
    if min_margin is not None:
        q = q.filter(PropertyForSale.margin.isnot(None),
                     PropertyForSale.margin >= min_margin)
    if min_comps is not None:
        q = q.filter(PropertyForSale.comps_used.isnot(None),
                     PropertyForSale.comps_used >= min_comps)
    if max_breakeven_deposit is not None:
        q = q.filter(PropertyForSale.breakeven_deposit_pct.isnot(None),
                     PropertyForSale.breakeven_deposit_pct <= max_breakeven_deposit)
    if min_score is not None:
        q = q.filter(PropertyForSale.opportunity_score_pct >= min_score)
    if min_price is not None:
        q = q.filter(BUDGET_PRICE >= min_price)
    if max_price is not None:
        q = q.filter(BUDGET_PRICE <= max_price)
    if min_beds is not None:
        q = q.filter(PropertyForSale.beds.isnot(None), PropertyForSale.beds >= min_beds)
    if district:
        q = q.filter(PropertyForSale.district.in_(
            _area_values(db, PropertyForSale, batch_id, "district", district)))
    if search:
        like = f"%{search}%"
        q = q.filter(or_(PropertyForSale.address.ilike(like), PropertyForSale.suburb.ilike(like)))
    if vendor:
        import vendor_signals as _vs
        pred = _vs.sql_filter(PropertyForSale, vendor)
        if pred is not None:
            q = q.filter(pred)
    if exclude_leaky:
        import vendor_signals as _vs
        q = q.filter(_vs.sql_not_leaky(PropertyForSale))

    return q


# What a deal list can be ordered by. ONE definition, used by the row list, by
# the summary that picks the headline card, and by the validation on both — so
# a page cannot be sorted on an axis the hero card has never heard of, which is
# exactly how the subdividable page came to be headed by its biggest
# underpricing while the rows underneath were ordered by subdivision profit.
SORTABLE = ("opportunity_score_pct|asking_price|market_value|fair_value|"
            "buy_price|cash_on_cash|breakeven_deposit_pct|max_addl_lots|"
            "best_net_gain|subdivision_profit|predicted_days|days_on_market|"
            "address|margin|margin_dollars")
_SORT_PATTERN = f"^({SORTABLE})$"


# The furthest anyone can page. There is a floor on `page` and there was no
# ceiling, so a number typed into the address bar went straight through
# validation and became an OFFSET: page=999999999999999999999 multiplied by the
# page size overflows what the database can hold, and the endpoint answers 500.
# Postgres rejects an out-of-range bigint offset exactly as SQLite does, so this
# is a public URL that returns a server error to anyone who edits a digit.
#
# 10,000 pages at the maximum page size is five million listings — past any
# batch this will ever hold, and small enough that the offset stays ordinary.
MAX_PAGE = 10_000


def _sort_expression(order_by: str):
    """The column a deal list is ordered by.

    "margin_dollars" is the dollar gap (fair value − asking) and is computed on
    the fly; everything else is a real column.
    """
    if order_by == "margin_dollars":
        return case((PropertyForSale.margin.isnot(None),
                     PropertyForSale.fair_value - PropertyForSale.asking_price),
                    else_=None)
    return getattr(PropertyForSale, order_by)


class ForSaleSummary(BaseModel):
    """Headline tiles for a deal-finder page — same filters as the row list."""
    total: int
    median_margin: float | None
    median_margin_dollars: float | None
    median_lots: float | None
    top_id: int | None


@router.get("/summary", response_model=ForSaleSummary)
def summarise_for_sale(
    region: str = "Auckland",
    suburb: str | None = None,
    type: str | None = None,
    category: str | None = None,
    underpriced: bool | None = None,
    cashflow_positive: bool | None = None,
    subdividable: bool | None = None,
    min_margin: float | None = Query(None, ge=0, le=1),
    min_comps: int | None = Query(None, ge=0, le=100),
    max_breakeven_deposit: float | None = Query(None, ge=0, le=1),
    min_score: float | None = Query(None, ge=0, le=100),
    min_price: float | None = None,
    max_price: float | None = None,
    min_beds: int | None = Query(None, ge=0, le=20),
    district: str | None = None,
    search: str | None = None,
    order_by: str = Query("margin", pattern=_SORT_PATTERN),
    db: Session = Depends(get_db),
) -> ForSaleSummary:
    batch_id = _active_batch(db, "for_sale", region)
    if batch_id is None:
        return ForSaleSummary(total=0, median_margin=None, median_margin_dollars=None,
                              median_lots=None, top_id=None)

    q = _filtered_query(
        db, batch_id,
        suburb=suburb, type=type, category=category, underpriced=underpriced,
        cashflow_positive=cashflow_positive, subdividable=subdividable,
        min_margin=min_margin, min_comps=min_comps,
        max_breakeven_deposit=max_breakeven_deposit, min_score=min_score,
        min_price=min_price, max_price=max_price,
        min_beds=min_beds, district=district, search=search,
    )
    rows = q.with_entities(
        PropertyForSale.id, PropertyForSale.margin,
        PropertyForSale.fair_value, PropertyForSale.asking_price,
        PropertyForSale.max_addl_lots,
    ).all()
    if not rows:
        return ForSaleSummary(total=0, median_margin=None, median_margin_dollars=None,
                              median_lots=None, top_id=None)

    def _median(vals):
        vals = sorted(v for v in vals if v is not None)
        if not vals:
            return None
        mid = len(vals) // 2
        return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2

    margins = [r.margin for r in rows]
    dollars = [r.fair_value - r.asking_price for r in rows
               if r.margin is not None and r.fair_value is not None and r.asking_price is not None]
    lots = [r.max_addl_lots for r in rows]

    # The hero card shows the single sharpest deal, on the SAME axis the list
    # below it is sorted by — the same expression, from the same function, so
    # the two cannot drift apart.
    #
    # They had. This was a two-case guess: max_addl_lots, or else margin. The
    # subdividable page sorts by best_net_gain, which is neither, so it fell
    # through to margin — and the headline card on that page was the biggest
    # UNDERPRICING in the list rather than the biggest subdivision profit, with
    # the rows underneath ordered by something else entirely. The top of the
    # page disagreed with the page.
    top_row = (q.with_entities(PropertyForSale.id)
               .order_by(desc(_sort_expression(order_by)).nullslast())
               .first())
    top = top_row[0] if top_row else None

    return ForSaleSummary(
        total=len(rows),
        median_margin=_median(margins),
        median_margin_dollars=_median(dollars),
        median_lots=_median(lots),
        top_id=top,
    )


@router.get("", response_model=ForSaleList)
def list_for_sale(
    region: str = "Auckland",
    suburb: str | None = None,
    type: str | None = None,
    category: str | None = None,
    underpriced: bool | None = None,
    cashflow_positive: bool | None = None,
    subdividable: bool | None = None,
    min_margin: float | None = Query(
        None, ge=0, le=1,
        description="Only listings with at least this margin, e.g. 0.15"),
    min_comps: int | None = Query(
        None, ge=0, le=100,
        description="Only listings backed by at least this many sold comps"),
    max_breakeven_deposit: float | None = Query(
        None, ge=0, le=1,
        description="Only listings that break even at or below this deposit fraction"),
    min_score: float | None = Query(None, ge=0, le=100),
    min_price: float | None = None,
    max_price: float | None = None,
    min_beds: int | None = Query(None, ge=0, le=20),
    district: str | None = None,
    search: str | None = None,
    zoning: str | None = Query(
        None,
        description="One or more exact zone names, comma separated — "
                    "e.g. 'Residential - Mixed Housing Urban Zone'"),
    vendor: str | None = Query(
        None,
        description="Vendor/negotiation signal: motivated, mortgagee, urgent, "
                    "present_all_offers, estate, price_cut, stale, negotiation"),
    exclude_leaky: bool | None = Query(
        None, description="Drop listings whose wording flags a leaky-home risk"),
    order_by: str = Query("opportunity_score_pct", pattern=_SORT_PATTERN),
    order_dir: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
) -> ForSaleList:
    batch_id = _active_batch(db, "for_sale", region)
    if batch_id is None:
        return ForSaleList(total=0, page=page, page_size=page_size, rows=[])

    q = _filtered_query(
        db, batch_id,
        suburb=suburb, type=type, category=category, underpriced=underpriced,
        cashflow_positive=cashflow_positive, subdividable=subdividable,
        min_margin=min_margin, min_comps=min_comps,
        max_breakeven_deposit=max_breakeven_deposit, min_score=min_score,
        min_price=min_price, max_price=max_price,
        min_beds=min_beds, district=district, search=search, zoning=zoning,
        vendor=vendor, exclude_leaky=exclude_leaky,
    )
    total = q.count()
    sort_col = _sort_expression(order_by)
    sort_col = desc(sort_col) if order_dir == "desc" else sort_col.asc()
    # Push NULLs to the end either way so empty values don't dominate the top.
    rows = q.order_by(sort_col.nullslast()).offset((page - 1) * page_size).limit(page_size).all()
    from asking_history import attach
    attach(db, rows)
    return ForSaleList(total=total, page=page, page_size=page_size, rows=rows)


class MapPoint(BaseModel):
    id: int
    lat: float
    lng: float
    address: str | None = None
    suburb: str | None = None
    price: float | None = None        # asking (for-sale) or sale price (sold)
    # How it is being sold, when there is no price to show. A pin that says
    # "Asking: —" claims we do not know; one that says "Auction" is the truth
    # about the listing and the reason there is no number beside it.
    listing_type: str | None = None   # for-sale only: auction | tender | negotiation | fixed
    est: float | None = None          # Ollie estimate — for-sale only
    score: float | None = None        # buy score — for-sale only
    beds: int | None = None
    underpriced: bool = False
    subdividable: bool = False
    sold_date: str | None = None      # sold only


class MapResponse(BaseModel):
    dataset: str
    count: int
    points: list[MapPoint]


@router.get("/map", response_model=MapResponse)
def map_points(
    dataset: str = Query("for_sale", pattern="^(for_sale|sold)$"),
    region: str = "Auckland",
    suburb: str | None = None,
    category: str | None = None,
    underpriced: bool | None = None,
    subdividable: bool | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
    min_beds: int | None = Query(None, ge=0, le=20),
    district: str | None = None,
    search: str | None = None,
    sold_months: int | None = Query(SOLD_MAP_MONTHS, ge=0, le=120),
    limit: int = Query(20000, ge=1, le=30000),
    db: Session = Depends(get_db),
    ptype: str | None = Query(None, max_length=32),
) -> MapResponse:
    """Geocoded points for the map view. Honours the same area/beds/budget/deal
    filters as the list, so the map and the table describe the same population.
    `dataset=sold` plots recent sales in the area instead of live listings.

    `sold_months` bounds how far back those sales reach — six by default. Every
    sale a suburb has ever recorded is 2,950 dots on one map, which is not a
    picture of a market, it is a texture. Ignored for dataset=for_sale, where
    every point is live by definition. Pass a bigger number for a longer view;
    the frontend offers 3 / 6 / 12 / 24 / all.""" 
    want = ptype.strip().lower() if isinstance(ptype, str) and ptype.strip() else None
    P = PropertyForSale
    if dataset == "sold":
        # Every live sold batch, like every other reader of sold data. Pinned to
        # the newest one, the map showed a slice: "Sold sale · 111" in the legend
        # beside a panel counting 231 sales in the same suburb.
        sold_ids = _public_sold_batches(db, region)
        batch_id = sold_ids[0] if sold_ids else None
        if not sold_ids:
            return MapResponse(dataset=dataset, count=0, points=[])
        S = PropertySold
        q = db.query(
            S.id, S.latitude, S.longitude, S.address, S.suburb,
            S.sale_price, S.beds, S.sold_date,
        ).filter(
            S.import_batch_id.in_(sold_ids),
            # NZ bounding box — drops the handful of rows with a broken geocode
            # (0,0, swapped, or a stray northern-hemisphere coord) that would
            # otherwise scatter pins across Europe/India and force a world zoom.
            S.latitude.between(-47.5, -34.0), S.longitude.between(166.0, 179.5),
        )
        if want:
            values = [v for (v,) in db.query(S.property_type).filter(S.import_batch_id.in_(sold_ids)).distinct()
                      if canonical_type(v).lower() == want]
            q = q.filter(S.property_type.in_(values))
        if suburb:
            q = q.filter(S.suburb.in_(_area_values(db, S, sold_ids, "suburb", suburb)))
        if district:
            q = q.filter(S.district.in_(_area_values(db, S, sold_ids, "district", district)))
        if min_beds is not None:
            q = q.filter(S.beds.isnot(None), S.beds >= min_beds)
        if min_price is not None:
            q = q.filter(S.sale_price >= min_price)
        if max_price is not None:
            q = q.filter(S.sale_price <= max_price)
        if search:
            like = f"%{search}%"
            q = q.filter(or_(S.address.ilike(like), S.suburb.ilike(like)))

        # Recency window. sold_date is a STRING and the feed carries two formats
        # ("5/14/2026" and "2026-05-14"), so the exact test has to be done in
        # Python by sold_year_month. What CAN be done in SQL is the year: it
        # appears verbatim in both formats, so a LIKE on the two or three years
        # the window spans cuts a region-wide query down before it is fetched,
        # and the precise month filter then runs over a small set.
        # Three cases, and they are genuinely different:
        #   an int          -> that many months
        #   None            -> no window, every sale on record (direct callers)
        #   anything else   -> an unpassed Query(6) default, so use the default
        #
        # isinstance rather than truthiness, because called directly as a
        # function the unpassed default arrives as the Query OBJECT, which is
        # truthy and then fails the first time it meets arithmetic. This
        # codebase has been bitten by exactly that on `limit` already.
        if isinstance(sold_months, int):
            window = sold_months
        elif sold_months is None:
            window = None
        else:
            window = SOLD_MAP_MONTHS
        wanted = _recent_months(window) if window else None
        if wanted:
            years = {m[:4] for m in wanted}
            q = q.filter(or_(*[S.sold_date.like(f"%{y}%") for y in sorted(years)]))
        rows = q.limit(limit).all()
        if wanted:
            rows = [r for r in rows if _in_months(r.sold_date, wanted)]
        points = [
            MapPoint(id=r.id, lat=r.latitude, lng=r.longitude, address=r.address,
                     suburb=r.suburb, price=r.sale_price, beds=r.beds,
                     sold_date=str(r.sold_date) if r.sold_date else None)
            for r in rows
        ]
        return MapResponse(dataset=dataset, count=len(points), points=points)

    # for-sale — reuse the shared filter chain, then keep only geocoded rows
    batch_id = _active_batch(db, "for_sale", region)
    if batch_id is None:
        return MapResponse(dataset=dataset, count=0, points=[])
    q = _filtered_query(
        db, batch_id,
        suburb=suburb, category=category, underpriced=underpriced,
        subdividable=subdividable, min_price=min_price, max_price=max_price,
        min_beds=min_beds, district=district, search=search,
    ).filter(
        # NZ bounding box — see the sold branch; drops broken geocodes.
        P.latitude.between(-47.5, -34.0), P.longitude.between(166.0, 179.5),
    ).with_entities(
        P.id, P.latitude, P.longitude, P.address, P.suburb, P.asking_price,
        P.listing_type,
        P.fair_value, P.market_value, P.opportunity_score_pct, P.beds,
        P.is_underpriced, P.is_subdividable,
    )
    if want:
        values = [v for (v,) in db.query(P.property_type).filter(P.import_batch_id == batch_id).distinct()
                  if canonical_type(v).lower() == want]
        q = q.filter(P.property_type.in_(values))
    rows = q.limit(limit).all()
    points = [
        MapPoint(
            id=r.id, lat=r.latitude, lng=r.longitude, address=r.address,
            suburb=r.suburb, price=r.asking_price, listing_type=r.listing_type,
            est=r.fair_value if r.fair_value is not None else r.market_value,
            score=r.opportunity_score_pct, beds=r.beds,
            underpriced=bool(r.is_underpriced), subdividable=bool(r.is_subdividable),
        )
        for r in rows
    ]
    return MapResponse(dataset=dataset, count=len(points), points=points)


class PvDiscrepancy(BaseModel):
    field: str
    ours: float | str | None = None
    theirs: float | str | None = None
    severity: str


class PvGap(BaseModel):
    field: str
    theirs: float | str | None = None


class ExternalEstimates(BaseModel):
    homes_valuation: float | None = None
    homes_valuation_low: float | None = None
    homes_valuation_high: float | None = None
    homes_cv: float | None = None
    homes_url: str | None = None
    # realestate.co.nz — slot reserved; null until a source is wired in.
    realestate_valuation: float | None = None
    realestate_valuation_low: float | None = None
    realestate_valuation_high: float | None = None
    realestate_url: str | None = None
    # propertyvalue.co.nz (CoreLogic): AVM range + council CV + zoning, plus a
    # verification cross-check of our attributes against theirs.
    pv_estimate_low: float | None = None
    pv_estimate_high: float | None = None
    pv_estimate_mid: float | None = None
    pv_cv: float | None = None
    pv_zoning: str | None = None
    pv_url: str | None = None
    pv_last_sale_price: float | None = None
    pv_last_sale_date: str | None = None
    pv_discrepancies: list[PvDiscrepancy] = []
    pv_gaps: list[PvGap] = []      # fields CoreLogic has that we're missing


_HOMES_TTL = timedelta(days=14)   # re-check a property at most every fortnight


@router.get("/{property_id}/external-estimates", response_model=ExternalEstimates)
def external_estimates(property_id: int, db: Session = Depends(get_db)) -> ExternalEstimates:
    """Third-party estimates for the Compare-estimates panel, fetched on demand
    the way an agent would — search the address, open the listing, read the
    figure — then cached per property so it isn't re-fetched on every view.
    Currently: homes.co.nz. Best-effort: a miss returns nulls, never an error."""
    p = db.get(PropertyForSale, property_id)
    if not p:
        raise HTTPException(status_code=404, detail="Not found")

    now = datetime.now(timezone.utc)

    def _fresh(stamp, ttl: timedelta) -> bool:
        """Was this checked within `ttl`? Works whatever the driver hands back.

        The column is DateTime(timezone=True), and what comes out of it depends
        on the database: Postgres returns an aware datetime, SQLite a naive one.
        Subtracting a naive from an aware raises TypeError, so this endpoint
        500'd on every property that had ever been checked — everywhere except
        production, which is the worst place for a bug to hide. A stored stamp
        is always UTC, so a naive one is simply told so.
        """
        if not stamp:
            return False
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return now - stamp < ttl

    # Full address (street + suburb) makes the search resolve to the right page.
    query_addr = ", ".join(x for x in (p.address, p.suburb, "Auckland") if x)

    # --- homes.co.nz -------------------------------------------------------------
    # Cache a hit for a fortnight; re-check a miss (e.g. search throttled) in 12h.
    ttl = _HOMES_TTL if p.homes_valuation is not None else timedelta(hours=12)
    if p.address and not _fresh(p.homes_checked_at, ttl):
        est = homes_estimate(query_addr)    # sync fetch; endpoint runs in a threadpool
        if est:
            p.homes_valuation = est.get("value")
            p.homes_valuation_low = est.get("low")
            p.homes_valuation_high = est.get("high")
            p.homes_cv = est.get("cv")
            p.homes_url = est.get("url")
        p.homes_checked_at = now            # stamp even on a miss
        db.commit()

    # --- propertyvalue.co.nz (CoreLogic) ----------------------------------------
    pv_ttl = _HOMES_TTL if p.pv_data is not None else timedelta(hours=12)
    if p.address and not _fresh(p.pv_checked_at, pv_ttl):
        pv = pv_lookup(query_addr)
        if pv:
            p.pv_estimate_low = pv.get("estimate_low")
            p.pv_estimate_high = pv.get("estimate_high")
            p.pv_estimate_mid = pv.get("estimate_mid")
            p.pv_cv = pv.get("cv")
            p.pv_url = pv.get("url")
            p.pv_last_sale_price = pv.get("last_sale_price")
            p.pv_last_sale_date = pv.get("last_sale_date")
            p.pv_data = json.dumps(pv)
        p.pv_checked_at = now
        db.commit()

    # Cross-check our stored attributes against CoreLogic's (from the cached blob),
    # and note fields they have that we're missing.
    discrepancies: list[PvDiscrepancy] = []
    gap_list: list[PvGap] = []
    pv_zoning = pv_last_price = pv_last_date = None
    pv_valid = False
    if p.pv_data:
        try:
            pv = json.loads(p.pv_data)
            from propertyvalue import cached_identity_matches
            if not cached_identity_matches(p.address, p.suburb, pv):
                raise ValueError('Cached external valuation identity differs')
            pv_valid = True
            pv_zoning = pv.get("zoning")
            pv_last_price = pv.get("last_sale_price")
            pv_last_date = pv.get("last_sale_date")
            # Fill our blanks (floor/land/beds/baths/cv/zoning) from CoreLogic so
            # the listing shows real numbers instead of 0/—. Gaps-only, never
            # overwrites. After filling, those fields stop showing as gaps too.
            fills = missing_fills({
                "floor_area_m2": p.floor_area_m2, "land_area_m2": p.land_area_m2,
                "beds": p.beds, "baths": p.baths, "cv_numeric": p.cv_numeric, "zoning": p.zoning,
            }, pv)
            if fills:
                for k, v in fills.items():
                    setattr(p, k, v)
                db.commit()
            ours = {
                "land_area_m2": p.land_area_m2, "floor_area_m2": p.floor_area_m2,
                "beds": p.beds, "baths": p.baths, "cv": p.cv_numeric, "zoning": p.zoning,
                "year_built": None, "last_sale_price": None,
            }
            discrepancies = [PvDiscrepancy(**d) for d in cross_check(ours, pv)]
            gap_list = [PvGap(**g) for g in pv_gaps_fn(ours, pv)]
        except (ValueError, TypeError):
            pass

    return ExternalEstimates(
        homes_valuation=p.homes_valuation, homes_valuation_low=p.homes_valuation_low,
        homes_valuation_high=p.homes_valuation_high, homes_cv=p.homes_cv,
        homes_url=p.homes_url,
        realestate_valuation=p.realestate_valuation,
        realestate_valuation_low=p.realestate_valuation_low,
        realestate_valuation_high=p.realestate_valuation_high,
        realestate_url=p.realestate_url,
        pv_estimate_low=p.pv_estimate_low if pv_valid else None,
        pv_estimate_high=p.pv_estimate_high if pv_valid else None,
        pv_estimate_mid=p.pv_estimate_mid if pv_valid else None,
        pv_cv=p.pv_cv if pv_valid else None, pv_zoning=pv_zoning,
        pv_url=p.pv_url if pv_valid else None, pv_last_sale_price=pv_last_price, pv_last_sale_date=pv_last_date,
        pv_discrepancies=discrepancies, pv_gaps=gap_list,
    )


class AgentContactIn(BaseModel):
    channel: str | None = None      # "email" | "phone"


@router.post("/{property_id}/agent-contact", status_code=201)
def log_agent_contact(property_id: int, body: AgentContactIn,
                      me: User = Depends(require_active), db: Session = Depends(get_db)):
    """Record a buyer's-agent enquiry so the admin dashboard can count them."""
    p = db.get(PropertyForSale, property_id)
    db.add(AgentContact(
        user_id=me.id, property_id=property_id,
        address=p.address if p else None, suburb=p.suburb if p else None,
        channel=body.channel,
    ))
    db.commit()
    return {"ok": True}


class ScenarioIn(BaseModel):
    """Developer overrides. Any field left null keeps the stored default."""
    services_per_section: float | None = None
    selling_pct: float | None = None
    acquisition_pct: float | None = None
    refurb_allowance: float | None = None
    house_resale_pct: float | None = None
    section_rate: float | None = None
    incidentals_per_section: float | None = None
    buy_price: float | None = None       # override the modelled acquisition price
    improvement_value: float | None = None   # what the buildings are worth
    raw_land_rate: float | None = None       # $/m² of land inside the parent title
    market_ratio: float | None = None        # scales council values to market
    build_rate: float | None = None          # $/m² replacement build cost
    holding_rate: float | None = None        # finance/holding per year on project cost
    holding_years: float | None = None       # how long the money is tied up
    contingency_rate: float | None = None    # contingency on the development spend
    gst_rate: float | None = None            # net GST on the margin
    full_subdivision: bool | None = None     # demolish the house & subdivide the whole site
    # How many lots the site really takes.
    #
    # Every other field here is an assumption about COST. This one is about the
    # site, and it is the one the model is least able to see: the count is land
    # area divided by the zone minimum less a road allowance, which cannot know
    # about a corner, an existing right of way, a boundary that already suits
    # three, or a consent somebody has been granted. Profit is close to linear
    # in the count, so a model that is one lot low understates the deal by about
    # a third — and it is low far more often than high.
    lots: float | None = None


class ScenarioOut(BaseModel):
    sections: int | None
    max_addl_lots: float | None
    section_rate: float | None
    house_resale: float | None
    retained_land_m2: float | None
    improvement_value: float | None
    raw_land_rate: float | None
    market_ratio: float | None
    new_sections_value: float | None
    gross_sales: float | None
    services_cost: float | None
    selling_cost: float | None
    acquisition_cost: float | None
    incidentals_cost: float | None
    demolition_cost: float | None            # only in demolish/full-subdivision mode
    holding_cost: float | None               # finance/holding over the project life
    holding_years: float | None              # the period the holding cost is charged over
    contingency_cost: float | None           # contingency on the development spend
    gst_cost: float | None                   # net GST on the development margin
    buy_price: float | None
    subdivision_profit: float | None
    is_profitable: bool
    implausible_vs_value: bool = False       # gross dwarfs the site's own market value
    has_house: bool                          # whether a retained-house option even exists
    full_subdivision: bool                   # which mode these numbers reflect
    best_strategy: str | None = None         # the real plan wording from compute()
    # The plan NOT chosen, and what it would have earned. A headline that says
    # "demolish" is a big thing to tell somebody; showing the number it beat is
    # what makes it an argument rather than an instruction.
    alternative_strategy: str | None = None
    alternative_profit: float | None = None
    demolish: bool = False                   # the headline plan knocks the house down
    is_terrace: bool = False                 # THAB build-and-sell (terraces), NOT a bare-section split
    dwellings: int | None = None             # terraces built — for the gross-sales descriptor
    defaults: dict


@router.post("/{property_id}/subdivision-scenario", response_model=ScenarioOut)
def subdivision_scenario(
    property_id: int, body: ScenarioIn, db: Session = Depends(get_db)
) -> ScenarioOut:
    """Recompute a property's subdivision profit under developer-supplied numbers.

    Deliberately server-side: the profit formula lives in exactly one place
    (pricing.subdivision.compute), so the editable UI can't drift away from what
    the batch ingest computes. Nothing is persisted — this is a what-if.
    """
    from pricing.subdivision import (
        SubdivisionAssumptions, compute as sd_compute,
        _road_allowance, _building_value,
        GROSS_VS_CV_CAP as SD_GROSS_VS_CV_CAP,
    )

    p = db.get(PropertyForSale, property_id)
    if not p:
        raise HTTPException(status_code=404, detail="Not found")

    defaults = SubdivisionAssumptions()

    buy = body.buy_price if (body.buy_price and body.buy_price > 0) else p.buy_price

    # market_ratio scales council figures to market. It normally derives from
    # buy / CV, but when a developer overrides the buy price it must NOT follow
    # it: choosing to pay more does not make the house worth more. Pin it to the
    # modelled price so an override costs what it should, unless the developer
    # sets the ratio explicitly too. Resolved BEFORE the (frozen) assumptions are
    # built, or the override silently has no effect.
    market_ratio_override = body.market_ratio
    if market_ratio_override is None and body.buy_price and p.buy_price and p.cv_numeric:
        market_ratio_override = p.buy_price / p.cv_numeric

    ap = SubdivisionAssumptions(
        services_per_section=_pick(body.services_per_section, defaults.services_per_section),
        terrace_services_per_unit=body.services_per_section,
        selling_pct=_pick(body.selling_pct, defaults.selling_pct),
        acquisition_pct=_pick(body.acquisition_pct, defaults.acquisition_pct),
        refurb_allowance=_pick(body.refurb_allowance, defaults.refurb_allowance),
        house_resale_pct=_pick(body.house_resale_pct, defaults.house_resale_pct),
        section_rate=body.section_rate if body.section_rate else None,
        incidentals_per_section=_pick(body.incidentals_per_section, 0.0),
        build_rate=_pick(body.build_rate, defaults.build_rate),
        holding_rate=_pick(body.holding_rate, defaults.holding_rate),
        holding_years=_pick(body.holding_years, defaults.holding_years),
        contingency_rate=_pick(body.contingency_rate, defaults.contingency_rate),
        gst_rate=_pick(body.gst_rate, defaults.gst_rate),
        improvement_value=body.improvement_value,
        raw_land_rate=body.raw_land_rate,
        market_ratio=market_ratio_override,
    )
    has_dwelling = bool((p.beds or 0) > 0 or (p.baths or 0) > 0)
    full = bool(body.full_subdivision) or not has_dwelling   # whole-site mode
    demolish = bool(body.full_subdivision) and has_dwelling   # a house is being knocked down

    sd = sd_compute(
        zone=p.zoning, land_area=p.land_area_m2, buy_price=buy,
        section_rate=p.section_rate, property_type=p.property_type,
        title_type=p.type_of_title, address=p.address,
        improvement_value=p.improvement_value_numeric,
        land_value=p.land_value_numeric, cv=p.cv_numeric,
        beds=p.beds, baths=p.baths, floor_area=p.floor_area_m2,
        force_full_subdivision=bool(body.full_subdivision),
        assumptions=ap,
        lots_override=body.lots,
    )

    demolish = bool(sd.demolish)
    full = demolish or not has_dwelling or sd.section_value_method == "thab_terraces"

    # Re-derive the individual lines so the UI can show the workings. In whole-site
    # mode there is no retained house: every lot sells as a section, and a house
    # (if there was one) carries a demolition/works allowance instead of a resale.
    addl = int(sd.max_addl_lots or 0)
    rate = sd.section_rate
    lots_for_value = sd.sections if full else addl
    new_sections_value = (lots_for_value * rate * sd.min_lot_m2) if (rate and sd.min_lot_m2) else None
    # The retained building is valued at replacement cost (floor × build rate),
    # unless the developer has typed an explicit "buildings worth".
    building_value = (ap.improvement_value if ap.improvement_value is not None
                      else _building_value(p.floor_area_m2, p.improvement_value_numeric, ap.build_rate))
    raw_rate = ap.raw_land_rate
    if raw_rate is None and p.land_value_numeric and p.land_area_m2:
        raw_rate = p.land_value_numeric / p.land_area_m2
    market_ratio = ap.market_ratio
    if market_ratio is None:
        market_ratio = (buy / p.cv_numeric) if (buy and p.cv_numeric) else 1.0
    retained_land = None
    house_resale = None
    demolition_cost = None
    if demolish:
        demolition_cost = ap.refurb_allowance
    elif not full:  # retain-house mode
        min_lot_v = sd.min_lot_m2 or 0
        prelim = int((p.land_area_m2 or 0) / min_lot_v) if min_lot_v else 0
        usable = (p.land_area_m2 * (1 - _road_allowance(prelim))) if p.land_area_m2 else None
        # Clamp to two min lots — mirrors compute() in pricing/subdivision.py. On a
        # large block `sections` (hence `addl`) is capped by MAX_PRACTICAL_LOTS_TOTAL,
        # so `usable − addl×min_lot` balloons to tens of thousands of m² and books a
        # phantom multi-million-dollar retained "house". A retained house keeps ONE
        # residential lot, never the undeveloped surplus.
        retained_land = (min(max(usable - addl * min_lot_v, min_lot_v), 2 * min_lot_v)
                         if usable is not None else None)
        if buy and building_value is not None and rate and retained_land is not None:
            house_resale = ((retained_land * rate + building_value)
                            * ap.house_resale_pct) - ap.refurb_allowance
    # Use the engine's actual selected strategy ledger, never a second formula.
    costs = sd.costs
    selling_cost = costs.get("selling_cost")
    acquisition_cost = costs.get("acquisition_cost")
    holding_cost = costs.get("holding_cost")
    incidentals_cost = costs.get("incidentals_cost", 0.0)
    demolition_cost = costs.get("demolition_cost")
    contingency_cost = costs.get("contingency_cost")
    gst_cost = costs.get("gst_cost")

    return ScenarioOut(
        sections=sd.sections, max_addl_lots=sd.max_addl_lots, section_rate=rate,
        house_resale=house_resale, retained_land_m2=retained_land,
        improvement_value=building_value, raw_land_rate=raw_rate,
        market_ratio=market_ratio, new_sections_value=new_sections_value,
        gross_sales=sd.gross_sales, services_cost=sd.services_cost,
        selling_cost=selling_cost, acquisition_cost=acquisition_cost,
        incidentals_cost=incidentals_cost,
        demolition_cost=demolition_cost, holding_cost=holding_cost,
        holding_years=ap.holding_years,
        contingency_cost=contingency_cost, gst_cost=gst_cost,
        buy_price=buy, subdivision_profit=sd.subdivision_profit,
        is_profitable=sd.is_subdividable,
        # The engine blanks the figures when its own sanity check fails, so this
        # comes from the explicit flag rather than re-deriving it from a gross
        # that is now None.
        implausible_vs_value=bool(getattr(sd, "implausible", False)),
        has_house=has_dwelling, full_subdivision=full,
        best_strategy=sd.best_strategy,
        alternative_strategy=getattr(sd, "alternative_strategy", None),
        alternative_profit=getattr(sd, "alternative_profit", None),
        demolish=bool(getattr(sd, "demolish", False)),
        is_terrace=(sd.section_value_method == "thab_terraces"),
        dwellings=sd.dwellings,
        defaults={
            "services_per_section": (50_000 if sd.section_value_method == "thab_terraces" else defaults.services_per_section),
            "selling_pct": defaults.selling_pct,
            "acquisition_pct": defaults.acquisition_pct,
            "refurb_allowance": defaults.refurb_allowance,
            "demolition_allowance": defaults.demolition_allowance,
            "house_resale_pct": defaults.house_resale_pct,
            "section_rate": p.section_rate,
            "incidentals_per_section": 0.0,
            "buy_price": p.buy_price,
            "improvement_value": building_value,
            "raw_land_rate": (p.land_value_numeric / p.land_area_m2)
                             if (p.land_value_numeric and p.land_area_m2) else None,
            "market_ratio": (p.buy_price / p.cv_numeric)
                            if (p.buy_price and p.cv_numeric) else None,
            "build_rate": defaults.build_rate,
            "holding_rate": defaults.holding_rate,
            "holding_years": defaults.holding_years,
            "contingency_rate": defaults.contingency_rate,
            "gst_rate": defaults.gst_rate,
        },
    )


def _pick(v, default):
    return float(v) if v is not None else float(default)


class CashflowIn(BaseModel):
    """Developer overrides. Any field left null keeps the stored default."""
    buy_price: float | None = None
    deposit_pct: float | None = None
    weekly_rent: float | None = None
    mortgage_rate: float | None = None
    loan_term_years: int | None = None
    opex_pct: float | None = None


class CashflowOut(BaseModel):
    buy_price: float | None
    deposit: float | None
    loan: float | None
    weekly_rent: float | None
    rent_source: str | None
    annual_gross_rent: float | None
    annual_net_rent: float | None
    annual_mortgage: float | None
    annual_cashflow: float | None
    weekly_cashflow: float | None
    cash_on_cash: float | None
    gross_yield: float | None
    breakeven_weekly_rent: float | None
    breakeven_deposit_pct: float | None
    is_cashflow_positive: bool
    defaults: dict


@router.post("/{property_id}/cashflow-scenario", response_model=CashflowOut)
def cashflow_scenario(
    property_id: int, body: CashflowIn, db: Session = Depends(get_db)
) -> CashflowOut:
    """Recompute cashflow on the buy price under developer-supplied numbers.

    Server-side for the same reason as the subdivision scenario: one copy of the
    formula. Nothing is persisted.
    """
    from pricing.cashflow import CashflowAssumptions, annual_mortgage_payment, compute as cf_compute

    p = db.get(PropertyForSale, property_id)
    if not p:
        raise HTTPException(status_code=404, detail="Not found")

    d = CashflowAssumptions()
    ca = CashflowAssumptions(
        deposit_pct=_pick(body.deposit_pct, d.deposit_pct),
        mortgage_rate=_pick(body.mortgage_rate, d.mortgage_rate),
        loan_term_years=int(_pick(body.loan_term_years, d.loan_term_years)),
        opex_pct=_pick(body.opex_pct, d.opex_pct),
        weekly_rent=body.weekly_rent,
        buy_price=body.buy_price,
    )
    cf = cf_compute(
        asking_price=p.asking_price, market_value=p.market_value, cv=p.cv_numeric,
        observed_weekly_rent=p.est_weekly_rent, buy_price=p.buy_price, assumptions=ca,
    )
    price = (body.buy_price if (body.buy_price and body.buy_price > 0)
             else (p.buy_price or p.market_value or p.asking_price))
    deposit = price * ca.deposit_pct if price else None
    loan = (price - deposit) if (price and deposit is not None) else None

    # Rent needed to cover the mortgage after opex — the number that decides it.
    breakeven = None
    if loan is not None:
        breakeven = (annual_mortgage_payment(loan, ca.mortgage_rate, ca.loan_term_years)
                     / (1 - ca.opex_pct) / 52)

    return CashflowOut(
        buy_price=price, deposit=deposit, loan=loan,
        weekly_rent=cf.est_weekly_rent, rent_source=cf.rent_source,
        annual_gross_rent=cf.annual_gross_rent, annual_net_rent=cf.annual_net_rent,
        annual_mortgage=cf.annual_mortgage, annual_cashflow=cf.annual_cashflow,
        weekly_cashflow=(cf.annual_cashflow / 52) if cf.annual_cashflow is not None else None,
        cash_on_cash=cf.cash_on_cash, gross_yield=cf.est_gross_yield,
        breakeven_weekly_rent=breakeven,
        breakeven_deposit_pct=cf.breakeven_deposit_pct,
        is_cashflow_positive=bool(cf.annual_cashflow and cf.annual_cashflow > 0),
        defaults={
            "buy_price": p.buy_price, "deposit_pct": d.deposit_pct,
            "weekly_rent": p.est_weekly_rent, "mortgage_rate": d.mortgage_rate,
            "loan_term_years": d.loan_term_years, "opex_pct": d.opex_pct,
        },
    )


@router.get("/{property_id}", response_model=ForSaleRow)
def get_for_sale(property_id: int, db: Session = Depends(get_db)) -> PropertyForSale:
    p = db.get(PropertyForSale, property_id)
    if not p:
        raise HTTPException(status_code=404, detail="Not found")
    # If the user landed on a stale URL (bookmark / shared link / old screenshot),
    # the row belongs to a prior batch and the numbers are from an old algo.
    # Auto-resolve to the same listing's row in the currently active batch so
    # the user always sees the latest pricing instead of a historical snapshot.
    active_batch_id = _active_batch(db, "for_sale", p.region or "Auckland")
    if active_batch_id and p.import_batch_id != active_batch_id:
        current = None
        if p.slug_id:
            current = (
                db.query(PropertyForSale)
                .filter(PropertyForSale.import_batch_id == active_batch_id)
                .filter(PropertyForSale.slug_id == p.slug_id)
                .first()
            )
        if not current and p.address and p.suburb:
            current = (
                db.query(PropertyForSale)
                .filter(PropertyForSale.import_batch_id == active_batch_id)
                .filter(PropertyForSale.address == p.address)
                .filter(PropertyForSale.suburb == p.suburb)
                .first()
            )
        if current:
            p = current

    # THE SAME TWO RULES THE LIST APPLIES. This endpoint used to return whatever
    # row carried that id, and it is the one a bookmark, a shared link or a
    # guessed number points at. Two things got through:
    #
    #   A HELD LISTING. An operator presses Hide on a listing that is wrong, it
    #   disappears from every list, and the direct link still served it —
    #   impossible margin and all. Hide did not hide.
    #
    #   A BATCH THAT HAS NEVER GONE LIVE. A staged or preview row has an
    #   ordinary sequential id, so next week's unreviewed data was readable by
    #   any signed-in customer who typed a number. That is worse than publishing
    #   something wrong: it is publishing without deciding to.
    #
    # Re-asked as a filtered query rather than checked field by field, so this
    # cannot drift from what the browse list hides. _active_batch honours
    # preview mode, so an admin previewing still sees the preview batch and a
    # customer still cannot.
    if active_batch_id is None:
        raise HTTPException(status_code=404, detail="Not found")
    visible = _hide_bad_data(
        db.query(PropertyForSale)
        .filter(PropertyForSale.id == p.id,
                PropertyForSale.import_batch_id == active_batch_id)
    ).first()
    if visible is None:
        raise HTTPException(status_code=404, detail="Not found")
    # Same-address records are disclosed, never silently merged or assigned a
    # winning price. Unit numbers remain part of the identity; only case and
    # leading/trailing whitespace are ignored. Held/staged rows stay private.
    visible.related_listings = []
    if visible.address and visible.address.strip() and visible.suburb and visible.suburb.strip():
        related = _hide_bad_data(db.query(PropertyForSale).filter(
            PropertyForSale.import_batch_id == active_batch_id,
            PropertyForSale.id != visible.id,
            func.lower(func.trim(PropertyForSale.address)) == visible.address.strip().lower(),
            func.lower(func.trim(PropertyForSale.suburb)) == visible.suburb.strip().lower(),
        )).order_by(PropertyForSale.id).all()
        visible.related_listings = [RelatedListing(
            id=r.id, asking_price=r.asking_price, floor_area_m2=r.floor_area_m2,
            days_on_market=r.days_on_market,
        ) for r in related]
    from asking_history import attach
    attach(db, [visible])
    return visible


class HistoryPoint(BaseModel):
    batch_id: int
    batch_date: str
    is_active: bool
    asking_price: float | None
    market_value: float | None
    opportunity_score_pct: float | None
    est_weekly_rent: float | None
    pred_vs_listing: float | None


class HistoryResponse(BaseModel):
    slug_id: str | None
    address: str | None
    suburb: str | None
    points: list[HistoryPoint]
    asking_observations: list[dict] = Field(default_factory=list)


class ComparableSale(BaseModel):
    id: int
    address: str | None
    suburb: str | None
    property_type: str | None
    beds: int | None
    baths: int | None
    floor_area_m2: float | None
    land_area_m2: float | None
    sale_price: float | None
    sold_date: str | None
    sale_method: str | None
    url: str | None
    image_url: str | None
    cv_numeric: float | None
    type_of_title: str | None
    has_pool: bool | None = None
    # Closeness diagnostics
    beds_delta: int | None
    floor_pct_delta: float | None


class MethodMixCoverage(BaseModel):
    """What the sell-method table could NOT account for, and why.

    The table only ever showed sales that had a usable council CV *and* a
    recognised method code. Everything else vanished without trace, so the
    counts never reconciled with the suburb's sale count and the gap read as a
    method nobody had named. Reporting the shortfall turns "the rest must be
    private treaty" from a guess into something the screen can answer.
    """
    total: int = 0             # sold records in the suburb with a sale price
    shown: int = 0             # rows behind the table's method rows
    no_cv: int = 0             # no council CV to measure a sale against
    implausible_cv: int = 0    # sale/CV outside 0.3-3.0 — a broken CV, not a sale
    no_method: int = 0         # no sale method recorded on the row at all
    # Of the rows shown, how many carry an INFERRED method rather than a
    # recorded one. Surface this wherever the negotiation figure is quoted: a
    # split resting mostly on inference is a weaker basis for an offer than one
    # measured from labelled sales, and the table cannot show the difference.
    inferred: int = 0


class MethodShare(BaseModel):
    method: str            # "Auction" / "By negotiation" / "Tender"
    count: int
    median_vs_cv: float | None   # 0.04 = this group sold 4% over CV
    # Under 8 sales the median is one or two properties talking. Flagged rather
    # than hidden, so a thin split reads as thin instead of as a finding.
    is_thin: bool = False


class ComparablesResponse(BaseModel):
    subject_id: int
    suburb: str | None
    matched_using: dict  # tells the UI which filters produced the comps
    median_sale_price: float | None
    comps: list[ComparableSale]
    # What these sales actually did against their council valuation — the local
    # context the whole valuation method rests on. Positive = area sells ABOVE CV.
    median_sale_vs_cv: float | None = None      # 0.043 = sold 4.3% over CV
    mean_sale_vs_cv: float | None = None        # same, averaged rather than ranked
    mean_sale_price: float | None = None
    comps_with_cv: int = 0
    sale_vs_cv_low: float | None = None         # 25th percentile
    sale_vs_cv_high: float | None = None        # 75th percentile
    subject_ask_vs_cv: float | None = None      # where this listing sits
    median_days_on_market: float | None = None
    mean_days_on_market: float | None = None
    comps_with_dom: int = 0
    # How these comps were sold. Method moves the sale/CV ratio materially —
    # across the whole sold set auctions clear at 1.000x CV against 0.957x for
    # private treaty — so an auction-heavy comp set reads high for a buyer who
    # intends to negotiate.
    method_mix: list[MethodShare] = []
    # The same split across every sold record in the suburb, not just the
    # handful of comps. Auction runs ~3.9 points dearer than private treaty in
    # 75% of Auckland suburbs, so this is the negotiating-position number.
    suburb_method_mix: list[MethodShare] = []
    # What that split could not account for. Without it the table's counts do
    # not reconcile with the suburb's sale count and the difference looks like
    # an unnamed method.
    suburb_method_coverage: MethodMixCoverage | None = None
    # The spread between the two methods in this suburb, and what the subject is
    # worth under each. Live listings carry no method, so rather than guess we
    # price both ways and let the buyer see the negotiating range.
    method_gap_pts: float | None = None       # 0.04 = auction clears 4 points dearer
    value_if_auction: float | None = None
    value_if_negotiation: float | None = None
    method_gap_is_thin: bool = True


# One definition, because this string is not only displayed — the auction-vs-
# negotiation gap looks the bucket up BY LABEL. Written out twice, renaming it
# in one place would leave that lookup silently finding nothing, and the gap
# would just stop appearing with nothing to say why.
#
# "By negotiation" rather than "Price by Negotiation": the bucket holds every
# negotiated sale plus every row with no method recorded, which is private
# treaty in the broad sense. PBN specifically means a listing advertised with no
# price, and claiming that precision would overstate what the data says.
NEGOTIATION_LABEL = "By negotiation"

_METHOD_LABELS = {"A": "Auction", "P": NEGOTIATION_LABEL, "T": "Tender"}

# Unrecorded methods stay unknown; do not infer how an unlabelled sale occurred.
_UNRECORDED_METHOD = "Not recorded"


def _method_label(raw: str | None) -> str:
    return _METHOD_LABELS.get((raw or "").split("-")[0].strip().upper(),
                              _UNRECORDED_METHOD)


def _method_recorded(raw: str | None) -> bool:
    """Did the row actually carry a method, or are we inferring one?"""
    return (raw or "").split("-")[0].strip().upper() in _METHOD_LABELS


def _method_mix_for_suburb(db: Session, sold_batch: int | None, suburb: str | None):
    """Sale method vs CV across every sold record in the suburb.

    Separate from the comp-level mix because a four-comp set can't support a
    per-method median — the suburb can.
    """
    if not sold_batch or not suburb:
        return [], MethodMixCoverage()
    # EVERY sold batch for the region, not just one. Sold history accumulates
    # now, so keying this to a single batch showed a slice of the suburb's
    # sales and called it the suburb.
    region = db.query(ImportBatch.region).filter(ImportBatch.id == sold_batch).scalar()
    batch_ids = live_sold_batch_ids(db, region)

    rows = db.query(PropertySold.sale_method, PropertySold.sale_price,
                    PropertySold.cv_numeric, PropertySold.sold_date).filter(
        PropertySold.import_batch_id.in_(batch_ids),
        PropertySold.suburb.in_(_area_values(db, PropertySold, sold_batch, "suburb", suburb)),
        PropertySold.sale_price.isnot(None),
    ).all()

    from periods import sale_day
    today = datetime.now(NZ_TZ).date()
    rows = [(method, price, cv) for method, price, cv, day in rows
            if sale_day(day) is not None and sale_day(day) <= today]

    # Three filters used to drop rows in silence, so the table's counts never
    # added up to the suburb's sale count and nothing said why. A reader seeing
    # "66 auctions" against 111 sales can only guess what the other 45 were —
    # and guessing "they must be negotiation" is exactly the wrong conclusion
    # when the real answer is that the export carries no sale method at all.
    cover = MethodMixCoverage(total=len(rows))
    groups: dict[str, list[float]] = {}
    for method, price, cv in rows:
        if not cv or cv <= 0:
            cover.no_cv += 1
            continue
        ratio = price / cv
        if not (0.3 <= ratio <= 3.0):     # broken council CVs
            cover.implausible_cv += 1
            continue
        if not _method_recorded(method):
            cover.no_method += 1
            cover.inferred += 1
        groups.setdefault(_method_label(method), []).append(ratio)

    out = []
    for label, ratios in groups.items():
        ratios.sort()
        med = ratios[len(ratios) // 2] if ratios else None
        out.append(MethodShare(method=label, count=len(ratios),
                               median_vs_cv=(med - 1) if med else None,
                               is_thin=len(ratios) < 8))
    out.sort(key=lambda m: m.median_vs_cv if m.median_vs_cv is not None else 9)
    cover.shown = sum(m.count for m in out)
    return out, cover


@router.get("/{property_id}/comparables", response_model=ComparablesResponse)
def property_comparables(property_id: int, db: Session = Depends(get_db)) -> ComparablesResponse:
    """The actual sold properties that backed this listing's market_value estimate.

    Runs the same suburb + beds±1 + baths±1 + floor±25% filter as the pricing model,
    against the currently active sold batch. Cascades to broader filters if too few.
    """
    p = db.get(PropertyForSale, property_id)
    if not p:
        raise HTTPException(status_code=404, detail="Not found")

    sold_batch = _active_batch(db, "sold", p.region or "Auckland")
    if not sold_batch:
        return ComparablesResponse(
            subject_id=property_id, suburb=p.suburb,
            matched_using={"error": "no_active_sold_batch"},
            median_sale_price=None, comps=[],
        )

    # Comparable sales should be recent. The sold-records dataset includes
    # historic sales going back 10+ years, but a 2016 comp tells a buyer
    # nothing about today's market. Client wants 2026, 2025 worst case —
    # we accept 2024+ to leave a small buffer for sparse suburbs.
    # The varchar sold_date is M/D/YYYY format from the scraper.
    # Both stored spellings. '%/2024' matches the scraper's M/D/YYYY; '2024-%'
    # matches the ISO form ingest writes now. Matching only the first returned
    # zero comparables for every listing the moment sale dates were
    # canonicalised — the panel went blank with nothing logged, because an empty
    # comp set is indistinguishable from a genuinely thin suburb.
    _RECENT_YEARS = ("2024", "2025", "2026")
    # Every sold delivery, not the newest. A batch is a delivery and sold
    # history accumulates: reading one of them drew the comparable sales on a
    # property page out of whichever file happened to arrive last, which is
    # indistinguishable on screen from a thin suburb.
    _sold_ids = live_sold_batch_ids(db, p.region or "Auckland") or [sold_batch]
    base_all = (
        db.query(PropertySold)
        .filter(PropertySold.import_batch_id.in_(_sold_ids))
        .filter(PropertySold.suburb == p.suburb)
        .filter(PropertySold.sale_price.isnot(None))
        .filter(PropertySold.sale_price >= 50_000)
        .filter(or_(*(
            [PropertySold.sold_date.like(f"%/{y}") for y in _RECENT_YEARS]
            + [PropertySold.sold_date.like(f"{y}-%") for y in _RECENT_YEARS]
        )))
    )

    from periods import sale_day
    today = datetime.now(NZ_TZ).date()
    # Validate BEFORE selecting a tier/limit, so invalid rows cannot crowd out
    # eligible evidence or affect summary statistics. Keep original source rows.
    dated = [(row, sale_day(row.sold_date)) for row in base_all.all()]
    valid_ids = [row.id for row, day in dated if day is not None and day <= today]
    base_all = base_all.filter(PropertySold.id.in_(valid_ids))

    def recent(query):
        return sorted(query.all(), key=lambda row: sale_day(row.sold_date), reverse=True)[:12]

    def _tiers(base):
        # Tier 1 — a true like-for-like: SAME beds, SAME baths, and within 25% on
        # both floor and land. Beds/baths are exact because a 3-bed and a 4-bed
        # are different products, not a tolerance apart; size is a band because
        # no two houses match to the m2.
        mu = {"suburb": p.suburb, "beds": "exact", "baths": "exact",
              "floor_pct": 0.25, "land_pct": 0.25}
        q = base
        if p.beds is not None:
            q = q.filter(PropertySold.beds == p.beds)
        if p.baths is not None:
            q = q.filter(PropertySold.baths == p.baths)
        if p.floor_area_m2 and p.floor_area_m2 > 0:
            q = q.filter(PropertySold.floor_area_m2.between(
                p.floor_area_m2 * 0.75, p.floor_area_m2 * 1.25))
        if p.land_area_m2 and p.land_area_m2 > 0:
            q = q.filter(PropertySold.land_area_m2.between(
                p.land_area_m2 * 0.75, p.land_area_m2 * 1.25))
        rows = recent(q)

        # Tier 2 — keep beds/baths exact, widen size to 50%. Size is the softer
        # constraint; room count is not.
        if len(rows) < 3:
            mu = {"suburb": p.suburb, "beds": "exact", "baths": "exact",
                  "floor_pct": 0.5, "land_pct": 0.5, "fallback": "wider_size"}
            q = base
            if p.beds is not None:
                q = q.filter(PropertySold.beds == p.beds)
            if p.baths is not None:
                q = q.filter(PropertySold.baths == p.baths)
            if p.floor_area_m2 and p.floor_area_m2 > 0:
                q = q.filter(PropertySold.floor_area_m2.between(
                    p.floor_area_m2 * 0.5, p.floor_area_m2 * 1.5))
            if p.land_area_m2 and p.land_area_m2 > 0:
                q = q.filter(PropertySold.land_area_m2.between(
                    p.land_area_m2 * 0.5, p.land_area_m2 * 1.5))
            rows = recent(q)

        # Tier 3 — same beds only. Anything looser stops being a comparable.
        if len(rows) < 3:
            mu = {"suburb": p.suburb, "beds": "exact", "fallback": "beds_only"}
            q = base
            if p.beds is not None:
                q = q.filter(PropertySold.beds == p.beds)
            rows = recent(q)

        # Tier 4 — suburb only, clearly flagged as not like-for-like.
        if len(rows) < 3:
            mu = {"suburb": p.suburb, "fallback": "suburb_wide"}
            rows = recent(base)
        return rows, mu

    # Prefer comps of the SAME title type as the subject (freehold vs cross-lease etc.) —
    # they can't be blended. Fall back to mixed titles only if same-title is too thin.
    subj_bucket = _title_bucket(p.type_of_title)
    title_codes = _BUCKET_CODES.get(subj_bucket)
    if title_codes:
        comps, matched_using = _tiers(base_all.filter(PropertySold.type_of_title.in_(title_codes)))
        if len(comps) >= 3:
            matched_using["title"] = _TITLE_LABEL.get(subj_bucket)
        else:
            comps, matched_using = _tiers(base_all)
            matched_using["title"] = "mixed"
    else:
        comps, matched_using = _tiers(base_all)

    # Pools, on the same principle as title: a house with one and a house
    # without are not the same product, and blending them puts a number on
    # screen that the reader cannot check. Same status when there are enough of
    # them; otherwise mixed, and said so.
    subject_pool = detect_pool(p)
    same_pool = [c for c in comps if bool(c.has_swimming_pool) == subject_pool]
    if len(same_pool) >= 3 and len(same_pool) < len(comps):
        comps = same_pool
        matched_using["pool"] = "with a pool" if subject_pool else "no pool"
    elif any(bool(c.has_swimming_pool) != subject_pool for c in comps):
        matched_using["pool"] = "mixed"

    def shape(c: PropertySold) -> ComparableSale:
        beds_delta = (c.beds - p.beds) if (c.beds is not None and p.beds is not None) else None
        floor_pct = None
        if c.floor_area_m2 and p.floor_area_m2 and p.floor_area_m2 > 0:
            floor_pct = round((c.floor_area_m2 / p.floor_area_m2 - 1), 3)
        return ComparableSale(
            id=c.id, address=c.address, suburb=c.suburb, property_type=c.property_type,
            beds=c.beds, baths=c.baths, floor_area_m2=c.floor_area_m2, land_area_m2=c.land_area_m2,
            sale_price=c.sale_price, sold_date=c.sold_date, sale_method=c.sale_method,
            url=c.url, image_url=c.image_url, cv_numeric=c.cv_numeric,
            type_of_title=_title_label(c.type_of_title),
            has_pool=bool(c.has_swimming_pool),
            beds_delta=beds_delta, floor_pct_delta=floor_pct,
        )

    prices = [c.sale_price for c in comps if c.sale_price]
    median = float(sorted(prices)[len(prices) // 2]) if prices else None

    # --- local context: what these comparable sales did against their CV ---
    # This is the basis of the whole valuation method, so it belongs on screen
    # rather than buried in the model.
    ratios = sorted(
        c.sale_price / c.cv_numeric
        for c in comps
        if c.sale_price and c.cv_numeric and c.cv_numeric > 0
        and 0.3 <= c.sale_price / c.cv_numeric <= 3.0   # drop broken council CVs
    )

    def _q(vals, frac):
        if not vals:
            return None
        i = max(0, min(len(vals) - 1, int(round(frac * (len(vals) - 1)))))
        return vals[i]

    med_vs_cv = _q(ratios, 0.5)
    lo_vs_cv = _q(ratios, 0.25)
    hi_vs_cv = _q(ratios, 0.75)
    # Mean alongside the median: the median says what the typical sale did, the
    # mean is pulled by the outliers. A gap between them is the signal that one
    # or two sales are dragging the area's ratio around.
    mean_vs_cv = (sum(ratios) / len(ratios)) if ratios else None
    sale_prices = [c.sale_price for c in comps if c.sale_price]
    mean_price = (sum(sale_prices) / len(sale_prices)) if sale_prices else None
    doms = sorted(c.days_on_market for c in comps
                  if c.days_on_market and c.days_on_market > 0)
    mean_dom = (sum(doms) / len(doms)) if doms else None

    # Group the comps by how they sold, with each group's own sale/CV median.
    by_method: dict[str, list[float]] = {}
    for c in comps:
        label = _method_label(c.sale_method)
        by_method.setdefault(label, [])
        if c.sale_price and c.cv_numeric and c.cv_numeric > 0:
            r = c.sale_price / c.cv_numeric
            if 0.3 <= r <= 3.0:
                by_method[label].append(r)
    mix = []
    for label, rs in by_method.items():
        n = sum(1 for c in comps
                if _method_label(c.sale_method) == label)
        med = _q(sorted(rs), 0.5)
        # count is every comp that sold this way; the percentage can only come
        # from those with a usable CV. Flag on the SECOND number — a row reading
        # "5 sales, -12%" where the -12% is one property is the kind of thing a
        # buyer takes to a negotiation.
        mix.append(MethodShare(method=label, count=n,
                               median_vs_cv=(med - 1) if med else None,
                               is_thin=len(rs) < 8))
    mix.sort(key=lambda m: -m.count)

    # Suburb-wide method split, and the subject priced under each method.
    smix, scover = _method_mix_for_suburb(db, sold_batch, p.suburb)
    _by = {m.method: m for m in smix}
    auc, neg = _by.get("Auction"), _by.get(NEGOTIATION_LABEL)
    gap_pts = v_auction = v_negotiation = None
    # Both sides need a real sample before a gap means anything — the 25-point
    # spreads in the data are genuine but so are the two-sale mirages.
    gap_thin = not (auc and neg and not auc.is_thin and not neg.is_thin)
    if auc and neg and auc.median_vs_cv is not None and neg.median_vs_cv is not None:
        gap_pts = auc.median_vs_cv - neg.median_vs_cv
        if p.cv_numeric and p.cv_numeric > 0:
            v_auction = round(p.cv_numeric * (1 + auc.median_vs_cv))
            v_negotiation = round(p.cv_numeric * (1 + neg.median_vs_cv))

    return ComparablesResponse(
        subject_id=property_id,
        suburb=p.suburb,
        matched_using=matched_using,
        median_sale_price=median,
        comps=[shape(c) for c in comps],
        median_sale_vs_cv=(med_vs_cv - 1) if med_vs_cv else None,
        mean_sale_vs_cv=(mean_vs_cv - 1) if mean_vs_cv else None,
        mean_sale_price=mean_price,
        comps_with_cv=len(ratios),
        sale_vs_cv_low=(lo_vs_cv - 1) if lo_vs_cv else None,
        sale_vs_cv_high=(hi_vs_cv - 1) if hi_vs_cv else None,
        subject_ask_vs_cv=((p.asking_price / p.cv_numeric) - 1)
                          if (p.asking_price and p.cv_numeric) else None,
        median_days_on_market=_q(doms, 0.5),
        mean_days_on_market=mean_dom,
        comps_with_dom=len(doms),
        method_mix=mix,
        suburb_method_mix=smix,
        suburb_method_coverage=scover,
        method_gap_pts=gap_pts,
        value_if_auction=v_auction,
        value_if_negotiation=v_negotiation,
        method_gap_is_thin=gap_thin,
    )


class UpliftOut(BaseModel):
    label: str
    pct: float | None
    dollars: float | None
    cells: int
    scope: str
    is_thin: bool
    caveat: str | None = None
    is_association: bool = False


class ValueAddResponse(BaseModel):
    subject_id: int
    options: list[UpliftOut]


@router.get("/{property_id}/value-add", response_model=ValueAddResponse)
def property_value_add(property_id: int, db: Session = Depends(get_db)) -> ValueAddResponse:
    """What each renovation adds, measured on size-controlled sold comparisons."""
    p = db.get(PropertyForSale, property_id)
    if not p:
        raise HTTPException(status_code=404, detail="Not found")
    sold_batch = _active_batch(db, "sold", p.region or "Auckland")
    if not sold_batch:
        return ValueAddResponse(subject_id=property_id, options=[])

    rows = db.query(
        PropertySold.suburb, PropertySold.district, PropertySold.property_type,
        PropertySold.beds, PropertySold.baths, PropertySold.floor_area_m2,
        PropertySold.sale_price, PropertySold.has_swimming_pool,
    ).filter(PropertySold.import_batch_id.in_(
                 live_sold_batch_ids(db, p.region or "Auckland") or [sold_batch]),
             PropertySold.sale_price.isnot(None)).all()
    sold = pd.DataFrame(rows, columns=["suburb", "district", "property_type", "beds",
                                       "baths", "floor", "price", "pool"])
    sold["pool"] = sold["pool"].fillna(False).astype(bool)
    for c in ("beds", "baths", "floor", "price"):
        sold[c] = pd.to_numeric(sold[c], errors="coerce")

    ups = value_add(
        sold, suburb=p.suburb, district=p.district, beds=p.beds, baths=p.baths,
        # Detected here as well as at ingest, so a listing loaded before the
        # text was read is not offered a pool it already has.
        has_pool=detect_pool(p),
        value=p.fair_value or p.buy_price or p.asking_price,
    )
    return ValueAddResponse(
        subject_id=property_id,
        options=[UpliftOut(**u.__dict__) for u in ups],
    )


@router.get("/{property_id}/history", response_model=HistoryResponse)
def property_history(property_id: int, db: Session = Depends(get_db)) -> HistoryResponse:
    """Same property across all historical batches, oldest first.

    Match key is slug_id (the source-portal ID). If a property's slug_id is missing,
    we fall back to (address, suburb) match.
    """
    p = db.get(PropertyForSale, property_id)
    subject_batch = db.get(ImportBatch, p.import_batch_id) if p else None
    if not p or p.is_held or not subject_batch or subject_batch.status not in ("published", "archived"):
        raise HTTPException(status_code=404, detail="Not found")

    q = db.query(PropertyForSale).join(ImportBatch, ImportBatch.id == PropertyForSale.import_batch_id).filter(ImportBatch.status.in_(("published", "archived")), PropertyForSale.is_held.is_(False))
    if p.slug_id:
        q = q.filter(PropertyForSale.slug_id == p.slug_id)
    elif p.address and p.suburb:
        q = q.filter(PropertyForSale.address == p.address, PropertyForSale.suburb == p.suburb)
    else:
        q = q.filter(PropertyForSale.id == property_id)

    from asking_history import identity, advertised, evidence
    # A reused source ID does not establish unit identity across uploads.
    rows = [r for r in q.order_by(ImportBatch.created_at.asc()).all()
            if identity(r) is not None and identity(r) == identity(p)]

    points: list[HistoryPoint] = []
    for r in rows:
        batch = db.get(ImportBatch, r.import_batch_id)
        if not batch:
            continue
        points.append(HistoryPoint(
            batch_id=batch.id,
            batch_date=batch.created_at.date().isoformat() if batch.created_at else "",
            is_active=batch.is_active,
            asking_price=r.asking_price if advertised(r) else None,
            market_value=r.fair_value if r.fair_value is not None and r.fair_value > 0 else r.market_value,
            opportunity_score_pct=r.opportunity_score_pct,
            est_weekly_rent=r.est_weekly_rent,
            pred_vs_listing=r.pred_vs_listing,
        ))

    return HistoryResponse(
        slug_id=p.slug_id, address=p.address, suburb=p.suburb, points=points,
        asking_observations=evidence(db, p)['observations'],
    )


# ---------- Sold list ----------
sold_router = APIRouter(prefix="/api/sold", tags=["sold"])


@sold_router.get("", response_model=SoldList)
def list_sold(
    region: str = "Auckland",
    suburb: str | None = None,
    search: str | None = None,
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
) -> SoldList:
    batch_id = _active_batch(db, "sold", region)
    if batch_id is None:
        return SoldList(total=0, page=page, page_size=page_size, rows=[])

    # The whole sold history, not the newest delivery. A list that silently
    # showed one file's worth of sales looked like a small dataset rather than
    # like a filtered one.
    q = db.query(PropertySold).filter(PropertySold.import_batch_id.in_(
        live_sold_batch_ids(db, region) or [batch_id]))
    if suburb:
        q = q.filter(PropertySold.suburb.in_(
            _area_values(db, PropertySold, batch_id, "suburb", suburb)))
    if search:
        like = f"%{search}%"
        q = q.filter(or_(PropertySold.address.ilike(like), PropertySold.suburb.ilike(like)))
    total = q.count()
    rows = q.order_by(desc(PropertySold.sold_date)).offset((page - 1) * page_size).limit(page_size).all()
    return SoldList(total=total, page=page, page_size=page_size, rows=rows)
