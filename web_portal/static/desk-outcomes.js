// Aggregate-only views inside the staff desks. Read no individual cases or orders here.
window.PhinsDeskOutcomes = (() => {
  'use strict';
  let he = PhinsViewerLanguage.read('en') === 'he';
  const text = (en, hebrew) => he ? hebrew : en;
  const locale = () => he ? 'he-IL' : 'en-US';
  const endpoints = {
    marketplace: '/api/admin/cashflow/marketplace-outcomes',
    underwriting: '/api/assessment-center/underwriting-review'
  };
  const titles = {
    get marketplace() { return text('Order outcomes & cash flow', 'תוצאות הזמנות ותזרים כספים'); },
    get underwriting() { return text('Underwriting review & agent evidence', 'בקרת חיתום ותיעוד עבודת הסוכנים'); }
  };
  function node(tag, value) {
    const el = document.createElement(tag);
    if (value !== undefined) el.textContent = value;
    return el;
  }
  function link(label, href) {
    const el = node('a', label); el.href = href; return el;
  }
  function count(n) {
    if (!Number.isSafeInteger(n) || n < 0) throw Error();
    return n.toLocaleString(locale());
  }
  function metrics(section, items) {
    const dl = node('dl'); dl.className = 'metric-grid';
    for (const [label, value] of items) {
      const cell = node('div'), term = node('dt'), amount = node('dd');
      cell.className = 'metric'; term.append(node('span', label)); amount.append(node('strong', value));
      cell.append(term, amount); dl.append(cell);
    }
    section.append(dl);
  }
  function warning(body, label) {
    const p = node('p', label); p.className = 'desk-warning'; body.append(p);
  }
  function market(body, data) {
    body.append(node('h3', text('Order book · customer price and supplier settlement', 'ספר ההזמנות · המחיר ללקוח והתשלום לספק')),
      node('p', text('Commission comes out of the customer price. The supplier share is split by settlement status; an order is not proof of payment. Orders without a currency follow the order book’s USD default.',
        'העמלה מנוכה מהמחיר ללקוח. חלקו של הספק מוצג לפי מצב התשלום; ההזמנה עצמה אינה אסמכתה לתשלום. בהזמנה ללא מטבע מפורש מוצגת ברירת המחדל של ספר ההזמנות: דולר ארה״ב.')));
    if (!data.cash.length) body.append(node('p', text('No orders recorded.', 'לא נרשמו הזמנות.')));
    for (const line of data.cash) {
      body.append(node('h3', line.currency === 'unknown' ? text('Unrecognized currency', 'מטבע לא מזוהה') : line.currency));
      if (line.currency === 'unknown' || line.incomplete > 0) {
        warning(body, text('Amounts withheld: check the currency and incomplete price splits in Transactions.',
          'הסכומים אינם מוצגים: יש לבדוק את המטבע ואת חלוקת המחיר בלשונית העסקאות.'));
        continue;
      }
      const fmt = new Intl.NumberFormat(locale(), { style: 'currency', currency: line.currency });
      const money = n => { if (!Number.isFinite(n)) throw Error(); return fmt.format(n); };
      metrics(body, [
        [text('Customer price', 'מחיר ללקוח'), money(line.customer_price)],
        [text('Platform commission', 'עמלת הפלטפורמה'), money(line.commission)],
        [text('Supplier share', 'חלק הספק'), money(line.supplier_payout)],
        [text('Ready for admin payout', 'מוכן לתשלום מנהל'), money(line.ready_for_payout != null ? line.ready_for_payout : line.pending)],
        [text('Awaiting customer approval', 'ממתין לאישור לקוח'), money(line.awaiting_customer || 0)],
        [text('Not yet requested', 'טרם נדרש תשלום'), money(line.open || 0)],
        [text('Settled', 'שולם לספק'), money(line.settled)],
        [text('In dispute', 'סכום במחלוקת'), money(line.disputed)]
      ]);
      if (line.orders_not_tying_count > 0) warning(body, text('Price splits to reconcile: ', 'חלוקות מחיר הדורשות התאמה: ') + count(line.orders_not_tying_count));
    }
    body.append(node('h3', text('Delivery and consulting handoffs', 'מסירות ללקוח ומימוש שירותי ייעוץ')),
      node('p', text('Cancelled and refunded orders are excluded. Confirmation requires recorded customer approval. Follow up on approvals and disputes in Settlements.',
        'הזמנות שבוטלו או הוחזרו אינן נכללות. אישור נספר רק אם תועד אישור מהלקוח. ניתן לטפל באישורים ובמחלוקות בלשונית התשלומים לספקים.')));
    const table = node('table'), head = table.createTHead().insertRow();
    for (const label of [text('Order type', 'סוג הזמנה'), text('Orders', 'הזמנות'), text('Awaiting approval', 'ממתינות לאישור'),
      text('Confirmed by customer', 'אושרו בידי הלקוח'), text('Approved by admin', 'אושרו בידי מנהל'), text('Disputed', 'במחלוקת')]) {
      const th = node('th', label); th.scope = 'col'; head.append(th);
    }
    const rows = table.createTBody();
    for (const [key, label] of [['delivery', text('Goods delivery / pickup', 'משלוח מוצרים או איסוף עצמי')],
      ['consulting', text('Consultations', 'ייעוץ')], ['other_service', text('Other services', 'שירותים אחרים')],
      ['unclassified', text('Type not recorded', 'סוג ההזמנה לא תועד')]]) {
      const lane = data.lanes[key], row = rows.insertRow(), th = node('th', label); th.scope = 'row'; row.append(th);
      for (const field of ['orders', 'awaiting', 'confirmed', 'admin_override', 'disputed']) row.insertCell().textContent = count(lane[field]);
    }
    const scroller = node('div'); scroller.className = 'desk-table'; scroller.append(table); body.append(scroller);
  }
  function underwriting(body, {queue, evidence}) {
    body.append(node('h3', text('Review queue', 'תור הבדיקה')),
      node('p', text('Start with senior referrals. Check the policy link and exam requirement before taking a decision. A file can need more than one check.',
        'יש להתחיל בהפניות לחתם בכיר. לפני ההחלטה יש לבדוק אם קיימת פוליסה מקושרת ואם נדרשת בדיקה רפואית. ייתכן שתיק אחד דורש כמה בדיקות.')));
    metrics(body, [
      [text('Open files', 'תיקים פתוחים'), count(queue.open)],
      [text('Referred / senior review', 'הופנו לבדיקה נוספת או לחתם בכיר'), count(queue.senior)],
      [text('No linked policy', 'ללא פוליסה מקושרת'), count(queue.no_policy)],
      [text('Exam requested', 'נדרשת בדיקה רפואית'), count(queue.medical_exam)]
    ]);
    body.append(node('h3', text('Recorded handoffs · all applications', 'תיעוד העברת הטיפול · כלל הבקשות')),
      node('p', text('Phin records intake, the risk engine records a decision-time assessment, and the underwriting bot can supply a report. Counts are files with a stored reference, not automated approvals.',
        'פין מתעד את הקליטה, מנוע הסיכון מתעד הערכה בעת קבלת ההחלטה, ובוט החיתום יכול לצרף דוח. נספרים תיקים עם הפניה מתועדת, לא אישורים אוטומטיים.')));
    metrics(body, [
      [text('Phin intake linked', 'קישור לשיחת קליטה עם פין'), count(evidence.chat)],
      [text('Risk assessment recorded', 'הערכת סיכון מתועדת'), count(evidence.risk_snapshot)],
      [text('Underwriting bot report linked', 'דוח מקושר של בוט החיתום'), count(evidence.bot_report)],
      [text('Decisions differing from recommendation', 'החלטות השונות מההמלצה'), count(evidence.divergence)]
    ]);
    if (!queue.open) body.append(node('p', text('No files currently await review.', 'אין כעת תיקים הממתינים לבדיקה.')));
  }
  async function show(kind, token) {
    const root = document.querySelector(`[data-desk-outcome="${kind}"]`);
    if (!root || !endpoints[kind]) return;
    he = PhinsViewerLanguage.read('en') === 'he';
    labels();
    root.lang = he ? 'he' : 'en'; root.dir = he ? 'rtl' : 'ltr';
    const controls = node('div'); controls.className = 'desk-controls';
    const reload = node('button', text('Refresh summary', 'רענון הסיכום')); reload.type = 'button';
    reload.onclick = () => show(kind, token);
    const languageUrl = new URL(location.href);
    languageUrl.searchParams.set('lang', he ? 'en' : 'he');
    languageUrl.hash = kind === 'marketplace' ? 'marketplace-outcomes' : 'underwriting-review';
    const language = link(he ? 'English' : 'עברית', languageUrl);
    language.onclick = e => {
      if (!e.ctrlKey && !e.metaKey && !e.shiftKey && !e.altKey) {
        e.preventDefault();
        PhinsViewerLanguage.choose(he ? 'en' : 'he');
        location.reload();
      }
    };
    controls.append(reload, language);
    const status = node('p', text('Reading the book…', 'נתוני הספר נטענים…')); status.setAttribute('role', 'status');
    const banner = node('header'), shield = node('img');
    banner.className = 'phins-meeting-banner';
    shield.src = '/phins-logo.svg'; shield.alt = 'PHINS'; shield.width = shield.height = 40;
    banner.append(shield, node('h2', titles[kind]));
    root.replaceChildren(banner, controls, status);
    try {
      if (!token) throw Error();
      const response = await fetch(endpoints[kind], {headers: {Authorization: `Bearer ${token}`}, cache: 'no-store'});
      if (!response.ok) throw Error();
      const data = await response.json(), body = node('div');
      if (kind === 'marketplace') market(body, data); else underwriting(body, data);
      // Older responses cannot replace a newer read or restore its action links.
      if (!root.contains(status)) return;
      status.replaceWith(body);
      const report = node('button', text('Download report (HTML)', 'הורדת דוח (HTML)'));
      report.type = 'button';
      report.onclick = async () => {
        report.disabled = true;
        try {
          // Serialize only the rendered aggregate, never the surrounding staff desk.
          const html = await PhinsDocument.render({lang: root.lang, title: titles[kind],
            eyebrow: titles[kind], body: body.outerHTML,
            footer: text('Source: recorded PHINS workflow', 'מקור: נתוני התהליך המתועדים ב־PHINS')});
          PhinsDocument.save(`PHINS-${kind}-${root.lang}.html`, html);
        } catch (_) {
          warning(controls, text('Report unavailable. Try again.', 'הדוח אינו זמין. נסו שוב.'));
        } finally { report.disabled = false; }
      };
      controls.append(report);
      if (kind === 'marketplace') controls.append(link(text('Review settlements', 'בדיקת תשלומים לספקים'), '#tab-settlements'),
        link(text('Inspect transactions', 'בדיקת עסקאות'), '#tab-transactions'));
      else controls.append(link(text('Open individual review files', 'פתיחת תיקים לבדיקה פרטנית'), '#review-queue'));
    } catch (_) {
      status.textContent = text('Summary unavailable. Check your desk access and retry.', 'הסיכום אינו זמין. יש לבדוק את הרשאת הגישה ולנסות שוב.');
    }
  }
  function labels() {
    he = PhinsViewerLanguage.read('en') === 'he';
    if (document.querySelector('[data-desk-outcome]')) {
      document.documentElement.lang = he ? 'he' : 'en';
      document.documentElement.dir = he ? 'rtl' : 'ltr';
      PhinsViewerLanguage.labels(document, he ? 'he' : 'en');
    }
    document.querySelectorAll('[data-desk-link]').forEach(el => {
      if (titles[el.dataset.deskLink]) {
        el.textContent = titles[el.dataset.deskLink];
        el.lang = he ? 'he' : 'en';
      }
    });
  }
  document.addEventListener('DOMContentLoaded', labels);
  return {show, labels};
})();
