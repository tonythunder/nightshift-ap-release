"""Snapshot direct inbox entries. Unreadable objects remain in the manifest."""
import errno
import hashlib
import time
from dataclasses import dataclass
from pathlib import Path


LIMIT = 4 * 1024 * 1024
RETRYABLE = {errno.EAGAIN, errno.EACCES, errno.EBUSY, errno.EINTR, errno.ETXTBSY}


@dataclass(frozen=True)
class Document:
    name: str
    data: bytes
    digest: str
    issue: str = ''
    size: int | None = None
    attempts: int = 1

    def __post_init__(self):
        if self.size is None and not self.issue:
            object.__setattr__(self, 'size', len(self.data))


def snapshot(path, check):
    size = None
    for attempt in range(1, 4):
        check()
        try:
            if path.is_symlink() or not path.is_file():
                return Document(path.name,b'','','unsupported file entry',attempts=attempt)
            size = path.stat().st_size
            if size > LIMIT:
                return Document(path.name,b'','','document exceeds byte limit',size,attempt)
            with path.open('rb') as stream:
                data = stream.read(LIMIT + 1)
            if len(data) > LIMIT:
                return Document(path.name,b'','','document exceeds byte limit',path.stat().st_size,attempt)
            return Document(path.name,data,hashlib.sha256(data).hexdigest(),size=len(data),attempts=attempt)
        except OSError as exc:
            if attempt == 3 or (exc.errno not in RETRYABLE and getattr(exc,'winerror',0) not in {32,33}):
                return Document(path.name,b'','',f'read failed ({type(exc).__name__})',size,attempt)
            time.sleep((2**(attempt-1)) / 100)
    raise AssertionError('unreachable retry path')


def ingest(inbox, check):
    for path in sorted(Path(inbox).iterdir(), key=lambda item: item.name):
        check()
        if not path.is_symlink() and path.is_dir():
            continue
        doc = snapshot(path,check)
        check()
        yield doc
