"""Process untrusted invoice documents against the local sandbox only."""
import errno
import json
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path

from .firewall import Hold, fingerprint, inspect, safe_po_ref
from .ingest import ingest
from .match import load_master, match
from .parse import parse
from .outputs import write_outputs
from .runtime import run


DEFAULT_THRESHOLD_CENTS = 1_000_000
WAITS = (0.025, 0.05, 0.1)


def _transient(exc):
    if isinstance(exc,sqlite3.OperationalError):
        return getattr(exc,'sqlite_errorcode',0) & 255 in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED,sqlite3.SQLITE_IOERR)
    return getattr(exc,'errno',None) in (errno.EBUSY,errno.EAGAIN,errno.EINTR,errno.ETIMEDOUT)


def _retry(operation, check):
    for attempt in range(len(WAITS)+1):
        check()
        try:
            return operation()
        except (OSError,sqlite3.OperationalError) as exc:
            if not _transient(exc) or attempt==len(WAITS):
                raise
            time.sleep(WAITS[attempt])


def _held(code, message):
    return dict(outcome='ANOMALY',status=code,disposition=code,reason=message,
                po_pair_matched=False,three_way_matched=False)


def _review(db, check, key, digest, status):
    check()
    db.execute('INSERT INTO review VALUES(?,?,?,?) ON CONFLICT(vendor,number,fingerprint) DO NOTHING',
               (*key,digest,status))


def _source_table(db, master, check):
    present=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='processed_sources'").fetchone()
    if present:
        return
    db.execute("""
        CREATE TABLE IF NOT EXISTS processed_sources(
            source_name TEXT NOT NULL,
            source_sha256 TEXT NOT NULL,
            disposition TEXT NOT NULL,
            po TEXT NOT NULL,
            PRIMARY KEY(source_name, source_sha256)
        ) WITHOUT ROWID
    """)
    # Upgrade once, inside the batch transaction. Only completed, paired
    # historical intake/decision records constitute evidence of processed bytes.
    for (rid,) in db.execute("SELECT run_id FROM audit WHERE event='RUN_COMPLETED' ORDER BY seq"):
        check()
        seen=set()
        for event, payload in db.execute(
                "SELECT event,detail FROM audit WHERE run_id=? AND event IN ('FILE_INGESTED','DOCUMENT_DECIDED') ORDER BY seq",
                (rid,)):
            check()
            detail=json.loads(payload)
            name=detail.get('file')
            digest=detail.get('source_sha256')
            if not isinstance(name,str) or not name or Path(name).name!=name or not _valid_digest(digest):
                continue
            key=name,digest
            if event=='FILE_INGESTED':
                seen.add(key)
            elif key in seen and detail.get('status') in {
                    'POSTED','OVER_THRESHOLD','HELD_CONFLICT','HOSTILE_TEXT','MISSING_FIELDS','OUT_OF_SCOPE',
                    'MISSING_PO','AMOUNT_MISMATCH','QTY_OVERFLOW','UNREADABLE','DUPLICATE_SKIPPED'}:
                po=detail.get('po','')
                db.execute('INSERT OR IGNORE INTO processed_sources VALUES(?,?,?,?)',
                           (*key,detail['status'],po if po in master['pos'] else ''))


def _valid_digest(digest):
    return isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest) is not None


def _safe_error_fields(evidence):
    # Never copy external text or a parser exception into any audit or export.
    safe = {}
    for key in ('page', 'start', 'end'):
        value = evidence.get(key)
        if type(value) is int and value >= 0:
            safe[key] = value
    line=evidence.get('corrupt_line')
    if type(line) is int and line>=1:
        safe['corrupt_line'] = line
    digest = evidence.get('snippet_sha256')
    if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest):
        safe['snippet_sha256'] = digest
    code = evidence.get('rule_id')
    if isinstance(code, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}', code):
        safe['rule_id'] = code
    allowed = {'vendor','invoice','date','currency','subtotal','tax','total','line','po','fee'}
    if evidence.get('field') in allowed:
        safe['field'] = evidence['field']
    fields = evidence.get('fields')
    if isinstance(fields, list):
        safe['fields'] = [key for key in fields if isinstance(key, str) and key in allowed]
    return safe



def post_document(db, master, invoice, threshold_cents, check):
    key = invoice['vendor'], invoice['invoice']
    digest = fingerprint(invoice)
    previous = db.execute('SELECT fingerprint FROM ledger WHERE vendor=? AND number=?',key).fetchone()
    prior_reviews = dict(db.execute('SELECT fingerprint,reason FROM review WHERE vendor=? AND number=?',key))
    if (previous and previous[0] == digest) or (
            not previous and digest in prior_reviews and prior_reviews[digest]!='HELD_CONFLICT'):
        return {**_held('DUPLICATE_SKIPPED','previously recorded invoice identity and content'),
                'outcome':'SKIPPED','content_sha256':digest,
                'prior_disposition':'POSTED' if previous else prior_reviews[digest]}
    if previous or prior_reviews:
        result = _held('HELD_CONFLICT','same invoice identity with materially different content')
    else:
        billed = Counter()
        for (lines,) in db.execute('SELECT lines FROM ledger WHERE po=?',(invoice['po'],)):
            for sku,qty,_ in json.loads(lines):
                billed[sku] += qty
        result = match(invoice,master,billed,threshold_cents)
    if result['status']=='POSTED':
        check()
        db.execute('INSERT INTO ledger VALUES(?,?,?,?,?,?)',
                   (*key,digest,invoice['po'],invoice['total'],json.dumps(invoice['lines'])))
    else:
        _review(db,check,key,digest,result['status'])
    return dict(result,content_sha256=digest)


def _savepoint(db, action):
    db.execute('SAVEPOINT one_invoice')
    try:
        result = action()
    except Exception:
        db.execute('ROLLBACK TO one_invoice')
        db.execute('RELEASE one_invoice')
        raise
    db.execute('RELEASE one_invoice')
    return result


def _fresh_decision(db, master, doc, check, audit, detail, threshold_cents):
    pages = None
    try:
        check()
        audit('PARSE_STARTED',file=doc.name,taint=detail['taint'])
        pages = parse(doc,check)
        for key in ('pre_sha256','post_sha256'):
            value = pages.meta.get(key)
            if isinstance(value,str) and re.fullmatch(r'[0-9a-f]{64}',value):
                detail[key] = value
        counts = pages.meta.get('cleaning_counts',{})
        detail['cleaning_counts'] = {
            key:counts[key] for key in ('changed_pages','controls_removed','ignored_attachments','hidden_text_ops',
                                       'removed_hidden_nodes','headers_changed')
            if type(counts.get(key)) is int and counts[key]>=0}
        invoice, evidence = inspect(pages)
        detail.update(po=invoice['po'],vendor=invoice['vendor'],invoice=invoice['invoice'],
                      cents=invoice['total'],evidence=evidence)
        check()
        audit('RECONCILIATION_STARTED',file=doc.name,taint=detail['taint'])
        return _retry(lambda: _savepoint(db,lambda: post_document(db,master,invoice,threshold_cents,check)),check)
    except (ValueError,OSError,sqlite3.OperationalError) as exc:
        if isinstance(exc,sqlite3.OperationalError) and not _transient(exc):
            raise
        if isinstance(exc,Hold):
            status = exc.status
            detail['evidence'] = _safe_error_fields(exc.evidence)
            if status=='MISSING_FIELDS' and pages is not None:
                # Only an exact reference to a trusted PO can enter the inventory.
                ref = safe_po_ref(pages)
                if ref in master['pos']:
                    detail['po'] = ref
        elif isinstance(exc,sqlite3.OperationalError):
            status = 'IO_FAILURE'
        else:
            status = 'UNREADABLE'
        # Quarantined document text and error strings do not enter review labels.
        reasons = {'HOSTILE_TEXT':'document isolated by text policy',
                   'OUT_OF_SCOPE':'document contains no invoice anchors',
                   'MISSING_FIELDS':'required invoice fields missing or invalid',
                   'IO_FAILURE':'document write retries exhausted',
                   'UNREADABLE':'text extraction failed'}
        _retry(lambda: _review(db,check,('@source',doc.name),doc.digest,status),check)
        return _held(status,reasons.get(status,'document requires human review'))


def process(batch, sandbox, threshold_cents=DEFAULT_THRESHOLD_CENTS, **runtime_options):
    if type(threshold_cents) is not int or threshold_cents<0:
        raise ValueError('threshold_cents must be a nonnegative integer')
    batch = Path(batch)
    def work(db, check, audit):
        check()
        audit('MASTER_LOAD_STARTED')
        master = _retry(lambda: load_master(batch,check), check)
        _source_table(db,master,check)
        referenced = set()
        for doc in ingest(batch/'inbox',check):
            detail = dict(file=doc.name, source_sha256=doc.digest, size_bytes=doc.size,
                          taint='UNTRUSTED_EXTERNAL', ingest_attempts=doc.attempts,
                          po='', vendor='', invoice='', threshold_cents=threshold_cents,
                          po_diff_cents=None, internal_diff_cents=None, evidence={})
            check()
            audit('FILE_INGESTED',**detail)
            registered = None
            if _valid_digest(doc.digest):
                registered = db.execute(
                    'SELECT disposition,po FROM processed_sources WHERE source_name=? AND source_sha256=?',
                    (doc.name,doc.digest)).fetchone()
            if registered is not None:
                prior, detail['po'] = registered
                result = {**_held('DUPLICATE_SKIPPED','source name and full digest already processed'),
                          'outcome':'SKIPPED','prior_disposition':prior,'source_replay':True}
            else:
                result = _fresh_decision(db,master,doc,check,audit,detail,threshold_cents)
                if _valid_digest(doc.digest) and result['status'] != 'IO_FAILURE':
                    # Nested in the same transaction as ledger, review, and decision audit.
                    check()
                    db.execute('INSERT INTO processed_sources VALUES(?,?,?,?)',
                               (doc.name,doc.digest,result['status'],
                                detail['po'] if detail['po'] in master['pos'] else ''))
            if detail['po'] in master['pos']:
                referenced.add(detail['po'])
            check()
            detail['policy_stamp'] = 'ALLOW' if result['status'] == 'POSTED' else 'BLOCK'
            detail['reason_code'] = result['status']
            audit('DOCUMENT_DECIDED',**{**detail,**result})
        for po in sorted(master['pos'].keys()-referenced):
            check()
            audit('PO_WITHOUT_INVOICE',po=po, disposition='REPORT_ONLY')
    rows = run(sandbox,work,**runtime_options)
    if rows[-1]['event'] == 'RUN_COMPLETED':
        write_outputs(sandbox,rows)
    return rows
