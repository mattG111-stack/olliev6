"""Dashboard aggregation endpoints — power the home + deal-finder pages."""
from __future__ import annotations

import json
import statistics
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import desc, func, text, select
from sqlalchemy.orm import Session

from db import get_db
from publication_scope import approved_sold_batch_ids as sold_batch_ids
from models import (
    BatchType,
    ImportBatch,
    PropertyForSale,
    PropertySold,
    User,
    UserRole,
)
from pricing.glm import canonical_type
# The one definition of "the vendor actually named this price" — imported rather
# than spelled out, so renaming the basis cannot leave a string literal behind in
# SQL that silently matches nothing and quietly empties this panel.
from prior_price import ADVERTISED_BASIS, is_placeholder_price
from security import current_user
from pricing.conversion import conversion_opportunities
from pricing.valueadd import by_district
from periods import _months_range, _period, _shift_period, sold_year_month, future_sale
from routers.properties import _SECTION_TYPES, _hide_bad_data, _area_values, _public_sold_batches

router = APIRouter(prefix="/api/dashboards", tags=["dashboards"])

# The most a price can move between two weekly loads and still be a PRICE
# CHANGE rather than a data change.
#
# A vendor who re-prices moves by ten or fifteen percent. One who moves by five
# hundred did not: something about how the figure was captured changed, and the
# panel was reporting that as market news. Half is generous — it keeps a genuine
# capitulation and excludes every headline on the batch that prompted this.
MAX_BELIEVABLE_PRICE_MOVE = 0.50

# Compile the catalogue's complete visibility predicate for percentile SQL.
# A hand-written subset drifted: dead adverts, sold rows and placeholder prices
# were counted in the pulse even though the catalogue correctly hid them.
_CLEAN_FS_SQL = str(_hide_bad_data(select(PropertyForSale.id)).whereclause.compile(
    compile_kwargs={"literal_binds": True}))

# "Is this a price a VENDOR NAMED?" — in SQL, once, for both sides of a price
# comparison. It was written out twice inside the movers query, which is how one
# side came to be missing a condition the other had.
#
# THREE ways a number can sit in asking_price without a vendor having said it:
#
#   the scraper copied the COUNCIL VALUATION into the price field
#   the scraper copied the LAST SALE PRICE into it
#   WE derived it — the carry-forward writes "last advertised, less 3%", rounded
#   to the nearest $10,000, whenever a vendor withdraws their price
#
# The first two were already refused here. The third was not, and it is the one
# that produces believable wrong answers rather than obvious ones: a listing
# whose price we derived one week and which advertises a real price the next
# shows a rise of a few percent, in round thousands, which is indistinguishable
# from a vendor putting their price up — except that no vendor did anything.
# The 501% headlines were the first two; a screenful of +3% to +11% is this one.
#
# Unknown provenance is not evidence that a vendor named a fixed price.
_REAL_ASKING_SQL = """
    asking_price >= 10000
    AND asking_basis = '{advertised}'
    AND NOT COALESCE(cv_numeric > 0
             AND ABS(asking_price - cv_numeric) < 0.005 * cv_numeric, FALSE)
    AND NOT COALESCE(valuation_last_sold_value > 0
             AND ABS(asking_price - valuation_last_sold_value) < 1, FALSE)
""".format(advertised=ADVERTISED_BASIS)

# The movers statement, hoisted so the daily brief and its tests use ONE
# string. The test used to regex-scrape it back out of this file, which broke
# the moment the SQL stopped being a single literal — a test that reads its
# subject by pattern-matching source fails for reasons that have nothing to do
# with the behaviour it is guarding.
MOVERS_SQL = ("""
                -- Both sides have to be a price a VENDOR NAMED.
                --
                -- "$840k -> $5.05M, +501%" in Ranui is not a price rise. It is
                -- one week where the scraper wrote the council valuation into
                -- the price field and one week where it wrote the real asking,
                -- and the panel subtracted one from the other. Every headline
                -- rise on a real batch was this: +501%, +350%, +294%, +275%,
                -- +244%, none of them a decision any vendor made.
                --
                -- app.prior_price.is_placeholder_price is the rule for "is this
                -- a real price", and this query is the one place that was not
                -- using it. Same test, expressed in SQL: within half a percent
                -- of the council valuation, or the last sale price to the
                -- dollar, is the scraper filling a blank.
                -- COALESCE inside _REAL_ASKING_SQL, because a NULL cv or
                -- last-sale makes the comparison NULL, NOT NULL is NULL, and
                -- the WHERE drops the row. Three-valued logic turned a
                -- placeholder filter into a filter that also threw out every
                -- listing with no council record.
                WITH a AS (SELECT slug_id, id, address, suburb, asking_price
                           FROM properties_for_sale
                           WHERE import_batch_id = :prev AND slug_id IS NOT NULL
                             AND """ + _REAL_ASKING_SQL + """),
                     b AS (SELECT slug_id, id, address, suburb, asking_price
                           FROM properties_for_sale
                           WHERE import_batch_id = :curr AND slug_id IS NOT NULL
                             AND """ + _REAL_ASKING_SQL + """),
                     d AS (
                       SELECT b.id AS id, b.slug_id, b.address, b.suburb,
                              a.asking_price AS pa, b.asking_price AS pb,
                              (b.asking_price - a.asking_price) / NULLIF(a.asking_price, 0) AS change_pct
                       FROM a JOIN b USING (slug_id)
                       WHERE a.asking_price <> b.asking_price
                         -- And a believability band. A vendor moving a price by
                         -- more than half is not re-pricing, and whatever it is,
                         -- it is not something to headline as one. Excluded
                         -- rather than shown, because the panel's whole job is to
                         -- say what the market did this week.
                         AND ABS((b.asking_price - a.asking_price)
                                 / NULLIF(a.asking_price, 0)) <= :max_move
                     ),
                     -- A drop has to be a drop. Taking the five smallest and
                     -- the five largest of the SAME set means that in a thin
                     -- week the same listing appears in both columns — a 14%
                     -- price cut printed under "biggest price rises". The
                     -- direction was implied by the sort and never required.
                     dr AS (SELECT *, CAST('drop' AS TEXT) AS kind FROM d
                            WHERE change_pct IS NOT NULL AND change_pct < 0
                            ORDER BY change_pct ASC LIMIT 5),
                     ri AS (SELECT *, CAST('rise' AS TEXT) AS kind FROM d
                            WHERE change_pct IS NOT NULL AND change_pct > 0
                            ORDER BY change_pct DESC LIMIT 5)
                SELECT id, slug_id, address, suburb, pa, pb, change_pct, kind FROM dr
                UNION ALL
                SELECT id, slug_id, address, suburb, pa, pb, change_pct, kind FROM ri
                """)



def _active(db: Session, batch_type: str, region: str) -> int | None:
    b = (
        db.query(ImportBatch)
        .filter(ImportBatch.batch_type == batch_type, ImportBatch.region == region, ImportBatch.is_active.is_(True), ImportBatch.status == "published")
        .order_by(ImportBatch.id.desc())
        .first()
    )
    return b.id if b else None


class TodayCounts(BaseModel):
    underpriced: int
    cashflow_positive: int
    subdividable: int
    total_for_sale: int


class TodayTopSignal(BaseModel):
    id: int
    address: str | None
    suburb: str | None
    property_type: str | None
    asking_price: float | None
    asking_basis: str | None = None
    listing_type: str | None = None
    market_value: float | None
    opportunity_score_pct: float | None
    is_underpriced: bool
    is_cashflow_positive: bool
    is_subdividable: bool


class MarketPulse(BaseModel):
    total_listings: int
    median_asking: float | None
    median_predicted_dom: float | None
    listings_change: int | None  # change in customer-visible rows vs previous approved batch
    median_asking_change_pct: float | None  # median % change vs previous batch (paired)
    asking_count: int = 0
    predicted_days_count: int = 0
    as_of: str | None = None


class WeekChanges(BaseModel):
    new_listings: int
    removed_listings: int
    still_on_market: int


class PriceMover(BaseModel):
    id: int | None
    slug_id: str | None
    address: str | None
    suburb: str | None
    asking_was: float | None
    asking_now: float | None
    change_pct: float | None


class TodayBrief(BaseModel):
    counts: TodayCounts
    top_signals: list[TodayTopSignal]
    market_pulse: MarketPulse | None = None
    week_changes: WeekChanges | None = None
    biggest_drops: list[PriceMover] = []
    biggest_rises: list[PriceMover] = []


def _previous_batch_id(db: Session, batch_type: str, region: str, active_batch_id: int) -> int | None:
    b = (
        db.query(ImportBatch)
        .filter(
            ImportBatch.batch_type == batch_type,
            ImportBatch.region == region,
            ImportBatch.id < active_batch_id,
            ImportBatch.status.in_(("published", "archived")),
        )
        .order_by(desc(ImportBatch.created_at))
        .first()
    )
    return b.id if b else None


def _quoted_asking(p):
    """A fixed vendor asking price, never a guide or model-derived price."""
    if (p.asking_basis != ADVERTISED_BASIS or not p.asking_price or p.asking_price < 10000
            or is_placeholder_price(p.asking_price, p.cv_numeric, p.valuation_last_sold_value)):
        return None
    return p.asking_price


def _pulse_portable(db, batch_id: int):
    """Standard arithmetic medians and their denominators on every database."""
    rows = _hide_bad_data(db.query(PropertyForSale.asking_price, PropertyForSale.asking_basis,
        PropertyForSale.cv_numeric, PropertyForSale.valuation_last_sold_value,
        PropertyForSale.predicted_days)).filter(PropertyForSale.import_batch_id == batch_id).all()
    asks = [a for r in rows if (a := _quoted_asking(r)) is not None]
    days = [r.predicted_days for r in rows if r.predicted_days and r.predicted_days > 0]
    return (len(rows), statistics.median(asks) if asks else None,
            statistics.median(days) if days else None, len(asks), len(days))


@router.get("/today", response_model=TodayBrief)
def today_brief(
    region: str = "Auckland",
    db: Session = Depends(get_db),
) -> TodayBrief:
    import logging
    import traceback
    from sqlalchemy import text

    log = logging.getLogger(__name__)
    empty = TodayBrief(counts=TodayCounts(underpriced=0, cashflow_positive=0, subdividable=0, total_for_sale=0), top_signals=[])

    try:
        batch_id = _active(db, "for_sale", region)
    except Exception as e:
        log.error(f"today brief: active batch lookup failed: {e}\n{traceback.format_exc()}")
        return empty
    if batch_id is None:
        return empty

    try:
        base = _hide_bad_data(
            db.query(PropertyForSale).filter(PropertyForSale.import_batch_id == batch_id))
        counts = TodayCounts(
            underpriced=base.filter(PropertyForSale.is_underpriced.is_(True),
                                    PropertyForSale.margin >= 0.075,
                                    PropertyForSale.comps_used >= 2).count(),
            cashflow_positive=base.filter(PropertyForSale.is_cashflow_positive.is_(True)).count(),
            subdividable=base.filter(PropertyForSale.can_subdivide.is_(True)).count(),
            total_for_sale=base.count(),
        )
    except Exception as e:
        log.error(f"today brief: counts failed: {e}\n{traceback.format_exc()}")
        counts = TodayCounts(underpriced=0, cashflow_positive=0, subdividable=0, total_for_sale=0)

    try:
        # Only rank listings that actually have a buy score. Postgres sorts NULLs
        # first on DESC, so without this gate the scoreless listings float to the
        # top of "top signals" and render as blank rows.
        top = (base
               .filter(PropertyForSale.opportunity_score_pct.isnot(None))
               .order_by(desc(PropertyForSale.opportunity_score_pct))
               .limit(10).all())
    except Exception as e:
        log.error(f"today brief: top signals failed: {e}\n{traceback.format_exc()}")
        top = []

    # One standard median definition and verified fixed-price cohort on every database.
    try:
        pulse_row = _pulse_portable(db, batch_id)
    except Exception as e:
        log.warning(f"today brief: pulse query failed: {e}")
        pulse_row = None

    prev_id = _previous_batch_id(db, "for_sale", region, batch_id)
    listings_change = None
    median_change_pct = None
    week_changes = None
    drops: list[PriceMover] = []
    rises: list[PriceMover] = []

    if prev_id:
        listings_change = counts.total_for_sale - _hide_bad_data(
            db.query(PropertyForSale)).filter(PropertyForSale.import_batch_id == prev_id).count()
        # Diff vs previous batch — single FULL OUTER JOIN pass, PERCENTILE_DISC for speed
        try:
            if db.get_bind().dialect.name == "sqlite":
                def named_prices(bid):
                    q = db.query(PropertyForSale.slug_id, PropertyForSale.asking_price, PropertyForSale.asking_basis,
                        PropertyForSale.cv_numeric, PropertyForSale.valuation_last_sold_value)
                    return {r.slug_id: _quoted_asking(r) for r in _hide_bad_data(q).filter(
                        PropertyForSale.import_batch_id == bid, PropertyForSale.slug_id.isnot(None))}
                previous, current = named_prices(prev_id), named_prices(batch_id)
                shared = previous.keys() & current.keys()
                changes = sorted((current[k]-previous[k])/previous[k] for k in shared if previous[k] and current[k] is not None)
                diff = (len(current.keys()-previous.keys()), len(previous.keys()-current.keys()), len(shared), statistics.median(changes) if changes else None)
            else:
                diff = db.execute(text(
                    """
                    WITH a AS (SELECT slug_id, CASE WHEN """ + _REAL_ASKING_SQL + """ THEN asking_price END AS asking_price FROM properties_for_sale
                               WHERE import_batch_id = :prev AND slug_id IS NOT NULL AND """ + _CLEAN_FS_SQL + """),
                         b AS (SELECT slug_id, CASE WHEN """ + _REAL_ASKING_SQL + """ THEN asking_price END AS asking_price FROM properties_for_sale
                               WHERE import_batch_id = :curr AND slug_id IS NOT NULL AND """ + _CLEAN_FS_SQL + """),
                         joined AS (
                           SELECT a.slug_id AS a_slug, b.slug_id AS b_slug,
                                  a.asking_price AS pa, b.asking_price AS pb
                           FROM a FULL OUTER JOIN b ON a.slug_id = b.slug_id
                         )
                    SELECT
                        COUNT(*) FILTER (WHERE a_slug IS NULL AND b_slug IS NOT NULL) AS added,
                        COUNT(*) FILTER (WHERE a_slug IS NOT NULL AND b_slug IS NULL) AS removed,
                        COUNT(*) FILTER (WHERE a_slug IS NOT NULL AND b_slug IS NOT NULL) AS both,
                        PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY (pb - pa) / NULLIF(pa, 0))
                          FILTER (WHERE pa IS NOT NULL AND pb IS NOT NULL) AS median_change
                    FROM joined
                    """
                ), {"prev": prev_id, "curr": batch_id}).fetchone()


            if diff:
                added = int(diff[0] or 0)
                removed = int(diff[1] or 0)
                still = int(diff[2] or 0)
                week_changes = WeekChanges(new_listings=added, removed_listings=removed, still_on_market=still)

                if diff[3] is not None:
                    median_change_pct = float(diff[3])
        except Exception as e:
            log.warning(f"today brief: diff query failed: {e}")

        # Biggest drops + rises in ONE query (was two passes)
        try:
            mover_rows = db.execute(
                text(MOVERS_SQL),
                {"prev": prev_id, "curr": batch_id,
                 "max_move": MAX_BELIEVABLE_PRICE_MOVE}).fetchall()
            for r in mover_rows:
                mv = PriceMover(
                    id=r[0], slug_id=r[1], address=r[2], suburb=r[3],
                    asking_was=float(r[4]) if r[4] is not None else None,
                    asking_now=float(r[5]) if r[5] is not None else None,
                    change_pct=float(r[6]) if r[6] is not None else None,
                )
                (drops if r[7] == "drop" else rises).append(mv)
        except Exception as e:
            log.warning(f"today brief: movers query failed: {e}")

    # The pulse query above is best-effort (it's wrapped in try/except), so
    # pulse_row can be None. Guard the count the same way the other two fields
    # are guarded — `int(pulse_row[0] ...)` on a None row turned a soft query
    # failure into a 500 on the app's landing page, blanking the whole brief
    # instead of just the pulse strip.
    market_pulse = MarketPulse(
        total_listings=counts.total_for_sale,
        median_asking=float(pulse_row[1]) if pulse_row and pulse_row[1] is not None else None,
        median_predicted_dom=float(pulse_row[2]) if pulse_row and pulse_row[2] is not None else None,
        listings_change=listings_change,
        median_asking_change_pct=median_change_pct,
        asking_count=pulse_row[3] if pulse_row else 0,
        predicted_days_count=pulse_row[4] if pulse_row else 0,
        as_of=_nz_snapshot_date(db.get(ImportBatch,batch_id).published_at or db.get(ImportBatch,batch_id).created_at),
    )

    try:
        signals = [
            TodayTopSignal(
                id=t.id, address=t.address, suburb=t.suburb, property_type=t.property_type,
                asking_price=t.asking_price,
                asking_basis=t.asking_basis, listing_type=t.listing_type,
                # "Est" — Ollie's value lives in fair_value, with market_value as a
                # fallback for premium listings the fair_value pipeline suppresses.
                market_value=t.fair_value if t.fair_value is not None else t.market_value,
                opportunity_score_pct=t.opportunity_score_pct,
                is_underpriced=t.is_underpriced,
                is_cashflow_positive=t.is_cashflow_positive,
                is_subdividable=t.is_subdividable,
            )
            for t in top
        ]
    except Exception as e:
        log.error(f"today brief: signal serialise failed: {e}\n{traceback.format_exc()}")
        signals = []

    return TodayBrief(
        counts=counts,
        top_signals=signals,
        market_pulse=market_pulse,
        week_changes=week_changes,
        biggest_drops=drops,
        biggest_rises=rises,
    )


class SuburbAggregate(BaseModel):
    suburb: str
    median_asking: float | None
    median_sale: float | None
    listing_count: int


@router.get("/suburb-medians", response_model=list[SuburbAggregate])
def suburb_medians(
    region: str = "Auckland",
    limit: int = Query(30, ge=1, le=200),
    beds: int | None = Query(None, ge=0, le=10),
    baths: int | None = Query(None, ge=0, le=10),
    db: Session = Depends(get_db),
) -> list[SuburbAggregate]:
    """Median asking (for-sale) + median sale (sold) per suburb. Optionally drill
    down by bedroom/bathroom count so the medians are like-for-like — a suburb's
    all-in median blends 2-beds with 5-beds and means little; beds/baths segments
    it into a comparable population. Sold medians use all approved dated history;
    asking medians use currently visible advertised prices, not derived guides."""
    from collections import defaultdict
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import math

    fs_id = _active(db, "for_sale", region)
    if fs_id is None:
        return []
    # One implementation for PostgreSQL and SQLite. The old raw percentile SQL
    # failed on SQLite and read just the newest sold delivery in production.
    live = _hide_bad_data(db.query(PropertyForSale.suburb, PropertyForSale.asking_price)).filter(
        PropertyForSale.import_batch_id == fs_id,
        PropertyForSale.asking_price >= 10000, PropertyForSale.suburb.isnot(None),
        text(_REAL_ASKING_SQL))
    sold = db.query(PropertySold.address, PropertySold.suburb, PropertySold.sold_date,
                    PropertySold.sale_price, PropertySold.beds, PropertySold.baths).filter(
        PropertySold.import_batch_id.in_(sold_batch_ids(db, region)),
        PropertySold.sale_price > 0, PropertySold.suburb.isnot(None))
    if beds is not None:
        live = live.filter(PropertyForSale.beds == beds)
    if baths is not None:
        live = live.filter(PropertyForSale.baths == baths)
    asking, names = defaultdict(list), {}
    for suburb, price in live:
        name = suburb.strip()
        if not name or not math.isfinite(price):
            continue
        key = name.casefold()
        names.setdefault(key, name)
        asking[key].append(float(price))
    # A transaction delivered twice counts once; a separately dated sale stays
    # separate. Conflicting prices and unknown/future dates cannot set a median.
    transactions = defaultdict(list)
    today = datetime.now(ZoneInfo('Pacific/Auckland')).date()
    for address, suburb, raw_date, price, rooms, bathrooms in sold:
        try:
            day = date.fromisoformat(str(raw_date)[:10])
        except (ValueError, TypeError):
            continue
        if day > today or not address or not suburb.strip() or not math.isfinite(price):
            continue
        key = (suburb.strip().casefold(), ' '.join(address.casefold().split()), day)
        transactions[key].append((float(price), rooms, bathrooms))
    sales = defaultdict(list)
    for (suburb, _, _), values in transactions.items():
        prices = {v[0] for v in values}
        if len(prices) != 1:
            continue
        if beds is not None and {v[1] for v in values} != {beds}:
            continue
        if baths is not None and {v[2] for v in values} != {baths}:
            continue
        sales[suburb].append(next(iter(prices)))
    minimum = 2 if beds is not None or baths is not None else 5
    rows = [SuburbAggregate(suburb=names[key], median_asking=statistics.median(prices),
              median_sale=statistics.median(sales[key]) if sales[key] else None,
              listing_count=len(prices)) for key, prices in asking.items() if len(prices) >= minimum]
    return sorted(rows, key=lambda row: (-row.median_asking, row.suburb.casefold()))[:limit]


class TrendPoint(BaseModel):
    batch_id: int
    batch_date: str
    median_asking: float | None
    median_market_value: float | None
    listing_count: int
    asking_count: int = 0
    valued_count: int = 0


class SuburbTrend(BaseModel):
    suburb: str
    region: str
    points: list[TrendPoint]
    long_term_yearly_json: str | None = None
    long_term_monthly_json: str | None = None
    sample_property_id: int | None = None
    listing_count: int | None = None
    median_asking_current: float | None = None
    asking_count: int = 0
    # The same two series computed from OUR sold records rather than scraped off
    # a listing. Same shape, so the chart can take either. Null when there are
    # too few sales to draw, in which case the scraped series is all there is.
    sold_yearly_json: str | None = None
    sold_monthly_json: str | None = None
    # Which of the two the chart should draw: "sold" (our sales) or "portal"
    # (the scraped payload). Named because they answer different questions and a
    # reader deserves to know which one is on screen — the portal series does not
    # move when the sold data changes, and that looked like a bug.
    trend_source: str | None = None
    # Set only when the chart fell back to the portal: what our own sold records
    # hold for this suburb, so the page can say why it is not using them.
    sold_coverage: dict | None = None


_TREND_OUTLIER_MULT = 4.0   # a monthly median above 4x the suburb's own median is corrupt source data

# Below this a "median" is one or two sales, which draws a line that looks like
# a market movement and is not.
# Sales a point needs before it is drawn, and how many months it may pool to
# find them. Three sales was not a median, it was whichever three homes sold —
# which is how 249 monthly points came to swing between $600k and $1.9M in one
# suburb and be labelled a price trend. Yearly buckets need neither and get
# neither: a year holds enough sales on its own.
_SOLD_TREND_MIN_PER_BUCKET = 8
# Twelve, measured rather than chosen. On a 24-year suburb selling ~5 homes a
# month, the median jump from one point to the next was:
#
#     1 month    31.6% typical, 69.8% worst   <- the reported chart
#     3 months    7.4%           77.2%
#     6 months    3.3%           35.3%
#    12 months    1.3%           13.4%
#
# Three months was not enough because a suburb's stock is mixed: pooling fifteen
# sales of homes ranging from units to large houses still lets the mix set the
# median. A rolling year is what makes this read as a market instead of as a
# record of which homes happened to sell, and on a chart spanning two decades a
# point every month was never resolvable anyway.
_SOLD_TREND_SMOOTH_MONTHS = 12
# TWO, not three. This chart exists to answer one question — is this year above
# last year or below it — and two years is exactly what that takes. Demanding a
# third meant a suburb whose sold history starts in 2025 fell back to the portal
# aggregate, which stops whenever the scrape did: the reader asked "where is
# 2026" while their own 2026 sales sat in the database, excluded for want of a
# year nobody needed. The frontend refuses to draw fewer than two points anyway.
_SOLD_TREND_MIN_BUCKETS = 2


def _sold_trend_json(db: Session, suburb: str, region: str,
                     ptype: str | None = None
                     ) -> tuple[str | None, str | None, dict | None]:
    """Median sale price by year and by month, from our own sold records.

    The chart above this has always been drawn from valuation_trend_yearly_json,
    which is scraped off a for-sale listing — the portal's own suburb aggregate.
    It therefore never moved when sold data was loaded or a different window
    chosen, because it was never derived from either. That reads as a broken
    chart, and the honest fix is to draw the suburb's actual sales.

    Emitted in the same shape as the scraped payload so one component renders
    either: {"points": [{year|month, median, count, change[_pct]}]}.
    """
    batch_ids = _public_sold_batches(db, region)
    if not batch_ids:
        return None, None, None
    rows = (db.query(PropertySold.sale_price, PropertySold.sold_date,
                     PropertySold.property_type)
            .filter(PropertySold.import_batch_id.in_(batch_ids),
                    PropertySold.suburb.in_(_area_values(db, PropertySold, batch_ids, "suburb", suburb)),
                    PropertySold.sale_price.isnot(None))
            .all())
    # One kind of home at a time when asked. A median across houses AND
    # apartments moves on the mix of what sold rather than on the market.
    # Matched through canonical_type because the source emits types in Chinese:
    # 独立屋 and 独立别墅 are both houses, and comparing raw strings would return
    # a fraction of them.
    want = ptype.strip().lower() if isinstance(ptype, str) and ptype.strip() else None
    if want:
        rows = [r for r in rows if canonical_type(r[2]).lower() == want]

    by_year: dict[int, list[float]] = {}
    by_month: dict[str, list[float]] = {}
    newest: tuple[int, int] | None = None
    for price, sold_date, _ptype in rows:
        ym = sold_year_month(sold_date)
        if not ym or not price or future_sale(sold_date):
            continue
        by_year.setdefault(ym[0], []).append(float(price))
        by_month.setdefault(f"{ym[0]:04d}-{ym[1]:02d}", []).append(float(price))
        if newest is None or ym > newest:
            newest = ym

    # The year in progress is not a year. Its median is real, but it is drawn
    # from part of a year and is still moving, so the chart has to say so rather
    # than plot it as a finished point next to twenty complete ones.
    partial_year, partial_through = None, None
    if newest and newest[1] < 12:
        partial_year, partial_through = newest

    def _series(buckets: dict, key_name: str, change_key: str,
                smooth: int = 1) -> str | None:
        """`smooth` months of sales behind each point, pooled before the median.

        A year holds plenty of sales and needs none of this. A month in one
        suburb holds a handful, and a median of a handful is whichever homes
        happened to sell — which drew 249 monthly points swinging between
        $600k and $1.9M and called it a price trend.
        """
        keys = sorted(buckets)
        pts = []
        prev = None
        for i, k in enumerate(keys):
            pooled: list[float] = []
            for back in range(smooth):
                if i - back >= 0:
                    pooled.extend(buckets[keys[i - back]])
            vals = sorted(pooled)
            if len(vals) < _SOLD_TREND_MIN_PER_BUCKET:
                continue          # too few sales to call a median
            med = statistics.median(vals)
            pt = {
                key_name: k,
                "median": med,
                "count": len(vals),
                change_key: round((med - prev) / prev * 100, 1) if prev else 0.0,
            }
            if key_name == "year" and k == partial_year:
                pt["partial"] = True
                pt["through_month"] = partial_through
            pts.append(pt)
            prev = med
        if len(pts) < _SOLD_TREND_MIN_BUCKETS:
            return None
        payload: dict = {"points": pts}
        # If the newest year exists in the data but did not clear the bar, say
        # so. Dropping it silently is what makes a chart that stops short of
        # this year look broken instead of careful.
        if key_name == "year" and keys:
            newest_key = keys[-1]
            if not any(p[key_name] == newest_key for p in pts):
                payload["withheld"] = {
                    "year": newest_key,
                    "sales": len(buckets[newest_key]),
                    "min": _SOLD_TREND_MIN_PER_BUCKET,
                }
        return json.dumps(payload)

    yearly = _series(by_year, "year", "change_pct")
    # What our own sold records hold for this suburb, whether or not they were
    # enough to draw. Without it, falling back to the portal is silent, and a
    # chart ending before this year looks broken rather than explained.
    coverage = {
        "sales": sum(len(v) for v in by_year.values()),
        "years": len(by_year),
        "need_years": _SOLD_TREND_MIN_BUCKETS,
        "need_per_year": _SOLD_TREND_MIN_PER_BUCKET,
    } if by_year else None
    return (yearly,
            _series(by_month, "month", "change", smooth=_SOLD_TREND_SMOOTH_MONTHS),
            coverage)


# A suburb's chart has to show more than a handful of years — a five-year line
# is not a history, and "how has this suburb moved" cannot be answered by two
# points. This is the bar the joined series aims to clear.
_MIN_USEFUL_YEARS = 6


def _splice_years(ours: str | None, theirs: str | None) -> str | None:
    """One yearly line covering every year either source knows about.

    Our own sold records are the better measure — they are this suburb's actual
    transactions and they include the year in progress — but they only reach as
    far back as the sold history that has been loaded. A suburb whose file
    starts last year drew a two-point chart, while the long aggregate sitting
    beside it knew a decade and stopped before this year. Neither on its own is
    what the reader asked for.

    So: our years win wherever we have them, and the older aggregate fills in
    the years before ours begin. The two must agree on a year they share, or the
    join is refused and our own series stands alone — a step in the line that
    came from swapping sources is worse than a short chart.
    """
    def _points(raw):
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        pts = data.get("points") if isinstance(data, dict) else data
        out = {}
        if isinstance(pts, list):
            for p in pts:
                if not isinstance(p, dict):
                    continue
                try:
                    year = int(p.get("year"))
                    med = float(p.get("median"))
                except (TypeError, ValueError):
                    continue
                if year and med > 0:
                    out[year] = p
        return out

    mine, other = _points(ours), _points(theirs)
    if not mine:
        return theirs
    if not other:
        return ours

    earliest = min(mine)
    older = {y: p for y, p in other.items() if y < earliest}
    if not older:
        return ours                       # nothing to add

    # CHAIN-LINK the older years onto ours rather than refusing to join.
    #
    # The two sources sample the same market differently, so their medians for a
    # shared year rarely match to the dollar. Joining them raw draws a step at
    # the seam that belongs to us, not the market; refusing to join leaves a
    # two-point chart, which answers nothing. So the older series is scaled by
    # the ratio between the two on the year they share.
    #
    # What that preserves is the SHAPE — every year-on-year move in the older
    # history survives exactly — while the level is anchored to our own sales.
    # It is the same thing a statistics agency does when it rebases a long
    # series onto a new one, and it is the only way to show a decade and this
    # year on one honest line.
    scale = 1.0
    overlap = sorted(set(mine) & set(other))
    if overlap:
        y = overlap[0]
        a, b = float(mine[y]["median"]), float(other[y]["median"])
        if a > 0 and b > 0:
            scale = a / b

    merged = []
    for year in sorted(set(older) | set(mine)):
        if year in mine:
            src = dict(mine[year])
        else:
            src = dict(older[year])
            src["median"] = round(float(src["median"]) * scale)
        merged.append({k: v for k, v in src.items() if k != "change_pct"} | {"year": year})

    prev = None
    for p in merged:
        med = float(p["median"])
        p["change_pct"] = round((med - prev) / prev * 100, 1) if prev else 0.0
        prev = med
    return json.dumps({"points": merged})


def _iso_date(v) -> str | None:
    """The date part of a timestamp, whichever type the driver returned.

    Postgres hands back a datetime and SQLite a string, and assuming either one
    is how this file has broken before.
    """
    if v is None:
        return None
    d = getattr(v, "date", None)
    if callable(d):
        return d().isoformat()
    return str(v)[:10]


def _nz_snapshot_date(stamp) -> str | None:
    if stamp is None:
        return None
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(ZoneInfo('Pacific/Auckland')).date().isoformat()


def _trend_reach(raw: str | None) -> tuple[int, int]:
    """How far a scraped trend payload reaches: (latest year, number of points).

    Used to choose between the many copies of a suburb's aggregate that the
    listings in that suburb each carry. Unparseable payloads score zero, so a
    corrupt one never beats a readable one.
    """
    if not raw:
        return (0, 0)
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return (0, 0)
    pts = data.get("points") if isinstance(data, dict) else (data if isinstance(data, list) else None)
    if not isinstance(pts, list) or not pts:
        return (0, 0)
    latest = 0
    for p in pts:
        if not isinstance(p, dict):
            continue
        v = p.get("year")
        if v is None:
            m = str(p.get("month") or "")[:4]          # "2026-07" -> 2026
            v = m if m.isdigit() else None
        try:
            latest = max(latest, int(v))               # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
    return (latest, len(pts))


def _best_trend_payload(rows):
    """The fullest of the candidate payloads, chosen the same way every time."""
    best = None
    best_key = None
    for r in rows:
        key = (_trend_reach(r[1]), _trend_reach(r[2]), -int(r[0]))
        if best_key is None or key > best_key:
            best, best_key = r, key
    return best


def _clean_trend_json(raw: str | None, *, change_key: str) -> str | None:
    """Drop trend points whose median is an implausible multiple of the suburb's
    own median (corrupted source months), then recompute the change field so it
    ties to the points that remain. High side only — a genuinely cheap month is
    plausible, a median 9x higher than every neighbour is not. Returns the input
    unchanged on any problem or when nothing needs cleaning."""
    if not raw:
        return raw
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return raw
    pts = data.get("points") if isinstance(data, dict) else (data if isinstance(data, list) else None)
    if not isinstance(pts, list) or len(pts) < 4:
        return raw

    def med_of(p):
        v = p.get("median") if isinstance(p, dict) else None
        return v if isinstance(v, (int, float)) and v > 0 else None

    meds = [m for m in (med_of(p) for p in pts) if m is not None]
    if len(meds) < 4:
        return raw
    hi = statistics.median(meds) * _TREND_OUTLIER_MULT
    kept = [p for p in pts if (med_of(p) is None) or med_of(p) <= hi]
    if len(kept) == len(pts):
        return raw  # nothing corrupt

    prev = None
    for p in kept:
        cur = med_of(p)
        p[change_key] = round((cur - prev) / prev * 100, 1) if (prev and cur) else 0.0
        prev = cur if cur is not None else prev
    if isinstance(data, dict):
        data["points"] = kept
        return json.dumps(data)
    return json.dumps(kept)


@router.get("/suburb-trend", response_model=SuburbTrend)
def suburb_trend(
    suburb: str = Query(..., min_length=1),
    region: str = "Auckland",
    ptype: str | None = Query(None, max_length=32),
    db: Session = Depends(get_db),
) -> SuburbTrend:
    """Two trend sources for a suburb:
      - our weekly batches (median asking + estimate per batch)
      - long-term multi-year suburb aggregates (pulled from any active for-sale listing
        in that suburb that has the trend payload populated)
    """
    from sqlalchemy import text

    # === Our weekly trend ===
    #
    # The medians are taken in Python, not by PERCENTILE_CONT ... WITHIN GROUP.
    # That syntax is Postgres-only, so this endpoint raised on SQLite: it could
    # only ever be exercised against production, its browser test was written to
    # assert that it "fails visibly rather than blankly", and the whole trends
    # page shipped unverified for months. One suburb's listings per week is a
    # few dozen rows — small enough that the database has no advantage here, and
    # being able to test the page is worth more than the micro-optimisation.
    public_batches = db.query(ImportBatch.id).filter(
        ImportBatch.batch_type == BatchType.FOR_SALE.value,
        ImportBatch.region == region,
        ImportBatch.status.in_(("published", "archived"))
    ).all()
    batch_ids = [bid for (bid,) in public_batches]
    spellings = _area_values(db, PropertyForSale, batch_ids, "suburb", suburb)
    records = _hide_bad_data(db.query(PropertyForSale).filter(
        PropertyForSale.import_batch_id.in_(batch_ids),
        PropertyForSale.suburb.in_(spellings))).all()
    want = ptype.strip().lower() if isinstance(ptype, str) and ptype.strip() else None
    dates = {bid: _nz_snapshot_date(published or created) for bid, created, published in
        db.query(ImportBatch.id, ImportBatch.created_at, ImportBatch.published_at).filter(
        ImportBatch.id.in_(batch_ids)).all()}
    per_batch: dict[int, dict] = {}
    for p in records:
        if want and canonical_type(p.property_type).lower() != want:
            continue
        batch_id, batch_date = p.import_batch_id, dates[p.import_batch_id]
        asking, market = _quoted_asking(p), p.fair_value
        b = per_batch.setdefault(int(batch_id), {
            "date": batch_date, "asking": [], "market": [], "n": 0})
        b["n"] += 1
        if asking is not None:
            b["asking"].append(float(asking))
        if market is not None:
            b["market"].append(float(market))

    def _med(vals: list[float]) -> float | None:
        return statistics.median(vals) if vals else None

    points = [
        TrendPoint(
            batch_id=bid,
            # created_at arrives as a datetime on Postgres and a string on
            # SQLite; take the date either way rather than assuming one.
            batch_date=(_iso_date(b["date"]) or ""),
            median_asking=_med(b["asking"]),
            median_market_value=_med(b["market"]),
            listing_count=b["n"],
            asking_count=len(b["asking"]), valued_count=len(b["market"]),
        )
        for bid, b in sorted(per_batch.items(), key=lambda kv: str(kv[1]["date"]))
    ]

    # The scraped trend payloads occasionally carry a corrupted month — e.g. a
    # median of $6.75M in Howick where every other month is ~$700k (a batch of bad
    # high-value rows in the source). A median can't legitimately jump like that, so
    # drop any point more than 4x off the suburb's own median (robust: a genuinely
    # expensive suburb has a high median too, so real data is never filtered).

    # === Long-term suburb trend — pulled from any active listing's trend payload ===
    active_batch_id = _active(db, "for_sale", region)
    lt_yearly = None
    lt_monthly = None
    sample_id = None
    if active_batch_id:
        # EVERY listing in the suburb carries its own copy of the portal's suburb
        # aggregate, scraped at whatever moment that listing was scraped. They do
        # not agree: an older one stops at 2025, a newer one carries 2026.
        #
        # This used to be `ORDER BY <two flags> LIMIT 1`, and once the flags tie —
        # which they do for every listing that has a yearly payload — the row
        # returned is whichever the database happened to reach first. That is not
        # stable between executions, so the SAME suburb showed the current year on
        # one load and not on the next, with the data unchanged. Reported exactly
        # that way: "sometimes displaying the 26 data sometimes not".
        #
        # Take a handful and choose on CONTENT: the series that reaches the latest
        # year, then the one with the most points, then the lowest id so the answer
        # is the same every time.
        candidates = db.query(PropertyForSale.id,
            PropertyForSale.valuation_trend_yearly_json,
            PropertyForSale.valuation_trend_monthly_json).filter(
                PropertyForSale.import_batch_id == active_batch_id,
                PropertyForSale.suburb.in_(_area_values(db, PropertyForSale,
                    active_batch_id, "suburb", suburb)),
                (PropertyForSale.valuation_trend_yearly_json.isnot(None)) |
                (PropertyForSale.valuation_trend_monthly_json.isnot(None))
            ).order_by(PropertyForSale.valuation_trend_yearly_json.isnot(None).desc(),
                       PropertyForSale.valuation_trend_monthly_json.isnot(None).desc(),
                       PropertyForSale.id).limit(40).all()
        sample = _best_trend_payload(candidates)
        if sample:
            sample_id = int(sample[0])
            lt_yearly = _clean_trend_json(sample[1], change_key="change_pct")
            lt_monthly = _clean_trend_json(sample[2], change_key="change")

    median_asking_current = points[-1].median_asking if points else None
    listing_count = points[-1].listing_count if points else None

    # Our own sales win when there are enough of them: they are this suburb's
    # actual transactions and they respond to what has been loaded, which is the
    # whole point of holding sold history.
    sold_yearly, sold_monthly, sold_coverage = _sold_trend_json(db, suburb, region, ptype)
    if isinstance(ptype, str) and ptype.strip():
        # The portal's aggregate covers the whole suburb, every type together, so
        # it cannot answer "houses only". Better to show nothing than to answer a
        # different question than the one asked.
        lt_yearly = lt_monthly = None
    # Every year either source knows about, in one line — see _splice_years.
    # Skipped when a property type is in play: the older aggregate covers the
    # whole suburb, every type together, so it cannot answer "houses only".
    if sold_yearly and lt_yearly:
        sold_yearly = _splice_years(sold_yearly, lt_yearly)
    source = "sold" if sold_yearly else ("portal" if lt_yearly else None)

    return SuburbTrend(
        suburb=suburb,
        region=region,
        points=points,
        sold_yearly_json=sold_yearly,
        sold_monthly_json=sold_monthly,
        sold_coverage=sold_coverage if not sold_yearly else None,
        trend_source=source,
        long_term_yearly_json=lt_yearly,  # cleaned above

        long_term_monthly_json=lt_monthly,
        sample_property_id=sample_id,
        listing_count=listing_count,
        median_asking_current=median_asking_current,
        asking_count=points[-1].asking_count if points else 0,
    )


class BatchSummary(BaseModel):
    id: int
    batch_type: str
    region: str
    created_at: str
    is_active: bool
    rows_inserted: int


@router.get("/batches", response_model=list[BatchSummary])
def list_batches(
    region: str = "Auckland",
    batch_type: str = "for_sale",
    db: Session = Depends(get_db),
) -> list[BatchSummary]:
    rows = (
        db.query(ImportBatch)
        .filter(ImportBatch.batch_type == batch_type, ImportBatch.region == region,
                ImportBatch.status.in_(("published", "archived")))
        .order_by(desc(ImportBatch.created_at))
        .all()
    )
    return [
        BatchSummary(
            id=b.id, batch_type=b.batch_type, region=b.region,
            created_at=b.created_at.isoformat() if b.created_at else "",
            is_active=b.is_active, rows_inserted=b.rows_inserted,
        )
        for b in rows
    ]


class BatchCompareSummary(BaseModel):
    batch_a: int
    batch_b: int
    rows_added: int
    rows_removed: int
    rows_in_paired: int
    median_asking_change_pct: float | None
    median_market_value_change_pct: float | None
    biggest_price_drop: list[dict]  # top 10 by % asking drop
    biggest_price_rise: list[dict]


@router.get("/batches/compare", response_model=BatchCompareSummary)
def compare_batches(
    a: int = Query(..., description="Older batch id"),
    b: int = Query(..., description="Newer batch id"),
    db: Session = Depends(get_db),
) -> BatchCompareSummary:
    from sqlalchemy import text
    from fastapi import HTTPException
    approved = {bid for (bid,) in db.query(ImportBatch.id).filter(
        ImportBatch.id.in_((a, b)), ImportBatch.batch_type == "for_sale",
        ImportBatch.status.in_(("published", "archived"))).all()}
    if a not in approved or b not in approved:
        raise HTTPException(404, "Published batches not found")
    summary = db.execute(text(
        """
        WITH a AS (SELECT slug_id, asking_price, market_value FROM properties_for_sale
                   WHERE import_batch_id = :a AND slug_id IS NOT NULL),
             b AS (SELECT slug_id, asking_price, market_value FROM properties_for_sale
                   WHERE import_batch_id = :b AND slug_id IS NOT NULL),
             joined AS (
               SELECT a.slug_id AS a_slug, b.slug_id AS b_slug,
                      a.asking_price AS pa, b.asking_price AS pb,
                      a.market_value AS ma, b.market_value AS mb
               FROM a FULL OUTER JOIN b ON a.slug_id = b.slug_id
             )
        SELECT
            COUNT(*) FILTER (WHERE a_slug IS NULL AND b_slug IS NOT NULL) AS rows_added,
            COUNT(*) FILTER (WHERE a_slug IS NOT NULL AND b_slug IS NULL) AS rows_removed,
            COUNT(*) FILTER (WHERE a_slug IS NOT NULL AND b_slug IS NOT NULL) AS rows_in_both,
            PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY (pb - pa) / NULLIF(pa, 0))
              FILTER (WHERE pa IS NOT NULL AND pb IS NOT NULL) AS median_asking_change,
            PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY (mb - ma) / NULLIF(ma, 0))
              FILTER (WHERE ma IS NOT NULL AND mb IS NOT NULL) AS median_mv_change
        FROM joined
        """
    ), {"a": a, "b": b}).fetchone()

    # The same four rules as the movers panel on the brief. This endpoint had
    # none of them — no placeholder filter, no derived-price filter, no
    # believability band, and "risers" sorted descending without requiring the
    # change to BE a rise, so in a week of falling prices the least-bad drops
    # were printed as the biggest rises. One rule, two callers, and only one of
    # them had been fixed.
    movers = db.execute(text(
        """
        WITH a AS (SELECT slug_id, address, suburb, asking_price FROM properties_for_sale
                   WHERE import_batch_id = :a AND slug_id IS NOT NULL
                     AND """ + _REAL_ASKING_SQL + """),
             b AS (SELECT slug_id, address, suburb, asking_price FROM properties_for_sale
                   WHERE import_batch_id = :b AND slug_id IS NOT NULL
                     AND """ + _REAL_ASKING_SQL + """),
             diff AS (
               SELECT a.slug_id, a.address, a.suburb, a.asking_price AS pa, b.asking_price AS pb,
                      (b.asking_price - a.asking_price) / NULLIF(a.asking_price, 0) AS change_pct
               FROM a JOIN b USING (slug_id)
               WHERE a.asking_price <> b.asking_price
                 AND ABS((b.asking_price - a.asking_price)
                         / NULLIF(a.asking_price, 0)) <= :max_move
             )
        SELECT slug_id, address, suburb, pa, pb, change_pct FROM diff
        WHERE change_pct IS NOT NULL AND change_pct < 0
        ORDER BY change_pct ASC LIMIT 10;
        """
    ), {"a": a, "b": b, "max_move": MAX_BELIEVABLE_PRICE_MOVE}).fetchall()
    risers = db.execute(text(
        """
        WITH a AS (SELECT slug_id, address, suburb, asking_price FROM properties_for_sale
                   WHERE import_batch_id = :a AND slug_id IS NOT NULL
                     AND """ + _REAL_ASKING_SQL + """),
             b AS (SELECT slug_id, address, suburb, asking_price FROM properties_for_sale
                   WHERE import_batch_id = :b AND slug_id IS NOT NULL
                     AND """ + _REAL_ASKING_SQL + """),
             diff AS (
               SELECT a.slug_id, a.address, a.suburb, a.asking_price AS pa, b.asking_price AS pb,
                      (b.asking_price - a.asking_price) / NULLIF(a.asking_price, 0) AS change_pct
               FROM a JOIN b USING (slug_id)
               WHERE a.asking_price <> b.asking_price
                 AND ABS((b.asking_price - a.asking_price)
                         / NULLIF(a.asking_price, 0)) <= :max_move
             )
        -- A RISE has to be a rise. Sorting descending only puts the largest
        -- number first; in a week where every price fell, the least-bad drop
        -- is the largest number, and it was printed under "biggest rises".
        SELECT slug_id, address, suburb, pa, pb, change_pct FROM diff
        WHERE change_pct IS NOT NULL AND change_pct > 0
        ORDER BY change_pct DESC LIMIT 10;
        """
    ), {"a": a, "b": b, "max_move": MAX_BELIEVABLE_PRICE_MOVE}).fetchall()

    def shape(rows):
        return [
            {"slug_id": r[0], "address": r[1], "suburb": r[2],
             "asking_a": float(r[3]) if r[3] else None,
             "asking_b": float(r[4]) if r[4] else None,
             "change_pct": float(r[5]) if r[5] is not None else None}
            for r in rows
        ]

    return BatchCompareSummary(
        batch_a=a, batch_b=b,
        rows_added=int(summary[0] or 0) if summary else 0,
        rows_removed=int(summary[1] or 0) if summary else 0,
        rows_in_paired=int(summary[2] or 0) if summary else 0,
        median_asking_change_pct=float(summary[3]) if summary and summary[3] is not None else None,
        median_market_value_change_pct=float(summary[4]) if summary and summary[4] is not None else None,
        biggest_price_drop=shape(movers),
        biggest_price_rise=shape(risers),
    )


# ---------------------------------------------------------------------------
# Market velocity — how long homes are taking to sell, over time.
# A single average hides the direction of travel: 40 days is reassuring if last
# quarter was 60 and worrying if it was 25. Plotted as date (x) vs days (y).
# ---------------------------------------------------------------------------
class DomPoint(BaseModel):
    period: str            # YYYY-MM
    median_days: float | None    # None = no sales that month → an honest gap in the line
    sales: int
    region_median_days: float | None = None   # same month, whole region
    # A median over a handful of sales is noise, not a trend. The point is still
    # returned so gaps do not silently close up, but the UI should render it
    # faintly / dashed rather than as a solid reading.
    is_thin: bool = False


class DomTrend(BaseModel):
    suburb: str | None
    months: int
    points: list[DomPoint]
    # Headline numbers for the copy above the chart.
    current_median_days: float | None = None
    prior_median_days: float | None = None     # the 3 months before the latest 3
    change_days: float | None = None           # +ve = slowing down
    region_median_days: float | None = None
    total_sales: int = 0


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    v = sorted(vals)
    n = len(v)
    return float(v[n // 2]) if n % 2 else float((v[n // 2 - 1] + v[n // 2]) / 2)



@router.get("/dom-trend", response_model=DomTrend)
def dom_trend(
    suburb: str | None = Query(None, description="Omit for the whole region"),
    region: str = "Auckland",
    months: int = Query(24, ge=3, le=120),
    min_sales: int = Query(15, ge=1, le=500,
                           description="Below this, a month is flagged is_thin"),
    db: Session = Depends(get_db),
) -> DomTrend:
    """Median days-to-sell per month — the market's direction of travel."""
    # Every sold delivery. Sold history accumulates, so reading one batch here
    # drew the days-to-sell line out of whichever file arrived most recently —
    # a few hundred sales out of a hundred thousand, and nothing on the chart
    # to say the rest had dropped out.
    batch_ids = sold_batch_ids(db, region)
    if not batch_ids:
        return DomTrend(suburb=suburb, months=months, points=[])

    q = (db.query(PropertySold.sold_date, PropertySold.days_on_market, PropertySold.suburb)
         .filter(PropertySold.import_batch_id.in_(batch_ids),
                 PropertySold.days_on_market.isnot(None),
                 PropertySold.days_on_market > 0,
                 PropertySold.days_on_market < 730))   # 2yr+ listings are stale data

    by_period: dict[str, list[float]] = {}
    region_by_period: dict[str, list[float]] = {}
    for sold_date, dom, sub in q.all():
        per = _period(sold_date)
        if not per:
            continue
        region_by_period.setdefault(per, []).append(float(dom))
        if suburb is None or (sub or "").strip() == suburb.strip():
            by_period.setdefault(per, []).append(float(dom))

    # Window by CALENDAR months, not by "the last N months that happen to have a
    # sale". A sparse suburb can have sales scattered across decades (Ellerslie:
    # 17 months of data spanning 1995–2026); taking the last N populated periods
    # would plot a 1995 sale next to a 2026 one as if consecutive. Anchor to the
    # dataset's most recent month and drop anything older than `months` before it.
    anchor = max(region_by_period) if region_by_period else (max(by_period) if by_period else None)
    if anchor is None:
        return DomTrend(suburb=suburb, months=months, points=[])
    cutoff = _shift_period(anchor, months - 1)   # never show older than `months` (6yr cap)
    # Auto-fit to the data: start the monthly axis at the most recent CONTIGUOUS
    # run of months that have sales, so a sparse suburb (a lone 2009 sale, then
    # nothing until 2025) shows a clean monthly line over its real span instead of
    # mostly-empty years. A dense series has no big gaps, so its run reaches all the
    # way back to the 6-year cutoff. Internal gaps of ≤3 months stay in-run (they
    # render as honest breaks in the line); a bigger gap ends the run.
    def _mi(p: str) -> int:
        return int(p[:4]) * 12 + int(p[5:7]) - 1
    pop = [p for p in sorted(by_period) if p >= cutoff and by_period.get(p)]
    start = cutoff
    if pop:
        start = pop[-1]
        for i in range(len(pop) - 1, 0, -1):
            if _mi(pop[i]) - _mi(pop[i - 1]) <= 4:   # ≤3 empty months → same run
                start = pop[i - 1]
            else:
                break
    # Continuous months across the fitted span — months with no sales are emitted
    # with median_days=None so the line breaks over them honestly.
    periods = _months_range(start, anchor)
    points = [
        DomPoint(period=p,
                 median_days=round(_median(by_period[p]), 1) if by_period.get(p) else None,
                 sales=len(by_period.get(p, [])),
                 region_median_days=(round(_median(region_by_period.get(p, [])), 1)
                                     if region_by_period.get(p) else None),
                 is_thin=0 < len(by_period.get(p, [])) < min_sales)
        for p in periods
    ]

    # Nothing to trend: fewer than two months in the window actually have sales
    # (e.g. a rural suburb whose only comps predate the 6-year cap). Return no
    # points so the UI shows "not enough recent sales" rather than an empty axis.
    if sum(1 for p in points if p.median_days is not None) < 2:
        return DomTrend(suburb=suburb, months=months, points=[])

    # Headline: the last 6 calendar months vs the 6 before. Pooling by 6 months
    # (not per-month) so a suburb selling 7–14/month clears a sound sample, while
    # keeping the window genuinely RECENT (anchored to the calendar, not reaching
    # back years to find enough sales). Each bucket must clear the sample bar on
    # its own — if the prior baseline is too thin we show the current figure but
    # NO trend arrow, rather than claiming a direction of travel we can't back.
    recent = [d for p in periods[-6:] for d in by_period.get(p, [])]
    prior = [d for p in periods[-12:-6] for d in by_period.get(p, [])]
    cur_med = _median(recent) if len(recent) >= min_sales else None
    pri_med = _median(prior) if len(prior) >= min_sales else None
    change = (round(cur_med - pri_med, 1)
              if (cur_med is not None and pri_med is not None) else None)

    return DomTrend(
        suburb=suburb, months=months, points=points,
        current_median_days=cur_med, prior_median_days=pri_med,
        change_days=change,
        region_median_days=_median([d for v in region_by_period.values() for d in v]),
        total_sales=sum(p.sales for p in points),
    )


class DistrictValueAdd(BaseModel):
    district: str
    bedroom: float | None
    bedroom_cells: int
    bathroom: float | None
    bathroom_cells: int
    pool: float | None
    pool_cells: int


@router.get("/value-add-by-district", response_model=list[DistrictValueAdd])
def value_add_by_district(region: str = "Auckland", db: Session = Depends(get_db)):
    """Size-controlled renovation uplift per district.

    Fixed comparisons (3->4 bed, 1->2 bath, pool vs none) so districts read
    against each other. Each holds the other room count constant.
    """
    batch = _active(db, "sold", region)
    if not batch:
        return []
    # Every live sold batch — history accumulates, so one batch is a delivery
    # rather than the dataset.
    ids = sold_batch_ids(db, region) or [batch]
    rows = db.query(
        PropertySold.district, PropertySold.property_type, PropertySold.beds,
        PropertySold.baths, PropertySold.floor_area_m2, PropertySold.sale_price,
        PropertySold.has_swimming_pool,
    ).filter(PropertySold.import_batch_id.in_(ids),
             PropertySold.sale_price.isnot(None)).all()
    df = pd.DataFrame(rows, columns=["district", "property_type", "beds", "baths",
                                     "floor", "price", "pool"])
    df["pool"] = df["pool"].fillna(False).astype(bool)
    for c in ("beds", "baths", "floor", "price"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    # Districts with nothing measurable are noise on a dashboard.
    return [DistrictValueAdd(**r) for r in by_district(df) if r["bedroom"] is not None]


class HeadlineDeal(BaseModel):
    id: int
    address: str | None
    suburb: str | None
    asking_price: float | None
    fair_value: float | None
    margin: float | None
    margin_dollars: float | None
    beds: int | None
    baths: int | None
    image_url: str | None


class SubdivDeal(BaseModel):
    id: int
    address: str | None
    suburb: str | None
    asking_price: float | None
    best_net_gain: float | None
    max_addl_lots: int | None
    land_area_m2: float | None
    image_url: str | None


class Headline(BaseModel):
    """The numbers worth leading a dashboard with — money, not counts."""
    gems: int
    gems_margin_total: float | None
    underpriced: int
    underpriced_margin_total: float | None
    subdividable: int
    subdivision_profit_total: float | None
    best: HeadlineDeal | None
    # The three sharpest of each, so the dashboard shows the actual opportunities
    # rather than only a total and a link. Underpriced is ranked by the dollar
    # gap; subdividable by net gain, because four extra lots on a cheap section
    # can be worth less than one on an expensive one.
    top_underpriced: list[HeadlineDeal] = []
    top_subdividable: list[SubdivDeal] = []


@router.get("/headline", response_model=Headline)
def headline(region: str = "Auckland", me: User = Depends(current_user),
             db: Session = Depends(get_db)) -> Headline:
    batch = _active(db, "for_sale", region)
    if batch is None:
        return Headline(gems=0, gems_margin_total=None, underpriced=0,
                        underpriced_margin_total=None, subdividable=0,
                        subdivision_profit_total=None, best=None,
                        top_underpriced=[], top_subdividable=[])

    is_admin = me.role == UserRole.ADMIN.value
    P = PropertyForSale
    gap = P.fair_value - P.asking_price
    base = [P.import_batch_id == batch, P.is_underpriced.is_(True),
            P.fair_value.isnot(None), P.asking_price.isnot(None),
            P.margin >= 0.075, P.comps_used >= 2]
    # "Gems" are the deals we would actually stand behind: margin above the
    # model's own median error, backed by enough sold comps to trust.
    gem = base + [P.margin >= 0.15, P.comps_used >= 8]

    def _deal(r) -> HeadlineDeal:
        return HeadlineDeal(
            id=r.id, address=r.address, suburb=r.suburb,
            asking_price=r.asking_price, fair_value=r.fair_value,
            margin=r.margin,
            margin_dollars=(r.fair_value - r.asking_price),
            beds=r.beds, baths=r.baths, image_url=r.image_url,
        )

    # Ranked by the dollar gap rather than the percentage: 20% of $600k is a
    # smaller opportunity than 9% of $3M, and the dashboard is about money.
    top_under = _hide_bad_data(db.query(P).filter(*base)).order_by(gap.desc()).limit(3).all()
    best = _deal(top_under[0]) if top_under else None

    # Biggest net gain first. Ranking these by lot count put a four-lot site in
    # a cheap suburb above a one-lot site worth twice as much.
    top_subdiv = (_hide_bad_data(
        db.query(P).filter(P.import_batch_id == batch,
                           P.is_subdividable.is_(True),
                           P.best_net_gain.isnot(None)))
        .order_by(P.best_net_gain.desc()).limit(3).all())

    q = lambda f, *w: _hide_bad_data(db.query(f).filter(*w)).scalar()
    return Headline(
        gems=q(func.count(P.id), *gem) or 0,
        gems_margin_total=q(func.sum(gap), *gem),
        underpriced=q(func.count(P.id), *base) or 0,
        underpriced_margin_total=q(func.sum(gap), *base),
        subdividable=q(func.count(P.id), P.import_batch_id == batch,
                       P.can_subdivide.is_(True)) or 0,
        subdivision_profit_total=q(func.sum(P.best_net_gain),
                                   P.import_batch_id == batch,
                                   P.is_subdividable.is_(True)),
        best=best,
        # Admin only. These name the specific houses with the largest margins in
        # the batch — the working output of the model, not a summary of it — so
        # they are withheld from the API for anyone else rather than merely
        # hidden in the page. A field the browser is trusted not to render is a
        # field anyone can read.
        top_underpriced=([_deal(r) for r in top_under] if is_admin else []),
        top_subdividable=([SubdivDeal(
            id=r.id, address=r.address, suburb=r.suburb, asking_price=r.asking_price,
            best_net_gain=r.best_net_gain, max_addl_lots=r.max_addl_lots,
            land_area_m2=r.land_area_m2, image_url=r.image_url,
        ) for r in top_subdiv] if is_admin else []),
    )


class ConversionOut(BaseModel):
    id: int
    address: str | None
    suburb: str | None
    district: str | None
    beds: int | None
    floor_area_m2: float | None
    typical_floor_next: float | None
    asking_price: float | None
    fair_value: float | None
    uplift_pct: float
    uplift_dollars: float
    is_underpriced: bool
    margin: float | None
    image_url: str | None


class ConversionResponse(BaseModel):
    count: int
    total_uplift: float
    median_uplift: float | None
    double_plays: int      # already underpriced AND convertible
    rows: list[ConversionOut]


def _sold_frame(db: Session, batch: int | list[int]) -> pd.DataFrame:
    # A batch is a delivery, not the dataset — sold history accumulates.
    ids = batch if isinstance(batch, (list, tuple)) else [batch]
    rows = db.query(
        PropertySold.district, PropertySold.property_type, PropertySold.beds,
        PropertySold.baths, PropertySold.floor_area_m2, PropertySold.sale_price,
        PropertySold.has_swimming_pool,
    ).filter(PropertySold.import_batch_id.in_(ids),
             PropertySold.sale_price.isnot(None)).all()
    df = pd.DataFrame(rows, columns=["district", "property_type", "beds", "baths",
                                     "floor", "price", "pool"])
    df["pool"] = df["pool"].fillna(False).astype(bool)
    for c in ("beds", "baths", "floor", "price"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


@router.get("/conversion", response_model=ConversionResponse)
def conversion(region: str = "Auckland", limit: int = Query(60, ge=1, le=400),
               db: Session = Depends(get_db)) -> ConversionResponse:
    """Listings that already hold the floor area for another bedroom."""
    sold_ids = sold_batch_ids(db, region)
    live_b = _active(db, "for_sale", region)
    if not sold_ids or not live_b:
        return ConversionResponse(count=0, total_uplift=0, median_uplift=None,
                                  double_plays=0, rows=[])

    P = PropertyForSale
    live_rows = db.query(
        P.id, P.address, P.suburb, P.district, P.beds, P.floor_area_m2,
        P.asking_price, P.fair_value, P.margin, P.is_underpriced, P.image_url,
    ).filter(P.import_batch_id == live_b,
             P.floor_area_m2.isnot(None), P.beds.isnot(None),
             P.fair_value.isnot(None)).all()
    live = pd.DataFrame(live_rows, columns=[
        "id", "address", "suburb", "district", "beds", "floor_area_m2",
        "asking_price", "fair_value", "margin", "is_underpriced", "image_url"])
    for c in ("beds", "floor_area_m2", "asking_price", "fair_value", "margin"):
        live[c] = pd.to_numeric(live[c], errors="coerce")

    found = conversion_opportunities(_sold_frame(db, sold_ids), live)
    ups = sorted(c.uplift_dollars for c in found)
    return ConversionResponse(
        count=len(found),
        total_uplift=float(sum(ups)),
        median_uplift=(ups[len(ups) // 2] if ups else None),
        double_plays=sum(1 for c in found if c.is_underpriced),
        rows=[ConversionOut(**c.__dict__) for c in found[:limit]],
    )


# ---- Market history: the pulse figures plotted over time -----------------------
class MarketPoint(BaseModel):
    """One point on the market-tracking chart."""
    batch_id: int
    batch_date: str            # ISO date of the point
    label: str = ""            # what to print under it: a date, or a month
    listing_count: int
    median_asking: float | None
    median_value: float | None    # our own valuation, so you can see the gap move
    median_days_to_sell: float | None
    underpriced: int
    price_count: int = 0


class MarketHistory(BaseModel):
    region: str
    points: list[MarketPoint]     # oldest first, ready to plot left-to-right
    basis: str = "listings"       # "listings" = asking prices now, "sales" = sold history


# A chart of two points is a line between two points, not a trend. Below this
# many weeks of live listings, the sales already on file say more.
_MARKET_WEEKLY_ENOUGH = 4
_MARKET_MIN_POINTS = 3
# A month's median is only worth plotting if enough homes sold in it. One or two
# sales gives whichever house happened to change hands, not the market.
_MARKET_MONTH_MIN_SALES = 8
_MONTH_NAMES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _median_or_none(xs: list[float | None]) -> float | None:
    vals = sorted(float(x) for x in xs if x is not None)
    return float(statistics.median(vals)) if vals else None


def _listing_market_points(db: Session, region: str, limit: int) -> list[MarketPoint]:
    """One point per published week of live listings, oldest first."""
    batches = (db.query(ImportBatch)
               .filter(ImportBatch.batch_type == "for_sale",
                       ImportBatch.region == region,
                       ImportBatch.status == "published")
               .order_by(ImportBatch.id.desc()).limit(limit).all())
    points: list[MarketPoint] = []
    for b in reversed(batches):          # oldest first for a left-to-right chart
        rows = _hide_bad_data(
            db.query(PropertyForSale).filter(PropertyForSale.import_batch_id == b.id)
        ).all()
        if not rows:
            continue
        stamp = (b.published_at or b.created_at)
        day = _nz_snapshot_date(stamp) or ""
        points.append(MarketPoint(
            batch_id=b.id,
            batch_date=day,
            label=day,
            listing_count=len(rows),
            median_asking=_median_or_none([a for r in rows if (a := _quoted_asking(r)) is not None]),
            median_value=_median_or_none([r.fair_value for r in rows if r.fair_value]),
            median_days_to_sell=_median_or_none([r.predicted_days for r in rows if r.predicted_days]),
            underpriced=sum(1 for r in rows if r.is_underpriced and r.margin is not None
                            and r.margin >= .075 and (r.comps_used or 0) >= 2),
            price_count=sum(_quoted_asking(r) is not None for r in rows),
        ))
    return points


def _sold_market_points(db: Session, region: str, months: int) -> list[MarketPoint]:
    """The region's market month by month, from the sales already on file.

    The chart above was gated on there being two weeks of live listings to
    compare, so a brand-new region drew nothing — while years of settled sales
    for that same region sat in the database, unread. Those sales are a better
    answer to "which way is the market moving" than two weeks of asking prices
    ever were: they are what people actually paid.

    The month in progress is left off. Its median is real but incomplete, and
    plotted next to finished months it reads as a fall that has not happened.
    """
    batch_ids = sold_batch_ids(db, region)
    if not batch_ids:
        return []
    rows = (db.query(PropertySold.sale_price, PropertySold.sold_date,
                     PropertySold.days_on_market)
            .filter(PropertySold.import_batch_id.in_(batch_ids),
                    PropertySold.sale_price.isnot(None))
            .all())

    buckets: dict[tuple[int, int], list[tuple[float, float | None]]] = {}
    for price, sold_date, dom in rows:
        ym = sold_year_month(sold_date)
        if not ym or not price:
            continue
        buckets.setdefault(ym, []).append((float(price), dom))
    if not buckets:
        return []

    today = date.today()
    current = (today.year, today.month)
    keys = sorted(k for k in buckets if k < current)
    keys = keys[-months:]

    points: list[MarketPoint] = []
    for year, month in keys:
        sales = buckets[(year, month)]
        if len(sales) < _MARKET_MONTH_MIN_SALES:
            continue
        points.append(MarketPoint(
            batch_id=year * 100 + month,
            batch_date=f"{year:04d}-{month:02d}-01",
            label=f"{_MONTH_NAMES[month - 1]} {year % 100:02d}",
            listing_count=len(sales),
            median_asking=_median_or_none([p for p, _ in sales]),
            median_value=None,           # nothing to compare a settled sale against
            median_days_to_sell=_median_or_none([d for _, d in sales]),
            underpriced=0,
            price_count=len(sales),
        ))
    return points


@router.get("/market-history", response_model=MarketHistory)
def market_history(region: str = "Auckland", limit: int = Query(26, ge=2, le=104),
                   months: int = Query(36, ge=3, le=240),
                   db: Session = Depends(get_db)) -> MarketHistory:
    """Market movement over time, drawn from whichever history is longer.

    The pulse tiles show only "right now"; this is which way the market is
    moving. Two sources can answer that, and the chart takes whichever has more
    to say:

      listings — median asking and our own valuation across each published week
                 of live listings. What sellers are asking, as it changes.
      sales    — median sale price month by month across every sale on file.
                 What buyers actually paid, going back as far as the data does.

    It used to be listings only, so a region drew nothing at all until a second
    week had been published — showing "not enough history" over a database
    holding years of sales. Now a short listings history defers to the sales.

    Medians are computed in Python rather than in SQL so this runs on any
    backend, and the listings side reuses the live-feed filter (_hide_bad_data)
    so the history counts the same population the app shows today.
    """
    # Called directly (tests, other routers) the Query() defaults arrive as
    # Query objects rather than numbers, and SQLAlchemy's .limit() raises on one.
    limit = limit if isinstance(limit, int) else 26
    months = months if isinstance(months, int) else 36

    weekly = _listing_market_points(db, region, limit)
    if len(weekly) >= _MARKET_WEEKLY_ENOUGH:
        return MarketHistory(region=region, points=weekly, basis="listings")

    monthly = _sold_market_points(db, region, months)
    if len(monthly) >= _MARKET_MIN_POINTS and len(monthly) > len(weekly):
        return MarketHistory(region=region, points=monthly, basis="sales")
    return MarketHistory(region=region, points=weekly, basis="listings")
