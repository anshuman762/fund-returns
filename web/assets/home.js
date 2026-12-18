/* Home page: "Interactive proof". Everything shown is read from the payloads status, index and fund:<code>. */
(function () {
  'use strict';
  var el = FR.el, $ = function (id) { return document.getElementById(id); };
  document.getElementById('hdr').innerHTML = FR.headerHtml('home');
  FR.sampleBanner();

  var st = { status: null, index: null, fund: null, funds: {}, mi: null, step: 5, sy: null, amount: null, open: 0 };
  var timers = { steps: null, run: null, runP: 1 };

  function stopTimers() { clearInterval(timers.steps); }

  FR.load(['status', 'index']).then(function (d) {
    if (!d.status || !d.index) throw new Error('The status or index row is missing from the data service.');
    st.status = d.status; st.index = d.index;
    FR.search($('s'), $('sres'), $('sstat'), d.index);
    var feat = (d.index.featured && d.index.featured.length ? d.index.featured : (d.status.featured || [])).map(String);
    if (!feat.length) feat = d.index.funds.slice(0, 5).map(function (f) { return String(f.code); });
    st.featured = feat;
    return FR.load(['fund:' + feat[0]]).then(function (f) {
      var p = f['fund:' + feat[0]];
      if (!p) throw new Error('Fund ' + feat[0] + ' is missing from the data service.');
      st.funds[feat[0]] = p; st.fund = p;
      boot();
    });
  }).catch(function (e) { FR.showError(e.message); });

  function nameOf(code) {
    var f = (st.index.funds || []).filter(function (x) { return String(x.code) === String(code); })[0];
    return f ? f.name : String(code);
  }

  function boot() {
    $('main').removeAttribute('aria-busy');
    var legal = 'Not investment advice. Past returns do not predict future returns. NAV data: AMFI. Figures as of ' +
      (st.status.asOf ? FR.date(st.status.asOf) : 'the latest run') + ' with rulebook ' + st.status.metricsVersion + '.';
    $('legal').textContent = legal;
    // fund pills
    var fp = $('fundPills');
    st.featured.forEach(function (code) {
      var b = el('button', { type: 'button', class: 'pill', 'aria-pressed': String(code === String(st.fund.code)), 'data-code': code, text: nameOf(code),
        onclick: function () { pickFund(code); } });
      fp.appendChild(b);
    });
    st.mi = defaultMetric(st.fund);
    st.sy = defaultYear(st.fund);
    st.amount = Number((st.fund.sip[st.sy] && st.fund.sip[st.sy].monthlyAmount) || 10000);
    $('amt').value = st.amount;
    $('amt').addEventListener('input', function (e) { st.amount = Number(e.target.value); renderSipNumbers(); });
    $('replay').addEventListener('click', function () { play(true); });
    $('replayRun').addEventListener('click', playRun);
    renderFund(true);
    renderRun();
    playRun();
  }

  function defaultMetric(f) { // the stepped-back example if there is one, else the last period
    var r = f.returns, pick = null;
    r.forEach(function (x, i) { if (x.value != null && x.working && x.working.asked !== x.working.startDate && pick === null) pick = i; });
    return pick !== null ? pick : r.length - 1;
  }
  function defaultYear(f) { var ys = Object.keys(f.sip).sort(function (a, b) { return a - b; }); var ok = ys.filter(function (y) { return f.sip[y].instalments.length; }); return (ok.length ? ok : ys).pop(); }

  function pickFund(code) {
    var go = function () {
      st.fund = st.funds[code];
      st.mi = Math.min(st.mi, st.fund.returns.length - 1);
      if (!st.fund.sip[st.sy]) st.sy = defaultYear(st.fund);
      Array.prototype.forEach.call($('fundPills').children, function (b) { b.setAttribute('aria-pressed', String(b.getAttribute('data-code') === String(code))); });
      renderFund(false);
    };
    if (st.funds[code]) return go();
    $('panel').setAttribute('aria-busy', 'true');
    FR.load(['fund:' + code]).then(function (d) {
      if (!d['fund:' + code]) throw new Error('Fund ' + code + ' is missing from the data service.');
      st.funds[code] = d['fund:' + code]; $('panel').removeAttribute('aria-busy'); go();
    }).catch(function (e) { FR.showError(e.message); });
  }

  /* ---------- prove ---------- */
  function renderFund() {
    var f = st.fund;
    renderTiles();
    $('fundNote').textContent = f.name + ', ' + f.plan + ' \u00B7 as of ' + FR.date(f.asOf) +
      ' \u00B7 shorter periods are absolute change, one year and over are yearly rates (CAGR).';
    renderProof(true);
    renderSipFrame();
    renderSipNumbers();
  }
  function renderTiles() {
    var box = $('tiles'); box.innerHTML = '';
    st.fund.returns.forEach(function (r, i) {
      var neg = r.value != null && FR.isNeg(r.value);
      var v = r.value == null ? el('span', { class: 'v nullv', text: '\u2014' }) : el('span', { class: 'v' + (neg ? ' neg' : ''), text: FR.pct(r.value) });
      var kids = [el('span', { class: 'l', text: r.label }), v];
      if (r.value == null) kids.push(el('span', { class: 'note', text: 'not available' }));
      box.appendChild(el('button', { type: 'button', class: 'tile', 'aria-pressed': String(i === st.mi), title: FR.HELP[r.metric] || '',
        'aria-label': r.label + ': ' + (r.value == null ? 'not available. ' + FR.reasonText(r.reason) : FR.pct(r.value)), 'data-i': i,
        onclick: function () { st.mi = i; updateTilePressed(); renderProof(true); } }, kids));
    });
    updateTilePressed();
  }
  function updateTilePressed() {
    Array.prototype.forEach.call($('tiles').children, function (b, i) { b.setAttribute('aria-pressed', String(i === st.mi)); });
    var r = st.fund.returns[st.mi];
    $('metricHelp').textContent = r.label + ': ' + (FR.HELP[r.metric] || '');
  }

  var stepEls = [];
  function renderProof(animate) {
    var f = st.fund, r = f.returns[st.mi], w = r.working, box = $('steps');
    stopTimers(); box.innerHTML = ''; stepEls = [];
    var valTxt = r.value == null ? '\u2014' : FR.pct(r.value);
    $('panelTitle').textContent = f.name + ' \u00B7 ' + r.label + ' = ' + valTxt;
    $('live').textContent = f.name + ', ' + r.label + ', ' + (r.value == null ? 'not available' : valTxt) + ', as of ' + FR.date(f.asOf);
    $('replay').hidden = r.value == null || !w;
    if (r.value == null || !w) {
      box.appendChild(el('div', { class: 'nullbox' }, [el('b', { text: 'Not available. ' }), FR.reasonText(r.reason),
        el('div', { class: 'note', style: 'margin-top:6px', text: 'We show a dash, never a zero, when a figure cannot be computed. As of ' + FR.date(f.asOf) + '.' +
          (r.check && r.check.agreedNull ? ' The second calculator also finds no value, for the same reason.' : '') })]));
      return;
    }
    var rules = st.status.rules || {};
    var isCagr = r.kind === 'cagr', stepped = w.asked !== w.startDate;
    // 1
    var days = el('div', { class: 'cal', role: 'list', 'aria-label': 'Calendar around the start date' });
    (w.calendar || []).forEach(function (d) {
      var isUsed = d.date === w.startDate, isAsked = d.date === w.asked;
      var cls = 'day' + (isUsed ? ' used' : '') + (isAsked && !isUsed ? ' asked' : '');
      var tag = isUsed && isAsked ? 'start' : isUsed ? 'used' : isAsked ? 'asked' : '';
      days.appendChild(el('div', { class: cls, role: 'listitem' }, [
        el('span', { class: 'wd', text: FR.wd(d.date) }), el('span', { class: 'd', text: FR.dayMonth(d.date) }),
        el('span', { class: 'n' + (d.nav == null ? ' no' : ''), text: d.nav == null ? 'no NAV' : FR.nav(d.nav) }),
        el('span', { class: 'tag', text: tag || '\u00A0' })]));
    });
    var startText = stepped
      ? 'Asked for ' + FR.dateLong(w.asked) + ': no NAV that day, so the rulebook (\u00A70.3) steps back to the last NAV on or before it' +
        (rules.maxStepBackDays != null ? ', at most ' + rules.maxStepBackDays + ' days' : '') + ': ' + FR.dateLong(w.startDate) + ', ' + FR.nav(w.startNav) + '.'
      : 'Asked for ' + FR.dateLong(w.asked) + ': a NAV exists that day, ' + FR.nav(w.startNav) + ', so it is used as is.';
    stepEls.push(step('1 \u00B7 FIND THE START NAV', [(w.calendar ? days : null), el('p', { style: 'font-size:14px;color:var(--ink2)', text: startText })]));
    // 2
    stepEls.push(step('2 \u00B7 GROWTH BETWEEN THE TWO NAVS', [
      el('p', { class: 'eq' }, [FR.nav(w.endNav) + ' \u00F7 ' + FR.nav(w.startNav) + ' = ', el('b', { text: '\u00D7 ' + FR.ratio(w.ratio) })]),
      el('p', { class: 'note', text: FR.dateLong(w.startDate) + ' to ' + FR.dateLong(w.endDate) + ', ' + FR.int(w.days) + ' days.' })]));
    // 3
    var formula = isCagr ? FR.ratio(w.ratio) + ' ^ (365 \u00F7 ' + FR.int(w.days) + ') \u2212 1' : FR.ratio(w.ratio) + ' \u2212 1';
    stepEls.push(step('3 \u00B7 TURN IT INTO A RETURN', [
      el('p', { class: 'eq' }, [formula + ' = ', el('b', { style: 'font-size:20px', text: valTxt })]),
      el('p', { class: 'note', text: isCagr ? 'CAGR: the steady yearly rate that turns the start NAV into the end NAV over that many days.' : 'Absolute return: the plain change over the period, not turned into a yearly rate.' })]));
    // 4 (only when the payload has the independent figure; older payloads have none)
    var ok = null, c = r.check;
    if (c && c.agreedNull) {
      // both calculators say 'no value' for the same reason; nothing to compare digit by digit
      ok = true;
      stepEls.push(el('div', { class: 'step dark' }, [el('span', { class: 'k', text: '4 \u00B7 TWO CALCULATORS, WRITTEN SEPARATELY' }),
        el('p', null, ['Both calculators give ', el('b', { text: 'no value' }), ' and for the same reason: ' + FR.reasonText(r.reason)])]));
    } else if (c) {
      var a = FR.pctPlain(r.value), b = FR.pctPlain(c.value), n = 0;
      while (n < a.length && n < b.length && a[n] === b[n]) n++;
      var dg = FR.agreeDigits(c.relDiff);
      ok = rules.tolerance != null ? FR.lte(c.relDiff, rules.tolerance) : null;
      var line = function (who, s) {
        return el('div', { class: 'row' }, [el('span', { class: 'who', text: who }),
          el('span', { class: 'num' }, [el('span', { class: 'm', text: s.slice(0, n) }), s.slice(n), '%'])]);
      };
      var gap = 'Relative gap ' + c.relDiff + (rules.tolerance != null ? '; the rulebook allows ' + rules.tolerance + '.' : '.');
      var verdict = dg == null ? el('p', null, ['The two figures are identical to the stored precision. ' + gap])
        : el('p', null, ['Checked: they agree to ', el('b', { text: dg + ' digits' }), '. ' + gap]);
      stepEls.push(el('div', { class: 'step dark' }, [el('span', { class: 'k', text: '4 \u00B7 TWO CALCULATORS, WRITTEN SEPARATELY' }),
        line('Engine (pandas, float64)', a), line('Expert (28-digit decimal)', b), verdict]));
    }
    // 5
    var chips = el('div', { class: 'chips' });
    if (c) chips.appendChild(el('span', { class: 'chip ' + (ok === false ? 'bad' : 'ok'), text: ok === false ? 'Independent check disagrees: under review' : 'Independent check agrees' }));
    else chips.appendChild(el('span', { class: 'chip', text: 'No independent check stored for this figure yet' }));
    chips.appendChild(amfiChip());
    stepEls.push(chips);
    stepEls.forEach(function (s) { s.hidden = true; box.appendChild(s); });
    play(true);
  }
  function amfiChip() {
    var am = FR.amfi(st.status.amfiComparison);
    return el('span', { class: 'chip warn', text: 'AMFI\u2019s own figure: comparison ' + am.state + (am.note ? ' \u00B7 ' + am.note : '') });
  }
  function step(title, kids) { return el('div', { class: 'step' }, [el('span', { class: 'k', text: title })].concat(kids)); }

  function play(animate) {
    stopTimers();
    if (!stepEls.length) return;
    var reveal = function (n) { stepEls.forEach(function (s, i) { var show = i < n; if (show && s.hidden) { s.hidden = false; if (!FR.reduced()) { s.classList.remove('in'); void s.offsetWidth; s.classList.add('in'); } } if (!show) s.hidden = true; }); };
    if (FR.reduced() || animate === false) { reveal(stepEls.length); return; }
    var n = 1; reveal(n);
    timers.steps = setInterval(function () { n++; reveal(n); if (n >= stepEls.length) stopTimers(); }, 650);
  }

  /* ---------- SIP ---------- */
  function sipOf() { return st.fund.sip[st.sy]; }
  function renderSipFrame() {
    var f = st.fund, years = Object.keys(f.sip).sort(function (a, b) { return a - b; });
    var box = $('years'); box.innerHTML = '';
    years.forEach(function (y) {
      box.appendChild(el('button', { type: 'button', class: 'pill', 'aria-pressed': String(y === st.sy), 'data-y': y,
        text: y + (y === '1' ? ' year' : ' years'), onclick: function () { st.sy = y; Array.prototype.forEach.call(box.children, function (b) { b.setAttribute('aria-pressed', String(b.getAttribute('data-y') === y)); }); renderSipNumbers(); } }));
    });
    $('sipIntro').textContent = 'Each dot is one monthly instalment of ' + f.name + ', placed on the NAV it bought at, as of ' + FR.date(f.asOf) +
      '. Bigger dots bought more units: when the price falls, the same money buys more.';
    $('chFrom').textContent = FR.monthYear(f.series[0][0]);
    $('chTo').textContent = FR.monthYear(f.series[f.series.length - 1][0]);
  }
  var CH = { w: 760, h: 240, pad: 12 };
  function renderSipNumbers() {
    var f = st.fund, s = sipOf(), basis = s.monthlyAmount, A = st.amount;
    $('amtText').textContent = FR.inr(String(A));
    if (!s.instalments.length) { // no instalment line-up stored: say why, show dashes, never zeros
      $('chart').innerHTML = '';
      var nb = $('stats'); nb.innerHTML = '';
      nb.appendChild(el('div', { class: 'nullbox' }, [el('b', { text: '\u2014 Not available. ' }), FR.reasonText(s.reason),
        el('div', { class: 'note', style: 'margin-top:6px', text: 'As of ' + FR.date(f.asOf) + '.' })]));
      $('sipInsight').textContent = '';
      return;
    }
    // chart
    var svg = $('chart'); svg.innerHTML = '';
    var ser = f.series, d0 = FR.dayNum(ser[0][0]), d1 = FR.dayNum(ser[ser.length - 1][0]);
    var navs = ser.map(function (p) { return Number(p[1]); });
    var lo = Math.min.apply(null, navs), hi = Math.max.apply(null, navs);
    var X = function (iso) { return CH.pad + (FR.dayNum(iso) - d0) / (d1 - d0) * (CH.w - 2 * CH.pad); };
    var Y = function (v) { return CH.h - CH.pad - (Number(v) - lo) / (hi - lo) * (CH.h - 2 * CH.pad); };
    var inst = s.instalments, bx0 = X(inst[0].date), bx1 = X(inst[inst.length - 1].date);
    svg.appendChild(FR.svg('rect', { x: bx0.toFixed(1), y: 0, width: (bx1 - bx0 + 8).toFixed(1), height: CH.h, fill: '#EEF3F9' }));
    svg.appendChild(FR.svg('polyline', { points: ser.map(function (p) { return X(p[0]).toFixed(1) + ',' + Y(p[1]).toFixed(1); }).join(' '),
      fill: 'none', stroke: '#1B3A5C', 'stroke-width': '1.6', 'stroke-linejoin': 'round' }));
    var us = inst.map(function (i) { return Number(i.units); }), umin = Math.min.apply(null, us), umax = Math.max.apply(null, us);
    inst.forEach(function (i) {
      var r = umax === umin ? 6 : 4 + 5.5 * (Number(i.units) - umin) / (umax - umin);
      svg.appendChild(FR.svg('circle', { cx: X(i.date).toFixed(1), cy: Y(i.nav).toFixed(1), r: r.toFixed(1), fill: '#D97706', 'fill-opacity': '0.85', stroke: '#FFFFFF', 'stroke-width': '1' }));
    });
    svg.setAttribute('aria-label', 'NAV of ' + f.name + ' from ' + FR.date(ser[0][0]) + ' to ' + FR.date(ser[ser.length - 1][0]) + ', with ' + s.n + ' SIP instalments marked');
    // stats
    var gainNeg = FR.isNeg(s.gain);
    var stats = [
      ['Instalments', String(s.n), 'instalments', ''],
      ['Invested', FR.inr(String(BigInt(A) * BigInt(s.n))), 'invested', ''],
      ['Units bought', FR.scaledText(s.units, A, basis, 2, false), 'units', ''],
      ['Worth now', FR.scaledText(s.finalValue, A, basis, 0, true), 'worth', ''],
      ['Gain', FR.scaledText(s.gain, A, basis, 0, true), 'gain', gainNeg ? 'neg' : 'pos'],
      ['XIRR', s.xirr == null ? '\u2014' : FR.pct(s.xirr), 'xirr', s.xirr == null ? 'nullv' : '']
    ];
    var box = $('stats'); box.innerHTML = '';
    stats.forEach(function (t) {
      box.appendChild(el('div', { class: 'stat' }, [
        el('span', { class: 'l' }, [t[0], FR.tip(FR.HELP[t[2]], t[0])]),
        el('span', { class: 'v ' + t[3], text: t[1] })]));
    });
    if (s.xirr == null) box.lastChild.appendChild(el('span', { class: 'note', text: FR.reasonText(s.reason) }));
    if (s.check) {
      var sc = s.check, dgs = sc.agreedNull ? null : FR.agreeDigits(sc.relDiff);
      box.lastChild.appendChild(el('span', { class: 'note', text: sc.agreedNull ? 'Second calculator: also no value, same reason.'
        : 'Second calculator: ' + FR.pct(sc.value) + (dgs == null ? ', identical' : ', agrees to ' + dgs + ' digits') + ' (relative gap ' + sc.relDiff + ').' }));
    }
    // insight
    var maxI = inst.reduce(function (a, b) { return Number(b.units) > Number(a.units) ? b : a; });
    var minI = inst.reduce(function (a, b) { return Number(b.units) < Number(a.units) ? b : a; });
    $('sipInsight').textContent = 'First instalment bought on ' + FR.date(inst[0].date) + ' at ' + FR.nav(inst[0].nav) +
      '. At the cheapest NAV, ' + FR.nav(maxI.nav) + ', one instalment bought ' + FR.scaledText(maxI.units, A, basis, 2, false) +
      ' units; at the dearest, ' + FR.nav(minI.nav) + ', only ' + FR.scaledText(minI.units, A, basis, 2, false) + '.' +
      (s.xirr == null ? '' : ' XIRR does not depend on the amount, so it stays ' + FR.pct(s.xirr) + '.') + ' Figures as of ' + FR.date(f.asOf) + '.';
  }

  /* ---------- last night's run ---------- */
  function renderRun() {
    var s = st.status;
    $('runTitle').textContent = s.runDate ? 'Last night\u2019s run, ' + FR.date(s.runDate) + ', ' + s.runTime : 'Last night\u2019s run: no successful run is stored yet';
    var ct = FR.istParts(s.computedAt), am = FR.amfi(s.amfiComparison), meta = $('runMeta');
    if (meta) meta.textContent = (ct ? 'Figures computed ' + FR.date(ct.date) + ', ' + ct.time + '. ' : '') + 'AMFI\u2019s own figures: comparison ' + am.state + (am.note ? ' (' + am.note + ')' : '') +
      (am.state === 'pending' ? '. Pending means not done yet; no result is shown.' : '.');
    var box = $('held'); box.innerHTML = '';
    var qr = Object.keys(s.quarantine || {}).sort();
    if (!(s.heldExamples || []).length) {
      $('heldTitle').textContent = qr.length ? 'Rows held for review, by reason' : 'Held for review: nothing stored';
      qr.forEach(function (k) {
        var q = s.quarantine[k];
        box.appendChild(el('div', { class: 'acc' }, [el('div', { style: 'display:flex;justify-content:space-between;padding:10px 0' }, [
          el('span', { style: 'font-weight:600', text: k }), el('span', { class: 'what', text: FR.int(q.open) + ' open, ' + FR.int(q.resolved) + ' resolved' })])]));
      });
    } else $('heldTitle').textContent = 'Held for review: ' + s.heldExamples.length + ' examples from last night\u2019s file';
    (s.heldExamples || []).forEach(function (h, i) {
      var pid = 'held' + i, open = i === st.open;
      var btn = el('button', { type: 'button', 'aria-expanded': String(open), 'aria-controls': pid }, [
        el('span', { style: 'font-weight:600' }, [h.name + ' ', el('span', { class: 'muted', style: 'font-weight:400', text: '\u00B7 ' + h.code })]),
        el('span', { class: 'what', text: h.what })]);
      var p = el('p', { id: pid, text: h.why + (h.navDate ? ' (NAV dated ' + FR.date(h.navDate) + ')' : '') }); p.hidden = !open;
      var wrap = el('div', { class: 'acc' + (open ? ' open' : '') }, [btn, p]);
      btn.addEventListener('click', function () {
        var now = btn.getAttribute('aria-expanded') !== 'true';
        Array.prototype.forEach.call(box.children, function (c) { c.classList.remove('open'); c.firstChild.setAttribute('aria-expanded', 'false'); c.lastChild.hidden = true; });
        if (now) { wrap.classList.add('open'); btn.setAttribute('aria-expanded', 'true'); p.hidden = false; if (!FR.reduced()) { p.classList.remove('in'); void p.offsetWidth; p.classList.add('in'); } }
      });
      box.appendChild(wrap);
    });
  }
  function drawBars(p) {
    var r = st.status.run;
    if (!r) { $('bars').innerHTML = ''; $('bars').appendChild(el('p', { class: 'note', text: '\u2014 No successful nightly file run is stored yet.' })); return; }
    var read = Number(r.read);
    var rows = [['New NAVs loaded', 'loaded', '#1B3A5C'], ['Unchanged, already stored', 'unchanged', '#8A9AAE'],
      ['Corrected by AMFI', 'corrected', '#1E7A4C'], ['Held for review', 'held', '#D97706']];
    var box = $('bars');
    if (!box.firstChild) {
      var top = el('div', { class: 'top' }, [el('span', { style: 'font-size:15px;font-weight:600', text: 'AMFI NAV file' }), el('b', { id: 'readN' })]);
      box.appendChild(top);
      rows.forEach(function (x) {
        box.appendChild(el('div', { class: 'bar' }, [el('span', { class: 't', text: x[0] }),
          el('div', { class: 'tr', 'aria-hidden': 'true' }, [el('div', { class: 'fl', id: 'fl-' + x[1], style: 'background:' + x[2] })]),
          el('span', { class: 'n', id: 'n-' + x[1] })]));
      });
    }
    $('readN').textContent = FR.int(Math.round(read * p)) + ' rows';
    rows.forEach(function (x) {
      var n = Number(r[x[1]]);
      $('fl-' + x[1]).style.width = (read ? n / read * 100 * p : 0) + '%';
      $('n-' + x[1]).textContent = FR.int(Math.round(n * p));
    });
  }
  function playRun() {
    clearInterval(timers.run);
    if (FR.reduced()) { drawBars(1); return; }
    var t0 = Date.now(); drawBars(0);
    timers.run = setInterval(function () {
      var x = Math.min(1, (Date.now() - t0) / 1400);
      drawBars(1 - Math.pow(1 - x, 3));
      if (x >= 1) clearInterval(timers.run);
    }, 30);
  }
})();
