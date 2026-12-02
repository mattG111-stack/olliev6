"""Conservative repairs against retained import evidence; never infer a fact."""
from prior_price import ADVERTISED_BASIS, DERIVED_BASIS, GUIDE_BASIS, derived_asking
from ingest import _detect_listing_type


def price_correction(p, source):
    """Return a provenance correction only for a conflicting stored price.

    A verifiable original anchor can retain its derived working estimate.
    Compounded or otherwise untraceable amounts are quarantined for review.
    Neither case invents a current vendor asking price from an older source.
    """
    if p.asking_basis not in (None, ADVERTISED_BASIS):
        return None
    try:
        source_price=float(source.get('price_numeric') or 0)
        current=float(p.asking_price or 0)
        prior=float(p.prior_asking_price or 0)
    except (ValueError, TypeError):
        return None
    kind = _detect_listing_type(source.get('price_display'), source_price,
                                source.get('sale_method'))
    if source_price > 0 and current > 0 and kind == 'guide':
        return {'asking_price': source_price, 'asking_basis': GUIDE_BASIS,
                'listing_type': 'guide', 'is_underpriced': False, 'margin': None,
                'is_held': True, 'hold_reason': (p.hold_reason if (p.hold_reason or '').startswith('Source review:')
                    else 'Source review: Restored guide price requires repricing')}
    if (source_price <= 0 or current <= 0 or abs(source_price-current) < 1
            or _detect_listing_type(source.get('price_display'),source_price,
                                    source.get('sale_method')) != 'fixed'):
        return None
    if prior > 0 and abs(prior-source_price) < 1 and derived_asking(prior)==current:
        return {'asking_basis': DERIVED_BASIS}
    return {'asking_basis':'source review', 'is_held':True,
            'hold_reason': (p.hold_reason if (p.hold_reason or '').startswith('Source review:')
                            else 'Source review: Advertised price provenance unverified')}


def hold_source_price_conflicts(db, batch_id):
    """Check retained source semantics before publication, including guide floors."""
    import json
    from models import PropertyForSale as P, PortalFinding as F
    from addresses import address_key
    from sqlalchemy import or_
    query = (db.query(P.id, P.address, P.suburb, P.url, P.asking_price,
                      P.hold_reason, F.extra_json)
        .join(F, F.property_id == P.id)
        .filter(P.import_batch_id == batch_id, F.field == 'import_record',
                F.status == 'approved', P.asking_price.isnot(None),
                or_(P.asking_basis.is_(None), P.asking_basis == ADVERTISED_BASIS))
        .order_by(F.id.desc()))
    seen, changes = set(), []
    for row in query.yield_per(250):
        if row.id in seen:
            continue
        seen.add(row.id)
        raw = json.loads(row.extra_json or '{}').get('original', {})
        if raw.get('url') != row.url or address_key(raw.get('address'), raw.get('suburb')) != address_key(row.address, row.suburb):
            continue
        try:
            offered = float(raw.get('price_numeric') or 0)
        except (ValueError, TypeError):
            continue
        kind = _detect_listing_type(raw.get('price_display'), offered, raw.get('sale_method'))
        conflict = kind in ('guide', 'auction', 'tender', 'negotiation') or (
            kind == 'fixed' and offered > 0 and abs(offered - row.asking_price) >= 1)
        if conflict:
            reason = (row.hold_reason if (row.hold_reason or '').startswith('Source review:')
                else 'Source review: Advertised price conflicts with retained source')
            changes.append((row.id, reason))
    for pid, reason in changes:
        db.query(P).filter(P.id == pid).update(
            {P.is_held: True, P.hold_reason: reason, P.is_underpriced: False},
            synchronize_session='fetch')
    db.flush()
    return len(changes)
