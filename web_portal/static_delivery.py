"""Transport helpers for files served from ``web_portal/static``.

These decide how bytes travel (validator, compression, length), never what
the bytes are: the handler builds the response body exactly as before and
hands it here. The caller decides which responses may use them; confidential
and share-viewer responses do not.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import threading
from collections import OrderedDict
from typing import Optional, Tuple

COMPRESSIBLE_SUFFIXES = (
    '.html', '.js', '.css', '.svg', '.json', '.md', '.txt', '.xml', '.ttf',
)
REVALIDATED_SUFFIXES = ('.js', '.css', '.json', '.md', '.txt')
LONG_LIVED_SUFFIXES = ('.svg', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ttf')

REVALIDATE_POLICY = 'no-cache'
LONG_LIVED_POLICY = 'public, max-age=3600'

MIN_COMPRESS_BYTES = 1024
# Larger files are streamed by the handler and are not held in memory.
MAX_BUFFERED_BYTES = 10 * 1024 * 1024
_GZIP_LEVEL = 6


class _ByteLru:
    """Bounded cache of byte values, evicting the least recently used."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max(0, int(max_bytes))
        self._items: "OrderedDict[object, Tuple[object, bytes]]" = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    def get(self, key, stamp=None) -> Optional[bytes]:
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            if entry[0] != stamp:
                self._size -= len(entry[1])
                del self._items[key]
                return None
            self._items.move_to_end(key)
            return entry[1]

    def put(self, key, value: bytes, stamp=None) -> None:
        if len(value) > self._max_bytes:
            return
        with self._lock:
            previous = self._items.pop(key, None)
            if previous is not None:
                self._size -= len(previous[1])
            self._items[key] = (stamp, value)
            self._size += len(value)
            while self._size > self._max_bytes and self._items:
                _, (_, evicted) = self._items.popitem(last=False)
                self._size -= len(evicted)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._size = 0


_ASSET_CACHE = _ByteLru(48 * 1024 * 1024)
_GZIP_CACHE = _ByteLru(48 * 1024 * 1024)


def reset_caches() -> None:
    _ASSET_CACHE.clear()
    _GZIP_CACHE.clear()


def strong_etag(body: bytes) -> str:
    """Validator derived from the bytes, so equal tags mean equal bodies."""
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


def encoded_etag(etag: str) -> str:
    """The gzip representation is a different sequence of bytes."""
    return etag[:-1] + '-gz"'


def read_asset(file_path: str) -> bytes:
    """File bytes, re-read whenever the file's size or mtime changes."""
    info = os.stat(file_path)
    stamp = (info.st_mtime_ns, info.st_size)
    cached = _ASSET_CACHE.get(file_path, stamp)
    if cached is not None:
        return cached
    with open(file_path, 'rb') as fh:
        body = fh.read()
    if len(body) == info.st_size:
        _ASSET_CACHE.put(file_path, body, stamp)
    return body


def is_compressible(file_path: str) -> bool:
    return str(file_path or '').lower().endswith(COMPRESSIBLE_SUFFIXES)


def accepts_gzip(accept_encoding: Optional[str]) -> bool:
    """True when the client lists gzip (or ``*``) with a non-zero weight."""
    wildcard = None
    for part in str(accept_encoding or '').split(','):
        token, _, params = part.strip().partition(';')
        token = token.strip().lower()
        if token not in ('gzip', 'x-gzip', '*'):
            continue
        weight = 1.0
        for param in params.split(';'):
            name, _, value = param.strip().partition('=')
            if name.strip().lower() == 'q':
                try:
                    weight = float(value.strip())
                except ValueError:
                    weight = 0.0
        if token == '*':
            wildcard = weight > 0
        else:
            return weight > 0
    return bool(wildcard)


def gzip_body(body: bytes, etag: str) -> bytes:
    """Deterministic gzip of ``body``; ``etag`` is its content validator."""
    cached = _GZIP_CACHE.get(etag)
    if cached is not None:
        return cached
    packed = gzip.compress(body, compresslevel=_GZIP_LEVEL, mtime=0)
    _GZIP_CACHE.put(etag, packed)
    return packed


def etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    """``If-None-Match`` comparison (weak comparison, as RFC 9110 requires)."""
    header = str(if_none_match or '').strip()
    if not header or not etag:
        return False
    if header == '*':
        return True
    for candidate in header.split(','):
        candidate = candidate.strip()
        if candidate.startswith('W/'):
            candidate = candidate[2:]
        if candidate == etag:
            return True
    return False


def cache_policy_for(file_path: str) -> Optional[str]:
    """Cache-Control for a public, non-HTML static asset that has a validator.

    Scripts, styles and data are revalidated on every load, so a deploy is
    never masked by a cached copy. Pictures and fonts may be reused for an
    hour. Anything else keeps having no directive.
    """
    lowered = str(file_path or '').lower()
    if lowered.endswith(REVALIDATED_SUFFIXES):
        return REVALIDATE_POLICY
    if lowered.endswith(LONG_LIVED_SUFFIXES):
        return LONG_LIVED_POLICY
    return None


def negotiate(
    file_path: str,
    body: bytes,
    *,
    accept_encoding: Optional[str],
    if_none_match: Optional[str],
) -> Tuple[int, bytes, list]:
    """Status, payload and transport headers for a public static response."""
    etag = strong_etag(body)
    headers = []
    payload = body
    if is_compressible(file_path):
        headers.append(('Vary', 'Accept-Encoding'))
        if len(body) >= MIN_COMPRESS_BYTES and accepts_gzip(accept_encoding):
            packed = gzip_body(body, etag)
            if len(packed) < len(body):
                payload = packed
                etag = encoded_etag(etag)
                headers.append(('Content-Encoding', 'gzip'))
    headers.append(('ETag', etag))
    if etag_matches(if_none_match, etag):
        return 304, b'', headers
    headers.append(('Content-Length', str(len(payload))))
    return 200, payload, headers
