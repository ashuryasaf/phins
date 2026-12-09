// Private, text-only drafts. The page never opens the media library or sends a generation job.
(() => {
  'use strict';
  const root = document.getElementById('supplier-storyboard-editor');
  const $ = id => document.getElementById(`sb-${id}`);
  const path = '/api/supplier/storyboards';
  const copy = {
    heading: ['Private storyboards', 'לוחות סיפור פרטיים'],
    intro: ['Plan a product or service story, scene by scene. Saving a draft does not publish an offer or generate a video.',
      'תכננו סיפור על מוצר או שירות, סצנה אחר סצנה. שמירת טיוטה אינה מפרסמת הצעה ואינה מפיקה סרטון.'],
    library: ['Saved drafts', 'טיוטות שמורות'], empty: ['No saved drafts', 'אין טיוטות שמורות'],
    create: ['New draft', 'טיוטה חדשה'], untitled: ['Unsaved draft', 'טיוטה שלא נשמרה'],
    refresh: ['Reload', 'טעינה מחדש'], prev: ['Previous page', 'העמוד הקודם'], next: ['Next page', 'העמוד הבא'],
    title: ['Storyboard title', 'שם לוח הסיפור'], scene: ['Scene', 'סצנה'],
    visual: ['What the viewer sees', 'מה רואים בסצנה'], narration: ['Narration (optional)', 'קריינות (לא חובה)'],
    seconds: ['Duration in seconds', 'משך בשניות'], total: ['Total seconds', 'משך כולל בשניות'],
    up: ['Move earlier', 'הקדמה'], down: ['Move later', 'דחייה'], remove: ['Remove scene', 'הסרת סצנה'],
    add: ['Add scene', 'הוספת סצנה'], save: ['Save draft', 'שמירת טיוטה'], del: ['Delete draft', 'מחיקת טיוטה'],
    delConfirm: ['Delete this saved draft?', 'למחוק את הטיוטה השמורה?'],
    discard: ['Discard unsaved changes?', 'לוותר על השינויים שלא נשמרו?'],
    saved: ['Draft saved.', 'הטיוטה נשמרה.'], deleted: ['Draft deleted.', 'הטיוטה נמחקה.'],
    invalid: ['Enter a title, a visual direction and 1–120 whole seconds for each scene.',
      'יש להזין שם ללוח, תיאור חזותי לכל סצנה ומשך של 1–120 שניות שלמות.'],
    closed: ['An active supplier desk is required to open private drafts.', 'נדרשת גישה פעילה לשולחן ספק כדי לפתוח טיוטות פרטיות.'],
    readonly: ['Read only. Switch to your approved supplier role to edit.', 'לקריאה בלבד. לעריכה יש לעבור לתפקיד הספק המאושר.'],
    loading: ['Loading…', 'בטעינה…'], conflict: ['The saved draft changed. Reload to see the latest version.',
      'הטיוטה השמורה השתנתה. יש לטעון מחדש כדי לראות את הגרסה העדכנית.'],
    failed: ['Could not complete the request. Reload to check the saved drafts.', 'הבקשה לא הושלמה. טענו מחדש לבדיקת הטיוטות השמורות.']
  };
  let he = PhinsViewerLanguage.read('en') === 'he';
  // The portal language switch must not reload. An unsaved draft stays on the page.
  window.PHINS_I18N_LIVE = true;
  function applyLanguage() {
    root.lang = he ? 'he' : 'en';
    root.dir = he ? 'rtl' : 'ltr';
    PhinsViewerLanguage.labels(document, root.lang);
  }
  applyLanguage();
  let page = 1, total = 0, items = [], draft = null, editable = false, loaded = false;
  let dirty = false, busy = false, message = '', token = '';
  const t = key => copy[key][he ? 1 : 0];
  const blankScene = () => ({visual: '', narration: '', seconds: 5});
  const blank = () => ({
    create_key: Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join(''),
    title: '', scenes: [blankScene()]
  });
  const canLeave = () => !dirty || window.confirm(t('discard'));
  const element = (tag, text) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  function button(parent, key, action, disabled = false) {
    const node = element('button', t(key));
    node.type = 'button'; node.className = 'btn btn-outline';
    node.disabled = disabled; node.onclick = action; parent.append(node);
  }
  function editField(parent, key, kind, value, limit, change) {
    const label = element('label', t(key));
    const node = element(kind === 'textarea' ? kind : 'input');
    if (kind === 'number') { node.type = kind; node.min = 1; node.max = 120; node.step = 1; }
    else { node.maxLength = limit; node.dir = 'auto'; }
    node.readOnly = !editable; node.value = value;
    node.oninput = () => {
      dirty = true; message = ''; $('status').textContent = '';
      change(kind === 'number' ? node.valueAsNumber : node.value);
    };
    label.append(node); parent.append(label);
  }
  function pick(board) {
    draft = board ? structuredClone(board) : (editable ? blank() : null);
    dirty = false;
  }
  function render() {
    root.inert = busy; root.setAttribute('aria-busy', String(busy));
    $('heading').textContent = t('heading'); $('description').textContent = t('intro');
    $('language').textContent = he ? 'English' : 'עברית';
    $('status').textContent = message ? t(message) : (loaded && !editable ? t('readonly') : '');
    const lib = $('library'), editor = $('draft');
    lib.replaceChildren(); editor.replaceChildren();
    if (!loaded) { button(lib, 'refresh', () => load(page)); return; }
    const label = element('label', t('library')), select = element('select');
    if (!draft?.id || !items.some(b => b.id === draft.id)) {
      select.add(new Option(draft?.title || t(items.length ? 'untitled' : 'empty'), draft?.id || ''));
    }
    for (const board of items) select.add(new Option(board.title, board.id));
    select.value = draft?.id || '';
    select.onchange = () => {
      if (canLeave()) { pick(items.find(b => b.id === select.value)); message = ''; }
      render();
    };
    label.append(select); lib.append(label);
    if (editable) button(lib, 'create', () => { if (canLeave()) { pick(null); message = ''; render(); } });
    button(lib, 'refresh', () => { if (canLeave()) load(page, draft?.id); });
    if (page > 1) button(lib, 'prev', () => { if (canLeave()) load(page - 1); });
    if (page * pageSize < total) button(lib, 'next', () => { if (canLeave()) load(page + 1); });
    if (!draft) return;
    editField(editor, 'title', 'text', draft.title, 120, value => { draft.title = value; });
    const duration = element('p');
    const updateTime = () => { duration.textContent = `${t('total')}: ${draft.scenes.reduce((n, s) => n + (s.seconds || 0), 0)}`; };
    const modify = fn => { fn(); dirty = true; message = ''; render(); };
    draft.scenes.forEach((s, i, scenes) => {
      const field = element('fieldset'); field.append(element('legend', `${t('scene')} ${i + 1}`));
      editField(field, 'visual', 'textarea', s.visual, 600, v => { s.visual = v; });
      editField(field, 'narration', 'textarea', s.narration, 1200, v => { s.narration = v; });
      editField(field, 'seconds', 'number', s.seconds, 0, v => { s.seconds = v; updateTime(); });
      if (editable) {
        const row = element('div'); row.className = 'sb-tools';
        const move = j => modify(() => { [scenes[i], scenes[j]] = [scenes[j], scenes[i]]; });
        button(row, 'up', () => move(i - 1), !i);
        button(row, 'down', () => move(i + 1), i === scenes.length - 1);
        button(row, 'remove', () => modify(() => scenes.splice(i, 1)), scenes.length === 1);
        field.append(row);
      }
      editor.append(field);
    });
    updateTime(); editor.append(duration);
    if (editable) {
      const row = element('div'); row.className = 'sb-tools';
      button(row, 'add', () => modify(() => draft.scenes.push(blankScene())), draft.scenes.length >= 16);
      button(row, 'save', () => save(false));
      if (draft.id) button(row, 'del', () => { if (window.confirm(t('delConfirm'))) save(true); });
      editor.append(row);
    }
  }
  let pageSize = 10;
  async function request(url, data) {
    const headers = {Authorization: `Bearer ${token}`};
    if (data) headers['Content-Type'] = 'application/json';
    const r = await fetch(url, {method: data ? 'POST' : 'GET', headers, cache: 'no-store',
      body: data ? JSON.stringify(data) : undefined});
    if (!r.ok) throw Object.assign(new Error(), {status: r.status});
    return r.json();
  }
  function clear() { loaded = editable = dirty = false; items = []; draft = null; page = 1; total = 0; }
  function failed(e) {
    if ([401,403].includes(e.status)) { clear(); message = 'closed'; }
    else message = [404,409].includes(e.status) ? 'conflict' : (e.status === 400 ? 'invalid' : 'failed');
  }
  async function load(target, id, note = '') {
    if (busy) return;
    if (token !== getToken()) { clear(); token = getToken(); target = 1; }
    busy = true; message = 'loading'; render();
    try {
      const data = await request(`${path}?page=${target}`);
      items = data.items; total = data.total; page = data.page; pageSize = data.page_size;
      editable = data.can_edit; loaded = true;
      pick(items.find(b => b.id === id) || items[0]); message = note;
    } catch (e) { failed(e); }
    finally { busy = false; if (token !== getToken()) { clear(); message = 'closed'; } render(); }
  }
  async function save(remove) {
    if (!editable || busy) return;
    if (token !== getToken()) { clear(); return load(1); }
    if (!remove && (!draft.title.trim() || draft.scenes.some(s => !s.visual.trim() ||
        !Number.isInteger(s.seconds) || s.seconds < 1 || s.seconds > 120))) {
      message = 'invalid'; render(); return;
    }
    const data = draft.id ? {id: draft.id, revision: draft.revision} : {create_key: draft.create_key};
    if (!remove) Object.assign(data, {title: draft.title, scenes: draft.scenes});
    busy = true; render();
    try {
      const result = await request(remove ? `${path}/delete` : path, data);
      pick(result.board);
      busy = false; await load(1, result.board?.id, remove ? 'deleted' : 'saved');
    } catch (e) { failed(e); }
    finally { busy = false; if (token !== getToken()) { clear(); message = 'closed'; } render(); }
  }
  document.addEventListener('phins:language', ev => {
    he = !!(ev.detail && ev.detail.lang === 'he');
    applyLanguage();
    render(); // Keep the draft and revision, including unsaved edits.
  });
  $('language').onclick = () => {
    const next = he ? 'en' : 'he';
    PhinsViewerLanguage.choose(next);
    if (window.PhinsI18n && PhinsI18n.applyLive) PhinsI18n.applyLive(next);
    else {
      he = next === 'he';
      applyLanguage();
      render();
    }
  };
  window.addEventListener('storage', ev => {
    if (ev.key === 'phins_token' || ev.key === null) { clear(); message = 'closed'; render(); }
  });
  window.SupplierStoryboards = {open() { if (!loaded || token !== getToken()) load(1); }};
})();
