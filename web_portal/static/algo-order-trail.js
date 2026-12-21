/**
 * Algo order trail on /cashflow-integrity.html.
 * Reads GET /api/admin/cashflow/algo-order-trail. A read of the books only:
 * this panel has no control that changes a row, a seal, or a balance.
 */
(function () {
  var root = document.getElementById('algo-order-trail');
  if (!root) return;

  var CLASS_LABEL = {
    failed_order: 'Not executed',
    filled: 'Filled',
    unconfirmed: 'Unconfirmed',
  };
  var CLASS_TAG = { failed_order: 'attention', filled: 'clear', unconfirmed: 'watch' };
  var REASON = {
    order_on_hand: 'The order is on the order list.',
    order_not_on_hand: 'The order is not on the order list this server holds.',
    no_order_id: 'The ledger row carries no order id.',
    order_on_hand_differs: 'The order list has this id for a different order.',
    row_status: 'The ledger row kept the order\u2019s status from the order list, and its seal verifies.',
    status_not_sealed: 'The ledger row carries an order status, but its seal does not cover it.',
    status_not_from_order_list: 'The ledger row carries an order status that did not come from the order list.',
    row_statuses_differ: 'The ledger rows of this order carry different order statuses.',
  };
  var FLAG = {
    broken_seal: 'a seal does not verify',
    no_trade_row: 'no balance row',
    repeated_trade_row: 'more than one balance row',
    unreadable_amount: 'an amount could not be read',
    balance_not_updated: 'the balance row records that the algo balance was not moved',
    balance_move_not_recorded: 'the balance row does not record whether the algo balance was moved',
    side_not_lowercase: 'the side was not recorded in lowercase, and a row like that was booked as a sale',
    row_status_differs_from_order_list: 'the status on the row differs from the order list',
    status_not_sealed: 'the status on the row is not covered by its seal',
    status_not_from_order_list: 'the status on the row did not come from the order list',
  };

  var verdictEl = document.getElementById('algo-trail-verdict');
  var basisEl = document.getElementById('algo-trail-basis');
  var bodyEl = document.getElementById('algo-trail-body');
  var customersEl = document.getElementById('algo-trail-customers');
  var ordersEl = document.getElementById('algo-trail-orders');
  var stampEl = document.getElementById('algo-trail-stamp');
  var classEl = document.getElementById('algo-trail-class');
  var prevBtn = document.getElementById('algo-trail-prev');
  var nextBtn = document.getElementById('algo-trail-next');
  var refreshBtn = document.getElementById('algo-trail-refresh');
  var page = 1;
  var pageSize = 25;

  function token() {
    try {
      return localStorage.getItem('phins_token') || sessionStorage.getItem('phins_token') || '';
    } catch (e) {
      return '';
    }
  }

  function headers() {
    var h = { Accept: 'application/json' };
    var t = token();
    if (t) h.Authorization = 'Bearer ' + t;
    return h;
  }

  function money(value) {
    if (value === null || value === undefined) return '—';
    var number = Number(value);
    if (!isFinite(number)) return '—';
    var text = Math.abs(number).toLocaleString(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    return (number < 0 ? '−$' : '$') + text;
  }

  function count(number, word) {
    var n = Number(number || 0);
    return n + ' ' + word + (n === 1 ? '' : 's');
  }

  function el(tag, text, className) {
    var node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }

  function table(head, rows) {
    var t = document.createElement('table');
    var thead = document.createElement('thead');
    var hr = document.createElement('tr');
    head.forEach(function (h) {
      hr.appendChild(el('th', h.label, h.amt ? 'amt' : ''));
    });
    thead.appendChild(hr);
    t.appendChild(thead);
    var tbody = document.createElement('tbody');
    rows.forEach(function (cells) {
      var tr = document.createElement('tr');
      cells.forEach(function (cell) { tr.appendChild(cell); });
      tbody.appendChild(tr);
    });
    t.appendChild(tbody);
    return t;
  }

  function pair(book) {
    if (!book) return '—';
    return money(book.available) + ' available · ' + money(book.in_positions) + ' in positions';
  }

  // Rows written before a row recorded whether it moved the algo balance.
  function unrecorded(book) {
    if (!book || !book.rows) return '';
    return ' · ' + book.rows + (book.rows === 1 ? ' balance row does' : ' balance rows do') +
      ' not record whether the balance was moved; if so: ' + pair(book);
  }

  function paintCustomers(customers) {
    customersEl.textContent = '';
    if (!customers.length) return;
    var head = [
      { label: 'Customer' },
      { label: 'Algo balance as stored' },
      { label: 'Moved by orders not executed' },
      { label: 'Stored balance less those moves' },
      { label: 'Unconfirmed orders', amt: true },
      { label: 'Filled orders', amt: true },
    ];
    var rows = customers.map(function (c) {
      var moved = c.moved || {};
      var failed = moved.failed_order || {};
      var who = el('td', null, 'who');
      who.appendChild(el('strong', c.name || c.customer_id));
      if (c.name && c.name !== c.customer_id) who.appendChild(document.createTextNode(c.customer_id));
      var stored = el('td', pair(c.stored_balance), 'wrap');
      if (c.available_below_zero) {
        stored.appendChild(document.createElement('br'));
        stored.appendChild(el('span', 'available is below zero', 'tag attention'));
      }
      var unconfirmed = moved.unconfirmed || {};
      var filled = moved.filled || {};
      return [
        who,
        stored,
        el('td', failed.orders ? failed.orders + ' · ' + pair(failed) + unrecorded(failed.move_not_recorded) : 'None', 'wrap'),
        el('td', c.without_failed_orders ? pair(c.without_failed_orders) + ' (not applied)'
          : c.without_failed_orders_if_rows_moved
            ? pair(c.without_failed_orders_if_rows_moved) + ' if those rows moved the balance (not applied)'
            : '—', 'wrap'),
        el('td', (unconfirmed.orders || 0) + ' · ' + money(unconfirmed.value), 'amt'),
        el('td', (filled.orders || 0) + ' · ' + money(filled.value), 'amt'),
      ];
    });
    customersEl.appendChild(table(head, rows));
  }

  function paintOrders(items) {
    ordersEl.textContent = '';
    if (!items.length) {
      ordersEl.appendChild(el('p', 'No order in this view.', 'note'));
      return;
    }
    var head = [
      { label: 'Order' },
      { label: 'Trade' },
      { label: 'Value', amt: true },
      { label: 'Status' },
      { label: 'Evidence' },
      { label: 'Ledger rows and seals' },
    ];
    var rows = items.map(function (item) {
      var evidence = item.evidence || {};
      var statusCell = document.createElement('td');
      statusCell.appendChild(el('span', CLASS_LABEL[item['class']] || item['class'], 'tag ' + (CLASS_TAG[item['class']] || 'watch')));
      var why = REASON[evidence.reason] || '';
      if (evidence.order_on_hand || evidence.reason === 'row_status') {
        why += ' Status: ' + (evidence.order_status || 'unknown') + '.';
        if (evidence.failure_reason) why += ' ' + evidence.failure_reason + '.';
        if (evidence.account_id) why += ' Savings account: ' + evidence.account_id + '.';
      }
      (item.flags || []).forEach(function (flag) {
        why += ' Flag: ' + (FLAG[flag] || flag) + '.';
      });
      var ledger = el('td', null, 'wrap');
      (item.rows || []).forEach(function (row, index) {
        if (index) ledger.appendChild(document.createElement('br'));
        ledger.appendChild(el('code', row.tx_id));
        var seal = row.seal || {};
        ledger.appendChild(document.createTextNode(
          ' ' + row.type + ' · seal ' + (seal.valid ? 'verifies' : 'does not verify (' + (seal.reason || 'unknown') + ')')
        ));
      });
      var order = el('td', null, 'who');
      order.appendChild(el('strong', item.order_id || 'No order id'));
      order.appendChild(document.createTextNode(String(item.recorded_at || '').replace('T', ' ').slice(0, 19)));
      order.appendChild(document.createElement('br'));
      order.appendChild(document.createTextNode(item.customer_id || ''));
      return [
        order,
        el('td', String(item.side || '').toUpperCase() + ' ' + (item.symbol || '')),
        el('td', money(item.value), 'amt'),
        statusCell,
        el('td', why, 'wrap'),
        ledger,
      ];
    });
    ordersEl.appendChild(table(head, rows));
  }

  function held(evidence) {
    var by = evidence.orders_on_hand_by_status || {};
    var parts = Object.keys(by).map(function (status) { return by[status] + ' ' + status; });
    return parts.length ? ' (' + parts.join(', ') + '; an order that was not executed has no ledger row)' : '';
  }

  function paint(trail) {
    var summary = trail.summary || {};
    var by = summary.by_class || {};
    var failed = by.failed_order || {};
    var unconfirmed = by.unconfirmed || {};
    var filled = by.filled || {};
    if (verdictEl) {
      if (failed.orders) {
        verdictEl.textContent = failed.orders + ' not executed';
        verdictEl.className = 'bad';
      } else if (unconfirmed.orders) {
        verdictEl.textContent = unconfirmed.orders + ' unconfirmed';
        verdictEl.className = 'warn';
      } else {
        verdictEl.textContent = summary.orders ? 'all filled' : 'no orders';
        verdictEl.className = 'ok';
      }
    }
    var evidence = trail.evidence || {};
    if (basisEl) basisEl.textContent = evidence.basis || '';
    if (bodyEl) {
      bodyEl.textContent =
        count(summary.orders, 'order') + ' on ' + count(summary.rows, 'ledger row') + ', ' +
        count(summary.customers, 'customer') + '. ' +
        'Not executed: ' + (failed.orders || 0) + ' (' + money(failed.value) + '). ' +
        'Unconfirmed: ' + (unconfirmed.orders || 0) + ' (' + money(unconfirmed.value) + '). ' +
        'Filled: ' + (filled.orders || 0) + ' (' + money(filled.value) + '). ' +
        'Seals that do not verify: ' + (summary.broken_seals || 0) + '. ' +
        'Balance rows that do not record whether the algo balance was moved: ' +
        (summary.rows_move_not_recorded || 0) + '. ' +
        'Orders on the list this server holds: ' + (evidence.orders_on_hand || 0) + held(evidence) + '.';
    }
    paintCustomers(trail.customers || []);
    paintOrders(trail.items || []);
    var total = trail.total || 0;
    var pages = Math.max(1, Math.ceil(total / (trail.page_size || pageSize)));
    page = trail.page || 1;
    if (prevBtn) prevBtn.disabled = page <= 1;
    if (nextBtn) nextBtn.disabled = page >= pages;
    if (stampEl) {
      stampEl.textContent = 'Page ' + page + ' of ' + pages + ' · ' + count(total, 'order') + ' in this view';
    }
  }

  function refresh() {
    if (bodyEl) bodyEl.textContent = 'Reading the algo order trail…';
    var query = '?page=' + page + '&page_size=' + pageSize;
    if (classEl && classEl.value) query += '&class=' + encodeURIComponent(classEl.value);
    return fetch('/api/admin/cashflow/algo-order-trail' + query, { headers: headers() })
      .then(function (r) {
        return r.json().then(function (body) {
          return { ok: r.ok, body: body };
        });
      })
      .then(function (pack) {
        if (!pack.ok) {
          if (bodyEl) {
            bodyEl.textContent = (pack.body && pack.body.error) || 'Could not read the algo order trail.';
          }
          return;
        }
        paint(pack.body || {});
      })
      .catch(function () {
        if (bodyEl) bodyEl.textContent = 'Could not reach the algo order trail.';
      });
  }

  if (refreshBtn) refreshBtn.addEventListener('click', refresh);
  if (classEl) classEl.addEventListener('change', function () { page = 1; refresh(); });
  if (prevBtn) prevBtn.addEventListener('click', function () { if (page > 1) { page -= 1; refresh(); } });
  if (nextBtn) nextBtn.addEventListener('click', function () { page += 1; refresh(); });
  refresh();
})();
