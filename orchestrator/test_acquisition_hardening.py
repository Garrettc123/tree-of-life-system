import os, sys, sqlite3, hashlib, json, time, hmac, subprocess
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from acquisition import AcquisitionStore, _validate
from revenue_webhook import Orders, router

LINK='plink_1UEcv4FKGbk21LK57hRic0dR'
SECRET='fixture-secret-'+'x'*48

def event(i=1,status='paid',session='cs_live_fixture12345678',reference=None):
    return {'id':f'evt_fixture{i:08d}','type':'checkout.session.completed','livemode':True,'data':{'object':{'object':'checkout.session','id':session,'payment_link':LINK,'amount_total':49700,'currency':'usd','mode':'payment','payment_status':status,'client_reference_id':reference}}}

def digest(e): return hashlib.sha256(json.dumps(e,sort_keys=True).encode()).hexdigest()
def record(s,e): return s.record(e,digest(e))
def counts(p):
    with sqlite3.connect(p) as db:
        return tuple(db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ('verified_checkout_events','verified_checkout_orders'))

def lead(s):
    return s.add(_validate({'company':'Fixture Company','full_name':'Test Buyer','email':'buyer@example.test','crm':'other','contact_permission':True,'marketing_consent':False}))['lead_id']

class RaceOrders(Orders):
    def __init__(self,p):
        self.barrier=Barrier(2,timeout=5)
        super().__init__(p)
    @contextmanager
    def connect(self):
        with super().connect() as db:
            barrier=self.barrier
            class Cursor:
                def __init__(self,c): self.c=c
                def fetchone(self):
                    row=self.c.fetchone(); barrier.wait(); return row
            class Conn:
                def __enter__(self): db.__enter__(); return self
                def __exit__(self,*a): return db.__exit__(*a)
                def execute(self,sql,*a):
                    c=db.execute(sql,*a)
                    # Force both original deferred transactions to finish their state read before writing.
                    if sql.startswith('SELECT state FROM verified_checkout_orders') and not db.in_transaction:
                        return Cursor(c)
                    return c
            yield Conn()

@pytest.mark.parametrize('n,workers',[(24,8),(100,16),(256,32)])
def test_acquisition_concurrent(tmp_path,n,workers):
    s=AcquisitionStore(tmp_path/'db.sqlite'); item=_validate({'company':'Fixture Co','full_name':'Test User','email':'test@example.test','crm':'other','contact_permission':True})
    with ThreadPoolExecutor(workers) as ex: results=list(ex.map(s.add,[item]*n))
    assert len({r['lead_id'] for r in results})==1
    assert sum(not r['duplicate'] for r in results)==1
    assert s.list_leads(10)[0]['submissions']==n
    assert s.summary()['attributed_paid_orders']==0

def test_concurrent_same_event(tmp_path):
    p=tmp_path/'db'; s=RaceOrders(p); e=event()
    with ThreadPoolExecutor(2) as ex: results=list(ex.map(lambda _:record(s,e),range(2)))
    assert sorted(r['duplicate'] for r in results)==[False,True]; assert counts(p)==(1,1)

def test_concurrent_paid_pending(tmp_path):
    p=tmp_path/'db'; s=RaceOrders(p)
    with ThreadPoolExecutor(2) as ex: list(ex.map(lambda e:record(s,e),[event(1,'paid'),event(2,'unpaid')]))
    assert s.list()[0]['state']=='paid_intake_pending'; assert counts(p)==(2,1)

def test_replay_payload_conflict(tmp_path):
    p=tmp_path/'db'; s=Orders(p); e=event(); record(s,e)
    assert record(s,e)['duplicate']
    with pytest.raises(HTTPException) as x: record(s,event(1,'unpaid'))
    assert x.value.status_code==409; assert counts(p)==(1,1)

def test_rollback_order_insert(tmp_path):
    p=tmp_path/'db'; s=Orders(p)
    with sqlite3.connect(p) as db: db.execute("CREATE TRIGGER fail_order BEFORE INSERT ON verified_checkout_orders BEGIN SELECT RAISE(ABORT,'fixture fault'); END")
    with pytest.raises(sqlite3.IntegrityError): record(s,event())
    assert counts(p)==(0,0)
    with sqlite3.connect(p) as db: db.execute('DROP TRIGGER fail_order')
    assert record(s,event())['duplicate'] is False; assert counts(p)==(1,1)

def test_missing_attribution_table_rolls_back(tmp_path):
    p=tmp_path/'db'; a=AcquisitionStore(p); lid=lead(a); s=Orders(p)
    with sqlite3.connect(p) as db: db.execute('DROP TABLE acquisition_attribution')
    with pytest.raises(sqlite3.OperationalError): record(s,event(reference=lid))
    assert counts(p)==(0,0)
    AcquisitionStore(p); assert record(s,event(reference=lid))['duplicate'] is False
    assert a.summary()['attributed_paid_orders']==1

def test_checkout_without_acquisition(tmp_path):
    p=tmp_path/'db'; s=Orders(p); assert record(s,event(reference='lead_'+'a'*32))['state']=='paid_intake_pending'; assert counts(p)==(1,1)

def test_lock_contention(tmp_path):
    p=tmp_path/'db'; s=Orders(p); db=sqlite3.connect(p); db.execute('BEGIN IMMEDIATE')
    try:
        with ThreadPoolExecutor(1) as ex:
            fut=ex.submit(record,s,event()); time.sleep(.1); assert not fut.done(); db.commit(); assert fut.result(timeout=5)['duplicate'] is False
    finally: db.close()
    assert counts(p)==(1,1)

def test_restart_and_abrupt_uncommitted_exit(tmp_path):
    p=tmp_path/'db'; s=Orders(p); record(s,event())
    child="import sqlite3,os,sys; d=sqlite3.connect(sys.argv[1]); d.execute('BEGIN IMMEDIATE'); d.execute(\"DELETE FROM verified_checkout_events\"); d.execute(\"DELETE FROM verified_checkout_orders\"); os._exit(17)"
    assert subprocess.run([sys.executable,'-c',child,str(p)],timeout=5).returncode==17
    reopened=Orders(p); assert counts(p)==(1,1); assert record(reopened,event())['duplicate']; assert reopened.list()[0]['state']=='paid_intake_pending'

def test_signed_replay_http(tmp_path,monkeypatch):
    monkeypatch.setenv('GARCAR_EVENT_DB_PATH',str(tmp_path/'db')); monkeypatch.setenv('GARCAR_STRIPE_WEBHOOK_SECRET',SECRET)
    app=FastAPI(); app.include_router(router); c=TestClient(app)
    raw=json.dumps(event()).encode(); stamp=int(time.time()); sig=hmac.new(SECRET.encode(),f'{stamp}.'.encode()+raw,hashlib.sha256).hexdigest(); hdr={'Stripe-Signature':f't={stamp},v1={sig}'}
    assert c.post('/webhooks/stripe',content=raw).status_code==403
    assert c.post('/webhooks/stripe',content=raw,headers=hdr).json()['duplicate'] is False
    assert c.post('/webhooks/stripe',content=raw,headers=hdr).json()['duplicate'] is True
