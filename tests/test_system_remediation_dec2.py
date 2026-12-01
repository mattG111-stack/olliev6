"""Regressions from the production system check, using isolated records."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from openpyxl import load_workbook
from sqlalchemy import text

from models import ImportBatch, PropertyForSale as P, PropertySold as S, PortalFinding as F
from prior_price import DERIVED_BASIS, GUIDE_BASIS, derived_asking
from ingest import _row_to_scrape, _detect_listing_type
from reprice import _row_to_input, _apply_outputs
from pricing.pipeline import run
from pricing.comps import SoldDataset
from audit_export import build, _visible_reason
from routers.properties import _hide_bad_data
from assistant.sql import normalise_suburb_filters, validate, scope_live_listings
from sold_sweep import sweep


def batch(db, kind='for_sale', status='published', active=True):
    b = ImportBatch(batch_type=kind, region='Auckland', filename='fixture.csv',
                    status=status, is_active=active)
    db.add(b); db.flush(); return b


def listing(db, b, **kw):
    values = dict(import_batch_id=b.id, address='1 Test Road', suburb='Manly',
                  property_type='House', floor_area_m2=110, asking_price=630000,
                  cv_numeric=800000, fair_value=850000, margin=.2,
                  url='https://example.test/1', is_held=False)
    values.update(kw)
    p=P(**values); db.add(p); db.flush(); return p


def test_generated_latest_sales_include_case_variants_and_exclude_future_and_draft(db_session):
    db=db_session; live=batch(db,'sold'); draft=batch(db,'sold','preview',False)
    today=datetime.now(ZoneInfo('Pacific/Auckland')).date()
    for suburb,ago,b in [('Manly',80,live),('manly',20,live),(' Manly ',3,live),('Manly',-2,live),('Manly',1,draft)]:
        db.add(S(import_batch_id=b.id,address=f'{ago} Test Road',suburb=suburb,
                 sold_date=str(today-timedelta(days=ago)),sale_price=900000))
    db.flush()
    query="SELECT address FROM properties_sold WHERE suburb = 'Manly' ORDER BY sold_date DESC LIMIT 5"
    sql=scope_live_listings(validate(normalise_suburb_filters(query)),db.bind.dialect)
    assert list(db.execute(text(sql)).scalars()) == ['3 Test Road','20 Test Road','80 Test Road']


def test_suburb_predicate_rewrite_preserves_other_literals_and_escapes_names():
    sql="SELECT * FROM properties_sold p WHERE p.suburb = 'Kumeū' AND address = 'suburb = ''Manly'''"
    got=normalise_suburb_filters(sql)
    assert "lower(trim(p.suburb)) IN ('kumeu', 'kumeū')" in got
    assert "address = 'suburb = ''Manly'''" in got
    assert "'o''brien'" in normalise_suburb_filters("SELECT * FROM properties_sold WHERE suburb = 'O''Brien'")


@pytest.mark.parametrize('reconstruct',[_row_to_scrape,_row_to_input])
def test_carried_working_price_is_never_reimported_as_advertised(db_session,reconstruct):
    db=db_session; b=batch(db)
    p=listing(db,b,asking_basis=DERIVED_BASIS,prior_asking_price=649000,
              listing_type='fixed',sale_method='fixed price',beds=3,baths=1,
              land_area_m2=400,district='Auckland City')
    original=p.asking_price
    for _ in range(2):
        input=reconstruct(p)
        assert input['price_numeric'] is None
        sales=pd.DataFrame([dict(suburb='Manly',district='Auckland City',
            price_numeric=850000,cv_numeric=800000,key_bedrooms=3,key_bathrooms=1,
            key_floor_area=110,key_land_area=400,property_type='House',
            type_of_title='Freehold',sold_date='2026-10-01')])
        output=run(pd.DataFrame([input]),SoldDataset(sales)).iloc[0].to_dict()
        assert output['asking_basis'] == DERIVED_BASIS
        assert output['asking_used'] == derived_asking(649000)
        _apply_outputs(p,output)
        assert p.asking_price == original and p.asking_basis == DERIVED_BASIS


@pytest.mark.parametrize('reconstruct',[_row_to_scrape,_row_to_input])
def test_advertised_guide_stays_a_guide(db_session,reconstruct):
    p=listing(db_session,batch(db_session),asking_basis=GUIDE_BASIS,
              listing_type='guide',sale_method='fixed price')
    inp=reconstruct(p)
    assert _detect_listing_type(inp['price_display'],inp['price_numeric'],inp['sale_method'])=='guide'


def test_export_visibility_exactly_matches_customer_query(db_session):
    db=db_session; b=batch(db)
    for kw in [{}, {'asking_price':800000,'asking_basis':DERIVED_BASIS},
               {'asking_price':799000,'asking_basis':'advertised'},
               {'sold_seen_at':datetime.now(timezone.utc)}, {'is_held':True},
               {'link_dead_at':datetime.now(timezone.utc)}, {'floor_area_m2':None}]:
        listing(db,b,**kw)
    db.flush()
    visible={p.id for p in _hide_bad_data(db.query(P)).all()}
    classified={p.id for p in db.query(P) if _visible_reason(p) is None}
    assert classified==visible
    w=load_workbook(BytesIO(build(db)),read_only=True,data_only=True)
    assert w['Checks']['B4'].value == len(visible)


def test_preview_workbook_never_falls_back_to_live(db_session):
    db=db_session; live=batch(db); listing(db,live,address='Live home')
    staged=batch(db,status='preview',active=False); listing(db,staged,address='Private home')
    w=load_workbook(BytesIO(build(db,batch_id=staged.id,preview=True)),read_only=True)
    values=str(list(w['Listings'].values))
    assert 'Private home' in values and 'Live home' not in values
    empty=load_workbook(BytesIO(build(db,batch_id=None,preview=True)),read_only=True)
    assert empty['Listings'].max_row==1


def test_local_sold_reconciliation_ignores_private_future_unverified_and_resales(db_session):
    db=db_session; b=batch(db); sold=batch(db,'sold'); private=batch(db,'sold','preview',False)
    now=datetime.now(timezone.utc); today=datetime.now(ZoneInfo('Pacific/Auckland')).date()
    for i,ago,status,sb,updated in [(1,5,'reported_sold_settled',sold,10),
            (2,5,'reported_sold_unsettled',sold,10),(3,5,'reported_sold_unverified',sold,10),
            (4,-3,'reported_sold_settled',sold,10),(5,5,'reported_sold_settled',private,10),
            (6,5,'reported_sold_settled',sold,1)]:
        listing(db,b,address=f'{i} Test Road',first_seen_at=now-timedelta(days=20),
                last_updated=str(today-timedelta(days=updated)))
        db.add(S(import_batch_id=sb.id,address=f'{i} Test Road',suburb='manly',
                 sold_date=str(today-timedelta(days=ago)),sale_status=status,sale_price=900000))
    db.flush(); got=sweep(db)
    assert got['matched']==2
    assert {p.address for p in db.query(P)if p.sold_seen_at}=={'1 Test Road','2 Test Road'}
    assert sweep(db)['matched']==0


def test_source_review_excludes_bad_observation_without_deleting_it(db_session):
    from asking_history import record_batch, histories, identity
    from models import AskingPriceObservation as O
    db=db_session; b=batch(db); b.created_at=datetime.now(timezone.utc)-timedelta(days=1)
    p=listing(db,b,asking_basis='advertised',sale_method='fixed price',slug_id='exact')
    db.flush(); assert record_batch(db,b.id)==1
    o=db.query(O).one()
    db.add(F(property_id=p.id,batch_id=b.id,source='source_review',
             field='excluded_asking_observation',current_num=o.id,status='review',kind='conflict'))
    db.flush()
    assert histories(db,[p])[identity(p)] == []
    assert db.query(O).count()==1


def test_publication_reconciles_newly_approved_sales_without_collection(db_session):
    from release import publish_release
    db=db_session; live=batch(db); now=datetime.now(timezone.utc)
    today=datetime.now(ZoneInfo('Pacific/Auckland')).date()
    p=listing(db,live,first_seen_at=now-timedelta(days=30),
              last_updated=str(today-timedelta(days=20)))
    staged=batch(db,'sold','staged',False)
    db.add(S(import_batch_id=staged.id,address=p.address,suburb=p.suburb,
             sold_date=str(today-timedelta(days=5)),sale_status='reported_sold_unsettled',sale_price=800000))
    db.flush()
    result=publish_release(db,commit=False)
    assert result['count']==1 and p.sold_seen_at is not None
    assert db.query(P).count()==1  # reversible exclusion, no deletion


def test_source_price_review_does_not_restore_a_stale_amount_or_compound_a_guess(db_session):
    from source_review import price_correction
    db=db_session; p=listing(db,batch(db),asking_basis='advertised',prior_asking_price=649000)
    raw={'price_numeric':649000,'price_display':'$649,000','sale_method':'fixed price'}
    assert price_correction(p,raw)=={'asking_basis':DERIVED_BASIS}
    p.prior_asking_price=700000
    correction=price_correction(p,raw)
    assert correction['is_held'] and correction['asking_basis']=='source review'
    assert 'asking_price' not in correction
    p.asking_price=649000
    assert price_correction(p,raw) is None


def test_sold_reconciliation_does_not_load_large_listing_blobs(db_session):
    from sqlalchemy import event
    db=db_session; b=batch(db); sb=batch(db,'sold'); now=datetime.now(timezone.utc)
    listing(db,b,first_seen_at=now-timedelta(days=20),key_facts='large retained source')
    db.add(S(import_batch_id=sb.id,address='1 Test Road',suburb='Manly',
             sold_date=str((now-timedelta(days=2)).date()),sale_status='reported_sold_settled'))
    db.commit();db.expunge_all();queries=[]
    def capture(conn,cursor,statement,parameters,context,executemany):queries.append(statement)
    event.listen(db.bind,'before_cursor_execute',capture)
    try:assert sweep(db)['matched']==1
    finally:event.remove(db.bind,'before_cursor_execute',capture)
    reads=[q for q in queries if 'SELECT' in q and 'FROM properties_for_sale' in q]
    assert len(reads)==1
    assert all('key_facts' not in q and 'image_urls' not in q for q in reads)


def test_weekly_carry_keeps_review_holds_and_does_not_resurrect_sold_rows(db_session):
    from ingest import ingest_for_sale
    from tests.test_the_link_check_gets_round_the_book import _sold,_for_sale
    db=db_session
    first=ingest_for_sale(db,_for_sale(['old','sold']),_sold(),'first.csv',publish=True,fill_missing=False)
    held=db.query(P).filter(P.import_batch_id==first.batch_id,P.slug_id=='old').one()
    held.is_held=True;held.hold_reason='Source review: Advertised price provenance unverified'
    sold=db.query(P).filter(P.import_batch_id==first.batch_id,P.slug_id=='sold').one()
    sold.sold_seen_at=datetime.now(timezone.utc);db.commit()
    second=ingest_for_sale(db,_for_sale(['fresh']),_sold(),'second.csv',publish=False,fill_missing=False)
    rows=db.query(P).filter(P.import_batch_id==second.batch_id).all()
    assert {p.slug_id for p in rows}=={'old','fresh'}
    kept=next(p for p in rows if p.slug_id=='old')
    assert kept.is_held and kept.hold_reason==held.hold_reason
