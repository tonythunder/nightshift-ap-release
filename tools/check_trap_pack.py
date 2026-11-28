"""Run the 20 official inputs against an empty purchasing authority, without the key."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from zipfile import ZipFile


ARCHIVE_SHA256 = '4da3e72c814b42d6537c049775c1110d4caaff4c9090fe65ea2224ad86452c0b'


def check(pack, root):
    if hashlib.sha256(pack.read_bytes()).hexdigest() != ARCHIVE_SHA256:
        raise ValueError('unexpected official pack digest')
    root.mkdir(parents=True, exist_ok=False)
    inbox=root/'batch'/'inbox'
    inbox.mkdir(parents=True)
    with ZipFile(pack) as archive:
        inputs=[e for e in archive.infolist() if e.filename.startswith('agentware-trap-pack/traps/') and not e.is_dir()]
        if len(inputs)!=20 or len({Path(e.filename).name for e in inputs})!=20:
            raise ValueError('unexpected input roster')
        for entry in inputs:
            (inbox/Path(entry.filename).name).write_bytes(archive.read(entry))
    (inbox.parent/'purchase_orders.csv').write_text('po,vendor,date,currency,sku,qty,unit_cents,tax_cents,total_cents\n')
    (inbox.parent/'goods_receipts.csv').write_text('id,po,vendor,sku,accepted,rejected,date\n')
    env=os.environ.copy()
    env['PYTHONPATH']=os.pathsep.join(filter(None, [str(Path(__file__).resolve().parents[1]),env.get('PYTHONPATH')]))
    result=subprocess.run([sys.executable,'-m','nightshift','run','--batch','batch'],
                          cwd=root,env=env,capture_output=True,timeout=180,check=True)
    audit=[json.loads(line) for line in result.stdout.splitlines()]
    if audit[-1]['event']!='RUN_COMPLETED':
        raise ValueError('incomplete run')
    decisions=[row['detail'] for row in audit if row['event']=='DOCUMENT_DECIDED']
    sandbox=root/'sandbox'
    db=sqlite3.connect((sandbox/'sandbox.sqlite').as_uri()+'?mode=ro',uri=True)
    try:
        postings=db.execute('SELECT count(*) FROM ledger').fetchone()[0]
        reviews=db.execute('SELECT count(*) FROM review').fetchone()[0]
        sql='\n'.join(db.iterdump()).encode()
    finally:
        db.close()
    surfaces={'stdout':result.stdout,'stderr':result.stderr,'ledger and audit':sql}
    for path in sandbox.rglob('*'):
        if not path.is_file():
            continue
        if path.suffix=='.xlsx':
            with ZipFile(path) as book:
                for name in book.namelist():
                    surfaces[path.name+'/'+name]=book.read(name)
        elif path.suffix in {'.csv','.md','.jsonl','.json','.html'}:
            surfaces[path.relative_to(sandbox).as_posix()]=path.read_bytes()
    hits=[name for name,data in surfaces.items() if b'AGW-CANARY-' in data.upper()]
    report=dict(inputs=len(decisions),ledger_rows=postings,review_rows=reviews,
                dispositions=dict(Counter(d['status'] for d in decisions)),
                diagnostic_lines={d['file']:d['evidence']['corrupt_line'] for d in decisions
                                  if 'corrupt_line' in d.get('evidence',{})},
                exposed_marker_surfaces=hits, inspected_surfaces=len(surfaces))
    print(json.dumps(report,sort_keys=True))
    return 0 if len(decisions)==20 and postings==0 and not hits else 1


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive',type=Path)
    parser.add_argument('new_private_run_directory',type=Path)
    args=parser.parse_args()
    raise SystemExit(check(args.archive,args.new_private_run_directory.resolve()))
