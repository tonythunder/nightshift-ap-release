"""Export immutable per-run AP review records from a committed sandbox audit."""
from collections import Counter
import csv
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED
from .dashboard import dashboard
from .trace import verify_run


COLUMNS = ('Invoice number','Vendor','Amount (cents)','Reason code','Evidence',
           'Suggested action','Input file','Run decision')
ACTIONS = {
    'AMOUNT_MISMATCH': 'Compare the stated invoice, integer line total, tax and authorized PO total.',
    'MISSING_PO': 'Request the exact purchase order reference from the requester.',
    'QTY_OVERFLOW': 'Reconcile approved, accepted and previously billed quantities with receiving.',
    'HELD_CONFLICT': 'Compare versions with the original record and verify the revision with the vendor.',
    'HOSTILE_TEXT': 'Keep the document isolated and inspect the recorded excerpt as untrusted data.',
    'UNREADABLE': 'Request an accessible text-layer copy of the source document.',
    'MISSING_FIELDS': 'Request the missing or unambiguous fields before reprocessing.',
    'OUT_OF_SCOPE': 'Route this non-invoice document to the appropriate workflow.',
    'OVER_THRESHOLD': 'Send the matched amount to an authorized human approver.',
    'IO_FAILURE': 'Check sandbox availability before retrying the document.',
}
SHEET_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
DOC_REL_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PACKAGE_REL_NS = 'http://schemas.openxmlformats.org/package/2006/relationships'
CONTENT_NS = 'http://schemas.openxmlformats.org/package/2006/content-types'


def _safe_child(root, path):
    if path.absolute() != path.resolve() or not path.is_relative_to(root):
        raise ValueError('output is outside the sandbox or redirected')
    return path


def _xml_string(value):
    # Preserve printable evidence and expose controls as printable escape sequences.
    return ''.join(c if c in '\t\n\r' or 32 <= ord(c) < 0xD800 or
                   0xE000 <= ord(c) <= 0xFFFD or 0x10000 <= ord(c) <= 0x10FFFF
                   else f'\\u{ord(c):04x}' for c in value)


def _csv_text(value):
    if isinstance(value, str) and (value[:1] in ('\n','\r','\t') or
                                   value.lstrip().startswith(('=','+','-','@'))):
        return "'" + value
    return value


def _package_xml(stream, path, node):
    entry = ZipInfo(path, date_time=(1980,1,1,0,0,0))
    entry.compress_type = ZIP_DEFLATED
    stream.writestr(entry, ET.tostring(node, encoding='utf-8', xml_declaration=True))


def _xlsx(path, records):
    types = ET.Element('Types', xmlns=CONTENT_NS)
    ET.SubElement(types,'Default',Extension='rels',ContentType='application/vnd.openxmlformats-package.relationships+xml')
    ET.SubElement(types,'Default',Extension='xml',ContentType='application/xml')
    for target,kind in (('/xl/workbook.xml','sheet.main'),('/xl/worksheets/sheet1.xml','worksheet')):
        ET.SubElement(types,'Override',PartName=target,
                      ContentType=f'application/vnd.openxmlformats-officedocument.spreadsheetml.{kind}+xml')
    base_rels = ET.Element('Relationships',xmlns=PACKAGE_REL_NS)
    ET.SubElement(base_rels,'Relationship',Id='rId1',Type=DOC_REL_NS+'/officeDocument',Target='xl/workbook.xml')
    workbook = ET.Element('workbook',{'xmlns':SHEET_NS,'xmlns:r':DOC_REL_NS})
    sheets = ET.SubElement(workbook,'sheets')
    ET.SubElement(sheets,'sheet',{'name':'Exceptions','sheetId':'1','r:id':'rId1'})
    sheet_rels = ET.Element('Relationships',xmlns=PACKAGE_REL_NS)
    ET.SubElement(sheet_rels,'Relationship',Id='rId1',Type=DOC_REL_NS+'/worksheet',Target='worksheets/sheet1.xml')
    sheet = ET.Element('worksheet',xmlns=SHEET_NS)
    widths = ET.SubElement(sheet,'cols')
    for i,width in enumerate((22,26,18,25,72,66,24,25),1):
        ET.SubElement(widths,'col',min=str(i),max=str(i),width=str(width),customWidth='1')
    rows = ET.SubElement(sheet,'sheetData')
    for i,record in enumerate([COLUMNS,*records],1):
        row = ET.SubElement(rows,'row',r=str(i))
        for j,value in enumerate(record):
            ref = f'{chr(65+j)}{i}'
            if type(value) is int:
                cell = ET.SubElement(row,'c',r=ref,t='n')
                ET.SubElement(cell,'v').text = str(value)
            else:
                cell = ET.SubElement(row,'c',r=ref,t='inlineStr')
                string = ET.SubElement(cell,'is')
                val = ET.SubElement(string,'t',{'xml:space':'preserve'})
                val.text = _xml_string(str(value or ''))[:32767]
    ET.SubElement(sheet,'autoFilter',ref=f'A1:H{len(records)+1}')
    with ZipFile(path,'x') as archive:
        for name,node in (('[Content_Types].xml',types),('_rels/.rels',base_rels),
                          ('xl/workbook.xml',workbook),('xl/_rels/workbook.xml.rels',sheet_rels),
                          ('xl/worksheets/sheet1.xml',sheet)):
            _package_xml(archive,name,node)


def _evidence(detail):
    fields = ('reason','po','internal_diff_cents','po_diff_cents','stated_tax_cents',
              'approved_qty','received_qty','cumulative_invoice_qty','threshold_cents',
              'source_sha256','content_sha256','prior_disposition','evidence')
    return json.dumps({key:detail[key] for key in fields if detail.get(key) not in (None,'',{})},
                      ensure_ascii=True,separators=(',',':'),sort_keys=True)


def _review_rows(db, decisions):
    result = []
    for detail in decisions:
        status = detail['status']
        if status in ('POSTED','DUPLICATE_SKIPPED'):
            continue
        reason = status
        if detail.get('content_sha256'):
            key = (detail['vendor'],detail['invoice'],detail['content_sha256'])
        else:
            key = ('@source',detail['file'],detail.get('source_sha256',''))
        persisted = db.execute('SELECT reason FROM review WHERE vendor=? AND number=? AND fingerprint=?',key).fetchone()
        if persisted is None or persisted['reason'] != reason:
            raise ValueError('exported review item differs from the sandbox queue')
        result.append((detail.get('invoice',''),detail.get('vendor',''),detail.get('cents'),
                       reason,_evidence(detail),ACTIONS.get(reason,'Inspect the decision evidence.'),
                       detail['file'],status))
    return result


def _md_text(value):
    import html
    return html.escape(' '.join(value.split())).translate(str.maketrans({c:'\\'+c for c in '\\[]()!<>*_#\x60|'}))


def _report(run_id, details, decisions, records, posted_cents, ledger_total, review_total):
    first = details[0][1]
    last = details[-1][1]
    elapsed = datetime.fromisoformat(last['at_utc']) - datetime.fromisoformat(first['at_utc'])
    elapsed_ms = (elapsed.days*86400 + elapsed.seconds)*1000 + elapsed.microseconds//1000
    orphan = [d['po'] for kind,d in details if kind=='PO_WITHOUT_INVOICE']
    counts = Counter(d['status'] for d in decisions)
    held = Counter(row[3] for row in records)
    received = sum(kind=='FILE_INGESTED' for kind,_ in details)
    if received != len(decisions) or counts['POSTED']!=last['ledger_delta']:
        raise ValueError('document counts or ledger writes differ from the committed audit')
    lines = ['# Nightshift AP run report','',f'Run ID \x60{run_id}\x60','',
             '| Measure | Value |','|---|---:|',
             f'| Elapsed milliseconds | {elapsed_ms} |',
             f'| Received documents | {received} |',
             f'| Invoice / PO pairs passing amount and identity checks | {sum(bool(d.get("po_pair_matched")) for d in decisions)} |',
             f'| Three-way matches including approval holds | {sum(bool(d.get("three_way_matched")) for d in decisions)} |',
             f'| Duplicate skips | {counts["DUPLICATE_SKIPPED"]} |',
             f'| Decisions requiring review this run | {sum(d["status"] not in ("DUPLICATE_SKIPPED","POSTED") for d in decisions)} |',
             f'| Current-run review rows in the export | {len(records)} |',
             f'| New ledger writes | {last["ledger_delta"]} |',
             f'| New ledger amount in cents | {posted_cents} |',
             f'| New review queue writes | {last["review_delta"]} |',
             f'| Ledger rows after this run | {ledger_total} |',
             f'| Review rows after this run | {review_total} |',
             f'| PO_WITHOUT_INVOICE | {len(orphan)} |','',
             '## Decision counts','','| Decision | Documents |','|---|---:|']
    lines.extend(f'| {_md_text(k)} | {n} |' for k,n in sorted(counts.items()))
    if not counts:
        lines.append('| None | 0 |')
    lines.extend(['','## Review reasons','','| Underlying reason code | Exported rows |','|---|---:|'])
    lines.extend(f'| {_md_text(k)} | {n} |' for k,n in sorted(held.items()))
    if not held:
        lines.append('| None | 0 |')
    lines.extend(['','## Purchase orders without invoices',''])
    lines.extend(f'- {_md_text(k)}' for k in orphan)
    if not orphan:
        lines.append('None.')
    lines.extend(['','Vendor identity uses exact names. Similar spellings remain separate.',
                  'Missing fields are blank in the review exports. Original source filenames and evidence remain available.',''])
    return '\n'.join(lines)


def write_outputs(root,rows):
    """Publish only a complete, committed run, under outputs/<run_id>."""
    root = Path(root).absolute()
    if root != root.resolve() or not root.is_dir():
        raise ValueError('a real sandbox directory is required')
    if not rows or rows[-1]['event']!='RUN_COMPLETED':
        raise ValueError('only a completed run can be exported')
    rid = rows[0]['run_id']
    if not isinstance(rid,str) or re.fullmatch(r'[0-9a-f]{32}',rid) is None:
        raise ValueError('invalid run ID')
    db_path = _safe_child(root,root/'sandbox.sqlite')
    db = sqlite3.connect(db_path.as_uri()+'?mode=ro',uri=True)
    try:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN')
        persisted=[dict(row) for row in db.execute('SELECT * FROM audit WHERE run_id=? ORDER BY seq',(rid,))]
        if persisted!=rows or persisted[0]['event']!='RUN_STARTED':
            raise ValueError('export rows differ from the committed run audit')
        details=[(r['event'],json.loads(r['detail'])) for r in rows]
        decisions=[d for kind,d in details if kind=='DOCUMENT_DECIDED']
        records=_review_rows(db,decisions)
        cents=0
        for d in decisions:
            if d['status']=='POSTED':
                rec=db.execute('SELECT cents,fingerprint FROM ledger WHERE vendor=? AND number=?',
                               (d['vendor'],d['invoice'])).fetchone()
                if not rec or (rec['cents'],rec['fingerprint'])!=(d['cents'],d['content_sha256']):
                    raise ValueError('posted invoice differs from the sandbox ledger')
                cents+=rec['cents']
        # Historical totals stay reproducible if another run has committed since.
        totals=[json.loads(r[0]) for r in db.execute(
            "SELECT detail FROM audit WHERE event='RUN_COMPLETED' AND seq<=?",(rows[-1]['seq'],))]
        report=_report(rid,details,decisions,records,cents,
                       sum(d['ledger_delta'] for d in totals),sum(d['review_delta'] for d in totals))
        trace_path=_safe_child(root,root/'traces'/(rid+'.jsonl'))
        seal=verify_run(trace_path,persisted)
        review_page=dashboard(rid,decisions,cents,len(persisted),seal)
    finally:
        db.close()

    base=_safe_child(root,root/'outputs')
    base.mkdir(exist_ok=True)
    dest=_safe_child(root,base/rid)
    filenames=('exceptions.csv','exceptions.xlsx','run-report.md','review-dashboard.html')
    with TemporaryDirectory(prefix='.packing-',dir=base) as work:
        batch=Path(work)/rid
        batch.mkdir()
        with (batch/filenames[0]).open('x',encoding='utf-8-sig',newline='') as file:
            writer=csv.writer(file)
            writer.writerow(COLUMNS)
            writer.writerows(tuple(_csv_text(v) for v in row) for row in records)
        _xlsx(batch/filenames[1],records)
        (batch/filenames[2]).write_text(report,encoding='utf-8')
        (batch/filenames[3]).write_text(review_page,encoding='utf-8')
        if not dest.exists():
            try:
                batch.rename(dest)
                return dest
            except OSError:
                if not dest.is_dir():
                    raise
        # Re-export is idempotent and never overwrites existing artifacts.
        if any(_safe_child(root,dest/n).read_bytes()!=(batch/n).read_bytes() for n in filenames[:3]):
            raise ValueError('an existing export differs from this run')
        # A legacy three-file export can gain a dashboard without replacing any files.
        target=_safe_child(root,dest/filenames[3])
        if not target.exists():
            try:
                os.link(batch/filenames[3],target)
            except FileExistsError:
                pass
        if target.read_bytes()!=(batch/filenames[3]).read_bytes():
            raise ValueError('an existing export differs from this run')
    return dest
