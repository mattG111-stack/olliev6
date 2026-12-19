import pytest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from fastapi import HTTPException
from models import ImportBatch, PropertyForSale as P, DevelopmentCheck
from routers import development as dev


def listing(db,address='8 Example Road',status='published',active=True,held=False):
    b=ImportBatch(batch_type='for_sale',region='Auckland',filename='fixture.csv',status=status,is_active=active)
    db.add(b);db.flush()
    p=P(import_batch_id=b.id,address=address,suburb='Riverhead',region='Auckland',floor_area_m2=200,
        property_type='House',is_held=held,latitude=-36.76,longitude=174.59)
    db.add(p);db.commit();return p


def response():
    return {'ok':True,'query':{'lat':-36.76,'lng':174.59},'parcel':{'found':True,'linz_id':123},
        'subdivision_summary':{'has_pipe_crossing_parcel':True,'crossing_pipe_count':1},
        'geojson':{'type':'FeatureCollection','features':[{'type':'Feature','properties':{'kind':'parcel'},'geometry':{'type':'Polygon','coordinates':[[[174.589,-36.761],[174.592,-36.761],[174.592,-36.758],[174.589,-36.758],[174.589,-36.761]]]}},{'type':'Feature','properties':{'network':'wastewater'},
        'geometry':{'type':'LineString','coordinates':[[174.59,-36.76],[174.591,-36.759]]}}]},
        'attribution':[{'name':'Fixture Council','licence':'CC BY 4.0'}], 'warnings':['Partial coverage']}


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv('VIKING_ATLAS_API_KEY','fake-key')
    monkeypatch.setenv('VIKING_ATLAS_ENABLED','true')
    monkeypatch.setenv('VIKING_ATLAS_MONTHLY_LIMIT','10')


def test_get_and_unconfigured_post_never_purchase(db_session,monkeypatch):
    db=db_session;p=listing(db);monkeypatch.delenv('VIKING_ATLAS_API_KEY',raising=False)
    monkeypatch.setattr(dev,'_fetch',lambda *x:pytest.fail('paid request'))
    assert dev.saved_check(p.id,db)['status']=='not_checked'
    with pytest.raises(HTTPException):dev.request_check(p.id,db)
    assert db.query(DevelopmentCheck).count()==0


def test_saved_indefinitely_once_across_viewers_and_imports(db_session,monkeypatch,enabled):
    db=db_session;p=listing(db);calls=[]
    monkeypatch.setattr(dev,'_fetch',lambda *x:(calls.append(x)or response()))
    first=dev.request_check(p.id,db)
    assert first['status']=='completed' and first['parcel_id']=='123' and first['retain_until']is None
    assert first['result']['warnings']==['Partial coverage']
    assert dev.request_check(p.id,db)['result']==first['result']
    assert dev.saved_check(p.id,db)['result']==first['result']
    b=db.get(ImportBatch,p.import_batch_id);b.is_active=False;b.status='archived';db.commit()
    newer=listing(db)
    assert dev.request_check(newer.id,db)['result']==first['result'] and len(calls)==1


@pytest.mark.parametrize('status,active,held',[('staged',False,False),('preview',False,False),('archived',False,False),('published',True,True)])
def test_private_or_held_stays_hidden(db_session,monkeypatch,enabled,status,active,held):
    db=db_session;p=listing(db,status=status,active=active,held=held)
    monkeypatch.setattr(dev,'_fetch',lambda *x:pytest.fail('paid request'))
    for action in [dev.saved_check,dev.request_check]:
        with pytest.raises(HTTPException)as e:action(p.id,db)
        assert e.value.status_code==404


def test_failure_not_retried_or_falsely_saved(db_session,monkeypatch,enabled):
    db=db_session;p=listing(db);calls=[]
    def fail(*args):calls.append(args);raise ValueError('private upstream error')
    monkeypatch.setattr(dev,'_fetch',fail)
    assert dev.request_check(p.id,db)['status']=='failed'
    assert dev.request_check(p.id,db)['result']is None and len(calls)==1
    row=db.query(DevelopmentCheck).one();assert row.saved_at is None and row.payload_json is None
    assert 'private upstream'not in str(dev.saved_check(p.id,db))


def test_budget_blocks_new_purchase_but_saved_result_available(db_session,monkeypatch,enabled):
    db=db_session;p=listing(db);monkeypatch.setenv('VIKING_ATLAS_MONTHLY_LIMIT','1')
    monkeypatch.setattr(dev,'_fetch',lambda *x:response());dev.request_check(p.id,db)
    q=listing(db,address='9 Example Road');q.latitude=-36.8;db.commit()
    with pytest.raises(HTTPException)as e:dev.request_check(q.id,db)
    assert e.value.status_code==429 and dev.request_check(p.id,db)['status']=='completed'


def test_missing_location_never_purchases(db_session,enabled):
    db=db_session;p=listing(db);p.latitude=None;db.commit()
    assert not dev.saved_check(p.id,db)['available']
    with pytest.raises(HTTPException):dev.request_check(p.id,db)
    assert db.query(DevelopmentCheck).count()==0


def test_concurrent_viewers_share_pending_reservation(db_session,monkeypatch,enabled):
    from db import SessionLocal
    db=db_session;p=listing(db);pid=p.id;started=Event();finish=Event();calls=[]
    def fetch(*args):
        calls.append(args);started.set();assert finish.wait(5);return response()
    monkeypatch.setattr(dev,'_fetch',fetch)
    def run():
        with SessionLocal()as other:return dev.request_check(pid,other)
    with ThreadPoolExecutor(max_workers=1)as pool:
        future=pool.submit(run);assert started.wait(5)
        try:
            db.expire_all();assert dev.request_check(pid,db)['status']=='pending';assert len(calls)==1
        finally:finish.set()
        assert future.result()['status']=='completed'


@pytest.mark.parametrize('change',['location','geometry','demo','error'])
def test_bad_response_not_success(db_session,monkeypatch,enabled,change):
    db=db_session;p=listing(db);data=response()
    if change=='location':data['query']['lat']=-39
    if change=='geometry':data['geojson']['features'][1]['geometry']['coordinates']=[[0,0],[1,1]]
    if change=='demo':data['demo_fallback']=True
    if change=='error':data['ok']=False
    monkeypatch.setattr(dev,'_fetch',lambda *x:data)
    assert dev.request_check(p.id,db)['status']=='failed'


def test_units_and_changed_location_not_merged(db_session,enabled):
    db=db_session;p=listing(db);q=listing(db,address='2/8 Example Road')
    assert dev._identity(p)!=dev._identity(q)
    before=dev._identity(p);p.longitude+=.0001;assert dev._identity(p)!=before


def test_new_pin_inside_saved_parcel_reuses_without_purchase(db_session,monkeypatch,enabled):
    db=db_session;p=listing(db);calls=[]
    monkeypatch.setattr(dev,'_fetch',lambda *x:(calls.append(x)or response()))
    dev.request_check(p.id,db)
    q=listing(db,address='2/8 Example Road');q.longitude+=.0001;db.commit()
    assert dev.request_check(q.id,db)['parcel_id']=='123' and len(calls)==1


def test_http_requires_login_for_saved_and_purchase(db_session):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app=FastAPI();app.include_router(dev.router)
    client=TestClient(app)
    assert client.get('/api/development/1').status_code==401
    assert client.post('/api/development/1/check').status_code==401


def test_migration_roundtrip_and_bootstrap_preserve_listings(db_session):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect
    p=listing(db_session);pid=p.id
    path=next((Path(__file__).parents[1]/'alembic/versions').glob('e0f1a2b3c4d5*'))
    spec=importlib.util.spec_from_file_location('development_migration',path)
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    with db_session.get_bind().begin()as conn:
        DevelopmentCheck.__table__.drop(conn)
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade();migration.upgrade()
            assert 'development_checks'in inspect(conn).get_table_names()
            assert db_session.get(P,pid)is not None
            migration.downgrade()
            assert 'properties_for_sale'in inspect(conn).get_table_names()
            migration.upgrade()
