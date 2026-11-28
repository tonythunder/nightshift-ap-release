"""Open independently reproducible synthetic release evidence. No live service access."""
import argparse
from collections import Counter
import csv
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
from xml.etree import ElementTree as ET
from zipfile import ZipFile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from generate import generate
from nightshift.trace import replay


def require(test, message):
    if not test:
        raise ValueError(message)


def json_read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def csv_read(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        rows = list(csv.reader(stream, strict=True))
    require(rows and rows[0] and all(len(row) == len(rows[0]) for row in rows),
            'CSV absent header or varying column count')
    return rows


def check_pair(path):
    expected = csv_read(path.with_suffix('.csv'))
    with ZipFile(path) as archive:
        require(archive.testzip() is None, 'workbook CRC mismatch')
        workbook = ET.fromstring(archive.read('xl/workbook.xml'))
        sheets = workbook.findall('./{*}sheets/{*}sheet')
        require([s.get('name') for s in sheets] == ['Exceptions'], 'unexpected sheets')
        sheet_id = sheets[0].get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
        relationships = ET.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
        targets = [rel.get('Target') for rel in relationships if rel.get('Id') == sheet_id]
        require(targets == ['worksheets/sheet1.xml'], 'unexpected worksheet target')
        sheet = ET.fromstring(archive.read('xl/worksheets/sheet1.xml'))
    require(sheet.find('.//{*}f') is None, 'unexpected executable spreadsheet cell')
    rows = sheet.findall('./{*}sheetData/{*}row')
    require(len(rows)==len(expected), 'CSV and workbook row counts differ')
    amount_col = expected[0].index('Amount (cents)')
    for row_num, (row, texts) in enumerate(zip(rows,expected),1):
        cells = row.findall('{*}c')
        require(row.get('r')==str(row_num) and len(cells)==len(texts), 'unexpected cell layout')
        for col,(cell,value) in enumerate(zip(cells,texts)):
            require(cell.get('r')==f'{chr(65+col)}{row_num}', 'cell reference mismatch')
            if row_num>1 and col==amount_col and value:
                require(cell.get('t')=='n' and re.fullmatch(r'-?[0-9]+',value)
                        and cell.findtext('{*}v')==value, 'expected exact integer cents')
            else:
                require(cell.get('t')=='inlineStr','expected inline text')
                literal=''.join(node.text or '' for node in cell.findall('.//{*}t'))
                protected = (literal[:1] in ('\\r','\\n','\\t') or literal.lstrip().startswith(('=','+','-','@')))
                require(value==("'" if protected else '')+literal, 'CSV and workbook text differ')
    return len(expected)-1


class ExtractHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fragments = []

    def handle_data(self,data):
        self.fragments.append(data)


def open_file(path):
    kind = path.suffix.lower()
    if path.name=='LICENSE':
        text=path.read_text(encoding='utf-8-sig')
        for phrase in ('MIT License','Copyright (c) 2026 Yuchen Deng','Permission is hereby granted','THE SOFTWARE IS PROVIDED'):
            require(phrase in text, 'missing MIT license text or copyright')
        return {'license':'MIT','copyright':'2026 Yuchen Deng'}
    if kind=='.csv':
        return {'rows':len(csv_read(path))-1}
    if kind=='.xlsx':
        return {'review_rows':check_pair(path)}
    if kind in ('.json','.jsonl'):
        if kind=='.json':
            require(isinstance(json_read(path),(list,dict)), 'wrong top-level JSON type')
        else:
            lines = path.read_text(encoding='utf-8-sig').splitlines()
            require(lines and all(isinstance(json.loads(line),dict) for line in lines),'invalid JSONL records')
            return {'records':len(lines)}
    elif kind=='.sqlite':
        with sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True) as db:
            require(db.execute('PRAGMA integrity_check').fetchall()==[('ok',)],'SQLite integrity check failed')
            if path.name=='sandbox.sqlite':
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                require({'audit','ledger','review'}<=tables,'missing sandbox tables')
    elif kind=='.pdf':
        from pypdf import PdfReader
        with path.open('rb') as stream:
            pdf = PdfReader(stream)
            require(any(page.extract_text().strip() for page in pdf.pages),'PDF has no invoice text')
    elif kind=='.eml':
        mail=BytesParser(policy=policy.default).parsebytes(path.read_bytes())
        require(not mail.defects and mail.get_body() is not None,'invalid fixture email')
    elif kind in {'.html','.htm'}:
        parser=ExtractHTML()
        parser.feed(path.read_text(encoding='utf-8-sig'))
        parser.close()
        require(any(s.strip() for s in parser.fragments),'empty HTML text')
    elif kind in ('.md','.txt','.log'):
        require(bool(path.read_text(encoding='utf-8-sig').strip()),'empty text file')
    elif kind=='.toml':
        tomllib.loads(path.read_text(encoding='utf-8-sig'))
    elif path.name=='STOP':
        require(path.read_bytes()==b'', 'unexpected stop-marker content')
    else:
        raise ValueError('no verifier for this delivered file type')
    return {}


def synthetic_provenance(root):
    """Rebuild the fixture tree from the tracked generator, compare all input bytes."""
    actual = root/'fixtures'
    with TemporaryDirectory() as tmp:
        regenerated = Path(tmp)/'fixtures'
        generate(regenerated)
        names = {p.relative_to(regenerated) for p in regenerated.rglob('*') if p.is_file()}
        delivered = {p.relative_to(actual) for p in actual.rglob('*') if p.is_file()}
        require(names==delivered,'delivered fixture roster differs from generator')
        for name in names:
            left, right = regenerated/name,actual/name
            # JSON line endings can differ between Windows and POSIX.
            equal = json_read(left)==json_read(right) if name.suffix=='.json' else left.read_bytes()==right.read_bytes()
            require(equal,'delivered fixture differs from independent generator replay')
    return {'generator_matched_files':len(names),'scope':'Deterministic synthetic fixture provenance only. No general personal-data detection.'}


def sqlite_summary(sandbox):
    with sqlite3.connect((sandbox/'sandbox.sqlite').as_uri()+'?mode=ro&immutable=1',uri=True) as db:
        ledger_rows,cents=db.execute('SELECT count(*),coalesce(sum(cents),0) FROM ledger').fetchone()
        reviews = db.execute('SELECT count(*) FROM review').fetchone()[0]
    return {'ledger_rows':ledger_rows,'ledger_cents':cents,'review_rows':reviews}


def cross_check(root):
    expected=json_read(root/'fixtures'/'expected.json')
    verification=json_read(root/'verification.json')
    sandbox=root/'sandbox'
    require(len(expected['cases'])==24,'unexpected synthetic document count')
    verified=replay(sandbox)
    killed=replay(root/'inflight-sandbox')
    require(verified==verification['replay'] and killed==verification['inflight_stop'],
            'trace replay differs from saved verification summary')
    baseline=sqlite_summary(sandbox)
    require(baseline=={'ledger_rows':expected['posted'],'ledger_cents':expected['posted_cents'],'review_rows':10},
            'sandbox readback differs from synthetic expectations')
    require(sqlite_summary(root/'inflight-sandbox')=={'ledger_rows':0,'ledger_cents':0,'review_rows':0},
            'in-flight emergency stop wrote business data')
    for n in (1,2):
        rows=json_read(root/f'run-{n}.json')
        require(rows[-1]['event']=='RUN_COMPLETED','missing completed run audit')
        rid=rows[0]['run_id']
        trusted_trace=[json.loads(s) for s in (sandbox/'traces'/f'{rid}.jsonl').read_text(encoding='utf8').splitlines()]
        for validated,raw in zip(trusted_trace,rows,strict=True):
            canonical={key:validated[key] for key in raw}
            require(canonical=={**raw,'detail':json.loads(raw['detail'])},'JSON run dump differs from validated trace')
        decisions=[row['detail'] for row in trusted_trace if row['event']=='DOCUMENT_DECIDED']
        require([d['file'] for d in decisions]==[e['file'] for e in expected['cases']],'document roster mismatch')
        if n==1:
            for got,wanted in zip(decisions,expected['cases']):
                require((got['status'],got['po_pair_matched'],got['three_way_matched'])==
                        (wanted['status'],wanted['po_pair'],wanted['three_way']),'unexpected first-run decision')
        else:
            require(Counter(d['status'] for d in decisions)=={
                'DUPLICATE_SKIPPED':24},
                    'unexpected rerun decisions')
        exported=sandbox/'outputs'/rid
        for name in ('exceptions.csv','exceptions.xlsx','run-report.md','review-dashboard.html'):
            require((exported/name).is_file(),'missing per-run export')
        require(check_pair(exported/'exceptions.xlsx')==(10 if n==1 else 0),'unexpected number of current-run exceptions')
    return {'trace_replay':verified,'inflight_trace_replay':killed,'sqlite':baseline}


PATTERNS = {
    'private key header':re.compile(rb'-----BEGIN (?:RSA |OPENSSH |EC |DSA |ENCRYPTED )?PRIVATE KEY-----'),
    'cloud credential id':re.compile(rb'(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])'),
    'GitHub token':re.compile(rb'(?<![a-zA-Z0-9])(?:gh[pousr]_[a-zA-Z0-9]{30,}|github_pat_[a-zA-Z0-9_]{40,})'),
    'API token':re.compile(rb'(?<![a-zA-Z0-9])(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{28,}|AIza[A-Za-z0-9_-]{35}|xox[baprs]-[A-Za-z0-9-]{20,})'),
    'literal credential assignment':re.compile(rb'(?i)\b(?:api[_-]?key|secret[_-]?key|client[_-]?secret|access[_-]?token|password)\s*[:=]\s*["\'][A-Za-z0-9_+./=-]{20,}["\']')
}


def git(*args):
    return subprocess.check_output(['git','-C',str(REPO),*args],stderr=subprocess.DEVNULL)


def git_checks():
    names=git('ls-files','-z').decode('utf-8').split('\x00')[:-1]
    require('LICENSE' in names,'missing tracked root LICENSE')
    license_info=open_file(REPO/'LICENSE')
    found=[]
    def scan(label, data):
        for rule,pattern in PATTERNS.items():
            if pattern.search(data):
                found.append({'location':label,'rule':rule})
    for name in names:
        path=REPO/name
        require(not path.is_symlink() and path.is_file(),'missing or redirected tracked file')
        scan(name,path.read_bytes())
    objects=git('cat-file','--batch-all-objects','--batch-check=%(objectname) %(objecttype)').decode('ascii').splitlines()
    count=0
    for item in objects:
        oid,kind=item.split()
        if kind in {'blob','commit','tag'}:
            scan(f'{kind} {oid}',git('cat-file',kind,oid))
            count+=1
    require('.env.example' in names and '.gitignore' in names,'missing environment template or ignore file')
    roots=git('rev-list','--max-parents=0','HEAD').decode('ascii').splitlines()
    require(len(roots)==1,'ambiguous root commit')
    original=git('show',roots[0]+':.gitignore').decode('utf-8')
    require(bool(original.strip()),'first commit has no ignore rules')
    return {'tracked_files':len(names),'scanned_objects':count,'first_commit':roots[0],
            'gitignore_in_first_commit':True,'env_ignore_in_first_commit':'.env' in original.splitlines(),
            'env_example_tracked':True, 'license':license_info['license'], 'rules':list(PATTERNS),'findings':found,
            'scope':'Working-tree tracked files and local Git blob, commit and tag objects. Pattern matching is not a general secrets or PII detector.'}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence_directory',type=Path)
    parser.add_argument('--git',action='store_true',help='scan this checkout and all local Git objects for credential patterns')
    args=parser.parse_args()
    root=args.evidence_directory.absolute()
    report={'errors':[],'files':[]}
    require(root.is_dir() and root.resolve()==root, 'expected an existing unredirected evidence directory')
    def checked(label,operation):
        try:
            return operation()
        except Exception as exc:
            # Field values, token candidates and parser snippets never enter this report.
            report['errors'].append({'check':label,'error_type':type(exc).__name__})
    counts=Counter()
    for path in sorted(root.rglob('*')):
        name=path.relative_to(root).as_posix()
        if path.is_symlink() or path.resolve()!=path:
            report['errors'].append({'check':name,'error_type':'RedirectedPath'})
        elif path.is_file():
            outcome=checked(name,lambda:open_file(path))
            report['files'].append({'path':name,'ok':outcome is not None,**(outcome or {})})
            counts[path.suffix.lower() or 'marker']+=1
    report['counts_by_file_type']=dict(counts)
    report['file_count']=len(report['files'])
    report['provenance']=checked('synthetic_fixture_provenance',lambda:synthetic_provenance(root))
    report['cross_checks']=checked('SQLite and trace cross-checks',lambda:cross_check(root))
    if args.git:
        report['git_scan']=checked('tracked files and Git history',git_checks)
        if report['git_scan'] and report['git_scan']['findings']:
            report['errors'].append({'check':'Git secret-pattern scan','error_type':'PatternHit'})
    report['ok']=not report['errors']
    print(json.dumps(report,sort_keys=True))
    return 0 if report['ok'] else 1


if __name__=='__main__':
    raise SystemExit(main())
