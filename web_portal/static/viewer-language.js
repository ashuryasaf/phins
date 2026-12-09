// Language for parallel, authored views that can switch without reloading a draft.
// Only an explicit choice changes the viewer's existing PHINS browser preference.
window.PhinsViewerLanguage = (() => {
  'use strict';
  const key = 'phins_language';
  const valid = value => value === 'he' || value === 'en';
  function read(fallback) {
    const requested = new URL(location.href).searchParams.get('lang');
    if (valid(requested)) return requested;
    try {
      const saved = localStorage.getItem(key);
      if (valid(saved)) return saved;
    } catch (_) { /* A URL choice still works with storage blocked. */ }
    return fallback;
  }
  function choose(lang) {
    if (!valid(lang)) return;
    const url = new URL(location.href);
    const hash = url.hash;
    url.searchParams.set('lang', lang);
    // Hashes are English anchors on every language. Do not rename them.
    url.hash = hash;
    const path = url.pathname || '';
    const target = path + url.search + hash;
    // A path that starts with "//" is scheme-relative. Leave the address alone.
    if (path.startsWith('/') && !path.startsWith('//') && !path.includes('\\')) {
      try {
        const resolved = new URL(target, location.origin);
        if (resolved.origin === location.origin) history.replaceState(history.state, '', target);
      } catch (_) { /* stay on this document */ }
    }
    try { localStorage.setItem(key, lang); } catch (_) {}
  }
  const english = new WeakMap();
  function labels(root, lang) {
    // Only authored labels opt in. Never translate record values, free text,
    // count badges or a form control's current value.
    root.querySelectorAll('[data-he]').forEach(el => {
      if (!english.has(el)) english.set(el, el.textContent);
      el.textContent = lang === 'he' ? el.dataset.he : english.get(el);
      el.lang = lang;
    });
  }
  return {read, choose, labels, key, valid};
})();
