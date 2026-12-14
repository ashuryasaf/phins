"""Access gate for confidential (non-customer-facing) documents.

The platform serves several classes of genuinely confidential material out of
``web_portal/static`` — investor business plans under ``/internal/`` and
corporate legal instruments under ``/legal/`` (cap table, term sheet,
shareholders/employment agreements, financial model). The static file handler
only guards against path traversal, so before this module those documents were
reachable by anyone who knew (or guessed) the URL; ``robots.txt`` even
advertises ``/internal/``. Folder naming and a robots ``Disallow`` are not
access control.

This module centralises the decision so both the static handler and the
``/api/legal-docs/*`` endpoints (which expose anchored signatures, signer names
and the signed content snapshot for a document instance) apply exactly one
consistent rule.

Access is granted when any of the following holds:

1. the caller has an authenticated staff session (admin/accountant/... — the
   roles that legitimately review corporate documents),
2. the caller presents a staff unlock cookie issued after an admin-level
   password entry on the access-restricted page (works even when no shared
   access token is configured on the deployment),
3. the caller presents a valid share-link cookie for an HTML page (single-use
   or multi-use links with a simple open password — downloadable documents are
   excluded from share-link authorisation),
4. the caller presents the shared access token configured in
   ``PHINS_CONFIDENTIAL_ACCESS_TOKEN`` (compared in constant time) via the
   ``phins_confidential_access`` cookie or a one-time ``?access_token=``
   query parameter,
5. the deployment is not production and no token is configured — local
   development and the pytest harness keep working unchanged,
6. an operator has explicitly opted into publishing the documents by setting
   ``PHINS_CONFIDENTIAL_DOCS_PUBLIC=true``.

In production with no token configured the gate fails closed for anonymous
callers: confidential paths are denied rather than silently served. Admins can
still unlock via password, and recipients can unlock via share links.

Tokens supplied in the query string are exchanged for an HttpOnly cookie and
the caller is redirected to the bare path, so the secret does not linger in
browser history, ``Referer`` headers, or access logs. The cookie carries an
HMAC of the token rather than the token itself, so a stolen cookie cannot be
replayed as the shared secret elsewhere.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import posixpath
import re
import time
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlencode, urljoin, urlsplit

# Cookie/query names for the shared-token exchange.
ACCESS_COOKIE_NAME = "phins_confidential_access"
ACCESS_QUERY_PARAM = "access_token"
SHARE_COOKIE_NAME = "phins_confidential_share"
SHARE_QUERY_PARAM = "share"
STAFF_UNLOCK_COOKIE_NAME = "phins_confidential_staff"
# Pitch-dashboard viewing clock. The value is an HMAC timestamp, not a
# credential. Idle close expires the viewing cookies; it does not rewrite
# share records, the ledger, or any business row.
PITCH_DASHBOARD_PATH = "/pitch-dashboard.html"
PITCH_ACTIVITY_COOKIE_NAME = "phins_pitch_activity"
PITCH_IDLE_TIMEOUT_SECONDS = 30 * 60

# Query parameters whose values must never reach an access log.
# ``t`` is the professional-inquiry email token. It is redacted in the access
# log only for those pages (see the portal log helper), not stripped from
# every other ``t`` on the site.
SENSITIVE_QUERY_PARAMS = (
    ACCESS_QUERY_PARAM,
    "token",
    "access_key",
    SHARE_QUERY_PARAM,
)

# Roles allowed to read corporate/investor documents with a normal session.
STAFF_ROLES = ("admin", "accountant", "underwriter", "actuary", "compliance", "founder")

# Confidential path prefixes (checked case-insensitively against the URL path).
DEFAULT_CONFIDENTIAL_PREFIXES = ("/internal/", "/legal/")

# The PHINS Unified Business Plan set: the live page in both languages, its
# model/portrait/access APIs and the PDF / Markdown editions. The HTML pages
# and APIs share one *scope root* so a share link minted for the page also
# authorises the Hebrew edition and the APIs the page calls; the PDF/MD
# editions are downloadable documents and therefore staff-only (a share
# cookie never unlocks them).
BUSINESS_PLAN_SCOPE_ROOT = "/business-plan.html"
BUSINESS_PLAN_SCOPE_PATHS = (
    "/business-plan.html",
    "/business-plan.he.html",
    "/api/business-plan/model",
    "/api/business-plan/founder-portrait",
    "/api/business-plan/access",
    "/api/business-plan/factors",
)
BUSINESS_PLAN_DOWNLOADS = (
    "/investor-docs/phins-unified-business-plan.pdf",
    "/investor-docs/phins-unified-business-plan.md",
    "/investor-docs/phins-unified-business-plan.he.pdf",
    "/investor-docs/phins-unified-business-plan.he.md",
)

# Customer cover (US$150,000, age 42) in both languages. One scope so the
# language switch stays inside a single open link. The forecast and copy
# scripts carry the figures and the wording, so they ride the same scope.
# The published rate table stays public: the Fefferman page uses it too.
CUSTOMER_COVER_SCOPE_ROOT = "/phins-customer-150k-one-pager.html"
CUSTOMER_COVER_SCOPE_PATHS = (
    "/phins-customer-150k-one-pager.html",
    "/phins-customer-150k-one-pager.he.html",
    "/customer-cover-forecast.js",
    "/customer-cover-copy.js",
    "/customer-cover-page.js",
)

# The 13-slide investor deck in both languages. One scope so a share of
# either page also authorises the other language, the read-only presentation
# API, and the founder portrait the slide shows. The lab (scene editor) and
# the write routes stay outside this scope.
INVESTOR_DECK_SCOPE_ROOT = "/investor-deck.html"
INVESTOR_DECK_SCOPE_PATHS = (
    "/investor-deck.html",
    "/investor-deck.he.html",
    "/api/admin/media/investor-deck/presentation",
    "/api/investor-deck/founder-portrait",
)
INVESTOR_DECK_PAGES = (
    "/investor-deck.html",
    "/investor-deck.he.html",
)
INVESTOR_DECK_SHARE_VIEW = "investor-deck"
# The controls an addressed deck link carries: the language switch,
# Previous, Next, and Present. Any other control closes the page.
INVESTOR_DECK_READER_CONTROLS = ("deck-lang", "deck-prev", "deck-next", "deck-full")
# Blocks the page script fills with editing controls. They are marked
# staff-only on the page; one that is still there closes the page.
INVESTOR_DECK_STAFF_BLOCKS = ("deck-mode", "deck-assign", "deck-scenes")

# The Swiss Re Israel meeting deck (16 December 2026) in both languages is its
# own scope: a share of either page also authorises the other language and
# the read-only presentation API, and nothing else. The reinsurer lab and its
# write routes stay outside this scope.
REINSURER_DECK_SCOPE_ROOT = "/reinsurer-deck.html"
REINSURER_DECK_SCOPE_PATHS = (
    "/reinsurer-deck.html",
    "/reinsurer-deck.he.html",
    "/api/admin/media/reinsurer-deck/presentation",
)
REINSURER_DECK_PAGES = (
    "/reinsurer-deck.html",
    "/reinsurer-deck.he.html",
)
REINSURER_DECK_SHARE_VIEW = "reinsurer-deck"
# An addressed meeting-deck link carries the same four controls as an
# addressed investor-deck link.
REINSURER_DECK_READER_CONTROLS = INVESTOR_DECK_READER_CONTROLS
# The film selector, the script sheet and its toggle, the per-slide film
# script, the reinsurance factor panel, and the lab stay with staff.
REINSURER_DECK_STAFF_BLOCKS = (
    "deck-mode", "deck-sheet-toggle", "deck-factors", "deck-script", "deck-sheet", "deck-lab",
)

# The Dr. Udi Frishman meeting deck (13 December 2026) in both languages.
# A share of either page also authorises the other language and the
# read-only presentation API. The media lab and the script sheet stay
# outside a reader's copy.
FRISHMAN_DECK_SCOPE_ROOT = "/frishman-deck.html"
FRISHMAN_DECK_SCOPE_PATHS = (
    "/frishman-deck.html",
    "/frishman-deck.he.html",
    "/api/admin/media/frishman-deck/presentation",
)
FRISHMAN_DECK_PAGES = (
    "/frishman-deck.html",
    "/frishman-deck.he.html",
)
FRISHMAN_DECK_SHARE_VIEW = "frishman-deck"
FRISHMAN_DECK_READER_CONTROLS = INVESTOR_DECK_READER_CONTROLS
FRISHMAN_DECK_STAFF_BLOCKS = (
    "deck-sheet-toggle", "deck-script", "deck-sheet", "deck-lab",
)

# Request for legal services sent to NBA Law, English and Hebrew. Staff read
# it with a session; an HTML edition can be opened on a share link, the PDF
# and Markdown stay staff-only.
NBA_LEGAL_SERVICES_REQUEST_FILES = (
    "/investor-docs/nba-law-legal-services-request-22nov2026.html",
    "/investor-docs/nba-law-legal-services-request-22nov2026.pdf",
    "/investor-docs/nba-law-legal-services-request-22nov2026.md",
    "/investor-docs/nba-law-legal-services-request-22nov2026.he.html",
    "/investor-docs/nba-law-legal-services-request-22nov2026.he.pdf",
    "/investor-docs/nba-law-legal-services-request-22nov2026.he.md",
)

# Platform one-pager for prospective investors, English and Hebrew. It
# states no figure and no term. Staff read it with a session; an HTML edition
# can be opened on a share link, one language per link, and the PDF and
# Markdown stay staff-only.
PLATFORM_ONE_PAGER_FILES = (
    "/investor-docs/phins-platform-one-pager.html",
    "/investor-docs/phins-platform-one-pager.pdf",
    "/investor-docs/phins-platform-one-pager.md",
    "/investor-docs/phins-platform-one-pager.he.html",
    "/investor-docs/phins-platform-one-pager.he.pdf",
    "/investor-docs/phins-platform-one-pager.he.md",
)

# Corporate, Legal & Funding Document Center: the hub and the instruments it
# lists under /legal/. A share minted for the hub opens the hub and these
# pages for reading. It does not open a signing or registry API, a download,
# the pitch dashboard, the NDA Center, or any staff dashboard. A share minted
# for one instrument keeps covering that instrument only.
LEGAL_CENTER_PATH = "/corporate-legal-dashboard.html"
LEGAL_CENTER_DOCUMENTS = (
    "/legal/incorporation-delaware.html",
    "/legal/founder-agreement.html",
    "/legal/cofounder-exit-clause.html",
    "/legal/shareholders-agreement.html",
    "/legal/cap-table.html",
    "/legal/esop-agreement.html",
    "/legal/employment-agreement.html",
    "/legal/offer-letter.html",
    "/legal/hr-policies.html",
    "/legal/ip-assignment.html",
    "/legal/trademark-ip.html",
    "/legal/legal-compliance.html",
    "/legal/nda.html",
    "/legal/term-sheet.html",
    "/legal/financial-model.html",
)
LEGAL_CENTER_SHARE_VIEW = "legal-center"
LEGAL_CENTER_SHARE_HOME_ATTR = "data-phins-share-home"
# Where the hub and the instrument header send staff. None of these may be
# left in a page served to a share viewer.
LEGAL_CENTER_STAFF_LINK_PREFIXES = (
    "/admin",
    "/pitch-dashboard.html",
    "/nda-dashboard.html",
)

# Individually confidential files that do not live under a gated prefix.
DEFAULT_CONFIDENTIAL_FILES = (
    "/pitch-dashboard.html",
    "/phins_business_plan_executive.pdf",
    "/phins_business_plan_executive.md",
    "/business-plan.html",
    "/business-plan.he.html",
    LEGAL_CENTER_PATH,
) + BUSINESS_PLAN_DOWNLOADS + CUSTOMER_COVER_SCOPE_PATHS + INVESTOR_DECK_PAGES + REINSURER_DECK_PAGES + FRISHMAN_DECK_PAGES + NBA_LEGAL_SERVICES_REQUEST_FILES + PLATFORM_ONE_PAGER_FILES

# API endpoints that expose anchored signatures + signed content snapshots,
# plus the business-plan APIs (the model is the document).
DEFAULT_CONFIDENTIAL_API_PATHS = (
    "/api/legal-docs/registry",
    "/api/legal-docs/sign",
    "/api/legal-docs/verify",
    "/api/business-plan/model",
    "/api/business-plan/founder-portrait",
    "/api/business-plan/access",
    "/api/business-plan/factors",
    "/api/admin/media/investor-deck/presentation",
    "/api/investor-deck/founder-portrait",
    "/api/admin/media/reinsurer-deck/presentation",
    "/api/admin/media/frishman-deck/presentation",
)

_TRUTHY = ("1", "true", "yes", "y", "on")

# Static assets that must stay readable even under a gated prefix, otherwise a
# 401 on the stylesheet/script/font would break the rendering of an authorised
# page. Image formats are deliberately excluded: a confidential diagram or
# export dropped under a gated prefix must not be served ungated just because it
# is a ``.png``/``.svg``/``.ico``.
_SHARED_ASSET_SUFFIXES = (".css", ".js", ".woff", ".woff2", ".ttf")

_DOWNLOAD_SUFFIXES = (
    ".pdf",
    ".md",
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".csv",
    ".zip",
    ".pptx",
    ".ppt",
)

_SIGNED_COOKIE_PREFIX = "v1."
_STAFF_UNLOCK_TTL_DEFAULT = 12 * 60 * 60
_SHARE_COOKIE_TTL_DEFAULT = 12 * 60 * 60


def _env(environ: Optional[Mapping[str, str]] = None) -> Mapping[str, str]:
    return environ if environ is not None else os.environ


def _flag(name: str, environ: Optional[Mapping[str, str]] = None) -> bool:
    return str(_env(environ).get(name, "")).strip().lower() in _TRUTHY


def is_production(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Production detection, reusing the shared secrets policy when available.

    Railway PR-preview environments clone production variables but are served
    on public ``phins-pr-*`` hosts. The secrets policy deliberately reports
    them as non-production so preview startup is not aborted; that relaxation
    must NOT extend to confidential-document access, or ``/internal/`` and
    ``/legal/`` would be served anonymously on a public preview URL. So gate
    previews as production here: they fail closed unless a token/unlock is
    supplied.
    """
    env = _env(environ)
    try:
        from security.secrets_policy import (
            _is_production,
            _is_railway_preview_environment,
        )

        if _is_railway_preview_environment(
            str(env.get("RAILWAY_ENVIRONMENT", "")).strip().lower()
        ) or _is_railway_preview_environment(
            str(env.get("RAILWAY_ENVIRONMENT_NAME", "")).strip().lower()
        ):
            return True
        return bool(_is_production(dict(env)))
    except Exception:
        if str(env.get("PHINS_TEST_MODE", "")).strip().lower() in _TRUTHY:
            return False
        return str(env.get("PHINS_ENVIRONMENT", "")).strip().lower() in (
            "production",
            "prod",
            "live",
        )


def configured_access_token(environ: Optional[Mapping[str, str]] = None) -> str:
    """Return the configured shared access token (empty when unset).

    ``PHINS_INVESTOR_ACCESS_TOKEN`` is accepted as an alias so an existing
    investor-only deployment can keep its variable name.
    """
    env = _env(environ)
    for name in ("PHINS_CONFIDENTIAL_ACCESS_TOKEN", "PHINS_INVESTOR_ACCESS_TOKEN"):
        value = str(env.get(name, "") or "").strip()
        if value:
            return value
    return ""


def docs_published_publicly(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True when an operator has deliberately made confidential docs public."""
    return _flag("PHINS_CONFIDENTIAL_DOCS_PUBLIC", environ)


def cookie_value_for_token(token: str) -> str:
    """Derive the cookie value for a token.

    The cookie carries ``HMAC-SHA256(token, "phins-confidential-cookie-v1")``
    instead of the raw token so the shared secret is never stored in a browser
    cookie jar or echoed back in request headers.
    """
    return hmac.new(
        str(token or "").encode("utf-8"),
        b"phins-confidential-cookie-v1",
        hashlib.sha256,
    ).hexdigest()


def _confidential_targets(
    environ: Optional[Mapping[str, str]] = None,
) -> Tuple[Sequence[str], Sequence[str], Sequence[str]]:
    """Return (prefixes, files, api_paths), honouring operator extensions."""
    extra = str(_env(environ).get("PHINS_CONFIDENTIAL_PATHS", "") or "").strip()
    prefixes = list(DEFAULT_CONFIDENTIAL_PREFIXES)
    files = list(DEFAULT_CONFIDENTIAL_FILES)
    for raw in extra.replace(",", " ").split():
        entry = raw.strip()
        if not entry:
            continue
        if not entry.startswith("/"):
            entry = "/" + entry
        (prefixes if entry.endswith("/") else files).append(entry.lower())
    return tuple(prefixes), tuple(files), tuple(DEFAULT_CONFIDENTIAL_API_PATHS)


def is_shared_asset(path: str) -> bool:
    """True for stylesheet/script assets that an authorised page needs."""
    return str(path or "").lower().endswith(_SHARED_ASSET_SUFFIXES)


def is_downloadable_document(path: str) -> bool:
    """True for export/download artefacts that share links must not unlock."""
    normalized = normalize_request_path(path)
    return any(normalized.endswith(suffix) for suffix in _DOWNLOAD_SUFFIXES)


def normalize_request_path(path: str) -> str:
    """Pathname only, lowercased, without query/fragment, as the file is named.

    The static handler resolves a trailing slash, a repeated slash and dot
    segments before it opens a file, so ``/plan.html/`` and ``/./plan.html``
    are ``/plan.html`` to it. The gate reads the path the same way. A
    backslash counts as a slash, which can only gate more.
    """
    raw = str(path or "").split("?", 1)[0].split("#", 1)[0].replace("\\", "/")
    if not raw:
        return ""
    return posixpath.normpath("/" + raw.lstrip("/")).lower()


def share_scope_root(path: str) -> str:
    """The path a share cookie is scoped to for ``path``.

    Most pages are their own scope. The business-plan set collapses onto
    ``/business-plan.html`` so one unlock covers the page, its Hebrew edition
    and the APIs it calls — never the PDF/Markdown downloads. The customer
    cover collapses onto its English page so one unlock covers Hebrew and
    the forecast scripts.
    """
    normalized = normalize_request_path(path).rstrip("/") or "/"
    if normalized in BUSINESS_PLAN_SCOPE_PATHS:
        return BUSINESS_PLAN_SCOPE_ROOT
    if normalized in CUSTOMER_COVER_SCOPE_PATHS:
        return CUSTOMER_COVER_SCOPE_ROOT
    if normalized in INVESTOR_DECK_SCOPE_PATHS:
        return INVESTOR_DECK_SCOPE_ROOT
    if normalized in REINSURER_DECK_SCOPE_PATHS:
        return REINSURER_DECK_SCOPE_ROOT
    if normalized in FRISHMAN_DECK_SCOPE_PATHS:
        return FRISHMAN_DECK_SCOPE_ROOT
    return normalized


def is_legal_center_path(path: str) -> bool:
    """True for the legal hub and the instruments it lists."""
    normalized = normalize_request_path(path).rstrip("/")
    return normalized == LEGAL_CENTER_PATH or normalized in LEGAL_CENTER_DOCUMENTS


def share_covers(share_path: str, requested_path: str) -> bool:
    """True when a share minted for ``share_path`` may open ``requested_path``.

    Two paths in one scope root cover each other. The legal hub is one-way:
    a hub share also opens the listed instruments, and a share minted for a
    single instrument does not open the hub or the other instruments.
    """
    share = normalize_request_path(share_path).rstrip("/")
    requested = normalize_request_path(requested_path).rstrip("/")
    if not share or not requested:
        return False
    if share_scope_root(share) == share_scope_root(requested):
        return True
    return share == LEGAL_CENTER_PATH and requested in LEGAL_CENTER_DOCUMENTS


_STAFF_ONLY_ELEMENT = re.compile(
    r"<(?P<tag>a|div|span|p|li|button|section)\b[^>]*\bdata-phins-staff-only\b[^>]*>.*?</(?P=tag)>",
    re.IGNORECASE | re.DOTALL,
)
_STAFF_ONLY_TAG = re.compile(r"<[a-z][^<>]*\bdata-phins-staff-only\b[^<>]*>", re.IGNORECASE)
_HTML_OPEN_TAG = re.compile(r"<html\b(?P<attrs>[^>]*)>", re.IGNORECASE)
_HREF_VALUE = re.compile(
    r"""\bhref\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s"'<>]+))""",
    re.IGNORECASE,
)
# Hosts whose links are this site's own pages.
_OWN_LINK_HOSTS = frozenset({"phins.ai", "www.phins.ai"})
_LINK_BASE_HOST = "legal-center.invalid"
_LEGAL_HUB_CTA = re.compile(
    r"(<div class=\"doc-cta\">)Open &amp; (?:sign|certify|acknowledge|attest) →(</div>)"
)


def _strip_staff_only(html: str) -> str:
    """Remove every ``data-phins-staff-only`` element, or raise.

    The pattern ends an element at its first closing tag, so an element that
    holds another of its own kind would leave its tail on the page. That
    case, and a mark on a tag the pattern does not remove, is refused.
    """

    def _drop(match: "re.Match[str]") -> str:
        tag = match.group("tag")
        inner = match.group(0)[1:]
        if re.search(rf"<{tag}\b", inner, re.IGNORECASE):
            raise ValueError("a staff-only element holds another of its own kind")
        return ""

    text = _STAFF_ONLY_ELEMENT.sub(_drop, html)
    if _STAFF_ONLY_TAG.search(text):
        raise ValueError("a staff-only element survived the legal center share view")
    return text


def _staff_link_survives(path: str, html: str) -> bool:
    """True when a link on the page resolves to a staff dashboard.

    Quoted and bare ``href`` values are read, and a relative value is
    resolved against the page, so ``../admin.html`` on an instrument and
    ``https://www.phins.ai/admin.html`` count the same as ``/admin.html``.
    """
    base = f"https://{_LINK_BASE_HOST}{normalize_request_path(path) or '/'}"
    for found in _HREF_VALUE.finditer(html):
        value = next(v for v in (found.group("dq"), found.group("sq"), found.group("bare")) if v is not None)
        try:
            target = urlsplit(urljoin(base, value.strip()))
        except ValueError:
            return True
        host = (target.hostname or "").lower()
        if host != _LINK_BASE_HOST and host not in _OWN_LINK_HOSTS:
            continue
        linked = normalize_request_path(target.path)
        if any(linked.startswith(prefix) for prefix in LEGAL_CENTER_STAFF_LINK_PREFIXES):
            return True
    return False


def legal_center_share_html(path: str, html: str, share_path: str = "") -> str:
    """The legal hub or one of its instruments as a share viewer receives it.

    The page is marked ``data-phins-share-view="legal-center"`` so the
    instrument script renders a reading copy (no signing, no staff links).
    ``share_path`` is the path the reader's link was minted for. Only a link
    that opens the hub gets ``data-phins-share-home``, so a reader holding
    one instrument is not offered a way back to a hub the link does not open.
    Elements marked ``data-phins-staff-only`` are removed. Raises
    ``ValueError`` when the page cannot be marked, a staff-only element
    cannot be removed whole, or a staff link survives, so the caller serves
    an error page and not the staff page.
    """
    if not is_legal_center_path(path):
        return html
    text = str(html or "")
    match = _HTML_OPEN_TAG.search(text)
    if not match:
        raise ValueError("legal center page has no <html> element to mark")
    attrs = match.group("attrs")
    if "data-phins-share-view" in attrs or LEGAL_CENTER_SHARE_HOME_ATTR in attrs:
        raise ValueError("legal center page already carries a share-view mark")
    marked = f'<html{attrs} data-phins-share-view="{LEGAL_CENTER_SHARE_VIEW}"'
    if share_path and share_covers(share_path, LEGAL_CENTER_PATH):
        marked += f' {LEGAL_CENTER_SHARE_HOME_ATTR}="{LEGAL_CENTER_PATH}"'
    text = text[: match.start()] + marked + ">" + text[match.end():]
    text = _strip_staff_only(text)
    if normalize_request_path(path).rstrip("/") == LEGAL_CENTER_PATH:
        text = _LEGAL_HUB_CTA.sub(r"\1Open to read →\2", text)
    if _staff_link_survives(path, text):
        raise ValueError("a staff link survived the legal center share view")
    return text


_STAFF_LINK_TAG = re.compile(
    r"<a\b(?P<attrs>[^<>]*\bdata-phins-staff-link\b[^<>]*)>", re.IGNORECASE
)
_STAFF_LINK_MARK = re.compile(
    r"""\s*\bdata-phins-staff-link\b(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'<>]+))?""",
    re.IGNORECASE,
)
_HREF_ATTR = re.compile(r"\s*" + _HREF_VALUE.pattern, re.IGNORECASE)
_BODY_MARKUP = re.compile(r"<body\b[^>]*>(?P<markup>.*?)(?:<script\b|</body\s*>)", re.IGNORECASE | re.DOTALL)
_CONTROL_TAG = re.compile(
    r"<(?P<tag>a|button|select|input|textarea|label|fieldset|form)\b(?P<attrs>[^<>]*)>",
    re.IGNORECASE,
)
_ID_VALUE = re.compile(
    r"""\bid\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s"'<>]+))""",
    re.IGNORECASE,
)


def _unlink_staff_links(html: str) -> str:
    """Leave a ``data-phins-staff-link`` anchor on the page without its address."""

    def _plain(match: "re.Match[str]") -> str:
        attrs = _STAFF_LINK_MARK.sub("", match.group("attrs"))
        return f"<a{_HREF_ATTR.sub('', attrs)}>"

    return _STAFF_LINK_TAG.sub(_plain, html)


def _body_markup(html: str) -> str:
    """The page's own markup: the body up to its first script."""
    found = _BODY_MARKUP.search(html)
    if not found:
        raise ValueError("deck page has no body markup to read")
    return found.group("markup")


def _reader_control_ids(html: str) -> list:
    """Ids of the controls in the page's own markup, or raise.

    Only the markup before the page script is read; controls drawn by the
    script are the slide dots. A control with no id, or a link with an
    address and no id, is refused.
    """
    ids = []
    for control in _CONTROL_TAG.finditer(_body_markup(html)):
        attrs = control.group("attrs")
        named = _ID_VALUE.search(attrs)
        if named:
            ids.append(next(v for v in (named.group("dq"), named.group("sq"), named.group("bare")) if v is not None))
            continue
        if control.group("tag").lower() == "a" and not _HREF_VALUE.search(attrs):
            continue
        raise ValueError("an unnamed control survived the deck share view")
    return ids


def _deck_reading_copy(path: str, html: str, *, view: str, controls: tuple, staff_blocks: tuple) -> str:
    """A deck page as the reader of an addressed link receives it, or raise.

    The page is marked ``data-phins-share-view="<view>"``. Elements marked
    ``data-phins-staff-only`` are removed and a ``data-phins-staff-link``
    anchor loses its address. What is left must be exactly ``controls``,
    with none of ``staff_blocks`` still on the page and no link to a staff
    dashboard. Nothing stored is read or written.
    """
    text = str(html or "")
    match = _HTML_OPEN_TAG.search(text)
    if not match:
        raise ValueError(f"{view} page has no <html> element to mark")
    attrs = match.group("attrs")
    if "data-phins-share-view" in attrs:
        raise ValueError(f"{view} page already carries a share-view mark")
    marked = f'<html{attrs} data-phins-share-view="{view}">'
    text = text[: match.start()] + marked + text[match.end():]
    text = _unlink_staff_links(_strip_staff_only(text))
    if "data-phins-staff-link" in text:
        raise ValueError(f"a staff link mark survived the {view} share view")
    if sorted(_reader_control_ids(text)) != sorted(controls):
        raise ValueError(f"the {view} share view carries a control it should not")
    present = {
        next(v for v in (found.group("dq"), found.group("sq"), found.group("bare")) if v is not None)
        for found in _ID_VALUE.finditer(_body_markup(text))
    }
    if present.intersection(staff_blocks):
        raise ValueError(f"a staff block survived the {view} share view")
    if _staff_link_survives(path, text):
        raise ValueError(f"a staff link survived the {view} share view")
    return text


def investor_deck_share_html(path: str, html: str) -> str:
    """The investor deck page as the reader of an addressed link receives it.

    The page is marked ``data-phins-share-view="investor-deck"``. Elements
    marked ``data-phins-staff-only`` (the combine-video selector, the media,
    watermark and slide-look editor, the filmed-scene picker and the editing
    note) are removed, and a ``data-phins-staff-link`` anchor loses its
    address. What is left must be exactly the language switch, Previous,
    Next, and Present. Raises ``ValueError`` otherwise, so the caller serves
    an error page and not the editing page. Nothing stored is read or written.
    """
    if not is_investor_deck_page(path):
        return html
    return _deck_reading_copy(
        path,
        html,
        view=INVESTOR_DECK_SHARE_VIEW,
        controls=INVESTOR_DECK_READER_CONTROLS,
        staff_blocks=INVESTOR_DECK_STAFF_BLOCKS,
    )


def reinsurer_deck_share_html(path: str, html: str) -> str:
    """The Swiss Re Israel meeting deck as the reader of an addressed link receives it.

    The page is marked ``data-phins-share-view="reinsurer-deck"``. Elements
    marked ``data-phins-staff-only`` (the film selector, the script sheet and
    its toggle, the per-slide film script, the reinsurance factor panel, the
    lab, and the editing note) are removed, and the pitch-dashboard address
    is dropped. What is left must be exactly the language switch, Previous,
    Next, and Present. Raises ``ValueError`` otherwise, so the caller serves
    an error page and not the staff page. Nothing stored is read or written.
    """
    if not is_reinsurer_deck_page(path):
        return html
    return _deck_reading_copy(
        path,
        html,
        view=REINSURER_DECK_SHARE_VIEW,
        controls=REINSURER_DECK_READER_CONTROLS,
        staff_blocks=REINSURER_DECK_STAFF_BLOCKS,
    )


def deck_share_html(path: str, html: str) -> str:
    """The reading copy of either deck page; any other path is returned as given."""
    if is_investor_deck_page(path):
        return investor_deck_share_html(path, html)
    if is_reinsurer_deck_page(path):
        return reinsurer_deck_share_html(path, html)
    if is_frishman_deck_page(path):
        return frishman_deck_share_html(path, html)
    return html


def is_business_plan_path(path: str) -> bool:
    normalized = normalize_request_path(path).rstrip("/")
    return normalized in BUSINESS_PLAN_SCOPE_PATHS or normalized in BUSINESS_PLAN_DOWNLOADS


def is_investor_deck_page(path: str) -> bool:
    """True for the English or Hebrew 13-slide presentation pages."""
    normalized = normalize_request_path(path).rstrip("/")
    return normalized in INVESTOR_DECK_PAGES


def is_reinsurer_deck_page(path: str) -> bool:
    """True for the Swiss Re Israel meeting-deck presentation page."""
    normalized = normalize_request_path(path).rstrip("/")
    return normalized in REINSURER_DECK_PAGES


def frishman_deck_share_html(path: str, html: str) -> str:
    """The Frishman meeting deck as the reader of an addressed link receives it."""
    if not is_frishman_deck_page(path):
        return html
    return _deck_reading_copy(
        path,
        html,
        view=FRISHMAN_DECK_SHARE_VIEW,
        controls=FRISHMAN_DECK_READER_CONTROLS,
        staff_blocks=FRISHMAN_DECK_STAFF_BLOCKS,
    )


def is_frishman_deck_page(path: str) -> bool:
    """True for the Dr. Udi Frishman meeting-deck presentation page."""
    normalized = normalize_request_path(path).rstrip("/")
    return normalized in FRISHMAN_DECK_PAGES


def is_investor_deck_scope_path(path: str) -> bool:
    """True for the investor, reinsurer and Frishman meeting-deck scopes.

    The media role reads these decks without becoming staff for the rest of
    the confidential library.
    """
    normalized = normalize_request_path(path).rstrip("/")
    return normalized in INVESTOR_DECK_SCOPE_PATHS or normalized in REINSURER_DECK_SCOPE_PATHS or normalized in FRISHMAN_DECK_SCOPE_PATHS


def signing_secret(environ: Optional[Mapping[str, str]] = None) -> str:
    """Secret used to mint staff-unlock and share cookies.

    Uses server-only secret material (``SESSION_SECRET_KEY`` then
    ``PHINS_ENCRYPTION_KEY``). The shared confidential access token is
    deliberately excluded: it is a widely distributed open password, so signing
    staff/share cookies with it would let anyone holding the token forge valid
    staff-unlock or share cookies without a password or use consumption. A weak
    fallback is only returned outside production so local/test flows still work
    when no secrets are configured.
    """
    env = _env(environ)
    for name in (
        "SESSION_SECRET_KEY",
        "PHINS_ENCRYPTION_KEY",
    ):
        value = str(env.get(name, "") or "").strip()
        if value:
            return value
    if is_production(env):
        return ""
    return "phins-confidential-dev-fallback"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(raw: str) -> bytes:
    padded = str(raw or "") + "=" * (-len(raw or "") % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _sign_payload(payload: Mapping[str, Any], secret: str) -> str:
    body = _b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    sig = hmac.new(
        str(secret).encode("utf-8"),
        body.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{_SIGNED_COOKIE_PREFIX}{body}.{sig}"


def _verify_signed_payload(
    cookie_value: Optional[str], secret: str
) -> Optional[Dict[str, Any]]:
    if not cookie_value or not secret:
        return None
    raw = str(cookie_value)
    if not raw.startswith(_SIGNED_COOKIE_PREFIX):
        return None
    try:
        body, sep, sig = raw[len(_SIGNED_COOKIE_PREFIX) :].partition(".")
        if not sep or not body or not sig:
            return None
        expected = hmac.new(
            str(secret).encode("utf-8"),
            body.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(_b64url_decode(body).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        exp = int(payload.get("exp") or 0)
    except (TypeError, ValueError):
        return None
    if exp and exp < int(time.time()):
        return None
    return payload


def mint_staff_unlock_cookie(
    *,
    username: str,
    role: str,
    environ: Optional[Mapping[str, str]] = None,
    ttl_seconds: Optional[int] = None,
) -> str:
    """Mint an HttpOnly staff-unlock cookie after admin password entry."""
    secret = signing_secret(environ)
    if not secret:
        raise RuntimeError("No signing secret available for staff unlock cookie.")
    if ttl_seconds is None:
        try:
            ttl_seconds = int(
                str(
                    _env(environ).get(
                        "PHINS_CONFIDENTIAL_COOKIE_MAX_AGE", str(_STAFF_UNLOCK_TTL_DEFAULT)
                    )
                ).strip()
                or str(_STAFF_UNLOCK_TTL_DEFAULT)
            )
        except ValueError:
            ttl_seconds = _STAFF_UNLOCK_TTL_DEFAULT
    payload = {
        "typ": "staff_unlock",
        "u": str(username or "")[:80],
        "r": str(role or "").strip().lower()[:40],
        "iat": int(time.time()),
        "exp": int(time.time()) + max(60, int(ttl_seconds)),
    }
    return _sign_payload(payload, secret)


def verify_staff_unlock_cookie(
    cookie_value: Optional[str], environ: Optional[Mapping[str, str]] = None
) -> Optional[Dict[str, Any]]:
    """Return staff-unlock claims when the cookie is valid."""
    payload = _verify_signed_payload(cookie_value, signing_secret(environ))
    if not payload or payload.get("typ") != "staff_unlock":
        return None
    role = str(payload.get("r") or "").strip().lower()
    if role not in STAFF_ROLES:
        return None
    return payload


def mint_share_cookie(
    *,
    share_id: str,
    path: str,
    environ: Optional[Mapping[str, str]] = None,
    ttl_seconds: Optional[int] = None,
    session_key: str = "",
) -> str:
    """Mint a path-scoped share cookie after a successful open-password entry.

    ``session_key`` binds the cookie to one opening of the link so the
    share service can enforce that opening's access window and idle timeout.
    """
    secret = signing_secret(environ)
    if not secret:
        raise RuntimeError("No signing secret available for share cookie.")
    if is_downloadable_document(path):
        raise ValueError("Share cookies cannot authorise downloaded documents.")
    if ttl_seconds is None:
        try:
            ttl_seconds = int(
                str(
                    _env(environ).get(
                        "PHINS_CONFIDENTIAL_COOKIE_MAX_AGE", str(_SHARE_COOKIE_TTL_DEFAULT)
                    )
                ).strip()
                or str(_SHARE_COOKIE_TTL_DEFAULT)
            )
        except ValueError:
            ttl_seconds = _SHARE_COOKIE_TTL_DEFAULT
    payload = {
        "typ": "share",
        "sid": str(share_id or "")[:80],
        "p": normalize_request_path(path),
        "iat": int(time.time()),
        "exp": int(time.time()) + max(60, int(ttl_seconds)),
    }
    if session_key:
        payload["sk"] = str(session_key)[:40]
    return _sign_payload(payload, secret)


def verify_share_cookie(
    cookie_value: Optional[str],
    path: str,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Return share claims when the cookie is valid for ``path`` (HTML only).

    The cookie's path must cover the requested path (``share_covers``), so a
    business-plan unlock also covers the Hebrew edition and the plan APIs,
    and a legal-hub unlock also covers the instruments the hub lists.
    """
    if is_downloadable_document(path):
        return None
    payload = _verify_signed_payload(cookie_value, signing_secret(environ))
    if not payload or payload.get("typ") != "share":
        return None
    if not share_covers(str(payload.get("p") or ""), path):
        return None
    if not str(payload.get("sid") or "").strip():
        return None
    return payload


def _subject_token(material: str) -> str:
    return hashlib.sha256(str(material or "").encode("utf-8")).hexdigest()[:24]


def pitch_viewer_subject(
    *,
    cookies: Optional[Mapping[str, str]] = None,
    bearer_token: str = "",
    session: Optional[Mapping[str, Any]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Identity of whoever is looking at the pitch dashboard.

    Cookie credentials are preferred over the bearer so a normal document
    load and a later ``fetch`` from the same browser share one idle clock.
    The result is a hash, not the credential itself.
    """
    jar = dict(cookies or {})
    env = _env(environ)
    staff = verify_staff_unlock_cookie(jar.get(STAFF_UNLOCK_COOKIE_NAME), env)
    if staff:
        return "staff:" + _subject_token(
            f"{staff.get('u')}|{staff.get('iat')}|{staff.get('exp')}"
        )
    share = verify_share_cookie(jar.get(SHARE_COOKIE_NAME), PITCH_DASHBOARD_PATH, env)
    if share:
        return "share:" + _subject_token(f"{share.get('sid')}|{share.get('sk')}")
    access = str(jar.get(ACCESS_COOKIE_NAME) or "")
    if access:
        return "access:" + _subject_token(access)
    token = str(bearer_token or "")
    if token:
        return "sess:" + _subject_token(token)
    if session_is_staff(session):
        return "sess:" + _subject_token(
            f"{session.get('username')}|{session.get('expires')}|{session.get('role')}"
        )
    return "open"


def read_pitch_activity(
    cookie_value: Optional[str],
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Return a verified pitch-activity payload, or ``None``."""
    payload = _verify_signed_payload(cookie_value, signing_secret(environ))
    if not payload or payload.get("typ") != "pitch_activity":
        return None
    return payload


def pitch_idle_state(
    cookie_value: Optional[str],
    subject: str,
    *,
    now: int,
    environ: Optional[Mapping[str, str]] = None,
    limit_seconds: int = PITCH_IDLE_TIMEOUT_SECONDS,
) -> str:
    """``start``, ``touch``, or ``expire``.

    A clock for a different viewer does not close this one. Exactly
    ``limit_seconds`` of quiet is still inside the window ("up to 30
    minutes"); the next second expires it.
    """
    payload = read_pitch_activity(cookie_value, environ)
    if not payload or str(payload.get("sub") or "") != str(subject or ""):
        return "start"
    try:
        seen = int(payload.get("t") or 0)
    except (TypeError, ValueError):
        return "start"
    if seen <= 0:
        return "start"
    try:
        limit = int(limit_seconds)
    except (TypeError, ValueError):
        limit = PITCH_IDLE_TIMEOUT_SECONDS
    if limit < 1:
        limit = PITCH_IDLE_TIMEOUT_SECONDS
    if int(now) - seen > limit:
        return "expire"
    return "touch"


def mint_pitch_activity_cookie(
    subject: str,
    seen_at: int,
    *,
    environ: Optional[Mapping[str, str]] = None,
    jti: str = "",
) -> str:
    """Sign the last-activity stamp. Empty when no signing secret exists."""
    secret = signing_secret(environ)
    if not secret:
        return ""
    try:
        seen = int(seen_at)
    except (TypeError, ValueError):
        seen = int(time.time())
    payload = {
        "typ": "pitch_activity",
        "sub": str(subject or "")[:80],
        "t": seen,
        # Signature lifetime. The idle decision uses ``t``, not this field.
        "exp": seen + 24 * 60 * 60,
        "jti": str(jti or "")[:80],
    }
    return _sign_payload(payload, secret)


def expired_cookie_header(cookie_name: str, *, secure: bool) -> str:
    """``Set-Cookie`` that drops a previously issued cookie. No new value."""
    name = str(cookie_name or "").strip()
    parts = [
        f"{name}=",
        "Path=/",
        "Max-Age=0",
        "HttpOnly",
        "SameSite=Lax",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def extract_share_id(query_params: Optional[Mapping[str, Iterable[str]]] = None) -> str:
    """Return the ``share`` query value when present."""
    if not query_params:
        return ""
    raw = query_params.get(SHARE_QUERY_PARAM)
    if isinstance(raw, (list, tuple)):
        return str(raw[0]).strip() if raw else ""
    if raw is not None:
        return str(raw).strip()
    return ""


def is_confidential_path(
    path: str, environ: Optional[Mapping[str, str]] = None
) -> bool:
    """True when ``path`` addresses confidential material.

    Shared CSS/JS assets under a gated prefix are excluded: they carry no
    confidential content of their own and blocking them would break the
    rendering of a page the caller is authorised to read.
    """
    normalized = normalize_request_path(path)
    if not normalized:
        return False
    prefixes, files, api_paths = _confidential_targets(environ)
    # ``normalize_request_path`` has already dropped a trailing slash and dot
    # segments, so ``/api/legal-docs/registry/`` and ``/plan.html/`` are the
    # endpoint and the file they name and stay confidential.
    if normalized in api_paths:
        return True
    if normalized in files:
        return True
    if any(normalized.startswith(prefix) or normalized + "/" == prefix for prefix in prefixes):
        return not is_shared_asset(normalized)
    return False


def session_is_staff(session: Optional[Mapping[str, Any]]) -> bool:
    """True when the session belongs to a role allowed to read the documents."""
    if not session:
        return False
    role = str(session.get("role") or "").strip().lower()
    return role in STAFF_ROLES


def parse_cookies(cookie_header: Optional[str]) -> Dict[str, str]:
    """Parse a ``Cookie`` header into a plain dict (never raises)."""
    if not cookie_header:
        return {}
    try:
        jar = SimpleCookie()
        jar.load(cookie_header)
        return {key: morsel.value for key, morsel in jar.items()}
    except Exception:
        return {}


def token_matches(candidate: Optional[str], token: str, *, hashed: bool) -> bool:
    """Constant-time comparison of a supplied credential against the token."""
    if not token or not candidate:
        return False
    expected = cookie_value_for_token(token) if hashed else token
    return hmac.compare_digest(str(candidate).encode("utf-8"), expected.encode("utf-8"))


@dataclass
class AccessDecision:
    """Outcome of an access evaluation for a confidential path."""

    allowed: bool
    reason: str
    confidential: bool = False
    # Set the access cookie (token was accepted from the query string).
    set_cookie: bool = False
    cookie_value: str = ""
    cookie_name: str = ACCESS_COOKIE_NAME
    # Redirect target that strips the token from the URL.
    redirect_to: Optional[str] = None
    status: int = 200
    warnings: list = field(default_factory=list)
    # Present when the denial page should show the share open-password form.
    share_id: str = ""
    # True when the denied path is a downloadable export (no share-link unlock).
    downloadable: bool = False
    # Opening key bound into the share cookie (share_cookie decisions only).
    share_session_key: str = ""
    # Path the share was minted for (share_cookie decisions only).
    share_path: str = ""

    @property
    def is_staff(self) -> bool:
        return self.reason in ("staff_session", "staff_unlock_cookie")

    @property
    def is_share_viewer(self) -> bool:
        return self.reason == "share_cookie"

    @property
    def requires_redirect(self) -> bool:
        return bool(self.redirect_to)


def evaluate_access(
    path: str,
    *,
    session: Optional[Mapping[str, Any]] = None,
    cookie_header: Optional[str] = None,
    query_params: Optional[Mapping[str, Iterable[str]]] = None,
    environ: Optional[Mapping[str, str]] = None,
    share_active_check: Optional[Any] = None,
) -> AccessDecision:
    """Decide whether a request may read a confidential document.

    ``query_params`` accepts the ``urllib.parse.parse_qs`` shape (``{name:
    [values]}``) as produced by the server's request parsing.

    ``share_active_check`` is an optional ``callable(share_id, path) -> bool``
    used to confirm a share cookie still refers to a non-revoked link. When
    omitted, a structurally valid share cookie alone is accepted (unit tests).
    """
    env = _env(environ)
    if not is_confidential_path(path, env):
        return AccessDecision(allowed=True, reason="not_confidential", confidential=False)

    downloadable = is_downloadable_document(path)
    share_id = extract_share_id(query_params)
    cookies = parse_cookies(cookie_header)

    if session_is_staff(session):
        return AccessDecision(allowed=True, reason="staff_session", confidential=True)

    # The media role reads the deck lab. It does not become staff for the
    # rest of the confidential library.
    if is_investor_deck_scope_path(path):
        role = str((session or {}).get("role") or "").strip().lower()
        if role == "media":
            return AccessDecision(allowed=True, reason="staff_session", confidential=True)

    staff_claims = verify_staff_unlock_cookie(
        cookies.get(STAFF_UNLOCK_COOKIE_NAME), env
    )
    if staff_claims:
        return AccessDecision(allowed=True, reason="staff_unlock_cookie", confidential=True)

    if not downloadable:
        share_claims = verify_share_cookie(
            cookies.get(SHARE_COOKIE_NAME), path, env
        )
        if share_claims:
            sid = str(share_claims.get("sid") or "")
            session_key = str(share_claims.get("sk") or "")
            # A cookie unlocks only the link it was minted for. Opening a
            # different ``?share=`` (the next link an admin just created, or
            # a second recipient) must go through that link's own password
            # and NDA — the previous opening does not carry over.
            active = False
            if not (share_id and share_id != sid):
                active = True
                if callable(share_active_check):
                    try:
                        if session_key:
                            try:
                                active = bool(share_active_check(sid, path, session_key))
                            except TypeError:
                                active = bool(share_active_check(sid, path))
                        else:
                            active = bool(share_active_check(sid, path))
                    except Exception:
                        active = False
            if active:
                return AccessDecision(
                    allowed=True,
                    reason="share_cookie",
                    confidential=True,
                    share_id=sid,
                    share_session_key=session_key,
                    share_path=normalize_request_path(str(share_claims.get("p") or "")),
                )

    token = configured_access_token(env)

    if token:
        if token_matches(cookies.get(ACCESS_COOKIE_NAME), token, hashed=True):
            return AccessDecision(allowed=True, reason="access_cookie", confidential=True)

        supplied = ""
        if query_params:
            raw = query_params.get(ACCESS_QUERY_PARAM)
            if isinstance(raw, (list, tuple)):
                supplied = str(raw[0]) if raw else ""
            elif raw is not None:
                supplied = str(raw)
        if supplied and token_matches(supplied, token, hashed=False):
            return AccessDecision(
                allowed=True,
                reason="access_token_query",
                confidential=True,
                set_cookie=True,
                cookie_value=cookie_value_for_token(token),
                cookie_name=ACCESS_COOKIE_NAME,
                redirect_to=redirect_after_token_exchange(path, query_params),
            )

        if share_id and not downloadable:
            return AccessDecision(
                allowed=False,
                reason="share_password_required",
                confidential=True,
                status=401,
                share_id=share_id,
                downloadable=False,
            )

        return AccessDecision(
            allowed=False,
            reason="token_required",
            confidential=True,
            status=401,
            share_id=share_id,
            downloadable=downloadable,
        )

    # No global token configured.
    if share_id and not downloadable:
        return AccessDecision(
            allowed=False,
            reason="share_password_required",
            confidential=True,
            status=401,
            share_id=share_id,
            downloadable=False,
        )

    if docs_published_publicly(env):
        return AccessDecision(
            allowed=True,
            reason="explicitly_public",
            confidential=True,
            warnings=["PHINS_CONFIDENTIAL_DOCS_PUBLIC=true — confidential documents are served to anyone."],
        )

    if is_production(env):
        # Fail closed for anonymous callers. Admin password unlock and share
        # links remain available through the denial page / unlock APIs.
        return AccessDecision(
            allowed=False,
            reason="not_configured_production",
            confidential=True,
            status=503,
            share_id=share_id,
            downloadable=downloadable,
        )

    return AccessDecision(
        allowed=True,
        reason="non_production_default",
        confidential=True,
    )


def strip_sensitive_query(path: str) -> str:
    """Remove sensitive query parameters from a path, preserving the rest."""
    raw = str(path or "")
    base, sep, query = raw.partition("?")
    if not sep or not query:
        return base or "/"
    kept = []
    for part in query.split("&"):
        if not part:
            continue
        name = part.split("=", 1)[0].strip().lower()
        if name in SENSITIVE_QUERY_PARAMS:
            continue
        kept.append(part)
    return base + ("?" + "&".join(kept) if kept else "")


def redirect_after_token_exchange(
    path: str, query_params: Optional[Mapping[str, Iterable[str]]] = None
) -> str:
    """Build the post-exchange redirect target with the token removed.

    The HTTP handler passes the pathname and the ``parse_qs`` query separately,
    so non-sensitive parameters (document ids, locale flags, ...) arrive in
    ``query_params`` rather than embedded in ``path``. Recombine them onto the
    stripped path so a tokenized deep link keeps its query state across the 302.
    """
    base = strip_sensitive_query(path)
    if not query_params:
        return base
    base_path, _sep, existing = base.partition("?")
    kept = [existing] if existing else []
    present = {
        part.split("=", 1)[0].strip().lower()
        for part in existing.split("&")
        if part
    }
    extra = []
    for name, values in query_params.items():
        key = str(name).strip().lower()
        if key in SENSITIVE_QUERY_PARAMS or key in present:
            continue
        if isinstance(values, (list, tuple)):
            extra.extend((str(name), str(value)) for value in values)
        elif values is not None:
            extra.append((str(name), str(values)))
    if extra:
        kept.append(urlencode(extra))
    query = "&".join(part for part in kept if part)
    return base_path + ("?" + query if query else "")


def redact_sensitive_query(path: str) -> str:
    """Replace sensitive query values with ``REDACTED`` for safe logging."""
    raw = str(path or "")
    base, sep, query = raw.partition("?")
    if not sep or not query:
        return raw
    parts = []
    for part in query.split("&"):
        if not part:
            continue
        name, eq, _value = part.partition("=")
        if name.strip().lower() in SENSITIVE_QUERY_PARAMS and eq:
            parts.append(f"{name}=REDACTED")
        else:
            parts.append(part)
    return base + "?" + "&".join(parts)


def has_sensitive_query(path: str) -> bool:
    """True when the path carries a credential-bearing query parameter."""
    _base, sep, query = str(path or "").partition("?")
    if not sep or not query:
        return False
    for part in query.split("&"):
        name, eq, _value = part.partition("=")
        if eq and name.strip().lower() in SENSITIVE_QUERY_PARAMS:
            return True
    return False


def access_cookie_header(
    cookie_value: str,
    *,
    secure: bool,
    max_age: Optional[int] = None,
    environ: Optional[Mapping[str, str]] = None,
    cookie_name: str = ACCESS_COOKIE_NAME,
) -> str:
    """Build the ``Set-Cookie`` value for an accepted access credential."""
    if max_age is None:
        try:
            max_age = int(
                str(_env(environ).get("PHINS_CONFIDENTIAL_COOKIE_MAX_AGE", "43200")).strip()
                or "43200"
            )
        except ValueError:
            max_age = 43200
    name = str(cookie_name or ACCESS_COOKIE_NAME).strip() or ACCESS_COOKIE_NAME
    # Lax (not Strict): unlock cookies are issued from a fetch() POST on the
    # denial page, then the browser navigates to the document. Lax keeps the
    # cookie available for that same-site follow-up GET across workers/browsers
    # while still blocking cross-site POST misuse.
    parts = [
        f"{name}={cookie_value}",
        "Path=/",
        f"Max-Age={max(60, int(max_age))}",
        "HttpOnly",
        "SameSite=Lax",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def denial_payload(decision: AccessDecision) -> Dict[str, str]:
    """JSON body for a denied confidential request (no content disclosure)."""
    if decision.reason == "not_configured_production":
        return {
            "error": (
                "Staff password unlock is required. Enter an admin-level "
                "username and password below, or open a shared link with its "
                "simple password."
            )
        }
    if decision.reason == "share_password_required":
        return {"error": "Share-link password required for this document."}
    if decision.downloadable:
        return {
            "error": (
                "Access required for this downloaded document. "
                "Use a staff account or the configured open password."
            )
        }
    return {"error": "Access token required for confidential documents."}


def _nda_share_block(
    *,
    nda: Mapping[str, Any],
    share: Mapping[str, Any],
    effective_share: str,
    target_path: str,
) -> str:
    """The conditional-NDA unlock panel (signature + password)."""
    labels = dict(nda.get("labels") or {})
    hours = max(1, int(round(int(share.get("access_window_seconds") or 10800) / 3600)))
    idle = max(1, int(round(int(share.get("idle_timeout_seconds") or 1800) / 60)))
    window_note = str(labels.get("window_note") or "").format(hours=hours, idle=idle)
    clauses = "".join(
        f"<li><strong>{_html_escape(c.get('heading'))}.</strong> {_html_escape(c.get('body'))}</li>"
        for c in (nda.get("clauses") or [])
    )
    addressed = _html_escape(nda.get("addressed_to") or share.get("label") or "")
    instance = str(nda.get("doc_instance_id") or share.get("nda_doc_instance_id") or "")
    instance_meta = (
        f' · <span class="gate-nda__instance" data-platform-document="{_html_escape(nda.get("platform_document") or "/legal/nda.html")}">'
        f"{_html_escape(instance)}</span>"
        if instance else ""
    )
    return f"""
<section class="gate-panel gate-panel--primary gate-nda" aria-labelledby="share-unlock-title">
  <div class="gate-panel__eyebrow">{_html_escape(nda.get("document"))}</div>
  <h2 id="share-unlock-title">{_html_escape(nda.get("title"))}</h2>
  <p class="gate-panel__copy">{_html_escape(nda.get("subtitle"))}</p>
  <p class="gate-nda__addressee"><span>{_html_escape(nda.get("addressed_to_label"))}:</span> <strong>{addressed}</strong></p>
  <div class="gate-nda__text" id="nda-text" tabindex="0">
    <p>{_html_escape(nda.get("intro"))}</p>
    <ol>{clauses}</ol>
    <p class="gate-nda__meta">{_html_escape(labels.get("version"))} {_html_escape(nda.get("version"))}{instance_meta} · {_html_escape(labels.get("checksum"))} <code>{_html_escape(str(nda.get("sha256") or "")[:16])}…</code></p>
  </div>
  <p class="gate-nda__window">{_html_escape(window_note)}</p>
  <form id="share-unlock-form" class="gate-form" autocomplete="on" data-nda="1">
    <input type="hidden" name="share_id" value="{_html_escape(effective_share)}">
    <input type="hidden" name="path" value="{_html_escape(target_path)}">
    <input type="hidden" name="nda_version" value="{_html_escape(nda.get("version"))}">
    <input type="hidden" name="nda_sha256" value="{_html_escape(nda.get("sha256"))}">
    <label class="gate-field">{_html_escape(labels.get("full_name"))}
      <input type="text" name="signer_name" required minlength="2" maxlength="120"
             autocomplete="name" placeholder="{_html_escape(labels.get("typed_signature"))}">
    </label>
    <div class="gate-field">
      <span>{_html_escape(labels.get("draw_signature"))}</span>
      <div class="gate-sign">
        <canvas id="nda-signature" width="520" height="150" aria-label="{_html_escape(labels.get("draw_signature"))}"></canvas>
        <button type="button" class="gate-sign__clear" id="nda-signature-clear">{_html_escape(labels.get("clear"))}</button>
      </div>
    </div>
    <label class="gate-check">
      <input type="checkbox" name="nda_accepted" value="1" required>
      <span>{_html_escape(nda.get("acknowledgement"))}</span>
    </label>
    <label class="gate-field">{_html_escape(labels.get("password"))}
      <input type="password" name="password" required minlength="4"
             autocomplete="current-password" placeholder="••••••••">
    </label>
    <button type="submit" class="gate-btn">{_html_escape(labels.get("submit"))}</button>
    <p id="share-unlock-msg" class="gate-msg" role="status" aria-live="polite"></p>
  </form>
</section>
"""


def denial_html(
    decision: AccessDecision,
    *,
    path: str = "",
    share_id: str = "",
    nda: Optional[Mapping[str, Any]] = None,
    share: Optional[Mapping[str, Any]] = None,
    preview_origin: str = "",
    preview_page_url: str = "",
    notice: str = "",
) -> str:
    """Branded HTML denial page with admin / share unlock forms.

    Visual language matches the portal login surface (navy gradient, gold
    accent, PHINS emblem). Form ids and unlock endpoints are unchanged so
    access integrity stays identical. When ``nda`` (see
    ``services.business_plan_nda.nda_document``) is given for a share, the
    share panel becomes the conditional-NDA signature form.
    """
    message = denial_payload(decision)["error"]
    effective_share = (share_id or decision.share_id or "").strip()
    target_path = normalize_request_path(path) or "/"
    show_share = bool(effective_share) and not decision.downloadable
    show_nda = bool(show_share and nda)
    page_lang = str((nda or {}).get("lang") or "en")
    page_dir = "rtl" if (nda or {}).get("rtl") else "ltr"

    if decision.reason == "not_configured_production":
        lead = "This document is confidential."
        detail = (
            "Enter your staff username and password to unlock this browser. "
            "Shared-link recipients should open the link they were given and "
            "use its simple open password."
        )
    elif decision.downloadable:
        lead = "This download is confidential."
        detail = (
            "PDF and export files are not unlocked by share links. "
            "Use a staff password or the deployment open password."
        )
    elif show_nda:
        lead = str(nda.get("subtitle") or "You have a shared confidential link.")
        detail = str(nda.get("intro") or "")
    elif show_share:
        lead = "You have a shared confidential link."
        detail = "Enter the open password you were given to continue."
    else:
        lead = "This document is confidential."
        detail = message

    has_open_token = bool(configured_access_token())
    open_token_hint = (
        " A deployment open password is also accepted (username may be left as admin)."
        if has_open_token
        else ""
    )

    share_block = ""
    if show_nda:
        share_block = _nda_share_block(
            nda=nda,
            share=share or {},
            effective_share=effective_share,
            target_path=target_path,
        )
    elif show_share:
        share_block = f"""
<section class="gate-panel gate-panel--primary" aria-labelledby="share-unlock-title">
  <div class="gate-panel__eyebrow">Shared link</div>
  <h2 id="share-unlock-title">Open shared link</h2>
  <p class="gate-panel__copy">Enter the simple password you were given for this link.</p>
  <form id="share-unlock-form" class="gate-form" autocomplete="on">
    <input type="hidden" name="share_id" value="{_html_escape(effective_share)}">
    <input type="hidden" name="path" value="{_html_escape(target_path)}">
    <label class="gate-field">Link password
      <input type="password" name="password" required minlength="4"
             autocomplete="current-password" placeholder="••••••••">
    </label>
    <button type="submit" class="gate-btn">Open document</button>
    <p id="share-unlock-msg" class="gate-msg" role="status" aria-live="polite"></p>
  </form>
</section>
"""

    admin_block = f"""
<section class="gate-panel{' gate-panel--secondary' if show_share else ' gate-panel--primary'}" aria-labelledby="admin-unlock-title">
  <div class="gate-panel__eyebrow">Staff access</div>
  <h2 id="admin-unlock-title">Staff / admin unlock</h2>
  <p class="gate-panel__copy">Enter an admin-level staff password to authorise this browser for confidential documents.{open_token_hint}</p>
  <form id="admin-unlock-form" class="gate-form" autocomplete="on">
    <input type="hidden" name="next" value="{_html_escape(target_path)}">
    <label class="gate-field">Username
      <input type="text" name="username" required autocomplete="username"
             value="admin" placeholder="admin">
    </label>
    <label class="gate-field">Password
      <input type="password" name="password" required minlength="4"
             autocomplete="current-password" placeholder="••••••••" autofocus>
    </label>
    <button type="submit" class="gate-btn{' gate-btn--ghost' if show_share else ''}">Unlock access</button>
    <p id="admin-unlock-msg" class="gate-msg" role="status" aria-live="polite"></p>
  </form>
</section>
"""

    styles = """
<style>
  :root {
    --gate-navy: #060d1f;
    --gate-ink: #0d2a5c;
    --gate-muted: #5a6b85;
    --gate-line: #dde7f5;
    --gate-gold: #e3bf6f;
    --gate-gold-hi: #f7e2a0;
    --gate-gold-lo: #b8893b;
    --gate-card: rgba(249, 251, 255, 0.97);
    --gate-field: #f8fbff;
    --gate-danger: #b42318;
    --gate-ok: #0f766e;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; min-height: 100%; }
  body {
    font-family: 'Inter', system-ui, -apple-system, sans-serif;
    color: var(--gate-ink);
    background: var(--gate-navy);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 28px 16px 40px;
    position: relative;
    overflow-x: hidden;
  }
  .gate-backdrop {
    position: fixed;
    inset: 0;
    z-index: 0;
    pointer-events: none;
    background:
      radial-gradient(1000px 600px at 80% -10%, rgba(21, 68, 155, 0.55), transparent 60%),
      radial-gradient(800px 520px at 8% 110%, rgba(11, 92, 130, 0.4), transparent 60%),
      radial-gradient(600px 400px at 50% 45%, rgba(30, 82, 170, 0.22), transparent 65%),
      linear-gradient(165deg, #081428 0%, #060d1f 45%, #0a1834 100%);
  }
  .gate-backdrop::before {
    content: '';
    position: absolute;
    inset: 0;
    background-image:
      linear-gradient(rgba(127, 178, 255, 0.05) 1px, transparent 1px),
      linear-gradient(90deg, rgba(127, 178, 255, 0.05) 1px, transparent 1px);
    background-size: 72px 72px;
    mask-image: radial-gradient(900px 620px at 50% 40%, rgba(0,0,0,0.85), transparent 78%);
    -webkit-mask-image: radial-gradient(900px 620px at 50% 40%, rgba(0,0,0,0.85), transparent 78%);
    animation: gate-grid-drift 28s linear infinite;
  }
  @keyframes gate-grid-drift {
    from { transform: translate3d(0, 0, 0); }
    to { transform: translate3d(-36px, -36px, 0); }
  }
  .gate-shell {
    width: min(100%, 460px);
    position: relative;
    z-index: 1;
    animation: gate-rise 0.7s cubic-bezier(.22, 1, .36, 1) both;
  }
  @keyframes gate-rise {
    from { opacity: 0; transform: translateY(18px) scale(0.985); }
    to { opacity: 1; transform: none; }
  }
  .gate-card {
    background: var(--gate-card);
    border-radius: 22px;
    padding: 40px 36px 28px;
    box-shadow: 0 30px 80px rgba(2, 8, 23, 0.65), 0 0 0 1px rgba(127, 178, 255, 0.22);
    border-top: 3px solid var(--gate-gold);
  }
  .gate-brand {
    text-align: center;
    margin-bottom: 22px;
  }
  .gate-brand a {
    display: inline-block;
    text-decoration: none;
  }
  .gate-brand img {
    width: 78px;
    height: 78px;
    display: block;
    margin: 0 auto 14px;
    filter: drop-shadow(0 8px 24px rgba(18, 63, 130, 0.35));
    animation: gate-logo-in 0.9s cubic-bezier(.22, 1, .36, 1) 0.08s both;
  }
  @keyframes gate-logo-in {
    from { opacity: 0; transform: translateY(-10px) scale(0.92); }
    to { opacity: 1; transform: none; }
  }
  .gate-wordmark {
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 700;
    font-size: 1.65rem;
    letter-spacing: 0.14em;
    color: var(--gate-ink);
    margin: 0 0 6px;
  }
  .gate-title {
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 600;
    font-size: 1.15rem;
    letter-spacing: 0.02em;
    margin: 0 0 8px;
    color: var(--gate-ink);
  }
  .gate-lead {
    margin: 0;
    color: var(--gate-muted);
    font-size: 0.95rem;
    line-height: 1.45;
  }
  .gate-detail {
    margin: 14px 0 0;
    padding: 12px 14px;
    border-radius: 12px;
    background: #eef4fc;
    border: 1px solid var(--gate-line);
    color: #334155;
    font-size: 0.88rem;
    line-height: 1.45;
  }
  .gate-panel {
    margin-top: 18px;
    padding: 16px 16px 14px;
    border-radius: 14px;
    border: 1px solid var(--gate-line);
    background: linear-gradient(180deg, #ffffff 0%, #f8fbff 100%);
  }
  .gate-panel--primary {
    border-color: rgba(201, 162, 75, 0.45);
    box-shadow: 0 0 0 3px rgba(227, 191, 111, 0.12);
  }
  .gate-panel--secondary { opacity: 0.98; }
  .gate-panel__eyebrow {
    font-size: 0.72rem;
    font-weight: 700;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: var(--gate-gold-lo);
    margin-bottom: 6px;
  }
  .gate-panel h2 {
    font-family: 'Space Grotesk', sans-serif;
    font-size: 1.05rem;
    font-weight: 600;
    margin: 0 0 6px;
    color: var(--gate-ink);
  }
  .gate-panel__copy {
    margin: 0 0 12px;
    color: var(--gate-muted);
    font-size: 0.88rem;
    line-height: 1.4;
  }
  .gate-form { display: grid; gap: 12px; }
  .gate-field {
    display: grid;
    gap: 6px;
    font-size: 0.9rem;
    font-weight: 600;
    color: var(--gate-ink);
  }
  .gate-field input {
    width: 100%;
    padding: 12px 14px;
    border: 2px solid var(--gate-line);
    border-radius: 10px;
    font-size: 1rem;
    font-family: inherit;
    background: var(--gate-field);
    color: var(--gate-ink);
    transition: border-color 0.25s, box-shadow 0.25s, background 0.25s;
  }
  .gate-field input:focus {
    outline: none;
    border-color: var(--gate-gold);
    box-shadow: 0 0 0 4px rgba(201, 162, 75, 0.14);
    background: #fff;
  }
  .gate-btn {
    width: 100%;
    padding: 14px 16px;
    border: none;
    border-radius: 999px;
    cursor: pointer;
    font-family: 'Space Grotesk', sans-serif;
    font-size: 0.95rem;
    font-weight: 600;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: #071022;
    background: linear-gradient(135deg, var(--gate-gold-hi) 0%, var(--gate-gold) 100%);
    box-shadow: 0 0 0 1px rgba(184, 137, 59, 0.35), 0 8px 26px rgba(227, 191, 111, 0.35);
    transition: transform 0.25s, box-shadow 0.25s;
  }
  .gate-btn:hover {
    transform: translateY(-2px);
    box-shadow: 0 0 0 1px rgba(184, 137, 59, 0.55), 0 12px 34px rgba(227, 191, 111, 0.5);
  }
  .gate-btn:active { transform: translateY(0); }
  .gate-btn--ghost {
    background: #fff;
    color: var(--gate-ink);
    border: 1.5px solid var(--gate-line);
    box-shadow: none;
    letter-spacing: 0.04em;
  }
  .gate-btn--ghost:hover {
    border-color: #b7c9e6;
    box-shadow: 0 6px 18px rgba(13, 42, 92, 0.08);
  }
  .gate-msg {
    min-height: 1.2em;
    margin: 0;
    font-size: 0.85rem;
    font-weight: 600;
    color: var(--gate-danger);
  }
  .gate-msg.is-ok { color: var(--gate-ok); }
  .gate-shell.gate-shell--wide { width: min(100%, 640px); }
  .gate-nda__addressee { margin: 0 0 10px; font-size: 0.92rem; color: var(--gate-ink); }
  .gate-nda__addressee span { color: var(--gate-muted); }
  .gate-nda__text {
    max-height: 260px; overflow: auto; padding: 12px 14px; border-radius: 10px;
    border: 1px solid var(--gate-line); background: #fff; font-size: 0.84rem;
    line-height: 1.5; color: #1f2a44;
  }
  .gate-nda__text ol { padding-inline-start: 1.2em; margin: 8px 0; }
  .gate-nda__text li { margin: 0 0 6px; }
  .gate-nda__text p { margin: 0 0 6px; }
  .gate-nda__meta { color: var(--gate-muted); font-size: 0.76rem; }
  .gate-nda__window { margin: 10px 0 4px; font-size: 0.82rem; color: var(--gate-muted); }
  .gate-sign { position: relative; border: 2px dashed var(--gate-line); border-radius: 10px; background: #fff; }
  .gate-sign canvas { display: block; width: 100%; height: 150px; touch-action: none; cursor: crosshair; }
  .gate-sign__clear {
    position: absolute; top: 6px; inset-inline-end: 6px; border: 1px solid var(--gate-line);
    background: #f8fbff; color: var(--gate-muted); border-radius: 999px; font-size: 0.72rem;
    padding: 3px 10px; cursor: pointer; font-family: inherit;
  }
  .gate-check { display: flex; gap: 10px; align-items: flex-start; font-size: 0.86rem; color: var(--gate-ink); }
  .gate-check input { margin-top: 3px; width: 18px; height: 18px; accent-color: var(--gate-gold-lo); }
  html[dir="rtl"] body { font-family: 'Heebo', 'Inter', system-ui, sans-serif; }
  html[dir="rtl"] .gate-nda__text { text-align: right; }
  .gate-footnote {
    margin: 18px 0 0;
    color: var(--gate-muted);
    font-size: 0.82rem;
    line-height: 1.45;
    text-align: center;
  }
  .gate-foot {
    margin-top: 18px;
    text-align: center;
    color: rgba(199, 214, 240, 0.72);
    font-size: 0.78rem;
    letter-spacing: 0.04em;
    animation: gate-rise 0.8s cubic-bezier(.22, 1, .36, 1) 0.15s both;
  }
  .gate-foot a {
    color: var(--gate-gold-hi);
    text-decoration: none;
  }
  .gate-foot a:hover { text-decoration: underline; }
  @media (max-width: 480px) {
    .gate-card { padding: 32px 22px 22px; border-radius: 18px; }
    .gate-brand img { width: 68px; height: 68px; }
    .gate-wordmark { font-size: 1.4rem; }
  }
  @media (prefers-reduced-motion: reduce) {
    .gate-shell, .gate-brand img, .gate-foot, .gate-backdrop::before {
      animation: none !important;
    }
  }
</style>
"""

    script = """
<script>
(function () {
  function postJson(url, body) {
    return fetch(url, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      credentials: "same-origin",
      body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().then(function (data) {
        return {ok: r.ok, status: r.status, data: data || {}};
      }).catch(function () {
        return {ok: r.ok, status: r.status, data: {error: "Unexpected response"}};
      });
    });
  }

  function setMsg(el, text, ok) {
    if (!el) return;
    el.textContent = text || "";
    el.classList.toggle("is-ok", !!ok);
  }

  var adminForm = document.getElementById("admin-unlock-form");
  if (adminForm) {
    adminForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var msg = document.getElementById("admin-unlock-msg");
      var btn = adminForm.querySelector('button[type="submit"]');
      setMsg(msg, "Checking…", true);
      if (btn) btn.disabled = true;
      var fd = new FormData(adminForm);
      postJson("/api/confidential/admin-unlock", {
        username: fd.get("username"),
        password: fd.get("password"),
        next: fd.get("next")
      }).then(function (res) {
        if (!res.ok) {
          setMsg(msg, (res.data && res.data.error) || "Unlock failed", false);
          if (btn) btn.disabled = false;
          return;
        }
        if (res.data && res.data.token) {
          try { localStorage.setItem("phins_auth_token", res.data.token); } catch (e) {}
        }
        setMsg(msg, "Access granted — opening…", true);
        var next = (res.data && res.data.redirect_to) || fd.get("next") || "/";
        window.location.replace(next);
      }).catch(function () {
        setMsg(msg, "Network error — try again", false);
        if (btn) btn.disabled = false;
      });
    });
  }

  // Drawn signature pad for conditional-NDA links (optional; the typed full
  // name is the binding signature, the drawing is kept as a PNG digest).
  var pad = document.getElementById("nda-signature");
  var padDrawn = false;
  if (pad && pad.getContext) {
    var ctx = pad.getContext("2d");
    var drawing = false;
    function pos(ev) {
      var r = pad.getBoundingClientRect();
      return { x: (ev.clientX - r.left) * (pad.width / r.width), y: (ev.clientY - r.top) * (pad.height / r.height) };
    }
    ctx.lineWidth = 2.2; ctx.lineCap = "round"; ctx.lineJoin = "round"; ctx.strokeStyle = "#0d2a5c";
    pad.addEventListener("pointerdown", function (ev) { drawing = true; var p = pos(ev); ctx.beginPath(); ctx.moveTo(p.x, p.y); pad.setPointerCapture(ev.pointerId); });
    pad.addEventListener("pointermove", function (ev) { if (!drawing) return; var p = pos(ev); ctx.lineTo(p.x, p.y); ctx.stroke(); padDrawn = true; });
    function stop() { drawing = false; }
    pad.addEventListener("pointerup", stop); pad.addEventListener("pointercancel", stop); pad.addEventListener("pointerleave", stop);
    var clearBtn = document.getElementById("nda-signature-clear");
    if (clearBtn) clearBtn.addEventListener("click", function () { ctx.clearRect(0, 0, pad.width, pad.height); padDrawn = false; });
  }

  var shareForm = document.getElementById("share-unlock-form");
  if (shareForm) {
    shareForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var msg = document.getElementById("share-unlock-msg");
      var btn = shareForm.querySelector('button[type="submit"]');
      setMsg(msg, "Checking…", true);
      if (btn) btn.disabled = true;
      var fd = new FormData(shareForm);
      var body = {
        share_id: fd.get("share_id"),
        password: fd.get("password"),
        path: fd.get("path")
      };
      if (shareForm.getAttribute("data-nda") === "1") {
        body.nda_accepted = fd.get("nda_accepted") === "1";
        body.signer_name = fd.get("signer_name") || "";
        body.nda_version = fd.get("nda_version") || "";
        body.nda_sha256 = fd.get("nda_sha256") || "";
        if (pad && padDrawn) { try { body.signature_png = pad.toDataURL("image/png"); } catch (e) {} }
      }
      postJson("/api/confidential/share-unlock", body).then(function (res) {
        if (!res.ok) {
          setMsg(msg, (res.data && res.data.error) || "Unlock failed", false);
          if (btn) btn.disabled = false;
          return;
        }
        setMsg(msg, "Access granted — opening…", true);
        var next = (res.data && res.data.redirect_to) || fd.get("path") || "/";
        window.location.replace(next);
      }).catch(function () {
        setMsg(msg, "Network error — try again", false);
        if (btn) btn.disabled = false;
      });
    });
  }
})();
</script>
"""

    # Share form first when the visitor arrived via a share link — primary path.
    panels = f"{share_block}{admin_block}" if show_share else f"{admin_block}"

    fonts = "family=Inter:wght@400;500;600&family=Space+Grotesk:wght@500;600;700"
    if page_dir == "rtl":
        fonts += "&family=Heebo:wght@400;500;600"
    preview_tags = ""
    try:
        from services.link_preview import open_graph_markup
        preview_tags = open_graph_markup(
            path=target_path,
            origin=preview_origin,
            page_url=preview_page_url,
        )
    except Exception:
        preview_tags = ""
    capture_guard = ""
    if show_nda:
        try:
            from services.document_capture_guard import markup as capture_markup
            who = str((share or {}).get("label") or effective_share or "PHINS confidential")
            capture_guard = capture_markup(who)
        except Exception:
            capture_guard = ""
    return f"""<!DOCTYPE html>
<html lang="{_html_escape(page_lang)}" dir="{page_dir}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex,nofollow">
  <meta name="theme-color" content="#060d1f">
  {preview_tags}
  <title>Access restricted · PHINS</title>
  <link rel="icon" type="image/svg+xml" href="/phins-logo.svg">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?{fonts}&display=swap" rel="stylesheet">
  {styles}
</head>
<body>
  <div class="gate-backdrop" aria-hidden="true"></div>
  <div class="gate-shell{' gate-shell--wide' if show_nda else ''}">
    <main class="gate-card">
      <header class="gate-brand">
        <a href="/" title="PHINS home">
          <img src="/phins-logo.svg" width="78" height="78" alt="PHINS emblem">
        </a>
        <p class="gate-wordmark">PHINS</p>
        <h1 class="gate-title">Access restricted</h1>
        {f'<p class="gate-lead">{_html_escape(notice)}</p>' if str(notice or '').strip() else ''}
        <p class="gate-lead">{_html_escape(lead)}</p>
      </header>
      <p class="gate-detail">{_html_escape(detail)}</p>
      {panels}
      <p class="gate-footnote">If you were given a shared document link, open it with the link password. Staff can unlock with an admin-level password. Downloaded exports are excluded from share links.</p>
    </main>
    <p class="gate-foot"><a href="/">phins.ai</a> · Confidential workspace</p>
  </div>
  {script}
  {capture_guard}
</body>
</html>
"""


def _html_escape(value: str) -> str:
    return (
        str(value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def startup_warnings(environ: Optional[Mapping[str, str]] = None) -> list:
    """Operator-facing warnings about the confidential-document configuration."""
    env = _env(environ)
    warnings: list = []
    token = configured_access_token(env)
    if docs_published_publicly(env):
        warnings.append(
            "PHINS_CONFIDENTIAL_DOCS_PUBLIC=true — investor/corporate documents "
            "under /internal/ and /legal/ are served to anyone. Unset it to "
            "restore the access gate."
        )
    elif not token:
        if is_production(env):
            warnings.append(
                "PHINS_CONFIDENTIAL_ACCESS_TOKEN is not set — anonymous access to "
                "confidential documents is DENIED in production. Admins can still "
                "unlock with a staff password; recipients can use single/multi-use "
                "share links. Set the token for a global open password."
            )
        else:
            warnings.append(
                "PHINS_CONFIDENTIAL_ACCESS_TOKEN is not set — confidential "
                "documents are open on this non-production deployment."
            )
    elif len(token) < 24:
        warnings.append(
            "PHINS_CONFIDENTIAL_ACCESS_TOKEN is shorter than 24 characters; "
            "use a long random value (e.g. `openssl rand -hex 32`)."
        )
    if is_production(env) and not signing_secret(env):
        warnings.append(
            "No signing secret available for confidential staff/share cookies "
            "(set SESSION_SECRET_KEY or PHINS_ENCRYPTION_KEY)."
        )
    return warnings
