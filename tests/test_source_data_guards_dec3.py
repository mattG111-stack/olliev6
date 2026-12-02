from types import SimpleNamespace
import json
import pandas as pd
import pytest
from ingest import _detect_listing_type, sale_identity, canonical_sale_date, _dedupe_by_slug, ingest_sold
from prior_price import _was_really_advertised, GUIDE_BASIS
from source_review import hold_source_price_conflicts
from models import ImportBatch, PropertyForSale as P, PortalFinding as F, PropertySold as S

@pytest.mark.parametrize('method',['eoi over','interest above','buyer interest over'])
def test_guide_method_survives_missing_display(method):
    assert _detect_listing_type('',595000,method)=='guide'

@pytest.mark.parametrize('method',['eoi over','enquiries over','auction','by negotiation'])
def test_non_fixed_number_cannot_seed_advertised_history(method):
    p=SimpleNamespace(asking_price=595000,asking_basis='advertised',sale_method=method,listing_type='fixed',cv_numeric=800000,valuation_last_sold_value=None)
    assert not _was_really_advertised(p)

def test_transaction_identity_crosses_portals_without_merging_units():
    assert sale_identity('one','1 / 12 Mattson Rd','Pakuranga','2026-08-04')==sale_identity('two','1/12 Mattson Road, Pakuranga','Pakuranga','2026-08-04')
    assert sale_identity('one','1/12 Mattson Rd','Pakuranga','2026-08-04')!=sale_identity('one','2/12 Mattson Rd','Pakuranga','2026-08-04')
    assert sale_identity('one','Lot 5','Pakuranga','2026-08-04')!=sale_identity('two','Lot 5','Pakuranga','2026-08-04')

def test_in_file_sale_dedupe_uses_exact_property_not_reused_portal_id():
    df=pd.DataFrame([{'slug_id':slug,'address':address,'suburb':'Pakuranga','sold_listing_date':'2026-08-04'} for slug,address in [('a','1/12 Mattson Rd'),('b','1/12 Mattson Road'),('a','2/12 Mattson Rd')]])
    kept,dropped=_dedupe_by_slug(df,keep_repeat_sales=True)
    assert dropped==1 and set(kept.address)=={'1/12 Mattson Road','2/12 Mattson Rd'}

def test_repeated_sale_different_date_survives():
    assert sale_identity('a','12 Mattson Rd','Pakuranga','2026-08-04')!=sale_identity('b','12 Mattson Road','Pakuranga','2014-04-02')

@pytest.mark.parametrize('stamp,expected',[('2026-08-04','2026-08-04'),('2026-08-04T23:30:00+13:00','2026-08-04'),('2026-08-04 00:00:00','2026-08-04'),('04/08/2026','2026-08-04')])
def test_iso_fast_path_preserves_recorded_calendar_day(stamp,expected):
    assert canonical_sale_date(stamp)==expected

def test_source_guide_mismatch_is_held_even_when_method_claims_fixed(db_session):
    db=db_session;b=ImportBatch(batch_type='for_sale',region='Auckland',status='staged',is_active=False,filename='test');db.add(b);db.flush()
    p=P(import_batch_id=b.id,address='35A Lammermoor Drive',suburb='Saint Heliers',url='https://example.com/house',asking_price=4700000,asking_basis='advertised',listing_type='fixed',is_held=False,is_underpriced=True)
    db.add(p);db.flush();db.add(F(property_id=p.id,batch_id=b.id,source='hougarden',field='import_record',kind='fact',status='approved',extra_json=json.dumps({'original':{'address':p.address,'suburb':p.suburb,'url':p.url,'price_display':'Enquiries Over $5M','price_numeric':5000000,'sale_method':'asking price'}})));db.commit()
    assert hold_source_price_conflicts(db,b.id)==1
    assert p.is_held and not p.is_underpriced and p.asking_price==4700000
    p.asking_price=5000000;p.asking_basis=GUIDE_BASIS;p.listing_type='guide';p.is_held=False;db.flush()
    assert hold_source_price_conflicts(db,b.id)==0

def test_cross_file_portal_ids_do_not_double_the_sale(db_session):
    def frame(slug):return pd.DataFrame([dict(slug_id=slug,address='12 Mattson Road',suburb='Pakuranga',region='Auckland',sold_listing_date='2026-08-04',price_numeric=800000,cv_numeric=800000,key_bedrooms=3,key_floor_area=100)])
    ingest_sold(db_session,frame('portal-a'),'first.csv')
    ingest_sold(db_session,frame('portal-b'),'second.csv')
    assert db_session.query(S).count()==1

@pytest.mark.parametrize('estate,expected',[('FSIM,1/1,LOT 23 DEPOSITED PLAN 12345,801m2',801),('FSIM,1/5,LOT 23 DEPOSITED PLAN 12345,4000m2',None),('FSIM,1/1,LOT 23 AND LOT 24 DEPOSITED PLAN 12345,801m2',None)])
def test_only_a_full_single_parcel_supplies_missing_land(estate,expected):
    from data_quality import retained_gap_facts
    p=SimpleNamespace(address='12 Mattson Road',suburb='Pakuranga',estate_description=estate,type_of_title='Freehold',cv_numeric=1000000,land_area_m2=None,land_area_flag=None,zoning=None,pv_data=None)
    assert retained_gap_facts(p).get('land_area_m2',{}).get('value')==expected

def test_retained_zoning_requires_exact_unit_and_suburb():
    from data_quality import retained_gap_facts
    p=SimpleNamespace(address='1/12 Mattson Road',suburb='Pakuranga',estate_description='',type_of_title='Freehold',cv_numeric=1000000,land_area_m2=None,land_area_flag=None,zoning=None,pv_data=json.dumps({'canonical_address':'2/12 Mattson Road','suburb':'Pakuranga','zoning':'Mixed Housing Suburban'}))
    assert retained_gap_facts(p)=={}

def test_uploaded_full_freehold_description_fills_land_before_pricing(db_session):
    from tests.test_a_guide_price_is_a_real_number import _sold, _row
    from ingest import ingest_for_sale
    row=_row(key_land_area=None,estate_description='FSIM,1/1,LOT 23 DEPOSITED PLAN 12345,801m2')
    result=ingest_for_sale(db_session,pd.DataFrame([row]),_sold(),'estate.csv',publish=False)
    p=db_session.query(P).filter_by(import_batch_id=result.batch_id).one()
    assert p.land_area_m2==801
    f=db_session.query(F).filter_by(property_id=p.id,field='import_record').one()
    assert json.loads(f.extra_json)['original']['estate_description']==row['estate_description']

@pytest.mark.parametrize('status,day',[('reported_sold_unverified','2026-08-04'),('sold','2099-01-01')])
def test_unverified_or_future_sale_cannot_be_published(db_session,status,day):
    from release_safety import validate_release
    b=ImportBatch(batch_type='sold',region='Auckland',status='staged',is_active=False,filename='test',rows_inserted=1);db_session.add(b);db_session.flush()
    db_session.add(S(import_batch_id=b.id,address='12 Mattson Road',suburb='Pakuranga',region='Auckland',sale_price=800000,sold_date=day,sale_status=status));db_session.commit()
    with pytest.raises(ValueError,match='unverified, duplicate or future'):
        validate_release(db_session,'Auckland')

def test_unverified_staged_sale_never_enters_private_pricing(db_session):
    from reprice import _sold_df
    b=ImportBatch(batch_type='sold',region='Auckland',status='staged',is_active=False,filename='test');db_session.add(b);db_session.flush()
    db_session.add(S(import_batch_id=b.id,address='12 Mattson Road',suburb='Pakuranga',region='Auckland',sale_price=800000,sold_date='2026-08-04',sale_status='reported_sold_unverified'));db_session.commit()
    assert _sold_df(db_session,'Auckland').empty

def test_source_repair_includes_legacy_guide_not_only_fixed_sources():
    from source_review import price_correction
    p=SimpleNamespace(asking_price=560000,asking_basis='advertised',prior_asking_price=None,hold_reason=None)
    changes=price_correction(p,{'price_numeric':595000,'price_display':'Buyer Interest Over $595,000','sale_method':'eoi over'})
    assert changes['asking_price']==595000 and changes['asking_basis']==GUIDE_BASIS
    assert changes['is_held'] and not changes['is_underpriced'] and changes['margin']is None

def test_missing_raw_ids_never_merge_unidentified_lots():
    df=pd.DataFrame([{'slug_id':float('nan'),'address':addr,'suburb':'Pakuranga','sold_listing_date':'2026-08-04'}for addr in ['Lot 5','Lot 6','Lot 5']])
    kept,dropped=_dedupe_by_slug(df,keep_repeat_sales=True)
    assert len(kept)==3 and dropped==0
    assert sale_identity(pd.NA,pd.NA,'Pakuranga','2026-08-04')is None

def test_a_correct_guide_is_not_hidden_by_a_fixed_price_margin_test():
    from release import _below_margin
    p=SimpleNamespace(asking_price=595000,fair_value=593480,asking_basis=GUIDE_BASIS,listing_type='guide')
    assert not _below_margin(p)
    p.asking_basis='advertised';p.listing_type='fixed'
    assert _below_margin(p)

def test_legacy_guide_cannot_be_borrowed_as_a_previous_fixed_price(db_session):
    from prior_price import carry_forward_prices
    db=db_session
    old_batch=ImportBatch(batch_type='for_sale',region='Auckland',status='published',is_active=True,filename='old');new_batch=ImportBatch(batch_type='for_sale',region='Auckland',status='staged',is_active=False,filename='new');db.add_all([old_batch,new_batch]);db.flush()
    old=P(import_batch_id=old_batch.id,address='35A Lammermoor Drive',suburb='Saint Heliers',url='https://example.com/guide',asking_price=4700000,asking_basis='advertised',listing_type='fixed',sale_method='asking price',cv_numeric=6000000)
    new=P(import_batch_id=new_batch.id,address=old.address,suburb=old.suburb,asking_price=None,listing_type='negotiation',sale_method='by negotiation',cv_numeric=6000000)
    db.add_all([old,new]);db.flush();db.add(F(property_id=old.id,batch_id=old_batch.id,source='hougarden',field='import_record',kind='fact',status='approved',extra_json=json.dumps({'original':{'address':old.address,'suburb':old.suburb,'url':old.url,'price_display':'Enquiries Over $5M','price_numeric':5000000,'sale_method':'asking price'}})));db.commit()
    assert carry_forward_prices(db,new_batch.id)==0
    assert new.prior_asking_price is None

def test_history_capture_does_not_load_listing_type_once_per_house(db_session):
    from sqlalchemy import event
    from asking_history import record_batch
    db=db_session;b=ImportBatch(batch_type='for_sale',region='Auckland',status='published',is_active=True,filename='history');db.add(b);db.flush();bid=b.id
    for i in range(8):db.add(P(import_batch_id=bid,address=f'{i+1} Test Road',suburb='Massey',url=f'https://example.com/{i}',asking_price=900000,asking_basis='advertised',listing_type='fixed',sale_method='fixed price',cv_numeric=800000,is_held=False))
    db.commit();db.expunge_all();statements=[]
    def capture(conn,cursor,statement,parameters,context,executemany):
        if statement.lstrip().upper().startswith('SELECT')and 'FROM properties_for_sale' in statement:statements.append(statement)
    event.listen(db.get_bind(),'before_cursor_execute',capture)
    try:assert record_batch(db,bid)==8
    finally:event.remove(db.get_bind(),'before_cursor_execute',capture)
    assert len(statements)==1
