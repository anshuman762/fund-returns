/* Fund page. Everything shown is read from the payload fund:<scheme_code>; this file only formats it. */
(function () {
  'use strict';
  var el = FR.el;
  document.getElementById('hdr').innerHTML = FR.headerHtml('fund');
  FR.sampleBanner();
  var main = document.getElementById('main');
  var code = new URLSearchParams(location.search).get('code');
  if (!code || !/^\d+$/.test(code)) { FR.showError('Open a fund from the search box or the home page (fund.html?code=SCHEME_CODE).'); return; }

  FR.load(['status', 'index', 'fund:' + code]).then(function (d) {
    if (d.index) FR.search(document.getElementById('s'), document.getElementById('sres'), document.getElementById('sstat'), d.index);
    var f = d['fund:' + code];
    if (!f) { FR.showError('No fund with scheme code ' + code + ' is in the data. It may be inactive or not loaded yet.'); return; }
    render(f, d.status || {});
  }).catch(function (e) { FR.showError(e.message); });

  function neg(v) { return v != null && FR.isNeg(v); }
  function pctCell(v, reason, cls) {
    if (v == null) return el('td', { class: cls || '' }, [el('span', { class: 'nullv', 'aria-label': 'not available', text: '\u2014' }), el('span', { class: 'why', text: FR.reasonText(reason) })]);
    return el('td', { class: (cls || '') + (neg(v) ? ' neg' : '') , text: FR.pct(v) });
  }
  function th(label, helpKey, extra) {
    return el('th', { scope: 'col' }, [el('span', { style: 'display:inline-flex;align-items:center;gap:4px' }, [label, FR.tip(FR.HELP[helpKey] || '', label)])]);
  }

  function render(f, status) {
    document.title = f.name + ' | fund-returns';
    main.removeAttribute('aria-busy'); main.innerHTML = '';
    var rules = status.rules || {};
    var asOf = FR.date(f.asOf);
    var parts = [];

    parts.push(el('div', { class: 'crumbs' }, [f.category || '']));
    parts.push(el('section', { class: 'fh' }, [
      el('div', { class: 'l' }, [el('h1', { text: f.name }), el('div', { class: 'badges' }, [
        f.amc ? el('span', { class: 'badge', text: f.amc }) : null, el('span', { class: 'badge', text: f.plan }),
        el('span', { class: 'badge', text: 'Scheme code ' + f.code })])]),
      el('div', { class: 'r' }, [el('span', { class: 's', text: 'NAV on ' + FR.date(f.navDate) }), el('span', { class: 'big', text: FR.nav(f.nav) })])]));

    // status chips: derived only from what the payload holds
    var withVal = f.returns.filter(function (r) { return r.value != null; });
    var checked = f.returns.filter(function (r) { return r.check; });
    var nullAgreed = checked.filter(function (r) { return r.value == null; }).length;
    var allOk = rules.tolerance != null && checked.length && checked.every(function (r) { return r.check.agreedNull || FR.lte(r.check.relDiff, rules.tolerance); });
    var chips = el('section', { class: 'badges', 'aria-label': 'Checks' });
    if (f.inactive) chips.appendChild(el('span', { class: 'chip warn', text: 'Inactive: no recent NAV, figures are as of ' + asOf }));
    if (checked.length) {
      chips.appendChild(el('span', { class: 'chip ' + (allOk ? 'ok' : 'warn') }, [
        allOk && checked.length === f.returns.length ? 'All ' + checked.length + ' return figures confirmed by the independent calculator'
          + (nullAgreed ? ' (' + nullAgreed + ' of them: both calculators find no value, for the same reason)' : '')
          : checked.length + ' of ' + f.returns.length + ' return figures checked by the independent calculator']));
    } else chips.appendChild(el('span', { class: 'chip', text: 'No independent check stored for this fund yet' }));
    var am = FR.amfi(status.amfiComparison);
    chips.appendChild(el('span', { class: 'chip warn', text: 'AMFI comparison ' + am.state + (am.note ? ': ' + am.note : '') }));
    chips.appendChild(el('span', { class: 'chip', text: 'Rulebook ' + f.metricsVersion + (status.computedAt ? ' \u00B7 computed ' + FR.date(FR.istParts(status.computedAt).date) + ', ' + FR.istParts(status.computedAt).time : (f.computedAt ? ' \u00B7 computed ' + FR.date(f.computedAt) : '')) }));
    parts.push(chips);

    // returns table
    var hr = el('tr', null, [el('th', { scope: 'col' }, [el('span', { class: 'sr-only', text: 'Row' })])]);
    f.returns.forEach(function (r) { hr.appendChild(th(r.label, r.metric)); });
    var rows = [];
    var r1 = el('tr', { class: 'r1' }, [el('th', { scope: 'row', text: 'This fund' })]);
    f.returns.forEach(function (r) { r1.appendChild(pctCell(r.value, r.reason)); });
    rows.push(r1);
    if (f.returns.some(function (r) { return r.check; })) {
      var r2 = el('tr', { class: 'sub' }, [el('th', { scope: 'row' }, [el('span', { style: 'display:inline-flex;align-items:center;gap:4px' }, ['Independent check', FR.tip(FR.HELP.independent, 'the independent check')])])]);
      f.returns.forEach(function (r) { if (!r.check) r2.appendChild(el('td', { 'aria-label': 'no independent check', text: '\u2014' }));
        else if (r.check.agreedNull) r2.appendChild(el('td', { 'aria-label': 'both calculators find no value' }, [el('span', { class: 'nullv', text: '\u2014' }), el('span', { class: 'why', text: 'Also no value, same reason' })]));
        else r2.appendChild(el('td', { class: neg(r.check.value) ? 'neg' : '', title: 'Relative gap to the engine: ' + r.check.relDiff, text: FR.pct(r.check.value) })); });
      rows.push(r2);
    }
    var r3 = el('tr', { class: 'sub' }, [el('th', { scope: 'row', text: 'Measured as' })]);
    f.returns.forEach(function (r) { r3.appendChild(el('td', { text: r.kind === 'cagr' ? 'CAGR' : 'Absolute' })); });
    rows.push(r3);
    parts.push(el('section', { class: 'sect' }, [
      el('header', null, [el('h2', { text: 'Lump-sum returns' }), el('span', { class: 'note', text: 'As of ' + asOf + '. Shorter periods: absolute change. One year and over: yearly rate (CAGR).' })]),
      el('div', { class: 'scroll' }, [el('table', { class: 't' }, [
        el('caption', { class: 'sr-only', text: 'Lump-sum returns of ' + f.name + ' as of ' + asOf }),
        el('thead', null, [hr]), el('tbody', null, rows)])])]));

    // growth + working
    var cols = el('section', { class: 'cols' });
    cols.appendChild(growthCard(f));
    cols.appendChild(workingCard(f, rules));
    parts.push(cols);

    // sip table
    var years = Object.keys(f.sip).sort(function (a, b) { return a - b; });
    var anyY = years.filter(function (y) { return f.sip[y].monthlyAmount != null; })[0];
    var amt = anyY ? FR.inr(f.sip[anyY].monthlyAmount) : null;
    var head = el('tr', null, [el('th', { scope: 'col', text: (amt ? 'Monthly ' + amt : 'Monthly instalment') + ' for' }),
      th('Instalments', 'instalments'), th('Invested', 'invested'), th('Worth now', 'worth'), th('Gain', 'gain'), th('XIRR', 'xirr')]);
    var body = years.map(function (y) {
      var s = f.sip[y];
      var dash = function (v, f2) { return el('td', { 'aria-label': v == null ? 'not available' : null, text: v == null ? '\u2014' : f2(v) }); };
      return el('tr', null, [el('th', { scope: 'row', text: y + (y === '1' ? ' year' : ' years') }), dash(s.n, String), dash(s.invested, FR.inr),
        dash(s.finalValue, FR.inr), s.gain == null ? dash(null) : el('td', { class: FR.isNeg(s.gain) ? 'neg' : '', text: FR.inr(s.gain) }),
        pctCell(s.xirr, s.reason, 'r1x')]);
    });
    parts.push(el('section', { class: 'sect' }, [
      el('header', null, [el('h2', { text: 'If you had run a SIP' }), el('span', { class: 'note', text: (amt || 'A fixed amount') + ' on the 1st of each month, bought at the first NAV on or after it. As of ' + asOf + '.' })]),
      el('div', { class: 'scroll' }, [el('table', { class: 't' }, [el('caption', { class: 'sr-only', text: 'SIP results as of ' + asOf }), el('thead', null, [head]), el('tbody', null, body)])])]));

    parts.push(el('section', { class: 'three' }, [
      el('div', null, [el('h3', { text: 'Where the numbers come from' }), el('p', { text: 'NAVs published by AMFI, loaded nightly. Rows that fail a check are held for review, never silently used.' })]),
      el('div', null, [el('h3', { text: 'How they\u2019re checked' }), el('p', { text: 'A second calculator, built separately in exact decimal arithmetic, must agree with the first' + (rules.tolerance != null ? ' to a relative gap of ' + rules.tolerance : '') + '. AMFI\u2019s own published figures are compared separately; ' + (FR.amfi(status.amfiComparison).state === 'pending' ? 'that comparison is pending: no result is stored yet, so none is shown.' : 'the stored comparison state is ' + FR.amfi(status.amfiComparison).state + '.') + '' })]),
      el('div', null, [el('h3', { text: 'What this isn\u2019t' }), el('p', { text: 'Not investment advice. Not a recommendation. Past returns do not predict future returns.' })])]));
    parts.push(el('footer', { class: 'legal', text: 'Not investment advice. Past returns do not predict future returns. NAV data: AMFI. Figures as of ' + asOf + '.' }));
    parts.forEach(function (p) { main.appendChild(p); });
  }

  /* ---------- growth chart ---------- */
  // Month-end NAV line cut into 1Y / 3Y / 5Y / Max by calendar date (ISO strings compare correctly); nothing is calculated.
  function navRanges(line) {
    var out = {};
    if (!line.length) return out;
    var end = line[line.length - 1][0];
    [['1Y', 1], ['3Y', 3], ['5Y', 5]].forEach(function (r) {
      var from = (Number(end.slice(0, 4)) - r[1]) + end.slice(4);
      var pts = line.filter(function (p) { return p[0] >= from; });
      if (pts.length >= 2 && line[0][0] <= from) out[r[0]] = pts;
    });
    out.Max = line;
    return out;
  }
  function growthCard(f) {
    var ranges = f.growth100 || navRanges(f.navLine || []), money = f.growth100 ? FR.rs2 : FR.nav;
    var what = f.growth100 ? 'Growth of 100 rupees' : 'Month-end NAV';
    var keys = Object.keys(ranges), cur = keys.indexOf('5Y') >= 0 ? '5Y' : keys[keys.length - 1];
    var title = el('h2'), endv = el('div', { class: 'endv' }), svgBox = el('div'), axis = el('div', { class: 'axis' });
    var seg = el('div', { class: 'seg', role: 'group', 'aria-label': 'Chart period' });
    keys.forEach(function (k) {
      seg.appendChild(el('button', { type: 'button', 'aria-pressed': String(k === cur), 'data-k': k, text: k, onclick: function () { cur = k; draw(); } }));
    });
    function draw() {
      Array.prototype.forEach.call(seg.children, function (b) { b.setAttribute('aria-pressed', String(b.getAttribute('data-k') === cur)); });
      var pts = ranges[cur], first = pts[0], last = pts[pts.length - 1];
      title.textContent = f.growth100 ? '\u20B9100 invested on ' + first[0] : 'NAV at each month end, from ' + FR.date(first[0]);
      endv.innerHTML = '';
      endv.appendChild(el('b', { text: money(last[1]) }));
      endv.appendChild(el('span', { class: 'note', text: 'on ' + last[0] + ', month-end NAVs' }));
      var d0 = FR.dayNum(first[0]), d1 = FR.dayNum(last[0]), vs = pts.map(function (p) { return Number(p[1]); });
      var lo = Math.min.apply(null, vs), hi = Math.max.apply(null, vs);
      var X = function (iso) { return 8 + (d1 === d0 ? 0 : (FR.dayNum(iso) - d0) / (d1 - d0)) * 624; };
      var Y = function (v) { return 212 - (hi === lo ? 0.5 : (Number(v) - lo) / (hi - lo)) * 204; };
      var svg = FR.svg('svg', { viewBox: '0 0 640 220', role: 'img', 'aria-label': what + ', month by month, from ' + first[0] + ' to ' + last[0] + ', ending at ' + money(last[1]) });
      svg.setAttribute('style', 'width:100%;height:auto');
      svg.appendChild(FR.svg('line', { x1: 8, y1: 212, x2: 632, y2: 212, stroke: '#E2E6EB' }));
      svg.appendChild(FR.svg('line', { x1: 8, y1: 110, x2: 632, y2: 110, stroke: '#EEF1F5' }));
      svg.appendChild(FR.svg('polyline', { points: pts.map(function (p) { return X(p[0]).toFixed(1) + ',' + Y(p[1]).toFixed(1); }).join(' '),
        fill: 'none', stroke: '#1B3A5C', 'stroke-width': '2.4', 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }));
      svgBox.innerHTML = ''; svgBox.appendChild(svg);
      axis.innerHTML = ''; axis.appendChild(el('span', { text: first[0] })); axis.appendChild(el('span', { text: last[0] }));
    }
    draw();
    return el('article', { class: 'art a3' }, [el('div', { class: 'hd' }, [title, seg]), endv, svgBox, axis]);
  }

  /* ---------- show the working ---------- */
  function workingCard(f, rules) {
    var avail = f.returns.map(function (r, i) { return { r: r, i: i }; }).filter(function (x) { return x.r.working && x.r.value != null; });
    var card = el('article', { class: 'art a2' });
    if (!avail.length) { card.appendChild(el('h2', { text: 'Show the working' })); card.appendChild(el('p', { class: 'note', text: 'No step-by-step working is stored for this fund yet.' })); return card; }
    var cur = avail.filter(function (x) { return x.r.metric === 'cagr_3y'; })[0] || avail[avail.length - 1];
    var sel = el('select', { id: 'wsel' });
    avail.forEach(function (x) { sel.appendChild(el('option', { value: x.i, text: x.r.label + (x.r.kind === 'cagr' ? ' CAGR' : ' absolute') })); });
    sel.value = cur.i;
    var h = el('h2', { text: 'Show the working' });
    var dl = el('dl', { class: 'w' }), note = el('p', { class: 'formula' });
    function draw() {
      var r = f.returns[Number(sel.value)], w = r.working;
      dl.innerHTML = '';
      function row(a, b, bold) { dl.appendChild(el('dt', { text: a })); dl.appendChild(el('dd', { style: bold ? 'font-weight:700' : null, text: b })); }
      var stepped = w.asked !== w.startDate;
      row('Start asked for', FR.dateLong(w.asked));
      row('Start used', FR.date(w.startDate) + ' \u00B7 ' + FR.nav(w.startNav));
      row('End', FR.date(w.endDate) + ' \u00B7 ' + FR.nav(w.endNav));
      row('Days between', FR.int(w.days));
      row('Growth', '\u00D7 ' + FR.ratio(w.ratio));
      row(r.kind === 'cagr' ? 'Yearly rate' : 'Change', FR.pct(r.value), true);
      note.textContent = (r.kind === 'cagr' ? 'CAGR = growth ^ (365 \u00F7 days) \u2212 1. ' : 'Absolute return = growth \u2212 1. ') +
        (stepped ? 'No NAV on the start date, so the rulebook (\u00A70.3) uses the last NAV on or before it' + (rules.maxStepBackDays != null ? ', up to ' + rules.maxStepBackDays + ' days back' : '') + '.'
          : 'A NAV exists on the start date, so it is used as is.') + ' As of ' + FR.date(f.asOf) + '.';
    }
    sel.addEventListener('change', draw); draw();
    card.appendChild(h);
    card.appendChild(el('label', { for: 'wsel', class: 'note' }, ['Choose a figure ']));
    card.lastChild.appendChild(sel);
    card.appendChild(dl); card.appendChild(note);
    return card;
  }
})();
