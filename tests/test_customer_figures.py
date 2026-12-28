from datetime import datetime, timezone
from statistics import median

from models import ImportBatch, PropertyForSale as P, PropertySold as S
from routers import properties as rp
from routers.dashboards import today_brief, suburb_trend


def batch(db, kind):
    b = ImportBatch(batch_type=kind, region='Auckland', filename='verified-fixture.csv', status='published', is_active=True)
    db.add(b); db.flush()
    return b


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 28, tzinfo=timezone.utc).astimezone(tz)


def test_recent_summary_chart_and_method_total_reconcile_to_individual_sales(db_session, monkeypatch):
    db = db_session; monkeypatch.setattr(rp, 'datetime', Clock)
    b = batch(db, 'sold')
    values = [(900000, 30, 'A - Auction'), (1100000, 60, 'P - Private Treaty(Neg.)'),
              (1200000, 40, None), (1300000, 50, 'P - Private Treaty(Neg.)'),
              (1400000, None, 'P - Private Treaty(Neg.)'), (1500000, 20, 'P - Private Treaty(Neg.)')]
    for i, (price, days, method) in enumerate(values):
        db.add(S(import_batch_id=b.id, region='Auckland', suburb='Riverhead', address=f'{i} Fixture Road',
                 sold_date=f'2026-09-{i+1:02}', sale_price=price, cv_numeric=1000000, days_on_market=days, sale_method=method))
    db.add(S(import_batch_id=b.id, region='Auckland', suburb='Riverhead', address='Prior period',
             sold_date='2026-03-01', sale_price=3000000, cv_numeric=2000000, days_on_market=200))
    db.commit()
    s = rp.suburb_stats('Riverhead', 'Auckland', None, None, None, db, analysis_window='recent')
    assert (s.period_start, s.period_end) == ('2026-07', '2026-09')
    assert s.sold_count == 6 == sum(m.sales for m in s.by_method)
    assert s.median_sold == median(x[0] for x in values) == 1250000
    assert s.median_days == median(x[1] for x in values if x[1]) == 40
    assert s.timing_sales == 5
    assert s.method_unknown_sales == 1
    assert next(m for m in s.by_method if m.method == 'unknown').sales == 1
    assert s.best_method is None
    p = next(p for p in s.monthly if p.month == s.period_end)
    assert (p.median_price, p.median_days, p.pooled_sales) == (s.median_sold, s.median_days, s.sold_count)


def test_missing_duration_is_not_replaced_with_a_delisting_statistic(db_session, monkeypatch):
    db = db_session; b = batch(db, 'sold')
    def forbidden(*args, **kwargs):
        raise AssertionError('A delisting is not proof of a timed sale')
    monkeypatch.setattr(rp, 'observed_days_to_sell', forbidden)
    db.add(S(import_batch_id=b.id, region='Auckland', suburb='Riverhead', sold_date='2026-09-01', sale_price=1000000))
    db.commit()
    s = rp.suburb_stats('Riverhead', 'Auckland', None, None, None, db)
    assert s.median_days is None and s.timing_sales == 0


def test_fixed_asking_median_and_valuation_have_distinct_verified_inputs(db_session):
    db = db_session; b = batch(db, 'for_sale')
    inputs = [(800000, 'advertised', 1800000), (1200000, 'advertised', 2200000),
              (500000, 'enquiries over', 2000000), (400000, 'derived', 2400000)]
    for i, (ask, basis, value) in enumerate(inputs):
        db.add(P(import_batch_id=b.id, region='Auckland', suburb='Riverhead', address=f'{i} Fixture Road',
                 property_type='House', floor_area_m2=100, asking_price=ask, asking_basis=basis,
                 market_value=ask * .95, fair_value=value, predicted_days=30+i, is_held=False))
    db.commit()
    t = today_brief('Auckland', db)
    assert t.market_pulse.asking_count == 2
    assert t.market_pulse.median_asking == 1000000
    assert t.market_pulse.median_predicted_dom == 31.5
    c = suburb_trend('Riverhead', 'Auckland', None, db)
    assert c.asking_count == 2 and c.median_asking_current == 1000000
    assert c.points[-1].median_market_value == median(x[2] for x in inputs) == 2100000
    assert c.points[-1].valued_count == 4


def test_guide_only_area_does_not_claim_a_fixed_asking_median(db_session):
    db = db_session; b = batch(db, 'for_sale')
    db.add(P(import_batch_id=b.id, region='Auckland', suburb='Riverhead', address='A guide only',
             property_type='House', floor_area_m2=100, asking_price=795000, asking_basis='enquiries over',
             fair_value=1600000, opportunity_score_pct=90, listing_type='guide', is_held=False))
    db.commit()
    c = suburb_trend('Riverhead', 'Auckland', None, db)
    assert c.listing_count == 1 and c.asking_count == 0 and c.median_asking_current is None
    signal=today_brief('Auckland',db).top_signals[0]
    assert signal.asking_basis=='enquiries over' and signal.listing_type=='guide'


def test_one_eligible_method_never_becomes_a_winner(db_session):
    db = db_session; b = batch(db, 'sold')
    for i in range(9):
        db.add(S(import_batch_id=b.id, region='Auckland', suburb='Riverhead', sold_date=f'2026-09-{i+1:02}',
                 sale_price=1000000, cv_numeric=1100000,
                 sale_method='P - Private Treaty(Neg.)' if i < 8 else 'A - Auction'))
    db.commit()
    s = rp.suburb_stats('Riverhead', 'Auckland', None, None, None, db)
    assert s.best_method is None and s.best_edge_pp is None


def test_all_market_medians_use_the_midpoint_and_dates_use_nz_publication_day():
    from routers.dashboards import _median_or_none, _nz_snapshot_date
    assert _median_or_none([1000000, 1200000]) == 1100000
    assert _median_or_none([None, 1000000, 1200000]) == 1100000
    assert _nz_snapshot_date(datetime(2026,12,25,21,0,tzinfo=timezone.utc)) == '2026-12-26'


def test_all_map_window_includes_more_than_ten_years(db_session):
    from fastapi.testclient import TestClient
    from main import app
    from models import User
    from security import create_access_token
    db = db_session; b = batch(db, 'sold')
    for year in (2010,2026):
        db.add(S(import_batch_id=b.id,region='Auckland',suburb='Riverhead',address=f'{year} Fixture Road',
                 sold_date=f'{year}-09-01',sale_price=1000000,latitude=-36.8,longitude=174.7))
    user=User(email='map-window@example.test',password_hash='synthetic',role='admin',status='approved')
    db.add(user); db.commit()
    token,_=create_access_token(user.id,db);db.commit()
    with TestClient(app) as client:
        response=client.get('/api/properties/map?dataset=sold&suburb=Riverhead&sold_months=0',headers={'Authorization':'Bearer '+token})
    assert response.status_code==200,response.text
    assert response.json()['count']==2


def test_same_day_snapshots_keep_stable_publication_order(db_session):
    db=db_session
    first=batch(db,'for_sale'); first.status='archived'; first.is_active=False
    second=batch(db,'for_sale')
    for b in (first,second):
        b.published_at=datetime(2026,12,25,21,0,tzinfo=timezone.utc)
        db.add(P(import_batch_id=b.id,region='Auckland',suburb='Riverhead',address='Same day',
                 property_type='House',floor_area_m2=100,asking_price=800000,asking_basis='advertised',
                 fair_value=1200000,is_held=False))
    db.commit()
    result=suburb_trend('Riverhead','Auckland',None,db)
    assert [p.batch_id for p in result.points]==[first.id,second.id]
    assert [p.batch_date for p in result.points]==['2026-12-26','2026-12-26']
