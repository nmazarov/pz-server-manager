"""Serialize world selection, writes and lifecycle transitions inside one manager."""
from functools import wraps
from threading import RLock

world_lock = RLock()


def synchronized(fn):
    @wraps(fn)
    def guarded(*args, **kwargs):
        with world_lock:
            return fn(*args, **kwargs)
    return guarded


def revision(path):
    """Bind a snapshot to both the exact world filename and on-disk contents."""
    import hashlib
    digest = hashlib.sha256(path.name.encode('utf-8') + b'\0')
    if path.exists():
        digest.update(b'file\0' + path.read_bytes())
    return '"' + digest.hexdigest() + '"'
