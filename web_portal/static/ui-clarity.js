(() => {
  // Same-origin PDF and Markdown opens keep a Go back / Close bar.
  if (typeof document !== "undefined" && !document.querySelector('script[src="/phins-doc-open.js"]')) {
    const openScript = document.createElement("script");
    openScript.src = "/phins-doc-open.js";
    openScript.async = true;
    (document.head || document.documentElement).appendChild(openScript);
  }

  // Every PHINS wordmark carries the copyright mark and "All rights reserved".
  if (typeof document !== "undefined" && !document.querySelector('script[src="/phins-brand-mark.js"]')) {
    const markScript = document.createElement("script");
    markScript.src = "/phins-brand-mark.js";
    markScript.async = true;
    (document.head || document.documentElement).appendChild(markScript);
  }

  // ── Defensive auth-fetch shim ───────────────────────────────────────────
  //
  // Several pages (dashboard.html, etc.) issue raw `fetch('/api/...')` calls
  // without explicitly attaching the `Authorization: Bearer <token>` header.
  // Those requests appear in Railway logs as 401/403 storms during normal
  // dashboard loads and break legitimate customer flows.
  //
  // Rather than chase every call site forever, we wrap window.fetch so that
  // any same-origin request to `/api/*` automatically gets the Authorization
  // header attached when the caller did not provide one. We touch nothing
  // else: third-party URLs, pages without a stored token, and callers who
  // already supply an Authorization header are passed through untouched.
  try {
    if (typeof window !== "undefined" && window.fetch && !window.__phinsAuthFetchInstalled) {
      const originalFetch = window.fetch.bind(window);
      const isApiPath = (url) => {
        if (!url) return false;
        if (typeof url !== "string") {
          try {
            url = url.url || String(url);
          } catch {
            return false;
          }
        }
        if (url.startsWith("/api/")) return true;
        try {
          const parsed = new URL(url, window.location.origin);
          return parsed.origin === window.location.origin && parsed.pathname.startsWith("/api/");
        } catch {
          return false;
        }
      };
      const readToken = () => {
        try {
          const fromLocal = window.localStorage && window.localStorage.getItem("phins_token");
          if (fromLocal) return fromLocal;
          const fromSession = window.sessionStorage && window.sessionStorage.getItem("phins_token");
          if (fromSession) return fromSession;
        } catch {
          // localStorage may be blocked (private mode); fall through.
        }
        return null;
      };
      const hasAuth = (headers) => {
        if (!headers) return false;
        if (headers instanceof Headers) return headers.has("Authorization");
        if (Array.isArray(headers)) {
          return headers.some(([k]) => String(k || "").toLowerCase() === "authorization");
        }
        if (typeof headers === "object") {
          return Object.keys(headers).some((k) => k.toLowerCase() === "authorization");
        }
        return false;
      };
      window.fetch = function patchedFetch(input, init) {
        try {
          const url = typeof input === "string" ? input : (input && input.url) || "";
          if (!isApiPath(url)) {
            return originalFetch(input, init);
          }
          const token = readToken();
          if (!token) {
            return originalFetch(input, init);
          }
          const opts = init ? { ...init } : {};
          let headers = opts.headers;
          if (hasAuth(headers) || (input && input.headers && hasAuth(input.headers))) {
            return originalFetch(input, init);
          }
          if (headers instanceof Headers) {
            const cloned = new Headers(headers);
            cloned.set("Authorization", "Bearer " + token);
            opts.headers = cloned;
          } else if (Array.isArray(headers)) {
            opts.headers = headers.concat([["Authorization", "Bearer " + token]]);
          } else {
            opts.headers = { ...(headers || {}), Authorization: "Bearer " + token };
          }
          return originalFetch(input, opts);
        } catch (err) {
          // Never let the shim break a real network call.
          try { console && console.warn && console.warn("[auth-fetch] shim error:", err); } catch {}
          return originalFetch(input, init);
        }
      };
      window.__phinsAuthFetchInstalled = true;
    }
  } catch (_) {
    // Hardening - shim setup must never throw.
  }

  const LEADING_EMOJI_RE = /^\s*(?:[\u{1F1E6}-\u{1F1FF}\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{2300}-\u{23FF}\u{FE0F}\u{200D}])+\s*/u;
  const TARGET_SELECTOR = [
    "nav a",
    ".phins-nav a",
    "button",
    ".btn",
    ".compact-tab",
    ".mini-tab",
    ".pill-tab",
    "[role='tab']",
  ].join(", ");

  const FLOATING_BAR_ID = "phins-vqa-bar";
  const FLOATING_STYLE_ID = "phins-vqa-inline-style";
  const VQA_INPUT_ID = "phins-vqa-input";
  const VQA_STATUS_ID = "phins-vqa-status";
  const VQA_ACTIONS_ID = "phins-vqa-actions";
  const VQA_TOGGLE_ID = "phins-vqa-toggle";
  const VQA_PANEL_ID = "phins-vqa-panel";
  const VQA_VOICE_BTN_ID = "phins-vqa-voice-btn";
  const VQA_PENDING_ACTION_KEY = "phins_vqa_pending_admin_action";
  const VQA_PENDING_ACTION_TTL_MS = 2 * 60 * 1000;

  let floatingRecognition = null;
  let floatingListening = false;
  let floatingAuthResolved = false;
  let floatingAuthAllowed = false;
  let floatingSessionRole = "";

  function cleanLeadingEmoji(element) {
    if (!element) {
      return;
    }

    if (element.closest && element.closest(`#${FLOATING_BAR_ID}`)) {
      return;
    }

    for (const child of element.childNodes) {
      if (child.nodeType !== Node.TEXT_NODE) {
        if (child.nodeType === Node.ELEMENT_NODE && child.tagName === "SPAN") {
          cleanLeadingEmoji(child);
        }
        continue;
      }

      const original = child.textContent || "";
      if (!original.trim()) {
        continue;
      }

      const cleaned = original.replace(LEADING_EMOJI_RE, "");
      if (cleaned !== original && cleaned.trim().length > 0) {
        child.textContent = cleaned.replace(/^\s+/, "");
      }
      break;
    }
  }

  function runCleanup(root = document) {
    const nodes = root.querySelectorAll ? root.querySelectorAll(TARGET_SELECTOR) : [];
    nodes.forEach(cleanLeadingEmoji);
  }

  function getSessionRole() {
    if (floatingSessionRole) {
      return floatingSessionRole;
    }
    try {
      const raw = localStorage.getItem("session");
      if (!raw) return "";
      const parsed = JSON.parse(raw);
      return String(parsed?.role || "").toLowerCase();
    } catch {
      return "";
    }
  }

  function isAdminRole(role) {
    return [
      "admin",
      "underwriter",
      "claims",
      "claims_adjuster",
      "adjuster",
      "accountant",
      "actuary",
    ].includes(role);
  }

  // Documents link only. Voice commands stay on role admin.
  function isDocumentsStaff(role) {
    return [
      "admin",
      "underwriter",
      "claims",
      "claims_adjuster",
      "adjuster",
      "accountant",
      "actuary",
      "compliance",
      "founder",
      "media",
      "manager",
    ].includes(role);
  }

  function canAccessDocuments(role) {
    const r = String(role || "").toLowerCase();
    return isDocumentsStaff(r) || r === "customer";
  }

  function documentsHomeUrl(role) {
    const r = String(role || "").toLowerCase();
    if (isDocumentsStaff(r)) {
      return "/documents.html#archive";
    }
    return "/documents.html#durable-objects";
  }

  function injectDocumentsNavAccess() {
    try {
      if (document.getElementById("phins-documents-nav-link")) return;
      const path = (window.location.pathname || "").toLowerCase();
      if (path.includes("/documents.html") || path.includes("/login") || path === "/" || path.endsWith("/index.html")) {
        return;
      }
      const role = getSessionRole();
      if (!canAccessDocuments(role)) return;
      const nav =
        document.querySelector(".phins-nav") ||
        document.querySelector("nav.phins-nav") ||
        document.querySelector("#mobile-nav");
      if (!nav) return;
      const existing = Array.from(nav.querySelectorAll("a")).find((a) =>
        String(a.getAttribute("href") || "").includes("/documents.html")
      );
      if (existing) {
        existing.id = existing.id || "phins-documents-nav-link";
        return;
      }
      const link = document.createElement("a");
      link.id = "phins-documents-nav-link";
      link.href = documentsHomeUrl(role);
      link.textContent = "Documents";
      link.setAttribute("data-phins-documents-access", "1");
      link.title = isDocumentsStaff(role)
        ? "Platform document archive (process hashtags)"
        : "Your document vault";
      const logout = nav.querySelector(".btn-logout, a[href*='login'], a[href='/']");
      if (logout && logout.parentElement === nav) {
        nav.insertBefore(link, logout);
      } else {
        nav.appendChild(link);
      }
    } catch (_) {
      /* never break host pages */
    }
  }

  function isSupplierRole(role) {
    return role === "supplier";
  }

  function buildSupplierPortalUrl(tabId) {
    const safeTab = String(tabId || "").trim();
    return safeTab ? `/supplier-portal.html?tab=${encodeURIComponent(safeTab)}` : "/supplier-portal.html";
  }

  function isPublicPage(pathname) {
    const p = String(pathname || "").toLowerCase().replace(/\/$/, "");
    return p === "" || p === "/index.html" || p === "/login.html";
  }

  // Every STAFF_PAGES key. A new staff page must be added here or the
  // customer fallback (used only when /api/access/surface throws) misses it.
  var STAFF_PATHS = [
    "/accountant-dashboard.html",
    "/actuary-dashboard.html",
    "/admin-agents.html",
    "/admin-ai-report.html",
    "/admin-desk.html",
    "/admin-foundations.html",
    "/admin-media.html",
    "/admin-portal.html",
    "/admin-supplier-dashboard.html",
    "/admin.html",
    "/agent-portal.html",
    "/chat-process-review.html",
    "/claims-adjuster-dashboard.html",
    "/corporate-legal-dashboard.html",
    "/customer-management.html",
    "/cyber-security.html",
    "/nda-dashboard.html",
    "/pitch-dashboard.html",
    "/regulator-dashboard.html",
    "/risk-dashboard.html",
    "/risk-reports-dashboard.html",
    "/settlement-approval.html",
    "/storyboard-editor.html",
    "/supplier-dashboard.html",
    "/supplier-login.html",
    "/supplier-portal.html",
    "/supplier-register.html",
    "/underwriter-dashboard.html",
    "/unified-workbench.html",
    "/video-agents.html",
  ];

  // Same map as ROLE_HOME. Customer and an unknown role keep the href
  // already in the page, which is the customer home.
  var ROLE_HOME = {
    admin: "/admin.html",
    media: "/admin-media.html",
    manager: "/admin-ai-report.html",
    development: "/admin-desk.html",
    underwriter: "/underwriter-dashboard.html",
    claims: "/claims-adjuster-dashboard.html",
    claims_adjuster: "/claims-adjuster-dashboard.html",
    claims_agent: "/chat-process-review.html",
    claims_manager: "/chat-process-review.html",
    adjuster: "/claims-adjuster-dashboard.html",
    accountant: "/accountant-dashboard.html",
    actuary: "/actuary-dashboard.html",
    compliance: "/admin.html",
    founder: "/admin.html",
    regulator: "/regulator-dashboard.html",
    supplier: "/supplier-portal.html",
    agent: "/agent-portal.html",
    customer: "/dashboard.html",
  };

  function isStaffPath(pathname) {
    var p = String(pathname || "").toLowerCase().split("?")[0].split("#")[0];
    if (p.length > 1 && p.charAt(p.length - 1) === "/") p = p.slice(0, -1);
    return STAFF_PATHS.indexOf(p) !== -1;
  }

  function applyRoleHomeLinks() {
    var role = getSessionRole();
    var staffHome = ROLE_HOME[role];
    var isStaff = !!staffHome && role !== "customer";
    var nodes = document.querySelectorAll("[data-phins-role-home]");
    for (var i = 0; i < nodes.length; i++) {
      var node = nodes[i];
      var kind = node.getAttribute("data-phins-role-home") || "";
      if (kind === "staff-only") {
        if (isStaff) node.removeAttribute("hidden");
        else node.setAttribute("hidden", "");
        continue;
      }
      if (kind === "customer-only") {
        if (isStaff) node.setAttribute("hidden", "");
        else node.removeAttribute("hidden");
        continue;
      }
      if ((kind === "logo" || kind === "dashboard") && isStaff) {
        node.setAttribute("href", staffHome);
      }
    }
    if (!isStaff) return;
    var docs = document.querySelectorAll("[data-phins-documents-role]");
    for (var j = 0; j < docs.length; j++) {
      docs[j].setAttribute("href", "/documents.html#archive");
    }
  }

  function detectContext() {
    // The signed-in role decides the surface. A customer on a staff URL does
    // not gain admin actions, and a staff account on the customer dashboard
    // does not inherit that customer's private quick actions.
    const role = getSessionRole();
    if (isAdminRole(role)) {
      return "admin";
    }
    if (isSupplierRole(role)) {
      return "supplier";
    }
    if (role === "customer") {
      return "customer";
    }
    return "generic";
  }

  async function enforceSurface() {
    const token = getSessionToken();
    if (!token) return true;
    try {
      const response = await fetch(
        "/api/access/surface?path=" + encodeURIComponent(window.location.pathname || "/"),
        { headers: { Authorization: "Bearer " + token } }
      );
      if (!response.ok) return true;
      const decision = await response.json().catch(() => ({}));
      const redirect = String(decision?.redirect || "");
      const here = window.location.pathname || "/";
      if (decision && decision.allowed === false && redirect && redirect !== here) {
        window.location.replace(redirect);
        return false;
      }
    } catch {
      if (getSessionRole() === "customer" && isStaffPath(window.location.pathname)) {
        window.location.replace("/dashboard.html");
        return false;
      }
      return true;
    }
    return true;
  }

  function setFloatingStatus(message, kind = "info") {
    const statusNode = document.getElementById(VQA_STATUS_ID);
    if (!statusNode) return;
    statusNode.textContent = message;
    statusNode.dataset.kind = kind;
  }

  function getAdminAssistantBranding() {
    const isAdminContext = detectContext() === "admin";
    if (isAdminContext) {
      return {
        toggleLabel: "Admin AI Mic",
        title: "Admin AI Mic",
        placeholder: "Voice or type admin command...",
      };
    }
    if (detectContext() === "supplier") {
      return {
        toggleLabel: "Supplier AI Mic",
        title: "Supplier Voice Quick Actions",
        placeholder: "Voice or type supplier command...",
      };
    }
    return {
      toggleLabel: "Voice Quick Actions",
      title: "Voice Quick Actions",
      placeholder: "Type action...",
    };
  }

  function getSessionToken() {
    return localStorage.getItem("phins_token") || "";
  }

  function setPendingAdminAction(actionId) {
    try {
      const payload = { actionId, createdAt: Date.now() };
      sessionStorage.setItem(VQA_PENDING_ACTION_KEY, JSON.stringify(payload));
    } catch {
      // no-op
    }
  }

  function consumePendingAdminAction() {
    try {
      const raw = sessionStorage.getItem(VQA_PENDING_ACTION_KEY);
      if (!raw) return null;
      sessionStorage.removeItem(VQA_PENDING_ACTION_KEY);
      const parsed = JSON.parse(raw);
      if (!parsed?.actionId || !parsed?.createdAt) return null;
      if (Date.now() - Number(parsed.createdAt) > VQA_PENDING_ACTION_TTL_MS) return null;
      return parsed.actionId;
    } catch {
      return null;
    }
  }

  function getFloatingActionsForContext(context) {
    const role = getSessionRole();
    const actions = {
      admin: [
        { id: "admin_overview", label: "Admin", query: "refresh overview", requiresAdmin: true, url: "/admin.html" },
        { id: "admin_underwriting", label: "Underwriter", query: "open underwriter dashboard", requiresAdmin: true, url: "/underwriter-dashboard.html" },
        { id: "admin_claims", label: "Claims", query: "open claims adjuster dashboard", requiresAdmin: true, url: "/claims-adjuster-dashboard.html" },
        { id: "admin_billing", label: "Billing", query: "open billing dashboard", requiresAdmin: true, url: "/billing.html" },
        { id: "admin_accounting", label: "Accountant", query: "open accountant dashboard", requiresAdmin: true, url: "/accountant-dashboard.html" },
        { id: "admin_actuary", label: "Actuary", query: "open actuary dashboard", requiresAdmin: true, url: "/actuary-dashboard.html" },
        { id: "admin_portfolio_simulation", label: "Actuary Sim", query: "run portfolio simulation", requiresAdmin: true, url: "/actuary-dashboard.html" },
        { id: "admin_ai_bi", label: "AI + BI", query: "run ai bi insights", requiresAdmin: true, url: "/admin.html" },
        { id: "admin_data_desk", label: "Data desk", query: "how many 85+ of 100k standard age distribution can be adl", requiresAdmin: true, url: "/admin.html" },
        { id: "admin_media", label: "Media", query: "open admin media dashboard", requiresAdmin: true, url: "/admin-media.html" },
        { id: "admin_risk", label: "Risk", query: "open risk dashboard", requiresAdmin: true, url: "/risk-dashboard.html" },
        { id: "admin_risk_reports", label: "Risk reports", query: "open risk reports dashboard", requiresAdmin: true, url: "/risk-reports-dashboard.html" },
        { id: "admin_video", label: "Video", query: "open video agents", requiresAdmin: true, url: "/video-agents.html" },
        { id: "admin_legal", label: "Legal", query: "open legal dashboard", requiresAdmin: true, url: "/corporate-legal-dashboard.html" },
        { id: "admin_nda", label: "NDA", query: "open nda dashboard", requiresAdmin: true, url: "/nda-dashboard.html" },
        { id: "admin_customers", label: "Customers", query: "open customer book", requiresAdmin: true, url: "/customer-management.html" },
        { id: "admin_cyber", label: "Cyber", query: "open cyber security dashboard", requiresAdmin: true, url: "/cyber-security.html" },
        { id: "admin_desk", label: "Desk", query: "open admin desk", requiresAdmin: true, url: "/admin-desk.html" },
        { id: "admin_chat_review", label: "Chat review", query: "open chat process review", requiresAdmin: true, url: "/chat-process-review.html" },
        { id: "admin_foundations", label: "Foundations", query: "open admin foundations dashboard", requiresAdmin: true, url: "/admin-foundations.html" },
        { id: "admin_video_agents", label: "Video Agents", query: "open video agents dashboard", requiresAdmin: true, url: "/admin-media.html#video-agents" },
        { id: "admin_storyboard", label: "Storyboard", query: "open storyboard editor", requiresAdmin: true, url: "/storyboard-editor.html?surface=media" },
        { id: "admin_pitch", label: "Pitch", query: "open pitch dashboard", requiresAdmin: true, url: "/pitch-dashboard.html" },
        { id: "admin_assessments", label: "Assessments", query: "open assessments workbench", requiresAdmin: true, url: "/unified-workbench.html" },
        { id: "admin_logout", label: "Logout", query: "logout", requiresAdmin: true, url: "/" },
      ],
      supplier: [
        { id: "supplier_orders", label: "Orders", query: "show supplier orders", requiresSupplier: true, url: buildSupplierPortalUrl("orders") },
        { id: "supplier_settlements", label: "Settlements", query: "show supplier settlements", requiresSupplier: true, url: buildSupplierPortalUrl("settlements") },
        { id: "supplier_offers", label: "Offers", query: "show supplier offers", requiresSupplier: true, url: buildSupplierPortalUrl("offers") },
        { id: "supplier_profile", label: "Profile", query: "show supplier profile", requiresSupplier: true, url: buildSupplierPortalUrl("profile") },
        { id: "supplier_new_offer", label: "New Offer", query: "create new supplier offer", requiresSupplier: true, url: buildSupplierPortalUrl("offers") },
        { id: "supplier_refresh", label: "Refresh", query: "refresh supplier dashboard", requiresSupplier: true, url: buildSupplierPortalUrl("orders") },
        { id: "supplier_logout", label: "Logout", query: "logout", requiresSupplier: true, url: "/" },
      ],
      customer: [
        { id: "cust_policies", label: "Policies", query: "show me my policies", url: "/dashboard.html" },
        { id: "cust_billing", label: "Billing", query: "show me all my billings", url: "/dashboard.html" },
        { id: "cust_claims", label: "Claims", query: "i want to file a claim", url: "/dashboard.html" },
        { id: "cust_wallet", label: "Wallet", query: "check my wallet balance", url: "/dashboard.html" },
      ],
      generic: [
        { id: "go_dashboard", label: "Customer", query: "show me my policies", url: "/dashboard.html" },
        { id: "go_billing", label: "Billing", query: "show me all my billings", url: "/billing.html" },
        { id: "go_assessments", label: "Assessments", query: "open assessments workbench", url: "/unified-workbench.html" },
        { id: "go_admin", label: "Admin", query: "refresh overview", requiresAdmin: true, url: "/admin.html" },
      ],
    };

    const selected = actions[context] || actions.generic;
    return selected.filter((action) => {
      if (!action.requiresAdmin) return true;
      return isAdminRole(role);
    }).filter((action) => {
      if (!action.requiresSupplier) return true;
      return isSupplierRole(role);
    });
  }

  function ensureFloatingStyles() {
    if (document.getElementById(FLOATING_STYLE_ID)) {
      return;
    }
    const style = document.createElement("style");
    style.id = FLOATING_STYLE_ID;
    style.textContent = `
      #${FLOATING_BAR_ID} {
        position: fixed;
        right: 16px;
        bottom: 16px;
        z-index: 2140;
        font-family: Inter, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      }
      #${FLOATING_BAR_ID} #${VQA_TOGGLE_ID} {
        border: none;
        border-radius: 999px;
        background: linear-gradient(135deg, #4a148c 0%, #7b1fa2 100%);
        color: #fff;
        padding: 12px 16px;
        font-size: 0.78rem;
        font-weight: 700;
        letter-spacing: 0.02em;
        box-shadow: 0 10px 28px rgba(74, 20, 140, 0.34);
        cursor: pointer;
      }
      #${FLOATING_BAR_ID}.open #${VQA_TOGGLE_ID} {
        display: none;
      }
      #${VQA_PANEL_ID} {
        width: min(330px, calc(100vw - 24px));
        border-radius: 14px;
        background: linear-gradient(135deg, #4a148c 0%, #7b1fa2 55%, #9c27b0 100%);
        box-shadow: 0 14px 36px rgba(74, 20, 140, 0.36);
        color: #fff;
        padding: 12px;
        display: none;
      }
      #${FLOATING_BAR_ID}.open #${VQA_PANEL_ID} {
        display: block;
      }
      .phins-vqa-header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        gap: 10px;
        margin-bottom: 10px;
      }
      .phins-vqa-title {
        font-size: 0.82rem;
        font-weight: 700;
        text-transform: uppercase;
        letter-spacing: 0.04em;
        opacity: 0.95;
      }
      .phins-vqa-min {
        border: 1px solid rgba(255,255,255,0.35);
        background: rgba(255,255,255,0.16);
        color: #fff;
        border-radius: 8px;
        padding: 4px 8px;
        font-size: 0.8rem;
        cursor: pointer;
      }
      .phins-vqa-row {
        display: grid;
        grid-template-columns: 1fr auto auto;
        gap: 6px;
        margin-bottom: 8px;
      }
      #${VQA_INPUT_ID} {
        border: 1px solid rgba(255,255,255,0.35);
        border-radius: 10px;
        padding: 8px 10px;
        font-size: 0.84rem;
        outline: none;
        /* Lets the field shrink, so Ask and Mic stay inside the panel on a phone. */
        min-width: 0;
        width: 100%;
        box-sizing: border-box;
      }
      .phins-vqa-ask,
      #${VQA_VOICE_BTN_ID} {
        border: none;
        border-radius: 10px;
        padding: 8px 10px;
        font-size: 0.78rem;
        font-weight: 700;
        cursor: pointer;
      }
      .phins-vqa-ask {
        background: linear-gradient(135deg, #e1bee7 0%, #ce93d8 100%);
        color: #4a148c;
      }
      #${VQA_VOICE_BTN_ID} {
        background: rgba(255,255,255,0.2);
        color: #fff;
        border: 1px solid rgba(255,255,255,0.35);
      }
      #${VQA_VOICE_BTN_ID}[data-listening="true"] {
        background: linear-gradient(135deg, #f44336 0%, #d32f2f 100%);
        border-color: transparent;
      }
      #${VQA_STATUS_ID} {
        font-size: 0.75rem;
        margin-bottom: 8px;
        color: rgba(255,255,255,0.92);
      }
      #${VQA_STATUS_ID}[data-kind="error"] { color: #ffebee; }
      #${VQA_STATUS_ID}[data-kind="warning"] { color: #fff8e1; }
      .phins-vqa-actions {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
      }
      .phins-vqa-action-btn {
        border: 1px solid rgba(255,255,255,0.32);
        background: rgba(255,255,255,0.14);
        color: #fff;
        border-radius: 14px;
        padding: 6px 10px;
        font-size: 0.74rem;
        font-weight: 700;
        cursor: pointer;
      }
      .phins-vqa-action-btn:hover {
        background: rgba(255,255,255,0.26);
      }
      /* Docked in the header (body[data-phins-vqa="header"]): the button sits in the
         navigation and the panel hangs under the header, so neither covers the page. */
      #${FLOATING_BAR_ID}.phins-vqa-docked {
        position: static;
        display: inline-flex;
        align-items: center;
      }
      #${FLOATING_BAR_ID}.phins-vqa-docked #${VQA_TOGGLE_ID} {
        padding: 0.4rem 0.95rem;
        font-size: 0.82rem;
        font-weight: 600;
        letter-spacing: 0;
        line-height: 1.2;
        white-space: nowrap;
        box-shadow: none !important;
      }
      #${FLOATING_BAR_ID}.phins-vqa-docked.open #${VQA_TOGGLE_ID} {
        display: inline-block;
      }
      #${FLOATING_BAR_ID}.phins-vqa-docked #${VQA_PANEL_ID} {
        position: absolute;
        top: calc(100% + 8px);
        right: 16px;
        z-index: 2140;
      }
      @media (max-width: 768px) {
        #${FLOATING_BAR_ID} {
          right: 10px;
          bottom: 10px;
        }
        #${FLOATING_BAR_ID}.phins-vqa-docked #${VQA_PANEL_ID} {
          right: 8px;
        }
        #${VQA_PANEL_ID} {
          width: min(310px, calc(100vw - 16px));
        }
      }
      @media print {
        #${FLOATING_BAR_ID} { display: none !important; }
      }
    `;
    document.head.appendChild(style);
  }

  function renderFloatingActions() {
    const actionsNode = document.getElementById(VQA_ACTIONS_ID);
    if (!actionsNode) return;
    const context = detectContext();
    if (actionsNode.dataset.context === context) {
      return;
    }
    actionsNode.dataset.context = context;
    const actions = getFloatingActionsForContext(context);
    actionsNode.innerHTML = "";

    actions.forEach((action) => {
      const btn = document.createElement("button");
      btn.className = "phins-vqa-action-btn";
      btn.type = "button";
      btn.textContent = action.label;
      btn.addEventListener("click", () => runFloatingAction(action));
      actionsNode.appendChild(btn);
    });
  }

  function callIfFunction(fn) {
    if (typeof fn !== "function") {
      return;
    }
    try {
      const result = fn();
      if (result && typeof result.then === "function") {
        result.catch(() => {});
      }
    } catch {
      // no-op
    }
  }

  function routeQueryToPageAssistant(query) {
    const normalized = String(query || "").toLowerCase();

    if (normalized.includes("run portfolio simulation") && typeof window.runSimulation === "function") {
      callIfFunction(window.runSimulation);
      setFloatingStatus("Running actuary portfolio simulation.", "info");
      return true;
    }
    if ((normalized.includes("automation") || normalized.includes("actuary automation")) && typeof window.calculateAutomation === "function") {
      callIfFunction(window.calculateAutomation);
      setFloatingStatus("Running actuary automation metrics.", "info");
      return true;
    }

    if ((normalized === "logout" || normalized.includes("sign out") || normalized.includes("log out")) && typeof window.logout === "function") {
      const proceed = window.confirm("Logout now?");
      if (!proceed) {
        setFloatingStatus("Logout cancelled.", "warning");
        return true;
      }
      callIfFunction(window.logout);
      return true;
    }

    const adminInput = document.getElementById("admin-ai-query-input");
    if (adminInput && isAdminRole(getSessionRole()) && typeof window.adminAssistantProcessQuery === "function") {
      adminInput.value = query;
      callIfFunction(window.adminAssistantProcessQuery);
      setFloatingStatus("Dispatched to admin assistant.", "info");
      return true;
    }

    const customerInput = document.getElementById("ai-query-input");
    if (customerInput && typeof window.processAIQuery === "function") {
      customerInput.value = query;
      callIfFunction(window.processAIQuery);
      setFloatingStatus("Dispatched to customer assistant.", "info");
      return true;
    }

    if (detectContext() === "supplier") {
      if ((normalized.includes("new offer") || normalized.includes("create offer")) && typeof window.openOfferModal === "function") {
        callIfFunction(() => window.openOfferModal());
        setFloatingStatus("Opening supplier offer form.", "info");
        return true;
      }
      if ((normalized.includes("show supplier settlements") || normalized.includes("open settlements")) &&
          typeof window.selectSupplierPortalTab === "function") {
        callIfFunction(() => window.selectSupplierPortalTab("settlements"));
        if (typeof window.loadSettlementData === "function") {
          callIfFunction(window.loadSettlementData);
        }
        setFloatingStatus("Opening supplier settlements.", "info");
        return true;
      }
      if ((normalized.includes("show supplier orders") || normalized.includes("open orders")) &&
          typeof window.selectSupplierPortalTab === "function") {
        callIfFunction(() => window.selectSupplierPortalTab("orders"));
        callIfFunction(window.refreshOrders);
        setFloatingStatus("Opening supplier orders.", "info");
        return true;
      }
      if ((normalized.includes("show supplier offers") || normalized.includes("open offers")) &&
          typeof window.selectSupplierPortalTab === "function") {
        callIfFunction(() => window.selectSupplierPortalTab("offers"));
        callIfFunction(window.loadOffers);
        setFloatingStatus("Opening supplier offers.", "info");
        return true;
      }
      if ((normalized.includes("show supplier profile") || normalized.includes("open profile")) &&
          typeof window.selectSupplierPortalTab === "function") {
        callIfFunction(() => window.selectSupplierPortalTab("profile"));
        setFloatingStatus("Opening supplier profile.", "info");
        return true;
      }
      if ((normalized.includes("settlement status") || normalized.includes("show settlement status")) &&
          typeof window.loadSettlementOverview === "function") {
        if (typeof window.selectSupplierPortalTab === "function") {
          callIfFunction(() => window.selectSupplierPortalTab("settlements"));
        }
        callIfFunction(window.loadSettlementOverview);
        setFloatingStatus("Refreshing settlement status.", "info");
        return true;
      }
      if ((normalized.includes("refund status") || normalized.includes("show refunds")) &&
          typeof window.loadSupplierPerformance === "function") {
        if (typeof window.selectSupplierPortalTab === "function") {
          callIfFunction(() => window.selectSupplierPortalTab("settlements"));
        }
        callIfFunction(window.loadSupplierPerformance);
        setFloatingStatus("Refreshing supplier refund and performance data.", "info");
        return true;
      }
      if ((normalized.includes("dispute") || normalized.includes("show disputes")) &&
          typeof window.loadSupplierPerformance === "function") {
        if (typeof window.selectSupplierPortalTab === "function") {
          callIfFunction(() => window.selectSupplierPortalTab("settlements"));
        }
        callIfFunction(window.loadSupplierPerformance);
        setFloatingStatus("Refreshing supplier dispute data.", "info");
        return true;
      }
      if ((normalized.includes("refresh supplier") || normalized.includes("refresh dashboard")) &&
          typeof window.refreshOrders === "function" &&
          typeof window.loadOffers === "function") {
        callIfFunction(window.refreshOrders);
        callIfFunction(window.loadOffers);
        if (typeof window.loadSettlementData === "function") {
          callIfFunction(window.loadSettlementData);
        }
        setFloatingStatus("Refreshing supplier dashboard.", "info");
        return true;
      }
      if (normalized.includes("settlement") && typeof window.loadSettlementData === "function") {
        callIfFunction(window.loadSettlementData);
        setFloatingStatus("Refreshing supplier settlements.", "info");
        return true;
      }
      if (normalized.includes("orders") && typeof window.refreshOrders === "function") {
        callIfFunction(window.refreshOrders);
        setFloatingStatus("Refreshing supplier orders.", "info");
        return true;
      }
      if (normalized.includes("offer") && typeof window.loadOffers === "function") {
        callIfFunction(window.loadOffers);
        setFloatingStatus("Refreshing supplier offers.", "info");
        return true;
      }
    }

    return false;
  }

  function fallbackNavigateForQuery(query) {
    const q = String(query || "").toLowerCase();
    if (!q) return false;
    const role = getSessionRole();
    const adminOnlyCommand =
      q.includes("admin") ||
      q.includes("underwriter") ||
      q.includes("underwriting") ||
      q.includes("media dashboard") ||
      q.includes("foundations") ||
      q.includes("claims adjuster") ||
      q.includes("accountant") ||
      q.includes("actuary") ||
      q.includes("reconcile") ||
      q.includes("ai bi") ||
      q.includes("risk reports") ||
      q.includes("video agents") ||
      q.includes("pitch dashboard") ||
      q.includes("portfolio simulation");

    if (adminOnlyCommand && !isAdminRole(role)) {
      setFloatingStatus("Admin role required for this command.", "warning");
      return true;
    }

    if (q.includes("supplier") && !isSupplierRole(role) && !isAdminRole(role)) {
      setFloatingStatus("Supplier role required for this command.", "warning");
      return true;
    }
    if (q.includes("supplier") && isAdminRole(role)) {
      window.location.href = "/admin-supplier-dashboard.html";
      return true;
    }

    if (q.includes("logout") || q.includes("sign out") || q.includes("log out")) {
      const proceed = window.confirm("Logout now?");
      if (!proceed) return true;
      try {
        sessionStorage.clear();
        localStorage.removeItem("phins_token");
      } catch {
        // no-op
      }
      window.location.href = "/";
      return true;
    }

    if (q.includes("supplier settlement") || q.includes("supplier settlements")) {
      window.location.href = buildSupplierPortalUrl("settlements");
      return true;
    }
    if (q.includes("settlement status")) {
      window.location.href = buildSupplierPortalUrl("settlements");
      return true;
    }
    if (q.includes("supplier offers") || q.includes("my offers")) {
      window.location.href = buildSupplierPortalUrl("offers");
      return true;
    }
    if (q.includes("supplier orders") || q.includes("my supplier orders")) {
      window.location.href = buildSupplierPortalUrl("orders");
      return true;
    }
    if (q.includes("supplier profile")) {
      window.location.href = buildSupplierPortalUrl("profile");
      return true;
    }
    if (q.includes("supplier dispute") || q.includes("supplier disputes")) {
      window.location.href = buildSupplierPortalUrl("settlements");
      return true;
    }
    if (q.includes("supplier refund") || q.includes("supplier refunds")) {
      window.location.href = buildSupplierPortalUrl("settlements");
      return true;
    }
    if (q.includes("supplier login")) {
      window.location.href = "/supplier-login.html";
      return true;
    }
    if (q.includes("supplier register")) {
      window.location.href = "/supplier-register.html";
      return true;
    }
    if (q.includes("supplier portal")) {
      window.location.href = "/supplier-portal.html";
      return true;
    }

    if (q.includes("run portfolio simulation") || q.includes("portfolio simulation")) {
      setPendingAdminAction("run_actuary_portfolio_simulation");
      window.location.href = "/actuary-dashboard.html";
      return true;
    }

    if (q.includes("open actuary") || q.includes("actuary dashboard")) {
      window.location.href = "/actuary-dashboard.html";
      return true;
    }
    if (q.includes("underwriter dashboard")) {
      window.location.href = "/underwriter-dashboard.html";
      return true;
    }
    if (q.includes("claims adjuster") || q.includes("claims dashboard")) {
      window.location.href = "/claims-adjuster-dashboard.html";
      return true;
    }
    if (q.includes("accountant dashboard")) {
      window.location.href = "/accountant-dashboard.html";
      return true;
    }
    if (q.includes("supplier dashboard")) {
      window.location.href = "/admin-supplier-dashboard.html";
      return true;
    }
    if (q.includes("media dashboard")) {
      window.location.href = "/admin-media.html";
      return true;
    }
    if (q.includes("foundations dashboard")) {
      window.location.href = "/admin-foundations.html";
      return true;
    }
    if (q.includes("risk reports") || q.includes("assessment center") || q.includes("assessments workbench") || q.includes("ai report")) {
      window.location.href = "/unified-workbench.html";
      return true;
    }
    if (q.includes("savings portfolio") || q.includes("investments dashboard")) {
      if (role !== "customer") {
        setFloatingStatus("A staff account cannot open a customer's savings portfolio.", "warning");
        return true;
      }
      window.location.href = "/savings-portfolio.html";
      return true;
    }
    if (q.includes("video agents")) {
      window.location.href = "/admin-media.html#video-agents";
      return true;
    }
    if (q.includes("storyboard")) {
      window.location.href = "/storyboard-editor.html?surface=media";
      return true;
    }
    if (q.includes("pitch dashboard")) {
      window.location.href = "/pitch-dashboard.html";
      return true;
    }

    if (q.includes("admin") || q.includes("underwriting") || q.includes("reconcile") || q.includes("ai bi")) {
      window.location.href = "/admin.html";
      return true;
    }
    if (q.includes("billing")) {
      window.location.href = "/billing.html";
      return true;
    }
    if (q.includes("risk") || q.includes("assessment")) {
      window.location.href = "/unified-workbench.html";
      return true;
    }
    if (q.includes("claim") || q.includes("policy") || q.includes("wallet") || q.includes("customer")) {
      if (isAdminRole(role)) {
        if (q.includes("wallet")) {
          setFloatingStatus("A staff account cannot open a customer's wallet.", "warning");
          return true;
        }
        if (q.includes("claim")) {
          window.location.href = "/claims-adjuster-dashboard.html";
          return true;
        }
        window.location.href = "/customer-management.html";
        return true;
      }
      if (role && role !== "customer") {
        setFloatingStatus("That dashboard is not available for this account.", "warning");
        return true;
      }
      window.location.href = "/dashboard.html";
      return true;
    }
    return false;
  }

  function dispatchFloatingQuery(rawQuery) {
    const query = String(rawQuery || "").trim();
    if (!query) {
      setFloatingStatus("Enter a command first.", "warning");
      return;
    }

    if (routeQueryToPageAssistant(query)) {
      return;
    }

    if (fallbackNavigateForQuery(query)) {
      setFloatingStatus("Opening relevant dashboard.", "info");
      return;
    }

    setFloatingStatus("No matching action on this page yet.", "warning");
  }

  function runFloatingAction(action) {
    if (!action) return;
    const role = getSessionRole();
    if (action.requiresAdmin && !isAdminRole(role)) {
      setFloatingStatus("Admin role required for this quick action.", "warning");
      return;
    }
    if (action.requiresSupplier && !isSupplierRole(role)) {
      setFloatingStatus("Supplier role required for this quick action.", "warning");
      return;
    }

    if (routeQueryToPageAssistant(action.query)) {
      return;
    }

    if (action.id === "admin_portfolio_simulation") {
      if (typeof window.runSimulation === "function") {
        setFloatingStatus("Running actuary portfolio simulation.", "info");
        callIfFunction(window.runSimulation);
        return;
      }
      setPendingAdminAction("run_actuary_portfolio_simulation");
    }

    if (action.id === "admin_logout") {
      const proceed = window.confirm("Logout now?");
      if (!proceed) {
        setFloatingStatus("Logout cancelled.", "warning");
        return;
      }
      if (typeof window.logout === "function") {
        callIfFunction(window.logout);
        return;
      }
      try {
        sessionStorage.clear();
        localStorage.removeItem("phins_token");
      } catch {
        // no-op
      }
      window.location.href = "/";
      return;
    }

    if (action.url && window.location.pathname !== action.url) {
      setFloatingStatus("Opening relevant dashboard for this action.", "info");
      window.location.href = action.url;
      return;
    }

    dispatchFloatingQuery(action.query);
  }

  function ensureFloatingVoiceRecognition() {
    if (floatingRecognition) {
      return floatingRecognition;
    }

    const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SpeechRecognition) {
      return null;
    }

    const recognition = new SpeechRecognition();
    recognition.continuous = false;
    recognition.interimResults = true;
    recognition.lang = "en-US";

    recognition.onstart = () => {
      floatingListening = true;
      const voiceBtn = document.getElementById(VQA_VOICE_BTN_ID);
      if (voiceBtn) {
        voiceBtn.dataset.listening = "true";
        voiceBtn.textContent = "⏹";
      }
      setFloatingStatus("Listening for voice command...", "info");
    };

    recognition.onresult = (event) => {
      let transcript = "";
      for (let i = event.resultIndex; i < event.results.length; i += 1) {
        transcript += event.results[i][0].transcript;
      }
      const cleaned = transcript.trim();
      if (!cleaned) return;

      const input = document.getElementById(VQA_INPUT_ID);
      if (input) input.value = cleaned;
      setFloatingStatus(`Heard: "${cleaned}"`, "info");

      if (event.results[event.results.length - 1].isFinal) {
        dispatchFloatingQuery(cleaned);
      }
    };

    recognition.onerror = (event) => {
      floatingListening = false;
      const voiceBtn = document.getElementById(VQA_VOICE_BTN_ID);
      if (voiceBtn) {
        voiceBtn.dataset.listening = "false";
        voiceBtn.textContent = "Mic";
      }
      setFloatingStatus(`Voice error: ${event.error}`, "error");
    };

    recognition.onend = () => {
      floatingListening = false;
      const voiceBtn = document.getElementById(VQA_VOICE_BTN_ID);
      if (voiceBtn) {
        voiceBtn.dataset.listening = "false";
        voiceBtn.textContent = "Mic";
      }
    };

    floatingRecognition = recognition;
    return recognition;
  }

  function startFloatingVoiceInput() {
    if (!floatingAuthAllowed) {
      setFloatingStatus("Login required before using voice quick actions.", "warning");
      return;
    }
    const recognition = ensureFloatingVoiceRecognition();
    if (!recognition) {
      if (typeof window.startAdminAssistantVoiceInput === "function") {
        callIfFunction(window.startAdminAssistantVoiceInput);
        setFloatingStatus("Using admin page voice assistant.", "info");
        return;
      }
      if (typeof window.startVoiceInput === "function") {
        callIfFunction(window.startVoiceInput);
        setFloatingStatus("Using customer page voice assistant.", "info");
        return;
      }
      setFloatingStatus("Voice input is not supported in this browser.", "warning");
      return;
    }

    if (floatingListening) {
      stopFloatingVoiceInput();
      return;
    }

    try {
      recognition.start();
    } catch {
      setFloatingStatus("Could not start voice recognition.", "warning");
    }
  }

  function stopFloatingVoiceInput() {
    if (!floatingRecognition) return;
    try {
      floatingRecognition.stop();
    } catch {
      // no-op
    }
    floatingListening = false;
  }

  function removeFloatingBar() {
    const existing = document.getElementById(FLOATING_BAR_ID);
    if (existing) {
      existing.remove();
    }
  }

  function isEmbeddedFrame() {
    try {
      if (document.documentElement.hasAttribute("data-embed")) return true;
      var embed = new URLSearchParams(window.location.search).get("embed") || "";
      return String(embed).trim() !== "";
    } catch (e) {
      return false;
    }
  }

  // A page whose content runs to the bottom-right corner (a report, a table)
  // opts in with <body data-phins-vqa="header">. The header must be the
  // positioned ancestor the panel hangs from; without one the bar floats.
  function headerDockForVoiceBar() {
    if (!document.body || document.body.getAttribute("data-phins-vqa") !== "header") return null;
    const nav = document.querySelector(".phins-header .phins-nav");
    if (!nav) return null;
    const header = nav.closest(".phins-header");
    const position = header ? window.getComputedStyle(header).position : "static";
    return position === "static" ? null : nav;
  }

  function placeVoiceBar(container) {
    const nav = headerDockForVoiceBar();
    if (!nav) {
      container.classList.remove("phins-vqa-docked");
      if (container.parentElement !== document.body) document.body.appendChild(container);
      return;
    }
    container.classList.add("phins-vqa-docked");
    const logout = nav.querySelector(".btn-logout");
    if (logout && logout.parentElement === nav) {
      if (container.nextElementSibling !== logout || container.parentElement !== nav) nav.insertBefore(container, logout);
    } else if (container.parentElement !== nav) {
      nav.appendChild(container);
    }
  }

  function ensureFloatingBar() {
    if (isEmbeddedFrame()) {
      removeFloatingBar();
      return;
    }
    if (!floatingAuthAllowed) {
      removeFloatingBar();
      return;
    }
    if (document.getElementById(FLOATING_BAR_ID)) {
      renderFloatingActions();
      const panel = document.getElementById(VQA_PANEL_ID);
      const status = document.getElementById(VQA_STATUS_ID);
      const branding = getAdminAssistantBranding();
      const titleNode = panel?.querySelector(".phins-vqa-title");
      const input = document.getElementById(VQA_INPUT_ID);
      const toggle = document.getElementById(VQA_TOGGLE_ID);
      if (titleNode) titleNode.textContent = branding.title;
      if (input) input.placeholder = branding.placeholder;
      if (toggle) toggle.textContent = branding.toggleLabel;
      if (status) {
        status.textContent = detectContext() === "admin"
          ? "Admin AI Mic ready."
          : detectContext() === "supplier"
            ? "Supplier voice quick actions ready."
            : "Ready for quick actions.";
      }
      return;
    }

    ensureFloatingStyles();

    const branding = getAdminAssistantBranding();
    const container = document.createElement("div");
    container.id = FLOATING_BAR_ID;
    container.className = "phins-vqa";
    container.innerHTML = `
      <button type="button" id="${VQA_TOGGLE_ID}" aria-label="Open voice quick actions">${branding.toggleLabel}</button>
      <div id="${VQA_PANEL_ID}">
        <div class="phins-vqa-header">
          <div class="phins-vqa-title">${branding.title}</div>
          <button type="button" class="phins-vqa-min" id="phins-vqa-minimize" aria-label="Minimize voice quick actions">−</button>
        </div>
        <div class="phins-vqa-row">
          <input id="${VQA_INPUT_ID}" type="text" placeholder="${branding.placeholder}" />
          <button type="button" class="phins-vqa-ask" id="phins-vqa-ask-btn">Ask</button>
          <button type="button" id="${VQA_VOICE_BTN_ID}" data-listening="false">Mic</button>
        </div>
        <div id="${VQA_STATUS_ID}" data-kind="info">${detectContext() === "admin" ? "Admin AI Mic ready." : "Ready for quick actions."}</div>
        <div id="${VQA_ACTIONS_ID}" class="phins-vqa-actions"></div>
      </div>
    `;
    placeVoiceBar(container);

    const toggle = document.getElementById(VQA_TOGGLE_ID);
    const minimize = document.getElementById("phins-vqa-minimize");
    const askBtn = document.getElementById("phins-vqa-ask-btn");
    const voiceBtn = document.getElementById(VQA_VOICE_BTN_ID);
    const input = document.getElementById(VQA_INPUT_ID);

    const setOpen = (open) => {
      container.classList.toggle("open", open);
      toggle?.setAttribute("aria-expanded", open ? "true" : "false");
    };
    toggle?.setAttribute("aria-expanded", "false");
    toggle?.setAttribute("aria-controls", VQA_PANEL_ID);
    // Floating, the toggle is hidden while the panel is open. Docked it stays in
    // the navigation, so a second press closes the panel.
    toggle?.addEventListener("click", () => setOpen(!container.classList.contains("open")));
    minimize?.addEventListener("click", () => setOpen(false));
    askBtn?.addEventListener("click", () => dispatchFloatingQuery(input?.value || ""));
    voiceBtn?.addEventListener("click", startFloatingVoiceInput);
    input?.addEventListener("keypress", (event) => {
      if (event.key === "Enter") {
        dispatchFloatingQuery(input?.value || "");
      }
    });

    renderFloatingActions();
  }

  async function resolveFloatingAuth() {
    if (floatingAuthResolved) {
      return floatingAuthAllowed;
    }
    floatingAuthResolved = true;

    const token = getSessionToken();
    if (!token) {
      floatingAuthAllowed = false;
      floatingSessionRole = "";
      return false;
    }

    try {
      const response = await fetch("/api/session/validate", {
        headers: {
          Authorization: `Bearer ${token}`,
        },
      });
      if (!response.ok) {
        floatingAuthAllowed = false;
        floatingSessionRole = "";
        return false;
      }
      const session = await response.json().catch(() => ({}));
      const role = String(session?.role || "").toLowerCase();
      if (!role) {
        floatingAuthAllowed = false;
        floatingSessionRole = "";
        return false;
      }

      floatingSessionRole = role;
      floatingAuthAllowed = ["customer", "supplier"].includes(role) || isAdminRole(role);

      try {
        const existingRaw = localStorage.getItem("session");
        let merged = {};
        if (existingRaw) {
          try { merged = JSON.parse(existingRaw); } catch { merged = {}; }
        }
        merged.role = role;
        merged.username = session?.username || merged.username || "";
        merged.customer_id = session?.customer_id || merged.customer_id || null;
        merged.supplier_id = session?.supplier_id || merged.supplier_id || null;
        localStorage.setItem("session", JSON.stringify(merged));
      } catch {
        // no-op
      }
      return floatingAuthAllowed;
    } catch {
      floatingAuthAllowed = false;
      floatingSessionRole = "";
      return false;
    }
  }

  function runPendingAdminActionIfAny() {
    const actionId = consumePendingAdminAction();
    if (!actionId) return;

    if (actionId === "run_actuary_portfolio_simulation" && typeof window.runSimulation === "function") {
      setFloatingStatus("Executing pending actuary portfolio simulation.", "info");
      callIfFunction(window.runSimulation);
      return;
    }

    setFloatingStatus("Pending action could not run on this page.", "warning");
  }

  async function start() {
    document.body.classList.add("ux-compact-dashboard");
    runCleanup(document);
    applyRoleHomeLinks();

    const onPublicPage = isPublicPage(window.location.pathname);
    const stayOnPage = await enforceSurface();
    if (!stayOnPage) return;
    const authAllowed = onPublicPage ? false : await resolveFloatingAuth();
    if (authAllowed) {
      ensureFloatingBar();
      runPendingAdminActionIfAny();
    } else {
      removeFloatingBar();
    }
    // Hierarchy-aware Documents access button for every authorized role.
    injectDocumentsNavAccess();

    const observer = new MutationObserver((mutations) => {
      for (const mutation of mutations) {
        const targetElement =
          mutation.target?.nodeType === Node.TEXT_NODE
            ? mutation.target.parentElement
            : mutation.target;
        if (targetElement && targetElement.closest && targetElement.closest(`#${FLOATING_BAR_ID}`)) {
          continue;
        }
        for (const node of mutation.addedNodes) {
          if (node.nodeType !== Node.ELEMENT_NODE) {
            continue;
          }
          if (node.closest && node.closest(`#${FLOATING_BAR_ID}`)) {
            continue;
          }
          if (node.matches && node.matches(TARGET_SELECTOR)) {
            cleanLeadingEmoji(node);
          }
          runCleanup(node);
        }
      }
      if (floatingAuthAllowed) {
        renderFloatingActions();
      }
    });

    observer.observe(document.body, {
      childList: true,
      subtree: true,
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start, { once: true });
  } else {
    start();
  }
})();
