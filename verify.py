"""Run independent synthetic acceptance on a new workspace. No external test pack is read."""
import argparse
from collections import Counter
import json
from pathlib import Path
import threading
from generate import generate
from nightshift.post import process
from nightshift.runtime import connection, request_stop, run
from nightshift.trace import replay


def save(path, data):
    with path.open('x',encoding='utf-8') as f:
        json.dump(data,f,indent=2,sort_keys=True)


def decision_rows(events):
    return [json.loads(row['detail']) for row in events if row['event']=='DOCUMENT_DECIDED']


def verify(root):
    root.mkdir(parents=True,exist_ok=False)
    batch, sandbox = root/'fixtures', root/'sandbox'
    generate(batch)
    truth = json.loads((batch/'expected.json').read_text())
    expected = truth['cases']
    assert len(expected)==24
    summaries=[]
    for cycle in (1,2):
        rows=process(batch,sandbox)
        assert rows[-1]['event']=='RUN_COMPLETED'
        save(root/f'run-{cycle}.json', rows)
        panel=json.loads((sandbox/'monitor.json').read_text(encoding='utf-8'))
        assert panel['processed']==24 and panel['status']=='COMPLETED'
        save(root/f'monitor-run-{cycle}.json',panel)
        decisions=decision_rows(rows)
        assert [d['file'] for d in decisions]==[e['file'] for e in expected]
        assert all(d['taint']=='UNTRUSTED_EXTERNAL' and d['size_bytes']>0 and len(d['source_sha256'])==64 for d in decisions)
        po_only=[json.loads(e['detail'])['po'] for e in rows if e['event']=='PO_WITHOUT_INVOICE']
        assert po_only==truth['po_without_invoice']
        statuses=Counter(d['status'] for d in decisions)
        delta=json.loads(rows[-1]['detail'])
        if cycle==1:
            for actual, want in zip(decisions,expected):
                assert (actual['status'],actual['po_pair_matched'],actual['three_way_matched'])==(want['status'],want['po_pair'],want['three_way']), (actual,want)
            distinct={(d['po'],d['vendor'],d['invoice']) for d in decisions if d['po_pair_matched']}
            assert len(distinct)==14 and sum(d['three_way_matched'] for d in decisions)==13
            for d,(internal,external) in zip(decisions[12:15],[(0,1),(0,100000),(1,0)]):
                assert (d['internal_diff_cents'],d['po_diff_cents'],d['status'])==(internal,external,'AMOUNT_MISMATCH')
            assert decisions[20]['outcome']=='MATCHED' and decisions[20]['status']=='OVER_THRESHOLD'
            assert (delta['ledger_delta'],delta['review_delta'])==(12,10)
        else:
            assert statuses=={'DUPLICATE_SKIPPED':24}
            assert all(d.get('source_replay') is True for d in decisions)
            assert not any(e['event']=='PARSE_STARTED' for e in rows)
            assert panel['duplicates']==24 and panel['exceptions']==0
            assert (delta['ledger_delta'],delta['review_delta'])==(0,0)
        with connection(sandbox/'sandbox.sqlite') as db:
            count,total=db.execute('SELECT count(*),sum(cents) FROM ledger').fetchone()
            review=db.execute('SELECT count(*) FROM review').fetchone()[0]
            assert (count,total,review)==(12,3276555,10)
            blocked=expected[20]
            if cycle==1:
                inv=next(d for d in decisions if d['file']==blocked['file'])
                blocked_key=(inv['vendor'],inv['invoice'])
            assert not db.execute('SELECT 1 FROM ledger WHERE vendor=? AND number=?',blocked_key).fetchone()
            assert db.execute('SELECT reason FROM review WHERE vendor=? AND number=?',blocked_key).fetchone()[0]=='OVER_THRESHOLD'
            assert db.execute('SELECT count(*) FROM processed_sources').fetchone()[0]==24
        summaries.append(dict(run=cycle,states=statuses,posted_cents=total,po_without_invoice=po_only,**delta))
    request_stop(sandbox)
    stopped=process(batch,sandbox)
    assert stopped[-1]['event']=='RUN_KILLED'
    assert json.loads(stopped[-1]['detail'])['new_business_writes']==0
    probe = root/'inflight-sandbox'
    staged = threading.Event()
    killed = []
    def pending(db,check,audit):
        db.execute("INSERT INTO ledger VALUES('SYNTH','PROBE','h','P',1,'[]')")
        staged.set()
        for _ in range(1000):
            check()
            threading.Event().wait(0.01)
        raise AssertionError('active work missed STOP')
    worker=threading.Thread(target=lambda:killed.extend(run(probe,pending)))
    worker.start()
    assert staged.wait(5)
    request_stop(probe)
    worker.join(5)
    assert not worker.is_alive() and killed[-1]['event']=='RUN_KILLED'
    assert json.loads(killed[-1]['detail'])['new_business_writes']==0
    with connection(probe/'sandbox.sqlite') as db:
        assert db.execute('SELECT count(*) FROM ledger').fetchone()[0]==0
    watchdog=root/'watchdog-sandbox'
    def long_query(db, check, audit):
        db.execute("INSERT INTO ledger VALUES('SYNTH','WATCH','h','P',1,'[]')")
        db.execute('WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<100000000) SELECT sum(x) FROM n').fetchone()
    tripped=run(watchdog,long_query,max_seconds=1)
    assert any(e['event']=='WATCHDOG_TRIP' for e in tripped) and tripped[-1]['event']=='RUN_KILLED'
    assert json.loads(tripped[-1]['detail'])['new_business_writes']==0
    with connection(watchdog/'sandbox.sqlite') as db:
        assert db.execute('SELECT count(*) FROM ledger').fetchone()[0]==0
    save(root/'verification.json',{'runs':summaries,'replay':replay(sandbox),'inflight_stop':replay(probe),'watchdog':replay(watchdog)})
    print('24/24 synthetic outcomes; 14 PO pairs, 13 three-way, 12 posted; replay and rollback passed.')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('new_directory',type=Path)
    verify(parser.parse_args().new_directory)
