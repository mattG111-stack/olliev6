"""Conservative repairs against retained import evidence; never infer a fact."""
from prior_price import ADVERTISED_BASIS, DERIVED_BASIS, derived_asking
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
    if (source_price <= 0 or current <= 0 or abs(source_price-current) < 1
            or _detect_listing_type(source.get('price_display'),source_price,
                                    source.get('sale_method')) != 'fixed'):
        return None
    if prior > 0 and abs(prior-source_price) < 1 and derived_asking(prior)==current:
        return {'asking_basis': DERIVED_BASIS}
    return {'asking_basis':'source review', 'is_held':True,
            'hold_reason': (p.hold_reason if (p.hold_reason or '').startswith('Source review:')
                            else 'Source review: Advertised price provenance unverified')}
