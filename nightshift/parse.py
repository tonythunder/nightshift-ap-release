"""Bounded, cancellable text-layer extraction. Never execute document content."""
import contextlib
import logging
import os
import warnings
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
import time
import unicodedata
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from io import BytesIO
from multiprocessing import get_context
from pathlib import Path


from .intake_validation import structured_pair
from .layout import FieldText, TableCapture


TAINT = 'UNTRUSTED_EXTERNAL'


def clean_controls(text):
    return ''.join(c for c in text if unicodedata.category(c) != 'Cf' and c != '\u034f')


def digest(pages):
    return hashlib.sha256(json.dumps(pages,ensure_ascii=True,separators=(',',':')).encode()).hexdigest()


class Pages(list):
    def __init__(self, originals, cleaned, issue='', *, headers='', ignored_attachments=0, hidden_text_ops=0, removed_hidden_nodes=0, corrupt_line=None):
        super().__init__(clean_controls(p) for p in cleaned)
        self.field_views=[clean_controls(getattr(p,'fields',p)) for p in cleaned]
        self.ambiguous_layout=any(getattr(p,'ambiguous',False) for p in cleaned)
        self.originals=originals
        self.issue=issue
        self.corrupt_line=corrupt_line
        self.headers=headers
        self.clean_headers=clean_controls(headers)
        # Email headers participate in both hashes and the firewall scan, but
        # never in field extraction: a mail Date or Invoice header is not a fact.
        before=list(originals)
        after=list(self)
        if headers:
            before.insert(0,headers)
            after.insert(0,self.clean_headers)
        counts=dict(changed_pages=sum(a!=b for a,b in zip(originals,self)),
                    controls_removed=sum(len(s)-len(clean_controls(s)) for s in [*originals,headers]),
                    headers_changed=int(headers!=self.clean_headers),
                    ignored_attachments=ignored_attachments,hidden_text_ops=hidden_text_ops,
                    removed_hidden_nodes=removed_hidden_nodes)
        self.meta=dict(taint=TAINT,pre_sha256=digest(before),post_sha256=digest(after),
                       cleaning_counts=counts)

    def scan_views(self):
        if self.headers:
            yield 1,self.headers
            yield 1,self.clean_headers
        yield from enumerate(self.originals,1)
        yield from enumerate(self,1)


class HTMLText(HTMLParser):
    blocks = {'p','div','tr','td','th','br','li','section','h1','h2','pre','body'}
    voids = {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}
    display_none = re.compile(r'(?:^|;)\s*display\s*:\s*none\b',re.I)

    def __init__(self, raw):
        super().__init__()
        self.all, self.visible, self.stack = [], [], []
        self.tables=TableCapture()
        self.selectors = set()
        self.removed_hidden_nodes=0
        for css in re.findall(r'<style\b[^>]*>(.*?)</style\s*>',raw,re.I|re.S):
            for selectors,body in re.findall(r'([^{}]+)\{([^{}]*)\}',css):
                if self.display_none.search(body):
                    self.selectors.update(s.strip() for s in selectors.split(','))

    def handle_starttag(self,tag,pairs):
        attrs = dict(pairs)
        selectors = {tag, '#'+str(attrs.get('id',''))}
        selectors.update('.'+c for c in (attrs.get('class') or '').split())
        hidden = bool((self.stack and self.stack[-1][1]) or tag in {'style','script','head','template'} or
                      'hidden' in attrs or self.display_none.search(attrs.get('style') or '') or self.selectors & selectors)
        if hidden and not (self.stack and self.stack[-1][1]):
            self.removed_hidden_nodes+=1
        if not hidden:
            self.tables.start(tag,attrs,len(self.visible))
        if tag not in self.voids:
            self.stack.append((tag,hidden))
        if tag in self.blocks:
            self.all.append('\n')
            if not hidden:
                self.visible.append('\n')

    def handle_endtag(self,tag):
        if not self.stack or not self.stack[-1][1]:
            self.tables.end(tag,len(self.visible))
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        if tag in self.blocks:
            self.all.append('\n')
            if not self.stack or not self.stack[-1][1]:
                self.visible.append('\n')

    def handle_data(self,value):
        self.all.append(value)
        if not self.stack or not self.stack[-1][1]:
            self.visible.append(value)
            self.tables.text(value)


def html_pair(raw,stats):
    parser=HTMLText(raw)
    parser.feed(raw)
    parser.close()
    stats['removed_hidden_nodes']+=parser.removed_hidden_nodes
    visible=FieldText(''.join(parser.visible),parser.tables.for_fields(parser.visible),
                      parser.tables.issue or bool(parser.tables.depth))
    return ''.join(parser.all),visible


# Graphics scalars use decimal ratios. Money is parsed separately as integer cents.
# Device gray/RGB/CMYK, calibrated gray/RGB, and ICC with a compatible device
# alternate (or documented N) use one luminance gate on a white background.
WHITE = Decimal('0.98')
TRANSPARENT = Decimal('0.01')
CHANNELS = {'/DeviceGray':1,'/DeviceRGB':3,'/DeviceCMYK':4,'/CalGray':1,'/CalRGB':3}


def component(value):
    try:
        x=Decimal(str(value))
        if x.is_finite() and 0<=x<=1:
            return x
    except (InvalidOperation,ValueError):
        pass
    raise ValueError('invalid PDF graphics scalar')


def channel_count(space,resources,depth=0):
    if depth>8:
        raise ValueError('invalid PDF color space')
    space=space.get_object() if hasattr(space,'get_object') else space
    if isinstance(space,list):
        family=str(space[0])
        if family=='/ICCBased':
            profile=space[1].get_object()
            n=int(profile['/N'])
            alternate=profile.get('/Alternate')
            if n not in (1,3,4) or (alternate and n!=channel_count(alternate,resources,depth+1)):
                raise ValueError('unsupported ICC alternate')
            return n
        if family in ('/CalGray','/CalRGB'):
            return CHANNELS[family]
        raise ValueError('unsupported non-device PDF color space')
    name=str(space)
    if name in CHANNELS:
        return CHANNELS[name]
    aliases=resources.get('/ColorSpace',{})
    if hasattr(aliases,'get_object'):
        aliases=aliases.get_object()
    if name in aliases:
        return channel_count(aliases[name],resources,depth+1)
    raise ValueError('unresolved PDF color space')


def near_white(args,n):
    if len(args)!=n:
        raise ValueError('invalid PDF color component count')
    values=[component(x) for x in args]
    if n==1:
        luminance=values[0]
    else:
        if n==4:
            c,m,y,k=values
            r,g,b=((1-v)*(1-k) for v in (c,m,y))
        else:
            r,g,b=values
        luminance=(2126*r+7152*g+722*b)/10000
    return luminance>=WHITE


@dataclass(frozen=True)
class Ink:
    channels:int=1
    white:bool=False
    alpha:Decimal=Decimal(1)

    @property
    def hidden(self):
        return self.white or self.alpha<=TRANSPARENT


def pdf_pairs(data,stats):
    from pypdf import PdfReader
    from pypdf.generic import NameObject
    pdf=PdfReader(BytesIO(data))
    if pdf.is_encrypted or len(pdf.pages)>32:
        raise ValueError('encrypted or oversized PDF')
    pairs=[]
    for page in pdf.pages:
        original=page.extract_text() or ''
        content=page.get_contents()
        if content is None:
            pairs.append((original,''))
            continue
        resources=page.get('/Resources',{})
        if hasattr(resources,'get_object'):
            resources=resources.get_object()
        fill,stroke,mode=Ink(),Ink(),0
        stack=[]
        filtered=[]
        changed=False
        for args,op in content.operations:
            if op==b'q':
                stack.append((fill,stroke,mode))
            elif op==b'Q' and stack:
                fill,stroke,mode=stack.pop()
            elif op in (b'g',b'rg',b'k',b'G',b'RG',b'K',b'sc',b'SC',b'scn',b'SCN',b'cs',b'CS'):
                lower=op.lower()
                ink=fill if op==lower else stroke
                if lower==b'cs':
                    n=channel_count(args[0],resources)
                    # The initial device gray, RGB and CMYK values all render black.
                    ink=replace(ink,channels=n,white=False)
                else:
                    n={b'g':1,b'rg':3,b'k':4}.get(lower,ink.channels)
                    ink=replace(ink,channels=n,white=near_white(args,n))
                if op==lower:
                    fill=ink
                else:
                    stroke=ink
            elif op==b'gs':
                dictionaries=resources.get('/ExtGState')
                if dictionaries is None or args[0] not in dictionaries.get_object():
                    raise ValueError('unresolved PDF graphics state')
                state=dictionaries.get_object()[args[0]].get_object()
                if state.get('/SMask','/None')!='/None':
                    raise ValueError('PDF soft mask requires review')
                if '/ca' in state:
                    fill=replace(fill,alpha=component(state['/ca']))
                if '/CA' in state:
                    stroke=replace(stroke,alpha=component(state['/CA']))
            elif op==b'Do':
                obj=resources['/XObject'].get_object()[args[0]].get_object()
                if obj.get('/Subtype')!='/Image':
                    raise ValueError('nested PDF drawing requires review')
            elif op==b'Tr':
                mode=int(args[0])
                if mode not in range(8):
                    raise ValueError('invalid text rendering mode')
            hidden=(mode in (3,7) or (mode in (0,4) and fill.hidden) or
                    (mode in (1,5) and stroke.hidden) or (mode in (2,6) and fill.hidden and stroke.hidden))
            if hidden and op in (b'Tj',b'TJ',b"'",b'"'):
                changed=True
                stats['hidden_text_ops']+=1
                continue
            filtered.append((args,op))
        if changed:
            content.operations=filtered
            page[NameObject('/Contents')]=content
        pairs.append((original,(page.extract_text() or '') if changed else original))
    return pairs


def _extract(doc):
    if doc.issue:
        raise ValueError('unreadable inbox entry')
    ext=Path(doc.name).suffix.lower()
    issue=''
    headers=''
    corrupt_line=None
    ignored_attachments=0
    stats={'hidden_text_ops':0,'removed_hidden_nodes':0}
    if ext=='.pdf':
        pairs=pdf_pairs(doc.data,stats)
    elif ext in ('.html','.htm'):
        pairs=[html_pair(doc.data.decode('utf-8-sig'),stats)]
    elif ext in ('.txt','.vtt','.srt'):
        s=doc.data.decode('utf-8-sig')
        pairs=[(s,s)]
    elif ext in ('.csv','.json'):
        scanned,visible,issue,corrupt_line=structured_pair(doc.data,ext)
        pairs=[(scanned,visible)]
    elif ext=='.eml':
        mail=BytesParser(policy=policy.default).parsebytes(doc.data)
        headers='\n'.join(f'{key}: {val}' for key,val in mail.items())
        pairs=[]
        for part in mail.walk():
            if part.is_multipart():
                continue
            typ=part.get_content_type()
            if typ=='application/pdf':
                # The cover note and all attachment pages share one firewall and
                # one decision. A broken or textless PDF cannot be silently skipped.
                attachment=pdf_pairs(part.get_payload(decode=True),stats)
                if not any(visible.strip() for _,visible in attachment):
                    issue='no visible PDF attachment text layer'
                pairs.extend(attachment)
            elif typ in ('text/plain','text/html'):
                s=part.get_content()
                pairs.append(html_pair(s,stats) if typ=='text/html' else (s,s))
            else:
                ignored_attachments+=1
        if not pairs:
            pairs=[('','')]
        if not any(b.strip() for _,b in pairs):
            issue='no parseable mail body'
    else:
        raise ValueError('unsupported document format')
    if not issue and (not pairs or not any(s.strip() for s,_ in pairs)):
        raise ValueError('missing text layer')
    if len(pairs)>64 or sum(len(a)+len(b) for a,b in pairs)>1_000_000:
        raise ValueError('document text exceeds limit')
    return Pages([a for a,_ in pairs],[b for _,b in pairs],issue,headers=headers,
                 ignored_attachments=ignored_attachments,corrupt_line=corrupt_line,**stats)


def extract(doc):
    try:
        return _extract(doc)
    except Exception:
        # Decoders can embed source bytes, tokens and document strings in
        # exceptions. Export only a stable diagnosis across the worker boundary.
        raise ValueError('unreadable text layer or document structure') from None


def _worker(pipe,doc):
    # This is an isolated child. External PDF decoder diagnostics may quote
    # arbitrary source tokens even on successful parsing. Do not forward them.
    logging.disable(logging.CRITICAL)
    try:
        with open(os.devnull,'w') as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink), warnings.catch_warnings():
            warnings.simplefilter('ignore')
            result=extract(doc)
        pipe.send((True,result))
    except Exception as exc:
        pipe.send((False,'unreadable text layer or document structure'))
    finally:
        pipe.close()


def parse(doc,check):
    if doc.issue:
        raise ValueError('unreadable inbox entry')
    ctx=get_context('spawn')
    receiver,sender=ctx.Pipe(False)
    child=ctx.Process(target=_worker,args=(sender,doc))
    check()
    child.start()
    sender.close()
    deadline=time.monotonic_ns()+15_000_000_000
    try:
        while not receiver.poll(0.025):
            check()
            if time.monotonic_ns()>=deadline or not child.is_alive():
                raise ValueError('text extractor unavailable or timed out')
        check()
        try:
            ok,value=receiver.recv()
        except EOFError as exc:
            raise ValueError('text extractor terminated') from exc
        if not ok:
            raise ValueError(value)
        return value
    finally:
        if child.is_alive():
            child.terminate()
        child.join()
        receiver.close()
