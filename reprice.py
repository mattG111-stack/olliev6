"""Recompute the valuation for stored for-sale listings, in place.

Used in the weekly two-stage flow: after CoreLogic fills blank attributes on the
staged batch, re-price so fair_value / buy price / margin / cashflow / subdivision
reflect the filled numbers *before* the batch goes live.

How it stays faithful:
  - It reconstructs the exact pipeline INPUT from each stored row (the same scrape
    column names the pipeline reads), so the identical code path that ran at
    ingest runs again.
  - It writes back only the pipeline OUTPUT columns (OUTPUT_COLS) — never the
    attributes — using the same mapping ingest uses.
  - `price_display` isn't stored, only the resulting `listing_type`; we rebuild a
    price_display that _detect_listing_type maps back to the stored listing_type.

Trust gate: `validate_noop()` re-prices an UNCHANGED batch and confirms it
reproduces the stored fair_value/buy_price. If it doesn't, the reconstruction is
wrong and must be fixed before this is trusted — we never silently shift prices.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd
from sqlalchemy.orm import Session

from ingest import _to_float, _to_int, _to_str
from models import BatchType, ImportBatch, PropertyForSale, PropertyRent, PropertySold
from prior_price import DERIVED_BASIS, GUIDE_BASIS, stored_price_fields
from pricing.cashflow import RentRates
from pricing.comps import SoldDataset
from pricing.pipeline import run as run_pipeline


def _price_display_for(listing_type: str | None) -> str:
    """Rebuild a price_display that _detect_listing_type maps to listing_type.
    'fixed'/'unknown' need no keyword (fixed is driven by a present asking price)."""
    return {"auction": "auction", "tender": "tender",
            "negotiation": "negotiation"}.get((listing_type or "").lower(), "")


def _row_to_input(p: PropertyForSale) -> dict:
    """A stored listing → the scrape-shaped dict the pipeline reads."""
    return {
        "address": p.address, "suburb": p.suburb, "district": p.district,
        "property_type": p.property_type, "type_of_title": p.type_of_title,
        "zoning": p.zoning,
        "key_bedrooms": p.beds, "key_bathrooms": p.baths, "key_carspaces": p.cars,
        "key_floor_area": p.floor_area_m2, "key_land_area": p.land_area_m2,
        # A stored working estimate is not a newly advertised price. Rebuild it
        # from the retained source anchor, rather than laundering it through
        # the fixed-price branch on the second pricing run.
        **stored_price_fields(p),
        # The feed's own word for how it sells, which is what decides whether
        # this listing is allowed an asking price at all. Rebuilding the price
        # text from listing_type (above) re-derives the CONCLUSION from itself,
        # so a listing filed wrongly once could never be put right by re-pricing
        # it. Rows loaded before this column was kept have None here and fall
        # back to that older reading, exactly as they did before.
        "sale_method": p.sale_method,
        "cv_numeric": p.cv_numeric, "land_value_numeric": p.land_value_numeric,
        "improvement_value_numeric": p.improvement_value_numeric,
        "building_age": p.building_age, "has_swimming_pool": p.has_swimming_pool,
        "days_on_market": p.days_on_market,
        "valuation_last_sold_value": p.valuation_last_sold_value,
        "valuation_last_sold_date": p.valuation_last_sold_date,
        # Independent external valuations — the pipeline uses these as a fallback
        # pricing anchor when the council CV is missing (see _external_anchor).
        # The vendor's own last advertised price, when they have stopped
        # naming one. Carried onto the row by prior_price.carry_forward_prices
        # before this runs.
        "prior_asking_price": p.prior_asking_price,
        "pv_estimate_mid": p.pv_estimate_mid,
        "homes_valuation": p.homes_valuation,
        # A lot count set by hand during the staged review. It has to travel
        # into the pricing run, or the next re-price quietly replaces the
        # operator's number with the model's — and a correction that does not
        # survive the step that comes after it is not a correction.
        "lots_override": p.lots_override,
    }


# The pipeline output columns → how ingest writes them (mirrors ingest.py:512-569).
def _apply_outputs(rec: PropertyForSale, row: dict) -> None:
    rec.market_value = _to_float(row.get("market_value"))
    rec.predicted_list = _to_float(row.get("predicted_list"))
    rec.predicted_days = _to_float(row.get("predicted_days"))
    rec.comps_used = _to_int(row.get("comps_used"))
    rec.confidence = _to_str(row.get("confidence"))
    rec.pred_vs_cv = _to_float(row.get("pred_vs_cv"))
    rec.pred_vs_listing = _to_float(row.get("pred_vs_listing"))
    rec.pred_v35 = _to_float(row.get("pred_v35"))
    rec.pred_v38 = _to_float(row.get("pred_v38"))
    rec.z_weight = _to_float(row.get("z_weight"))
    rec.beta_tier = _to_str(row.get("beta_tier"))
    rec.cv_anchor = _to_float(row.get("cv_anchor"))
    rec.cv_ratio_tier = _to_str(row.get("cv_ratio_tier"))
    rec.correction_used = _to_str(row.get("correction_used"))
    rec.listing_type = _to_str(row.get("listing_type"))
    rec.pricing_path = _to_str(row.get("pricing_path"))
    rec.range_low = _to_float(row.get("range_low"))
    rec.range_high = _to_float(row.get("range_high"))
    rec.subdivision_premium = _to_float(row.get("subdivision_premium"))
    rec.fair_value = _to_float(row.get("fair_value"))
    rec.margin = _to_float(row.get("margin"))
    rec.is_premium = bool(row.get("is_premium", False))
    rec.buy_price = _to_float(row.get("buy_price"))
    rec.area_value = _to_float(row.get("area_value"))
    rec.comp_tier = _to_int(row.get("comp_tier"))
    rec.comps_matched = _to_int(row.get("comps_matched"))
    rec.min_lot_m2 = _to_float(row.get("min_lot_m2"))
    rec.max_addl_lots = _to_float(row.get("max_addl_lots"))
    rec.sections = _to_int(row.get("sections"))
    rec.dwellings = _to_int(row.get("dwellings"))
    rec.section_rate = _to_float(row.get("section_rate"))
    rec.gross_sales = _to_float(row.get("gross_sales"))
    rec.subdivision_profit = _to_float(row.get("subdivision_profit"))
    rec.section_price_per_m2 = _to_float(row.get("section_price_per_m2"))
    rec.section_value_method = _to_str(row.get("section_value_method"))
    rec.services_cost = _to_float(row.get("services_cost"))
    rec.total_subdivided_value = _to_float(row.get("total_subdivided_value"))
    rec.uplift_vs_asking = _to_float(row.get("uplift_vs_asking"))
    rec.est_weekly_rent = _to_float(row.get("est_weekly_rent"))
    rec.est_gross_yield = _to_float(row.get("est_gross_yield"))
    rec.annual_gross_rent = _to_float(row.get("annual_gross_rent"))
    rec.annual_net_rent = _to_float(row.get("annual_net_rent"))
    rec.annual_mortgage = _to_float(row.get("annual_mortgage"))
    rec.annual_cashflow = _to_float(row.get("annual_cashflow"))
    rec.cash_on_cash = _to_float(row.get("cash_on_cash"))
    rec.breakeven_deposit_pct = _to_float(row.get("breakeven_deposit_pct"))
    rec.expected_sale = _to_float(row.get("expected_sale"))
    rec.expected_sale_path = _to_str(row.get("expected_sale_path"))
    rec.expected_sale_band = _to_float(row.get("expected_sale_band"))
    rec.opportunity_score = _to_float(row.get("opportunity_score"))
    rec.opportunity_score_pct = _to_float(row.get("opportunity_score_pct"))
    rec.best_strategy = _to_str(row.get("best_strategy"))
    rec.best_net_gain = _to_float(row.get("best_net_gain"))
    # Cleared as well as set — this must always describe the CURRENT pricing
    # run, never a reason left over from the last one.
    rec.asking_basis = _to_str(row.get("asking_basis"))
    # And when the run priced this listing off the vendor's last advertised
    # figure, that figure has to land on the row.
    #
    # This is what made the carry-forward rescue nothing. The load writes the
    # carried price (ingest reads price_numeric, which the pipeline sets to the
    # derived figure) — but the load runs BEFORE carry_forward_prices, so at
    # that point there is no prior price to derive from. The price stage runs it
    # the right way round, and reprice was the one path that never wrote the
    # asking price back. So the row ended up saying "last advertised, less 3%"
    # in one column and showing the council valuation in the next, with a margin
    # computed from a third number that appeared nowhere.
    #
    # Only on the derived path. price_numeric is deliberately blanked for
    # auctions and by-negotiation listings, and copying that over a stored
    # asking price would erase it.
    if rec.asking_basis == DERIVED_BASIS:
        _carried = _to_float(row.get("asking_used"))
        if _carried is None:
            _carried = _to_float(row.get("price_numeric"))
        if _carried and _carried > 0:
            rec.asking_price = _carried
    elif rec.listing_type == "guide" and rec.asking_basis == GUIDE_BASIS:
        # A disclosed floor remains a labelled guide after every reprice.
        # It is not a firm asking price and the pipeline suppresses its margin.
        rec.asking_price = _to_float(row.get("price_numeric"))
    elif rec.listing_type not in ("fixed", "", None):
        # And the other direction, which is what makes re-pricing a REPAIR.
        #
        # A listing the run has just concluded sells by auction, tender or
        # negotiation has no asking price. If one is sitting on the row from an
        # earlier load — the whole 718 Remuera Road fault, where the council
        # valuation was stored as though the vendor had named it — leaving it
        # there means the number survives every re-price and stays on the site
        # for as long as the listing does. It is cleared here, so an operator
        # re-running the pricing actually puts the row right.
        #
        # Guarded on the derived branch above, which owns the case where we DO
        # have a real figure to show for a listing with no advertised price.
        rec.asking_price = None
    rec.deal_block_reason = _to_str(row.get("deal_block_reason"))
    rec.is_underpriced = bool(row.get("is_underpriced", False))
    rec.is_cashflow_positive = bool(row.get("is_cashflow_positive", False))
    rec.is_subdividable = bool(row.get("is_subdividable", False))
    rec.can_subdivide = bool(row.get("can_subdivide", False))


def _sold_df(db: Session, region: str, *, published_only: bool = False) -> pd.DataFrame | None:
    """Every loaded sold batch (staged or published), as the pipeline df.

    This is the dataset every valuation is priced against, so taking only the
    newest batch quietly narrowed it to whatever was uploaded last: load a small
    weekly file on top of years of history and the whole re-price ran against
    the small file. Sold data accumulates now — a batch is a delivery, not the
    dataset — and ingest guarantees a given sale appears once across all of them.
    """
    batch_ids = [b.id for b in db.query(ImportBatch.id)
                 .filter(ImportBatch.batch_type == BatchType.SOLD.value,
                         ImportBatch.region == region,
                         ImportBatch.status.in_(("published",) if published_only else ("staged", "preview", "published")))
                 .all()]
    if not batch_ids:
        return None
    # COLUMNS, not objects, and streamed.
    #
    # This used to be `.all()` on the full model: fifty thousand PropertySold
    # instances built, each with every mapped column, all held in the session's
    # identity map — and then a DataFrame of the same data beside them. Two
    # copies of the sold history in memory to produce one, on a container that
    # has already been OOM-killed twice for less. Fourteen columns as tuples,
    # yielded in blocks, builds the same frame without the objects.
    q = (db.query(
            PropertySold.address, PropertySold.suburb, PropertySold.district,
            PropertySold.property_type, PropertySold.beds, PropertySold.baths,
            PropertySold.floor_area_m2, PropertySold.land_area_m2,
            PropertySold.sale_price, PropertySold.cv_numeric,
            PropertySold.land_value_numeric, PropertySold.type_of_title,
            PropertySold.sold_date, PropertySold.days_on_market)
         .filter(PropertySold.import_batch_id.in_(batch_ids),
                 (PropertySold.sale_status.is_(None)) |
                 (~PropertySold.sale_status.in_(['reported_sold_unverified', 'duplicate'])))
         .yield_per(5_000))
    records = q
    if published_only:
        # A later source can dispute a transaction already imported. Keep the
        # original evidence, but omit that dated sale until review resolves it.
        from models import PortalListing
        from portals.sold_acceptance import identity
        disputed = {identity({'address': row.address, 'suburb': row.suburb,
                              'sold_date': row.sold_date})
                    for row in db.query(PortalListing.address, PortalListing.suburb,
                                        PortalListing.sold_date)
                    .filter(PortalListing.kind == 'sold', PortalListing.status == 'pending',
                            PortalListing.price_flag.isnot(None), PortalListing.price_flag != '')}
        records = (row for row in q if identity({'address': row.address,
                   'suburb': row.suburb, 'sold_date': row.sold_date}) not in disputed)
    frame = pd.DataFrame.from_records(
        list(records),
        columns=["address", "suburb", "district", "property_type", "key_bedrooms",
                 "key_bathrooms", "key_floor_area", "key_land_area",
                 "price_numeric", "cv_numeric", "land_value_numeric",
                 "type_of_title", "sold_date", "days_on_market"])
    from suburbs import canonical_suburb
    frame["suburb"] = frame["suburb"].map(canonical_suburb)
    return frame


def _rent_rates(db: Session, region: str) -> RentRates | None:
    rr = (db.query(PropertyRent).join(ImportBatch, ImportBatch.id == PropertyRent.import_batch_id)
          .filter(ImportBatch.batch_type == BatchType.RENT.value,
                  ImportBatch.region == region, ImportBatch.is_active.is_(True)).all())
    if not rr:
        return None
    return RentRates(pd.DataFrame([{
        "weekly_rent": x.weekly_rent, "suburb": x.suburb, "district": x.district,
        "property_type": x.property_type, "beds": x.beds} for x in rr]))


@dataclass
class RepriceResult:
    rows: int = 0
    changed_fair_value: int = 0
    max_fair_value_delta_pct: float = 0.0
    committed: bool = False
    error: str | None = None
    samples: list = field(default_factory=list)   # a few {id, old, new} for spot-checks


# Listings re-priced per pass. The sold history has to be in memory whatever
# happens — it is the comp pool — so this bounds the OTHER half.
#
# It used to load every listing in the batch as an ORM object, build a DataFrame
# of all of them, and hold the pipeline's output frame beside both: ten thousand
# objects plus three frames, on top of fifty thousand sold records. That is what
# an OOM kill looks like from the inside, and it happened on a container that
# had already been killed twice for the same shape of mistake.
REPRICE_CHUNK = 500


def reprice_batch(db: Session, batch_id: int, *, region: str = "Auckland",
                  commit: bool = False, tol: float = 0.005,
                  chunk: int = REPRICE_CHUNK, on_chunk=None,
                  commit_chunks: bool = True, published_only: bool = False) -> RepriceResult:
    """Re-run pricing on every listing in a batch using its CURRENT stored
    attributes. With commit=False it computes and reports the diff but writes
    nothing (used by validate_noop). tol = fractional change treated as 'same'.

    Works in chunks so peak memory is the sold history plus `chunk` listings,
    not the sold history plus the whole batch. The sold data is read ONCE and
    the comp engine built ONCE — rebuilding it per chunk would trade a memory
    problem for a time one.

    `on_chunk(done, total)` is called after each chunk, if given. The stage that
    runs this is watched by a liveness check that reads a heartbeat, and a
    single call lasting several minutes with nothing written in between looks
    exactly like a hung process — which would get the run declared dead and its
    lock released underneath it. This is how it says it is still working.
    """
    res = RepriceResult()
    ids = [i for (i,) in db.query(PropertyForSale.id)
           .filter(PropertyForSale.import_batch_id == batch_id)
           .order_by(PropertyForSale.id).all()]
    if not ids:
        res.error = "no listings in batch"
        return res
    sold_df = _sold_df(db, region, published_only=True) if published_only else _sold_df(db, region)
    if sold_df is None or sold_df.empty:
        res.error = "no sold batch to price against"
        return res

    sold = SoldDataset(sold_df)
    rents = _rent_rates(db, region)

    # Loaded ONCE, outside the chunk loop. Inside it, every chunk would reload
    # and re-deserialise the same model, and — worse — a retrain finishing
    # mid-run would price the back half of the batch with a different valuation
    # from the front half.
    from ml.store import live_model
    model = live_model(db)
    if model is not None:
        print(f"  [reprice] using the trained valuation "
              f"(fitted on {model.n_train:,} sales)")

    for start in range(0, len(ids), max(1, chunk)):
        block = ids[start:start + max(1, chunk)]
        recs = (db.query(PropertyForSale)
                .filter(PropertyForSale.id.in_(block))
                .order_by(PropertyForSale.id).all())
        if not recs:
            continue
        df = pd.DataFrame([_row_to_input(p) for p in recs]).reset_index(drop=True)
        enriched = run_pipeline(df, sold, rents, model=model).reset_index(drop=True)
        res.rows += len(recs)

        for i, rec in enumerate(recs):
            row = enriched.iloc[i].to_dict()
            old_fv = rec.fair_value
            new_fv = _to_float(row.get("fair_value"))
            if old_fv and new_fv:
                delta = abs(new_fv - old_fv) / old_fv
                if delta > tol:
                    res.changed_fair_value += 1
                    res.max_fair_value_delta_pct = max(res.max_fair_value_delta_pct, delta)
                    if len(res.samples) < 8:
                        res.samples.append({"id": rec.id, "address": rec.address,
                                            "old": round(old_fv), "new": round(new_fv)})
            elif bool(old_fv) != bool(new_fv):
                res.changed_fair_value += 1
            if commit:
                _apply_outputs(rec, row)

        if commit:
            # Per chunk, so a run that is killed halfway has still saved half its
            # work rather than none of it.
            if commit_chunks:
                db.commit()
                res.committed = True
            else:
                db.flush()  # Caller owns the single publication transaction.
        # Let the chunk go. Without this the identity map keeps every object
        # from every chunk and the chunking buys nothing.
        del df, enriched, recs
        db.expunge_all()
        if on_chunk is not None:
            try:
                on_chunk(res.rows, len(ids))
            except Exception:                  # noqa: BLE001
                # A heartbeat that throws must not lose a re-priced batch. The
                # work is already committed; the worst case without it is that
                # the run is mistaken for a dead one.
                pass

    return res


def reprice_one(db: Session, listing_id: int, *, region: str = "Auckland", commit: bool = True) -> PropertyForSale | None:
    """Re-price a SINGLE listing on demand from its current stored attributes,
    commit, and re-evaluate its hold. Returns the updated row, None if the listing
    doesn't exist. Raises ValueError('no sold batch to price against') when there's
    no sold data to value it against. Powers the per-listing 'Re-price' button."""
    rec = db.get(PropertyForSale, listing_id)
    if rec is None:
        return None
    sold_df = _sold_df(db, region)
    if sold_df is None or sold_df.empty:
        raise ValueError("no sold batch to price against")
    df = pd.DataFrame([_row_to_input(rec)]).reset_index(drop=True)
    from ml.store import live_model
    enriched = run_pipeline(df, SoldDataset(sold_df), _rent_rates(db, region),
                            model=live_model(db)).reset_index(drop=True)
    _apply_outputs(rec, enriched.iloc[0].to_dict())
    # Re-evaluate this row's hold on the fresh numbers — a manual enrich + re-price
    # that lifts the margin over the floor should drop it back into the feed.
    from release import _hold_reason
    reason = _hold_reason(rec)
    rec.is_held = bool(reason)
    rec.hold_reason = reason
    if commit:
        db.commit()
        db.refresh(rec)
    else:
        db.flush()
    return rec


def validate_noop(db: Session, batch_id: int, *, region: str = "Auckland") -> dict:
    """Trust gate: re-price WITHOUT committing and report how many rows would
    change. On a batch whose attributes haven't changed since ingest this should
    be ~0. A large unexplained change count means the reconstruction is wrong."""
    r = reprice_batch(db, batch_id, region=region, commit=False)
    return {
        "rows": r.rows, "would_change_fair_value": r.changed_fair_value,
        "pct_reproduced": round(100 * (r.rows - r.changed_fair_value) / r.rows, 2) if r.rows else 0,
        "max_delta_pct": round(r.max_fair_value_delta_pct * 100, 2),
        "samples": r.samples, "error": r.error,
    }
