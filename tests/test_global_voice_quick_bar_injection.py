import json
import os
import subprocess
from pathlib import Path
from urllib.request import urlopen

UI_CLARITY = Path(__file__).resolve().parents[1] / "web_portal" / "static" / "ui-clarity.js"


def _js_function(content: str, signature: str) -> str:
    start = content.index(signature)
    depth = 0
    for position in range(content.index("{", start), len(content)):
        depth += {"{": 1, "}": -1}.get(content[position], 0)
        if depth == 0:
            return content[start:position + 1]
    raise AssertionError(f"{signature} is not closed")


def _fetch(path: str) -> str:
    base = os.environ.get("TEST_BASE_URL", "http://localhost:8000")
    with urlopen(f"{base}{path}") as resp:
        return resp.read().decode("utf-8")


def test_ui_clarity_script_injected_on_customer_dashboard_html():
    content = _fetch("/dashboard.html")
    assert '<script src="/ui-clarity.js"></script>' in content
    assert content.count('<script src="/ui-clarity.js"></script>') == 1


def test_ui_clarity_script_injected_on_login_html():
    content = _fetch("/login.html")
    assert '<script src="/ui-clarity.js"></script>' in content
    assert content.count('<script src="/ui-clarity.js"></script>') == 1


def test_supplier_portal_supports_query_param_tab_activation():
    # ?tab=<offers|orders|settlements|profile> deep links (used by the voice
    # quick bar) activate the matching tab on load and fall back to "offers".
    content = _fetch("/supplier-portal.html")
    assert "function selectSupplierPortalTab(tabId)" in content
    assert "function getSupplierPortalRequestedTab()" in content
    assert "new URLSearchParams(window.location.search || '')" in content
    assert "params.get('tab')" in content
    assert "allowedTabs.has(normalized) ? normalized : 'offers'" in content
    assert "selectSupplierPortalTab(getSupplierPortalRequestedTab());" in content
    # clicking a tab keeps the URL shareable
    assert "url.searchParams.set('tab', targetTab);" in content


def test_ui_clarity_asset_contains_floating_voice_quick_actions_bootstrap():
    content = _fetch("/ui-clarity.js")
    assert 'const FLOATING_BAR_ID = "phins-vqa-bar";' in content
    assert 'Voice Quick Actions' in content
    assert "startFloatingVoiceInput" in content
    assert "dispatchFloatingQuery" in content


def test_ui_clarity_asset_contains_admin_hierarchy_voice_actions():
    content = _fetch("/ui-clarity.js")
    assert "Admin AI Mic" in content
    assert "PHINS admin AI Assistant" not in content
    assert "Admin AI Mic ready." in content
    assert "run_actuary_portfolio_simulation" in content
    assert "open actuary dashboard" in content
    assert "/underwriter-dashboard.html" in content
    assert "/claims-adjuster-dashboard.html" in content
    assert "/accountant-dashboard.html" in content
    assert "/actuary-dashboard.html" in content
    assert "/admin-media.html" in content
    assert "/admin-foundations.html" in content
    assert "/risk-reports-dashboard" in content
    assert 'id: "admin_logout"' in content
    assert "Logout now?" in content


def test_admin_dashboard_voice_button_starts_disabled_until_session_validates():
    content = _fetch("/admin.html")
    assert 'id="admin-ai-voice-btn"' in content
    assert "Voice input available after login validation" in content
    assert "disabled" in content
    assert "voiceBtn.disabled = false;" in content
    assert "if (voiceBtn && voiceBtn.disabled)" in content


def test_ui_clarity_asset_contains_supplier_voice_actions_and_hierarchy():
    content = _fetch("/ui-clarity.js")
    assert 'return "supplier";' in content
    assert "Supplier Voice Quick Actions" in content
    assert 'id: "supplier_orders"' in content
    assert 'id: "supplier_settlements"' in content
    assert 'id: "supplier_offers"' in content
    assert 'id: "supplier_profile"' in content
    assert 'id: "supplier_new_offer"' in content
    assert 'id: "supplier_logout"' in content
    assert "/supplier-portal.html" in content
    # supplier actions deep-link to portal tabs via buildSupplierPortalUrl
    assert "function buildSupplierPortalUrl(tabId)" in content
    assert "`/supplier-portal.html?tab=${encodeURIComponent(safeTab)}`" in content
    for tab in ("orders", "settlements", "offers", "profile"):
        assert f'buildSupplierPortalUrl("{tab}")' in content, tab
    assert "Opening supplier offer form." in content
    assert "Refreshing supplier dashboard." in content
    assert "Refreshing supplier settlements." in content
    assert "Refreshing supplier orders." in content
    assert "Refreshing supplier offers." in content
    assert "supplier dispute" in content
    assert "supplier refund" in content
    # "supplier settlement status" is routed by the substring intents
    # "supplier settlement" / "settlement status" (both open the settlements tab)
    assert 'q.includes("supplier settlement")' in content
    assert 'q.includes("settlement status")' in content


def test_ui_clarity_asset_requires_authenticated_session_before_render():
    content = _fetch("/ui-clarity.js")
    assert "async function resolveFloatingAuth()" in content
    assert "if (!token) {" in content
    assert "const response = await fetch(\"/api/session/validate\"" in content
    assert "floatingAuthAllowed = [\"customer\", \"supplier\"].includes(role) || isAdminRole(role);" in content
    assert "if (authAllowed) {" in content
    assert "removeFloatingBar();" in content
    assert "ensureFloatingBar();" in content


def test_ui_clarity_suppresses_floating_bar_on_public_pages():
    content = _fetch("/ui-clarity.js")
    assert "function isPublicPage(pathname)" in content
    assert '"/index.html"' in content
    assert '"/login.html"' in content
    assert "const onPublicPage = isPublicPage(window.location.pathname);" in content
    assert "onPublicPage ? false : await resolveFloatingAuth();" in content


def test_customer_dashboard_voice_button_starts_disabled_until_session_validates():
    content = _fetch("/dashboard.html")
    assert 'id="voice-btn"' in content
    assert "Voice input available after login validation" in content
    assert "voiceBtn.disabled = false;" in content
    assert "voiceBtn.disabled = true;" in content


def test_ui_clarity_observer_avoids_floating_self_render_loop():
    content = _fetch("/ui-clarity.js")
    assert "if (actionsNode.dataset.context === context)" in content
    assert "actionsNode.dataset.context = context;" in content
    assert "targetElement && targetElement.closest && targetElement.closest(`#${FLOATING_BAR_ID}`)" in content
    assert "node.closest && node.closest(`#${FLOATING_BAR_ID}`)" in content
    assert "characterData: true" not in content


def test_voice_bar_docks_in_the_header_only_on_a_page_that_asks_for_it():
    content = UI_CLARITY.read_text(encoding="utf-8")
    script = "\n".join((
        _js_function(content, "function headerDockForVoiceBar("),
        _js_function(content, "function placeVoiceBar("),
        """
        function scene({ optIn, position, hasNav = true, hasLogout = true }) {
          const moves = [];
          const header = { position };
          const logout = { name: 'logout' };
          const nav = {
            name: 'nav',
            closest: () => header,
            querySelector: () => (hasLogout ? logout : null),
            insertBefore: (node, before) => { node.parentElement = nav; node.nextElementSibling = before; moves.push('before-logout'); },
            appendChild: (node) => { node.parentElement = nav; node.nextElementSibling = null; moves.push('end-of-nav'); },
          };
          logout.parentElement = nav;
          const body = {
            name: 'body',
            getAttribute: (name) => (name === 'data-phins-vqa' ? optIn : null),
            appendChild: (node) => { node.parentElement = body; node.nextElementSibling = null; moves.push('body'); },
          };
          const classes = new Set();
          const container = {
            parentElement: null, nextElementSibling: null,
            classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) },
          };
          global.document = { body, querySelector: () => (hasNav ? nav : null) };
          global.window = { getComputedStyle: (node) => ({ position: node.position }) };
          placeVoiceBar(container);
          placeVoiceBar(container);  // a second pass must not move it again
          return { docked: classes.has('phins-vqa-docked'), parent: container.parentElement.name, moves };
        }
        console.log(JSON.stringify({
          docked: scene({ optIn: 'header', position: 'sticky' }),
          notAsked: scene({ optIn: null, position: 'sticky' }),
          otherValue: scene({ optIn: 'off', position: 'sticky' }),
          staticHeader: scene({ optIn: 'header', position: 'static' }),
          noNav: scene({ optIn: 'header', position: 'sticky', hasNav: false }),
          noLogout: scene({ optIn: 'header', position: 'sticky', hasLogout: false }),
        }));
        """,
    ))
    completed = subprocess.run(["node", "--input-type=module", "-e", script], check=False,
                               capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["docked"] == {"docked": True, "parent": "nav", "moves": ["before-logout"]}
    assert result["noLogout"] == {"docked": True, "parent": "nav", "moves": ["end-of-nav"]}
    for case in ("notAsked", "otherValue", "staticHeader", "noNav"):
        assert result[case] == {"docked": False, "parent": "body", "moves": ["body"]}, case


def test_docked_voice_bar_keeps_its_button_and_hangs_the_panel_under_the_header():
    content = _fetch("/ui-clarity.js")
    assert "placeVoiceBar(container);" in content
    assert "#${FLOATING_BAR_ID}.phins-vqa-docked {" in content
    docked = content[content.index("#${FLOATING_BAR_ID}.phins-vqa-docked {"):content.index("@media (max-width: 768px)")]
    assert "position: static;" in docked
    assert "#${FLOATING_BAR_ID}.phins-vqa-docked.open #${VQA_TOGGLE_ID}" in docked
    assert "top: calc(100% + 8px);" in docked
    # one press opens, the next closes; the floating bar hides its button while open
    assert 'setOpen(!container.classList.contains("open"))' in content
    assert 'data-phins-vqa="header"' in _fetch("/vault-report.html")
    assert "data-phins-vqa" not in _fetch("/dashboard.html")
