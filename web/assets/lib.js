/* Shared helpers. No framework. Every number shown comes from the payload; this file only formats it.
   Decimals are handled as strings / BigInt, never as floats, so the browser never re-rounds a stored figure. */
(function () {
  'use strict';
  var FR = (window.FR = {});
  var MINUS = '\u2212';

  /* ---------- exact decimals ---------- */
  // {n: BigInt, s: scale} meaning n / 10^s
  function parse(str) {
    var m = /^([+-]?)(\d*)\.?(\d*)(?:[eE]([+-]?\d+))?$/.exec(String(str).trim());
    if (!m || (m[2] === '' && m[3] === '')) return null;
    var n = BigInt((m[2] + m[3]) || '0');
    if (m[1] === '-') n = -n;
    return { n: n, s: m[3].length - (m[4] ? parseInt(m[4], 10) : 0) };
  }
  function pow10(k) { return 10n ** BigInt(k); }
  // scaled integer at dp places, round half up (away from zero for negatives, like Decimal ROUND_HALF_UP)
  function scaled(d, dp) {
    if (d.s <= dp) return d.n * pow10(dp - d.s);
    var div = pow10(d.s - dp), neg = d.n < 0n, a = neg ? -d.n : d.n;
    var q = a / div;
    if ((a % div) * 2n >= div) q += 1n;
    return neg ? -q : q;
  }
  function fixedAbs(q, dp) {
    var a = q < 0n ? -q : q, t = a.toString();
    if (dp === 0) return t;
    while (t.length <= dp) t = '0' + t;
    return t.slice(0, t.length - dp) + '.' + t.slice(t.length - dp);
  }
  function group(intStr) { // Indian digit grouping
    if (intStr.length <= 3) return intStr;
    var last = intStr.slice(-3), rest = intStr.slice(0, -3);
    return rest.replace(/\B(?=(\d{2})+(?!\d))/g, ',') + ',' + last;
  }
  FR.dec = { parse: parse };

  FR.pct = function (fraction, dp) { // "0.1126065" -> "+11.26%"
    var d = parse(fraction); if (!d) return null;
    dp = dp == null ? 2 : dp;
    var q = scaled({ n: d.n, s: d.s - 2 }, dp);
    if (q === 0n) return fixedAbs(0n, dp) + '%';
    return (q < 0n ? MINUS : '+') + fixedAbs(q, dp) + '%';
  };
  FR.pctPlain = function (fraction) { // exact percent text for the two-calculators panel (no rounding, no sign)
    var d = parse(fraction); if (!d) return null;
    var neg = d.n < 0n, a = neg ? -d.n : d.n, s = d.s - 2, t;
    if (s <= 0) t = (a * pow10(-s)).toString();
    else { t = a.toString(); while (t.length <= s) t = '0' + t; t = t.slice(0, t.length - s) + '.' + t.slice(t.length - s); }
    if (t.indexOf('.') >= 0) t = t.replace(/0+$/, '').replace(/\.$/, '');
    return (neg ? '-' : '') + t;
  };
  FR.fixed = function (str, dp) { // round half up to dp places
    var d = parse(str); if (!d) return null;
    var q = scaled(d, dp);
    return (q < 0n ? MINUS : '') + fixedAbs(q, dp);
  };
  FR.inr = function (str, opts) { // whole rupees, Indian grouping
    var d = parse(str); if (!d) return null;
    var q = scaled(d, 0), t = group(fixedAbs(q, 0));
    return (q < 0n ? MINUS : (opts && opts.plus && q > 0n ? '+' : '')) + '\u20B9' + t;
  };
  FR.rs2 = function (str) { // rupees with 2 decimals
    var d = parse(str); if (!d) return null;
    var q = scaled(d, 2), t = fixedAbs(q, 2).split('.');
    return (q < 0n ? MINUS : '') + '\u20B9' + group(t[0]) + '.' + t[1];
  };
  FR.nav = function (str) { // as published: keep digits, pad to 4 places, never round
    var s = String(str);
    if (s.indexOf('.') < 0) s += '.';
    var p = s.split('.'); while (p[1].length < 4) p[1] += '0';
    return '\u20B9' + group(p[0]) + '.' + p[1];
  };
  FR.ratio = function (str) { return FR.fixed(str, 6); };
  // amount scaling for the SIP playground: figure stored for 10,000 a month -> any whole-rupee monthly amount, exact
  FR.scale = function (str, amount, basis, dp) { // value * amount / basis, exact, round half up -> BigInt at dp places
    var d = parse(str), b = parse(basis);
    if (!d || !b) return null;
    var bi = b.s >= 0 ? b.n / pow10(b.s) : b.n * pow10(-b.s);
    var neg = d.n < 0n, a = (neg ? -d.n : d.n) * BigInt(amount) * pow10(dp);
    var den = (d.s >= 0 ? pow10(d.s) : 1n) * bi;
    if (d.s < 0) a = a * pow10(-d.s);
    var qq = a / den;
    if ((a % den) * 2n >= den) qq += 1n;
    return neg ? -qq : qq;
  };
  FR.scaledText = function (str, amount, basis, dp, money) {
    var v = FR.scale(str, amount, basis, dp);
    if (v == null) return null;
    var t = fixedAbs(v, dp).split('.');
    var out = (money ? group(t[0]) : group(t[0])) + (t[1] ? '.' + t[1] : '');
    return (v < 0n ? MINUS : '') + (money ? '\u20B9' : '') + out;
  };
  FR.isNeg = function (str) { var d = parse(str); return !!d && d.n < 0n; };
  FR.lte = function (a, b) { return Number(a) <= Number(b); }; // comparison only (is the gap within tolerance)

  /* ---------- dates (ISO in, text out) ---------- */
  var WD = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  var MO = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  function dp(iso) { var p = iso.split('-'); return new Date(Date.UTC(+p[0], +p[1] - 1, +p[2])); }
  FR.date = function (iso) { var d = dp(iso); return pad(d.getUTCDate()) + ' ' + MO[d.getUTCMonth()] + ' ' + d.getUTCFullYear(); };
  FR.dateLong = function (iso) { return WD[dp(iso).getUTCDay()] + ' ' + FR.date(iso); };
  FR.dayMonth = function (iso) { var d = dp(iso); return pad(d.getUTCDate()) + ' ' + MO[d.getUTCMonth()]; };
  FR.wd = function (iso) { return WD[dp(iso).getUTCDay()]; };
  FR.monthYear = function (iso) { var d = dp(iso); return MO[d.getUTCMonth()] + ' ' + d.getUTCFullYear(); };
  FR.dayNum = function (iso) { return dp(iso).getTime() / 86400000; };
  function pad(n) { return n < 10 ? '0' + n : '' + n; }
  FR.int = function (n) { return Number(n).toLocaleString('en-IN'); };

  /* ---------- plain-language text (words only, no figures) ---------- */
  FR.HELP = {
    abs_1w: 'Plain change in the NAV over the last week, not turned into a yearly rate.',
    abs_1m: 'Plain change in the NAV over the last calendar month, not turned into a yearly rate.',
    abs_3m: 'Plain change in the NAV over the last three calendar months, not turned into a yearly rate.',
    abs_6m: 'Plain change in the NAV over the last six calendar months, not turned into a yearly rate.',
    cagr_1y: 'The steady yearly rate that turns the NAV of one year ago into today\u2019s NAV.',
    cagr_3y: 'The steady yearly rate that turns the NAV of three years ago into today\u2019s NAV.',
    cagr_5y: 'The steady yearly rate that turns the NAV of five years ago into today\u2019s NAV.',
    sip_xirr_1y: 'The yearly rate earned on monthly instalments over the last year, counting when each rupee went in.',
    sip_xirr_3y: 'The yearly rate earned on monthly instalments over the last three years, counting when each rupee went in.',
    sip_xirr_5y: 'The yearly rate earned on monthly instalments over the last five years, counting when each rupee went in.',
    instalments: 'How many monthly purchases the SIP made in this period.',
    invested: 'Total rupees paid in across all instalments.',
    units: 'Fund units the instalments bought; a lower NAV buys more units for the same money.',
    worth: 'Units bought, valued at the latest NAV.',
    gain: 'Worth now minus the money invested.',
    xirr: 'The yearly rate of return that accounts for the date of every instalment.',
    independent: 'The same figure from a second calculator, written separately in exact decimal arithmetic.',
    measured: 'For periods up to six months we show the plain change; from one year, the yearly rate (CAGR).'
  };
  FR.REASON = {
    insufficient_history: 'The fund has not existed long enough for this period.',
    stale_start: 'No NAV close enough to the start date (the rulebook limits how far back we may step).',
    no_nav_on_or_after: 'No NAV was published on or after an instalment date.',
    xirr_undefined_single_date: 'All instalments fall on one date, so a yearly rate is undefined.',
    stale_instalment: 'An instalment date has no NAV close enough to use.',
    xirr_no_root_in_bracket: 'The yearly rate could not be solved inside the allowed range.',
    sparse_series: 'The NAV history has too many gaps to compute this.'
  };
  FR.reasonText = function (code) { return FR.REASON[code] || ('Not computed (' + code + ').'); };

  /* ---------- DOM ---------- */
  FR.el = function (tag, attrs, kids) {
    var e = document.createElement(tag);
    if (attrs) Object.keys(attrs).forEach(function (k) {
      var v = attrs[k];
      if (v == null || v === false) return;
      if (k === 'class') e.className = v;
      else if (k === 'text') e.textContent = v;
      else if (k.slice(0, 2) === 'on') e.addEventListener(k.slice(2), v);
      else e.setAttribute(k, v === true ? '' : v);
    });
    (kids || []).forEach(function (c) { if (c != null) e.appendChild(typeof c === 'string' ? document.createTextNode(c) : c); });
    return e;
  };
  var uid = 0;
  FR.tip = function (text, label) { // visible on hover, keyboard focus and tap
    var id = 'tip' + (++uid);
    var b = FR.el('button', { type: 'button', class: 'tip', 'aria-label': 'What is ' + label + '?', 'aria-describedby': id, text: '?' });
    var box = FR.el('span', { class: 'tipbox', role: 'tooltip', id: id, text: text });
    var w = FR.el('span', { class: 'tipw' }, [b, box]);
    b.addEventListener('click', function (ev) { ev.stopPropagation(); w.classList.toggle('on'); });
    b.addEventListener('keydown', function (ev) { if (ev.key === 'Escape') w.classList.remove('on'); });
    return w;
  };
  document.addEventListener('click', function () {
    document.querySelectorAll('.tipw.on').forEach(function (n) { n.classList.remove('on'); });
  });
  FR.reduced = function () {
    try { return window.matchMedia('(prefers-reduced-motion: reduce)').matches; } catch (e) { return true; }
  };
  FR.svg = function (tag, attrs) {
    var e = document.createElementNS('http://www.w3.org/2000/svg', tag);
    Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
    return e;
  };


  /* ---------- adapter: the stored payloads (pipeline/export_site.py, "v": 1) -> the shapes the pages read ---------- */
  // Words only. The stored payload carries metric names, not labels.
  FR.LABEL = { abs_1w: '1 week', abs_1m: '1 month', abs_3m: '3 months', abs_6m: '6 months', cagr_1y: '1 year', cagr_3y: '3 years', cagr_5y: '5 years' };
  // Plain-words labels for the reasons a NAV row can be held (the explanation sentence itself is stored in the payload).
  FR.HELD_WHAT = {
    nav_not_a_number: 'No usable number', nav_not_positive: 'NAV of zero or below', future_date: 'Dated in the future',
    day_change_exceeds_limit: 'Moved more than the daily limit', first_nav_implausible: 'First NAV looks implausible',
    no_scheme_code: 'No scheme code', bad_date: 'Unreadable date', nav_exceeds_storage_precision: 'Too many digits',
    conflicting_duplicate_in_file: 'Listed twice with different NAVs', malformed_line: 'Line not in the expected layout'
  };
  function adaptStatus(p) {
    var runs = p.runs || {}, daily = (runs.daily || []).filter(function (r) { return r.status === 'success'; })[0] || null;
    var t = p.totals || {}, am = p.amfi_comparison;
    return {
      metricsVersion: p.metrics_version, asOf: t.metrics_as_of || null, totals: t,
      runDate: daily && daily.finished_at ? daily.finished_at.slice(0, 10) : null,
      runTime: daily && daily.finished_at ? daily.finished_at.slice(11, 16) + ' IST' : null,
      computedAt: p.computed_at || null, // ISO text with +05:30 (IST); the page cuts it into date and time as text
      run: daily ? { read: daily.read, loaded: daily.loaded, unchanged: daily.unchanged, corrected: daily.corrected, held: daily.held } : null,
      quarantine: p.quarantine_items || {},
      heldExamples: (p.held_examples || []).map(function (h) {
        return { code: String(h.scheme_code), name: h.scheme_name || ('Scheme ' + h.scheme_code), navDate: h.nav_date, reason: h.reason,
          what: FR.HELD_WHAT[h.reason] || h.reason, why: h.explanation };
      }),
      featured: [], // the featured list now travels in 'index'
      rules: p.rules ? { tolerance: p.rules.tolerance, maxStepBackDays: p.rules.maxStepBackDays } : {},
      amfiComparison: am ? { state: am.state, note: am.note || '' } : null
    };
  }
  /* The index is one row 'index' (page 1: columns, amcs, categories, featured, pages, rows) and, when large, 'index:2'..'index:<pages>'
     (same columns, rows only). All pages are turned into one funds list. */
  var IX = null; // page-1 lookup tables, kept so later pages can be decoded
  function indexRows(p, ix) {
    var c = ix.columns, at = function (n) { return c.indexOf(n); };
    return (p.rows || []).map(function (r) {
      var cat = ix.categories[r[at('category')]];
      return { code: r[at('code')], name: r[at('name')], amc: ix.amcs[r[at('amc')]] || null, category: cat ? cat[0] : null, plan: r[at('plan')], option: r[at('option')] };
    });
  }
  function adaptIndex(p) {
    IX = { columns: p.columns || [], amcs: p.amcs || [], categories: p.categories || [] };
    return { asOf: null, featured: (p.featured || []).map(String), pages: p.pages || 1, loadedPages: 1, funds: indexRows(p, IX) };
  }
  function adaptIndexPage(p) {
    if (!IX) throw new Error('Index page ' + p.page + ' arrived before page 1.');
    return { page: p.page, funds: indexRows(p, IX) };
  }
  // check {value, rel_diff} -> {value, relDiff}. value null means both calculators agree on 'no value, same reason'
  // (agreedNull). No 'check' key at all (older payloads) -> null: no independent check stored.
  function adaptCheck(e) {
    var c = e && e.check;
    if (!c) return null;
    return { value: c.value == null ? null : c.value, relDiff: c.rel_diff == null ? null : c.rel_diff, agreedNull: c.value == null };
  }
  /* Digits of agreement, read from the stored rel_diff text only: '3.355e-15' -> 14 (the gap is below 1e-14, so at least 14 digits agree); '0' -> null (identical). Display only. */
  FR.agreeDigits = function (relDiff) {
    var m = /^[0-9.]+[eE]-(\d+)$/.exec(String(relDiff));
    return m ? parseInt(m[1], 10) - 1 : null; // 1e-15 or smaller means the first 14 digits agree, so N-1 (conservative)
  };
  /* amfi_comparison: {state, note} (payload) or a plain string (sample fixture) -> {state, note} */
  FR.amfi = function (x) { return !x ? { state: 'pending', note: '' } : typeof x === 'string' ? { state: x, note: '' } : x; };
  FR.istParts = function (iso) { return iso ? { date: iso.slice(0, 10), time: iso.slice(11, 16) + ' IST' } : null; };
  function adaptFund(p) {
    var id = p.identity, m = p.metrics || {}, w = p.working || {}, ret = [], sip = {};
    Object.keys(FR.LABEL).forEach(function (k) {
      if (!m[k]) return;
      var x = w[k];
      ret.push({ metric: k, kind: k.indexOf('cagr') === 0 ? 'cagr' : 'abs', label: FR.LABEL[k], value: m[k].value, reason: m[k].reason, check: adaptCheck(m[k]),
        working: x && x.start_date ? { asked: x.start_requested, startDate: x.start_date, startNav: x.start_nav, endDate: x.end_date, endNav: x.end_nav, days: x.days, ratio: x.ratio, calendar: null } : null });
    });
    [1, 3, 5].forEach(function (y) {
      var e = m['sip_xirr_' + y + 'y']; if (!e) return;
      var l = (p.sip || {})[String(y)];
      sip[String(y)] = { n: l ? l.count : null, monthlyAmount: l ? l.amount_each : null, invested: e.total_invested == null ? null : e.total_invested,
        finalValue: e.final_value == null ? null : e.final_value, gain: e.gain == null ? null : e.gain, units: l ? l.units_total : null,
        xirr: e.value, reason: e.reason, check: adaptCheck(e),
        instalments: l ? l.instalments.map(function (a) { return { scheduled: a[0], date: a[1], nav: a[2], units: a[3] }; }) : [] };
    });
    return { code: id.code, name: id.name, amc: id.amc, category: id.category, plan: id.plan + ' \u00B7 ' + id.option, nav: p.nav.value, navDate: p.nav.date,
      asOf: p.as_of, metricsVersion: p.metrics_version, computedAt: null, inactive: false, returns: ret, sip: sip, series: p.nav_line || [], growth100: null, navLine: p.nav_line || [] };
  }
  FR.adapt = function (key, p) { return adapt(key, p); };
  function adapt(key, p) {
    if (!p || p.v == null) return p; // the local sample fixture (schema 1) already has the page shapes
    if (key === 'status') return adaptStatus(p);
    if (key === 'index') return adaptIndex(p);
    if (/^index:\d+$/.test(key)) return adaptIndexPage(p);
    return adaptFund(p);
  }

  /* ---------- data ---------- */
  var cfg = window.FR_CONFIG || {};
  var isLocal = /^(localhost|127\.0\.0\.1|\[::1\])$/.test(location.hostname);
  var configured = !!cfg.SUPABASE_URL && !/YOUR-/.test(cfg.SUPABASE_URL) && !!cfg.SUPABASE_ANON_KEY && !/YOUR-/.test(cfg.SUPABASE_ANON_KEY);
  var q = new URLSearchParams(location.search);
  // Sample data is allowed only on localhost, and only when the live source is not configured or ?source=sample is given.
  FR.mode = (isLocal && (!configured || q.get('source') === 'sample')) ? 'sample' : (configured ? 'live' : 'unconfigured');
  var cache = {}, fixturePromise = null;

  function fixture() {
    if (!fixturePromise) fixturePromise = fetch('fixtures/site_export.json').then(function (r) {
      if (!r.ok) throw new Error('Sample data file not found (HTTP ' + r.status + ').');
      return r.json();
    });
    return fixturePromise;
  }
  // keys -> {key: payload}; a missing key is simply absent from the result
  FR.load = function (keys) {
    var need = keys.filter(function (k) { return !(k in cache); });
    var p;
    if (!need.length) p = Promise.resolve();
    else if (FR.mode === 'sample') {
      p = fixture().then(function (rows) { rows.forEach(function (r) { if (need.indexOf(r.key) >= 0) cache[r.key] = adapt(r.key, r.payload); }); });
    } else if (FR.mode === 'live') {
      var list = need.map(function (k) { return '"' + k.replace(/"/g, '') + '"'; }).join(',');
      var url = cfg.SUPABASE_URL.replace(/\/$/, '') + '/rest/v1/site_export?select=key,payload&key=in.(' + encodeURIComponent(list) + ')';
      p = fetch(url, { headers: { apikey: cfg.SUPABASE_ANON_KEY, Accept: 'application/json', 'Accept-Profile': 'calc' } }).then(function (r) {
        if (!r.ok) { var err = new Error('The data service answered HTTP ' + r.status + '.'); err.http = r.status; throw err; }
        return r.json();
      }, function (e) { if (!e.http) e.message = 'The data service could not be reached.'; throw e; }).then(function (rows) { rows.forEach(function (r) { cache[r.key] = adapt(r.key, r.payload); }); });
    } else {
      p = Promise.reject(new Error('The data source is not configured yet (web/config.js still has placeholders).'));
    }
    return p.then(function () { var o = {}; keys.forEach(function (k) { if (k in cache) o[k] = cache[k]; }); return o; });
  };

  // Fetch index:2..index:<pages> and append their funds to index.funds (same array object, so a search already running sees them).
  FR.loadIndexRest = function (index) {
    if (!index || index.rest) return index && index.rest;
    var keys = [];
    for (var n = 2; n <= (index.pages || 1); n++) keys.push('index:' + n);
    if (!keys.length) { index.rest = Promise.resolve(); return index.rest; }
    index.rest = FR.load(keys).then(function (d) {
      keys.forEach(function (k) { if (!d[k]) throw new Error('Index page ' + k + ' is missing from the data service.'); });
      keys.forEach(function (k) { Array.prototype.push.apply(index.funds, d[k].funds); index.loadedPages++; });
    });
    return index.rest;
  };

  FR.showError = function (msg) {
    var m = document.getElementById('main');
    if (m) { m.innerHTML = ''; m.appendChild(FR.el('div', { class: 'error', role: 'alert' }, [
      FR.el('b', { text: 'Results are not available right now. ' }),
      'The numbers could not be loaded from the data service, so nothing is shown rather than anything out of date or made up. Please try again later. ',
      FR.el('span', { class: 'note', text: '(Detail: ' + msg + ')' })])); }
  };
  FR.sampleBanner = function () {
    if (FR.mode !== 'sample') return;
    var b = FR.el('div', { class: 'sample', role: 'note', text: 'SAMPLE DATA for local development. These are not real figures and this banner never appears in production.' });
    document.body.insertBefore(b, document.body.firstChild);
  };

  /* ---------- search over the 'index' payload ---------- */
  FR.search = function (input, list, status, index) {
    var funds = (index && index.funds) || [], more = false;
    // Further index pages load in the background as soon as the search is set up, so they are normally there before the first key.
    // A search typed earlier still works on what has arrived, says so, and is re-run when the rest lands.
    if (index && (index.pages || 1) > 1) {
      more = true;
      FR.loadIndexRest(index).then(function () { more = false; if (input.value) run(); },
        function (e) { more = false; status.textContent = 'Part of the fund list could not be loaded: ' + e.message; });
    }
    function norm(s) { return String(s).toLowerCase(); }
    function run() {
      var t = norm(input.value).trim();
      list.innerHTML = '';
      if (!t) { list.hidden = true; input.setAttribute('aria-expanded', 'false'); status.textContent = ''; return; }
      var words = t.split(/\s+/);
      var hits = funds.filter(function (f) {
        var hay = norm(f.name + ' ' + f.code + ' ' + (f.amc || ''));
        return words.every(function (w) { return hay.indexOf(w) >= 0; });
      }).slice(0, 8);
      if (!hits.length) list.appendChild(FR.el('li', { class: 'none', text: more ? 'No match yet. Still loading the rest of the fund list.' : 'No fund matches that.' }));
      else if (more) list.appendChild(FR.el('li', { class: 'none', text: 'Still loading the rest of the fund list; more may appear.' }));
      hits.forEach(function (f) {
        list.appendChild(FR.el('li', null, [FR.el('a', { href: 'fund.html?code=' + encodeURIComponent(f.code) }, [
          FR.el('span', { text: f.name }), FR.el('small', { text: (f.amc ? f.amc + ' \u00B7 ' : '') + 'code ' + f.code })])]));
      });
      list.hidden = false; input.setAttribute('aria-expanded', 'true');
      status.textContent = hits.length + (hits.length === 1 ? ' fund found' : ' funds found');
    }
    input.addEventListener('input', run);
    input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { var a = list.querySelector('a'); if (a) location.href = a.href; }
      if (e.key === 'Escape') { input.value = ''; run(); }
      if (e.key === 'ArrowDown') { var a2 = list.querySelector('a'); if (a2) { e.preventDefault(); a2.focus(); } }
    });
    list.addEventListener('keydown', function (e) {
      var cur = document.activeElement;
      var nx = cur.parentNode && cur.parentNode.nextElementSibling, na = nx && nx.querySelector('a');
      if (e.key === 'ArrowDown' && na) { e.preventDefault(); na.focus(); }
      if (e.key === 'ArrowUp') { e.preventDefault(); var p = cur.parentNode.previousElementSibling; (p ? p.querySelector('a') : input).focus(); }
      if (e.key === 'Escape') input.focus();
    });
    document.addEventListener('click', function (e) { if (!input.parentNode.contains(e.target)) { list.hidden = true; input.setAttribute('aria-expanded', 'false'); } });
    input.addEventListener('focus', function () { if (input.value) run(); });
  };

  FR.headerHtml = function (active) {
    return '<header class="top"><div class="wrap">' +
      '<a class="brand" href="index.html">fund-returns</a>' +
      '<div class="search"><label for="s" class="sr-only">Search funds by name or scheme code</label>' +
      '<input id="s" type="search" placeholder="Search funds" autocomplete="off" role="combobox" aria-expanded="false" aria-controls="sres">' +
      '<ul id="sres" hidden></ul><div id="sstat" class="sr-only" role="status"></div></div>' +
      '<nav class="navlinks" aria-label="Main">' +
      '<a href="index.html#prove"' + (active === 'home' ? ' aria-current="page"' : '') + '>Prove a number</a>' +
      '<a href="index.html#sip">SIP playground</a><a href="index.html#run">Last night\u2019s run</a></nav>' +
      '<a class="ext" href="https://github.com/anshuman762/fund-returns">GitHub \u2197</a></div></header>';
  };
})();
