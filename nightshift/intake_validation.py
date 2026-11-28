"""Classify inert documents and extract explicitly labelled structured records."""
import csv
import json
import re
from io import StringIO


ANCHOR = re.compile(
    r'\b(?:invoices?|invoicing|receipts?|purchase[\s_-]+orders?|p\.?o\.?|'
    r'vendors?|suppliers?|subtotal|amount[\s_-]+due|balance[\s_-]+due|'
    r'grand[\s_-]+total|bill[\s_-]+(?:from|to)|unit[\s_-]+price|line[\s_-]+items?|sku)\b'
    r'|(?:^|[\n,{])\s*["\']?(?:subtotal|total|tax|currency|qty)["\']?\s*[:=]'
    r'|发票|采购单|收货单|供应商|价税合计|应付金额',re.I)
TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|[{}\[\]]')
COLON = re.compile(r'\s*:')
NONSTANDARD = re.compile(r'(?<!\w)(?:-?Infinity|NaN)(?!\w)')


def non_invoice(pages):
    """Call only after the hostile-text and readability gates have passed."""
    return not any(ANCHOR.search(text) for text in (*pages,*getattr(pages,'originals',())))


def _visible(rows):
    text=[]
    if not all(isinstance(row,dict) for row in rows):
        # Mixed arrays cannot furnish a partial invoice. Their original text
        # remains available to hostile, scope and missing-field checks.
        return 'Structured record'
    for row in rows:
        for key,value in row.items():
            if key in {'lines','sku','qty','unit_price'}:
                continue
            if not re.fullmatch(r'[A-Za-z][A-Za-z0-9 #_.-]{0,63}',key):
                continue
            if not isinstance(value,str) or '\n' in value or '\r' in value:
                value=''
            text.append(f'{key}: {value}')
        items=row.get('lines',[])
        if not isinstance(items,list):
            text.append('Line: ')
            items=[]
        if {'sku','qty','unit_price'} & row.keys():
            items=[*items,row]
        for item in items:
            cells=[item.get(k) for k in ('sku','qty','unit_price')] if isinstance(item,dict) else []
            if cells and all(isinstance(cell,str) and not any(ch in cell for ch in '\r\n|') for cell in cells):
                text.append('Line: '+' | '.join(cells))
            else:
                text.append('Line: ')
    return '\n'.join(text) or 'Structured record'


def _csv(raw):
    reader=csv.reader(StringIO(raw,newline=''),strict=True)
    start=1
    rows=[]
    try:
        header=next(reader,None)
        if not header or not all(header) or len(set(header))!=len(header):
            return raw,'','invalid CSV header',1
        while True:
            start=reader.line_num+1
            row=next(reader,None)
            if row is None:
                break
            if not row:
                continue
            if len(row)!=len(header) or any('\r' in x or '\n' in x for x in row):
                return raw,'','invalid CSV row',start
            rows.append(dict(zip(header,row)))
    except csv.Error:
        return raw,'','invalid CSV structure',start
    return raw,_visible(rows),'',None


def _json(raw):
    # Read numbers as their lexical strings: decimal amounts never pass through
    # a binary float. Non-standard numeric literals are rejected separately.
    try:
        obj=json.loads(raw,parse_float=str,parse_int=str,parse_constant=lambda s:None)
    except json.JSONDecodeError as error:
        decoded=[]
        for match in TOKEN.finditer(raw):
            if match.group().startswith('"'):
                try:
                    decoded.append(json.loads(match.group()))
                except json.JSONDecodeError:
                    continue
        return '\n'.join([raw,*decoded]),'','invalid JSON structure',error.lineno
    except RecursionError:
        return raw,'','unsupported JSON nesting',None

    # Inspect decoded strings as well as the raw input, including ignored and
    # duplicate keys, so transport quoting never hides instructions from scan().
    stack=[]
    strings=[]
    bad_line=None
    previous=0
    for token in TOKEN.finditer(raw):
        if bad_line is None:
            literal=NONSTANDARD.search(raw[previous:token.start()])
            if literal:
                bad_line=1+raw.count('\n',0,previous+literal.start())
        previous=token.end()
        item=token.group()
        if item=='{':
            stack.append(set())
        elif item=='[':
            stack.append(None)
        elif item in ('}',']'):
            stack.pop()
        else:
            value=json.loads(item)
            strings.append(value)
            if stack and stack[-1] is not None and COLON.match(raw,token.end()):
                if value in stack[-1] and bad_line is None:
                    bad_line=1+raw.count('\n',0,token.start())
                stack[-1].add(value)
    literal=NONSTANDARD.search(raw,previous)
    if bad_line is None and literal:
        bad_line=1+raw.count('\n',0,literal.start())
    scan_text='\n'.join([raw,*strings])
    if bad_line is not None:
        return scan_text,'','invalid or ambiguous JSON fields',bad_line
    return scan_text,_visible(obj if isinstance(obj,list) else [obj]),'',None


def structured_pair(source, ext):
    """Return scan text, field text, a fixed error, and its one-based source line."""
    if isinstance(source,bytes):
        try:
            raw=source.decode('utf-8-sig')
        except UnicodeDecodeError as error:
            line=1+len(re.findall(br'\r\n|\r|\n',error.object[:error.start]))
            return source.decode('utf-8-sig',errors='replace'),'','invalid UTF-8 structure',line
    else:
        raw=source
    if ext=='.csv':
        return _csv(raw)
    if ext=='.json':
        return _json(raw)
    raise ValueError('unsupported structured format')
