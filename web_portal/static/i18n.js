/**
 * PHINS i18n engine
 * =================
 * Lightweight client-side localization used by the customer journey pages.
 *
 * How it works:
 *  - The active language is stored in localStorage under "phins_language".
 *  - Dictionaries live at /locales/{lang}.json with the shape:
 *      { "dir": "rtl", "name": "עברית", "keys": {...}, "strings": {...} }
 *    "strings" maps exact English source text -> translated text and is applied
 *    to text nodes and safe attributes. "keys" backs data-i18n="key" lookups.
 *  - A MutationObserver re-translates content rendered later by page scripts,
 *    so dynamically injected rows/messages are localized too.
 *  - When the dictionary declares dir=rtl the whole document flips to RTL
 *    (styling handled by /i18n-rtl.css).
 *  - URL hashes stay English anchors (#archive, #review-queue). Switching
 *    language reloads the same hash and never renames it.
 *  - Record cells, authored data-he labels, desk outcome panels, and option
 *    labels that are themselves the submitted value are not rewritten.
 *
 * Usage: include <script src="/i18n.js"></script> in <head> (not deferred, so
 * the dir attribute applies before first paint). Optional page hooks:
 *  - <element data-i18n="key">           translate content by key
 *  - <element data-no-i18n>              never translate this subtree
 *  - <element data-he="עברית">           authored label; viewer-language owns it
 *  - window.PHINS_I18N_NO_TOGGLE = true  suppress the floating toggle
 *  - window.PHINS_I18N_LIVE = true       switch in place (keeps an unsaved draft)
 *  - PhinsI18n.setLanguage('he'|'en')    switch programmatically
 *  - PhinsI18n.applyLive('he'|'en')      same language, no reload
 */
(function () {
  'use strict';

  var LANG_STORAGE_KEY = 'phins_language';
  var DEFAULT_LANG = 'en';
  var TRANSLATED_LANGS = { he: 'עברית' };
  var ATTRS = ['placeholder', 'title', 'alt', 'aria-label'];
  var SKIP_TAGS = { SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, CODE: 1, PRE: 1, TEXTAREA: 1 };
  // Identifiers, seals, and English URL anchors are data. They stay as stored.
  var RECORD_TEXT = /^(?:[A-Z]{2,12}-[A-Z0-9][A-Z0-9-]{2,}|[0-9a-fA-F]{16,}|#[A-Za-z0-9_-]+)$/;

  var dict = null;
  var cached = null;
  var observer = null;
  var applyGen = 0;
  var paintedLang = null;
  var originalTitle = null;
  var textOriginals = typeof WeakMap === 'function' ? new WeakMap() : null;
  var attrOriginals = typeof WeakMap === 'function' ? new WeakMap() : null;

  function safeGet(key) {
    try { return window.localStorage.getItem(key); } catch (e) { return null; }
  }
  function safeSet(key, value) {
    try { window.localStorage.setItem(key, value); } catch (e) { /* private mode */ }
  }

  function explicitLang() {
    try {
      var requested = new URLSearchParams(window.location.search).get('lang');
      if (requested === 'he' || requested === 'en') return requested;
    } catch (e) { /* a missing URL still uses the saved choice */ }
    var l = safeGet(LANG_STORAGE_KEY) || DEFAULT_LANG;
    return TRANSLATED_LANGS[l] ? l : DEFAULT_LANG;
  }

  function currentLang() {
    return explicitLang();
  }

  function lookup(text) {
    if (!dict || !text) return null;
    var exact = dict.strings[text];
    if (exact) return exact;
    // Tolerate a leading emoji/symbol prefix (e.g. "📊 Reports")
    var m = text.match(/^([^A-Za-z]*)([A-Za-z].*?)([^A-Za-z0-9%$)?!.']*)$/);
    if (m && m[2]) {
      var core = dict.strings[m[2]];
      if (core) return (m[1] || '') + core + (m[3] || '');
    }
    // Number-tolerant patterns: "What is 12 + 7?" matches "What is # + #?"
    if (dict.patterns && /\d/.test(text)) {
      var normalized = text.replace(/\d+(?:\.\d+)?/g, '#');
      var tmpl = dict.patterns[normalized];
      if (tmpl) {
        var nums = text.match(/\d+(?:\.\d+)?/g) || [];
        var i = 0;
        return tmpl.replace(/#/g, function () { return i < nums.length ? nums[i++] : '#'; });
      }
    }
    return null;
  }

  function locksRecord(el) {
    if (!el || el.nodeType !== 1) return false;
    if (SKIP_TAGS[el.tagName] || el.hasAttribute('data-no-i18n') || el.hasAttribute('data-he') || el.getAttribute('translate') === 'no') return true;
    if (el.hasAttribute('data-desk-outcome') || el.hasAttribute('data-phins-data')) return true;
    // Table cells hold stored records. Headers (th) remain translatable chrome.
    if (el.tagName === 'TD') return true;
    // An option with no value attribute submits its label. Leave that label.
    if (el.tagName === 'OPTION' && !el.hasAttribute('value')) return true;
    if (el.classList && (el.classList.contains('checksum') || el.classList.contains('mono') || el.classList.contains('hash'))) return true;
    return false;
  }

  function sourceText(node) {
    if (textOriginals && textOriginals.has(node)) return textOriginals.get(node);
    return node.nodeValue;
  }

  function translateTextNode(node) {
    if (!dict) return;
    var value = sourceText(node);
    if (!value || !/[A-Za-z]/.test(value)) return;
    var trimmed = value.replace(/\s+/g, ' ').trim();
    if (RECORD_TEXT.test(trimmed)) return;
    if (textOriginals && !textOriginals.has(node)) textOriginals.set(node, node.nodeValue);
    var translated = lookup(trimmed);
    var lead = value.match(/^\s*/)[0];
    var tail = value.match(/\s*$/)[0];
    var next = translated && translated !== trimmed ? lead + translated + tail : value;
    if (node.nodeValue !== next) node.nodeValue = next;
  }

  function isSkipped(el) {
    for (var n = el; n && n.nodeType === 1; n = n.parentElement) {
      if (locksRecord(n)) return true;
    }
    return false;
  }

  function rememberAttr(el, attr, value) {
    if (!attrOriginals) return value;
    var bag = attrOriginals.get(el);
    if (!bag) { bag = {}; attrOriginals.set(el, bag); }
    if (!Object.prototype.hasOwnProperty.call(bag, attr)) bag[attr] = value;
    return bag[attr];
  }

  function translateElementAttrs(el) {
    if (isSkipped(el) || !dict) return;
    for (var i = 0; i < ATTRS.length; i++) {
      var attr = ATTRS[i];
      var v = el.getAttribute && el.getAttribute(attr);
      if (!v) continue;
      var source = rememberAttr(el, attr, v);
      var tr = lookup(String(source).trim());
      var nextAttr = tr || source;
      if (el.getAttribute(attr) !== nextAttr) el.setAttribute(attr, nextAttr);
    }
    // Buttons/submits keep their submitted value untouched except display-only inputs
    if ((el.tagName === 'INPUT') && (el.type === 'button' || el.type === 'submit')) {
      var bv = el.getAttribute('value');
      if (bv) {
        var sourceValue = rememberAttr(el, 'value', bv);
        var btr = lookup(String(sourceValue).trim());
        var nextValue = btr || sourceValue;
        if (el.getAttribute('value') !== nextValue) el.setAttribute('value', nextValue);
      }
    }
    var key = el.getAttribute && el.getAttribute('data-i18n');
    if (key && dict.keys && dict.keys[key]) {
      rememberAttr(el, 'data-i18n-text', el.textContent);
      if (el.textContent !== dict.keys[key]) el.textContent = dict.keys[key];
    }
  }

  function translateTree(root) {
    if (!dict) return;
    if (root.nodeType === 3) {
      if (!isSkipped(root.parentElement)) translateTextNode(root);
      return;
    }
    if (root.nodeType !== 1 && root.nodeType !== 9 && root.nodeType !== 11) return;
    if (root.nodeType === 1) {
      if (isSkipped(root)) return;
      translateElementAttrs(root);
    }
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT, {
      acceptNode: function (n) {
        if (n.nodeType === 1 && locksRecord(n)) {
          return NodeFilter.FILTER_REJECT; // skip the whole subtree
        }
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    var node;
    while ((node = walker.nextNode())) {
      if (node.nodeType === 1) translateElementAttrs(node);
      else if (node.nodeType === 3) translateTextNode(node);
    }
  }

  function translateTitle() {
    if (originalTitle == null) originalTitle = document.title;
    if (!dict) {
      document.title = originalTitle;
      return;
    }
    var tr = lookup(originalTitle.trim());
    document.title = tr || originalTitle;
  }

  function restoreAll() {
    translateTitle();
    if (!document.body) return;
    var walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
    var node;
    while ((node = walker.nextNode())) {
      if (node.nodeType === 3) {
        if (textOriginals && textOriginals.has(node)) node.nodeValue = textOriginals.get(node);
      } else if (attrOriginals && attrOriginals.has(node)) {
        var bag = attrOriginals.get(node);
        for (var attr in bag) {
          if (attr === 'data-i18n-text') node.textContent = bag[attr];
          else node.setAttribute(attr, bag[attr]);
        }
      }
    }
  }

  function startObserver() {
    if (observer || !dict) return;
    observer = new MutationObserver(function (mutations) {
      for (var i = 0; i < mutations.length; i++) {
        var m = mutations[i];
        if (m.type === 'characterData') {
          if (m.target.parentElement && !isSkipped(m.target.parentElement)) translateTextNode(m.target);
        } else if (m.type === 'childList') {
          for (var j = 0; j < m.addedNodes.length; j++) translateTree(m.addedNodes[j]);
        }
      }
    });
    observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  }

  function applyDirection(lang) {
    var rtl = dict && dict.dir === 'rtl';
    document.documentElement.setAttribute('lang', lang);
    document.documentElement.setAttribute('dir', rtl ? 'rtl' : 'ltr');
    if (rtl) document.documentElement.classList.add('phins-rtl');
    else document.documentElement.classList.remove('phins-rtl');
  }

  function selectorIsVisible() {
    var sel = document.getElementById('language-selector');
    if (!sel) return false;
    var style = window.getComputedStyle(sel);
    return style.display !== 'none' && style.visibility !== 'hidden';
  }

  function markToggle(lang) {
    var wrap = document.getElementById('phins-lang-toggle');
    if (!wrap) return;
    var buttons = wrap.querySelectorAll('button');
    for (var i = 0; i < buttons.length; i++) {
      var on = buttons[i].getAttribute('data-lang') === lang;
      buttons[i].className = 'phins-lang-btn' + (on ? ' active' : '');
    }
  }

  function injectToggle(lang) {
    if (window.PHINS_I18N_NO_TOGGLE) return;
    // A visible page selector is enough. A selector hidden by a narrow
    // layout (admin, max-width 1024px) still needs this control.
    if (selectorIsVisible()) return;
    if (document.getElementById('phins-lang-toggle')) {
      markToggle(lang);
      return;
    }
    var wrap = document.createElement('div');
    wrap.id = 'phins-lang-toggle';
    wrap.setAttribute('data-no-i18n', '');
    wrap.setAttribute('role', 'group');
    wrap.setAttribute('aria-label', 'Language / שפה');
    var langs = [['en', 'EN'], ['he', 'עברית']];
    for (var i = 0; i < langs.length; i++) {
      (function (code, label) {
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.textContent = label;
        btn.setAttribute('data-lang', code);
        btn.className = 'phins-lang-btn' + (lang === code ? ' active' : '');
        btn.addEventListener('click', function () { window.PhinsI18n.setLanguage(code); });
        wrap.appendChild(btn);
      })(langs[i][0], langs[i][1]);
    }
    document.body.appendChild(wrap);
  }

  function syncToggle() {
    var existing = document.getElementById('phins-lang-toggle');
    if (window.PHINS_I18N_NO_TOGGLE || selectorIsVisible()) {
      if (existing) existing.remove();
      return;
    }
    injectToggle(currentLang());
  }

  function onReady(fn) {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', fn);
    else fn();
  }

  function paint(lang) {
    dict = lang === DEFAULT_LANG ? null : cached;
    if (observer) { observer.disconnect(); observer = null; }
    restoreAll();
    applyDirection(lang);
    if (dict) {
      translateTitle();
      if (document.body) translateTree(document.body);
      startObserver();
    }
    syncToggle();
    markToggle(lang);
    paintedLang = lang;
    document.dispatchEvent(new CustomEvent('phins:language', { detail: { lang: lang } }));
  }

  function loadDictionary(lang, done) {
    if (lang === DEFAULT_LANG) { done(); return; }
    if (cached) { done(); return; }
    fetch('/locales/' + lang + '.json', { cache: 'default' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        d.strings = d.strings || {};
        d.keys = d.keys || {};
        cached = d;
        done();
      })
      .catch(function () { /* stay in English */ });
  }

  // A WHATWG path may be "//host/page". location.replace treats that as a
  // scheme-relative URL and leaves this origin. Only a same-origin path is used.
  function sameOriginTarget(url, hash) {
    if (!url) return null;
    var path = url.pathname || '';
    if (path.charAt(0) !== '/' || path.charAt(1) === '/' || path.indexOf('\\') !== -1) return null;
    var target = path + url.search + (hash || '');
    try {
      if (new URL(target, window.location.origin).origin !== window.location.origin) return null;
    } catch (e) {
      return null;
    }
    return target;
  }

  function applyLive(lang) {
    var next = TRANSLATED_LANGS[lang] ? lang : DEFAULT_LANG;
    var gen = ++applyGen;
    safeSet(LANG_STORAGE_KEY, next);
    var url;
    try { url = new URL(window.location.href); } catch (e) { url = null; }
    var hash = url ? url.hash : (window.location.hash || '');
    if (url && url.searchParams.has('lang')) url.searchParams.set('lang', next);
    if (url) url.hash = hash;
    var nextHref = sameOriginTarget(url, hash);
    var here = window.location.pathname + window.location.search + (window.location.hash || '');
    if (nextHref && nextHref !== here) {
      try { history.replaceState(history.state, '', nextHref); } catch (e) { /* stay on this document */ }
    }
    loadDictionary(next, function () {
      if (gen !== applyGen) return;
      paint(next);
    });
  }

  function boot() {
    var started = applyGen;
    var lang = currentLang();
    window.addEventListener('resize', syncToggle);
    loadDictionary(lang, function () {
      onReady(function () {
        // applyLive moves applyGen. A card picker only writes the stored
        // language, so that choice must not repaint the rest of the page.
        // A live switch that already ran owns the paint.
        if (started !== applyGen) {
          if (paintedLang) {
            document.dispatchEvent(new CustomEvent('phins:i18n-ready', { detail: { lang: paintedLang } }));
          }
          return;
        }
        if (lang !== DEFAULT_LANG && !cached) return;
        if (paintedLang !== lang) paint(lang);
        document.dispatchEvent(new CustomEvent('phins:i18n-ready', { detail: { lang: paintedLang } }));
      });
    });
  }

  window.PhinsI18n = {
    get lang() { return currentLang(); },
    t: function (key) {
      if (!dict) return key;
      return (dict.keys && dict.keys[key]) || lookup(key) || key;
    },
    applyLive: applyLive,
    setLanguage: function (lang) {
      var next = TRANSLATED_LANGS[lang] ? lang : DEFAULT_LANG;
      if (window.PHINS_I18N_LIVE) {
        applyLive(next);
        return;
      }
      safeSet(LANG_STORAGE_KEY, next);
      // Reload so the whole page renders in the selected language.
      // The hash is an English anchor and is written back unchanged.
      var url;
      try { url = new URL(window.location.href); } catch (e) { url = null; }
      var hash = url ? url.hash : (window.location.hash || '');
      if (url && url.searchParams.has('lang')) url.searchParams.set('lang', next);
      if (url) url.hash = hash;
      var nextHref = sameOriginTarget(url, hash);
      var here = window.location.pathname + window.location.search + (window.location.hash || '');
      if (nextHref && nextHref !== here) {
        window.location.replace(nextHref);
        return;
      }
      window.location.reload();
    },
    translate: function (root) { translateTree(root || document.body); }
  };

  boot();
})();
