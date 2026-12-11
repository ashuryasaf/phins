"""Static files: validators, compression and length change transport only.

The body a browser ends up with is the file (or the page the server built)
byte for byte. Confidential pages keep the response they had: no validator,
no stored copy, no compression.
"""

from __future__ import annotations

import gzip
import http.client
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from web_portal import static_delivery as sd

STATIC = Path(__file__).resolve().parents[1] / 'web_portal' / 'static'
CONFIDENTIAL_PAGE = '/internal/phins-investor-business-plan.html'


def _request(path, method='GET', **headers):
    base = urlsplit(os.environ.get('TEST_BASE_URL', 'http://127.0.0.1:8000'))
    conn = http.client.HTTPConnection(base.hostname, base.port, timeout=20)
    try:
        conn.request(method, path, headers={'Accept-Encoding': 'identity', **headers})
        response = conn.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
    finally:
        conn.close()


# ── unit: negotiation ─────────────────────────────────────────────────────


@pytest.mark.parametrize('header,expected', [
    ('gzip', True),
    ('gzip, deflate, br', True),
    ('br;q=1.0, gzip;q=0.8', True),
    ('x-gzip', True),
    ('*', True),
    ('gzip;q=0', False),
    ('gzip;q=0, *;q=1', False),
    ('*;q=0', False),
    ('gzip;q=abc', False),
    ('identity', False),
    ('br', False),
    ('', False),
    (None, False),
])
def test_accepts_gzip(header, expected):
    assert sd.accepts_gzip(header) is expected


def test_etag_matches_lists_weak_tags_and_wildcard():
    tag = sd.strong_etag(b'body')
    assert sd.etag_matches(tag, tag)
    assert sd.etag_matches(f'"other", W/{tag}', tag)
    assert sd.etag_matches('*', tag)
    assert not sd.etag_matches('"other"', tag)
    assert not sd.etag_matches('', tag)
    assert not sd.etag_matches(None, tag)
    assert not sd.etag_matches(tag[1:-1], tag)


def test_validator_follows_the_bytes():
    assert sd.strong_etag(b'one') == sd.strong_etag(b'one')
    assert sd.strong_etag(b'one') != sd.strong_etag(b'two')
    assert sd.encoded_etag(sd.strong_etag(b'one')) != sd.strong_etag(b'one')


def test_negotiate_identity_and_gzip_carry_the_same_body():
    body = (b'function a() { return 1; }\n' * 400)
    status, payload, headers = sd.negotiate('/x/app.js', body, accept_encoding=None, if_none_match=None)
    plain = dict(headers)
    assert (status, payload) == (200, body)
    assert plain['Content-Length'] == str(len(body))
    assert plain['Vary'] == 'Accept-Encoding'
    assert 'Content-Encoding' not in plain

    status, packed, headers = sd.negotiate('/x/app.js', body, accept_encoding='gzip', if_none_match=None)
    zipped = dict(headers)
    assert status == 200
    assert zipped['Content-Encoding'] == 'gzip'
    assert zipped['Content-Length'] == str(len(packed)) and len(packed) < len(body)
    assert gzip.decompress(packed) == body
    assert zipped['ETag'] != plain['ETag']
    # Deterministic: the same bytes pack to the same bytes.
    sd.reset_caches()
    assert sd.negotiate('/x/app.js', body, accept_encoding='gzip', if_none_match=None)[1] == packed


def test_negotiate_not_modified_only_for_the_representation_asked_for():
    body = b'body { color: #123; }\n' * 200
    plain_tag = dict(sd.negotiate('/x/a.css', body, accept_encoding=None, if_none_match=None)[2])['ETag']
    gzip_tag = dict(sd.negotiate('/x/a.css', body, accept_encoding='gzip', if_none_match=None)[2])['ETag']

    status, payload, headers = sd.negotiate('/x/a.css', body, accept_encoding=None, if_none_match=plain_tag)
    assert (status, payload) == (304, b'')
    assert 'Content-Length' not in dict(headers)
    assert sd.negotiate('/x/a.css', body, accept_encoding='gzip', if_none_match=gzip_tag)[0] == 304
    assert sd.negotiate('/x/a.css', body, accept_encoding='gzip', if_none_match=plain_tag)[0] == 200
    assert sd.negotiate('/x/a.css', body + b'x', accept_encoding=None, if_none_match=plain_tag)[0] == 200


def test_negotiate_leaves_small_and_binary_files_uncompressed():
    small = dict(sd.negotiate('/x/a.js', b'var a=1;', accept_encoding='gzip', if_none_match=None)[2])
    assert 'Content-Encoding' not in small
    picture = dict(sd.negotiate('/x/a.jpg', os.urandom(4096), accept_encoding='gzip', if_none_match=None)[2])
    assert 'Content-Encoding' not in picture and 'Vary' not in picture
    assert picture['ETag']


def test_cache_policy_by_kind():
    assert sd.cache_policy_for('/s/app.js') == 'no-cache'
    assert sd.cache_policy_for('/s/site.CSS') == 'no-cache'
    assert sd.cache_policy_for('/s/locales/he.json') == 'no-cache'
    assert sd.cache_policy_for('/s/logo.svg') == 'public, max-age=3600'
    assert sd.cache_policy_for('/s/fonts/DejaVuSans.ttf') == 'public, max-age=3600'
    assert sd.cache_policy_for('/s/report.pdf') is None
    assert sd.cache_policy_for('/s/data.bin') is None


def test_read_asset_sees_a_changed_file(tmp_path):
    target = tmp_path / 'a.js'
    target.write_bytes(b'one')
    assert sd.read_asset(str(target)) == b'one'
    target.write_bytes(b'three')
    os.utime(target, ns=(1, 1))
    assert sd.read_asset(str(target)) == b'three'
    target.write_bytes(b'four!')
    os.utime(target, ns=(2, 2))
    assert sd.read_asset(str(target)) == b'four!'


def test_byte_cache_is_bounded():
    cache = sd._ByteLru(10)
    cache.put('a', b'12345')
    cache.put('b', b'12345')
    cache.put('c', b'123')
    assert cache.get('a') is None
    assert cache.get('b') == b'12345' and cache.get('c') == b'123'
    cache.put('big', b'x' * 11)
    assert cache.get('big') is None


# ── HTTP: public assets ───────────────────────────────────────────────────


def test_script_is_served_whole_with_a_validator():
    on_disk = (STATIC / 'ui-clarity.js').read_bytes()
    status, headers, body = _request('/ui-clarity.js')
    assert status == 200
    assert body == on_disk
    assert headers['content-length'] == str(len(on_disk))
    assert headers['etag'] == sd.strong_etag(on_disk)
    assert headers['cache-control'] == 'no-cache'
    assert headers['vary'] == 'Accept-Encoding'
    assert headers['x-content-type-options'] == 'nosniff'
    assert 'content-encoding' not in headers


def test_script_is_compressed_for_a_client_that_asks():
    on_disk = (STATIC / 'ui-clarity.js').read_bytes()
    status, headers, body = _request('/ui-clarity.js', **{'Accept-Encoding': 'gzip, br'})
    assert status == 200
    assert headers['content-encoding'] == 'gzip'
    assert headers['content-length'] == str(len(body))
    assert len(body) < len(on_disk)
    assert gzip.decompress(body) == on_disk
    assert headers['etag'] == sd.encoded_etag(sd.strong_etag(on_disk))


def test_unchanged_script_answers_not_modified():
    _, first, _ = _request('/ui-clarity.js')
    status, headers, body = _request('/ui-clarity.js', **{'If-None-Match': first['etag']})
    assert status == 304
    assert body == b''
    assert headers['etag'] == first['etag']
    assert headers['cache-control'] == 'no-cache'
    status, _, body = _request('/ui-clarity.js', **{'If-None-Match': '"stale"'})
    assert status == 200 and body == (STATIC / 'ui-clarity.js').read_bytes()


def test_picture_may_be_reused_for_an_hour():
    on_disk = (STATIC / 'phins-logo.svg').read_bytes()
    status, headers, body = _request('/phins-logo.svg')
    assert status == 200 and body == on_disk
    assert headers['cache-control'] == 'public, max-age=3600'
    assert headers['etag'] == sd.strong_etag(on_disk)


def test_head_reports_the_same_headers_without_a_body():
    _, get_headers, _ = _request('/ui-clarity.js')
    status, headers, body = _request('/ui-clarity.js', method='HEAD')
    assert status == 200 and body == b''
    assert headers['etag'] == get_headers['etag']
    assert headers['content-length'] == get_headers['content-length']


# ── HTTP: pages ───────────────────────────────────────────────────────────


def test_page_keeps_its_policy_and_gains_a_validator():
    status, headers, body = _request('/index.html')
    assert status == 200
    assert headers['cache-control'] == 'no-cache'
    assert headers['content-type'].startswith('text/html')
    assert headers['content-length'] == str(len(body))
    assert headers['etag'] == sd.strong_etag(body)
    assert 'content-security-policy' in headers

    status, zipped_headers, packed = _request('/index.html', **{'Accept-Encoding': 'gzip'})
    assert status == 200 and zipped_headers['content-encoding'] == 'gzip'
    assert gzip.decompress(packed) == body

    status, _, empty = _request('/index.html', **{'If-None-Match': headers['etag']})
    assert status == 304 and empty == b''


def test_no_store_pages_stay_no_store():
    status, headers, body = _request('/actuary-dashboard.html')
    assert status == 200
    assert 'no-store' in headers['cache-control']
    assert headers['content-length'] == str(len(body))
    status, headers, _ = _request('/login.html')
    assert status == 200 and 'no-store' in headers['cache-control']


def test_confidential_page_has_no_validator_and_is_not_compressed():
    status, headers, body = _request(
        CONFIDENTIAL_PAGE, **{'Accept-Encoding': 'gzip', 'If-None-Match': '*'}
    )
    assert status == 200
    assert 'etag' not in headers
    assert 'content-encoding' not in headers
    assert 'vary' not in headers
    assert headers['content-length'] == str(len(body))
    assert b'PHINS' in body


def test_confidential_download_keeps_no_cache_directive():
    status, headers, body = _request(
        '/investor-docs/phins-unified-business-plan.md', **{'Accept-Encoding': 'gzip'}
    )
    assert status == 200
    assert 'etag' not in headers and 'content-encoding' not in headers
    assert 'cache-control' not in headers
    assert headers['content-length'] == str(len(body))


def test_missing_file_is_still_not_found():
    status, headers, _ = _request('/no-such-file-here.js', **{'If-None-Match': '*'})
    assert status == 404
    assert 'etag' not in headers
