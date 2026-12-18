"""Build web/fixtures/site_export.json (SAMPLE DATA) from the local mock-data folder.

Usage: python3 -I web/fixtures/build_fixtures.py /path/to/mock-data > web/fixtures/site_export.json

Every figure is produced by this code from the mock NAV file and the mock engine/expert outputs; none is typed in.
The result has the shape of the production table calc.site_export(key, payload): a list of {"key", "payload"}.
It is sample data for local development only and is never deployed.
"""

import csv
import datetime as dt
import json
import sys
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal, getcontext

getcontext().prec = 28
root = sys.argv[1].rstrip("/")


def plain(x, dp=None):
    d = Decimal(str(x))
    if dp is not None:
        d = d.quantize(Decimal(1).scaleb(-dp), rounding=ROUND_HALF_UP)
    s = format(d, "f")
    return s


def nav_txt(s):  # NAV exactly as published: 4 decimals
    return plain(Decimal(s).quantize(Decimal("0.0001")))


navs = defaultdict(dict)
for r in csv.DictReader(open(f"{root}/navs.csv")):
    navs[r["scheme_code"]][r["nav_date"]] = Decimal(r["nav"])
metrics = defaultdict(dict)
for r in csv.DictReader(open(f"{root}/metrics.csv")):
    metrics[r["scheme_code"]][r["metric"]] = r
ev = json.load(open(f"{root}/expert_vs_engine.json"))
inter = json.load(open(f"{root}/interactive.json"))
disp = {str(f["code"]): f for f in json.load(open(f"{root}/display.json"))["funds"]}

MON = {m: i + 1 for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}


def iso_from_long(s):  # "Wed 09 Dec 2026"
    _, d, m, y = s.split()
    return f"{y}-{MON[m]:02d}-{int(d):02d}"


def d2(s):
    return dt.date.fromisoformat(s)


def last_on_or_before(code, day):
    c = [x for x in navs[code] if x <= day]
    return max(c) if c else None


def fund_payload(f):
    code = str(f["code"])
    dd = disp[code]
    series = navs[code]
    dates = sorted(series)
    end = dates[-1]
    endnav = series[end]
    ret = []
    for p in f["proofs"]:
        m = p["metric"]
        row = metrics[code][m]
        val = plain(Decimal(row["value"])) if row["value"] != "" else None
        exp = ev.get(f"{code}:{m}")
        asked = iso_from_long(p["asked"])
        used = iso_from_long(p["startDate"])
        sn = series[used]
        ratio = endnav / sn
        # calendar of 7 days around the asked date, dated from the position of the asked day
        ai = [i for i, c in enumerate(p["calendar"]) if c["role"] == "asked"][0]
        cal = []
        for i, c in enumerate(p["calendar"]):
            day = d2(asked) + dt.timedelta(days=i - ai)
            assert f"{day.day:02d} " + day.strftime("%b") == c["day"], (c, day)
            iso = day.isoformat()
            cal.append({"date": iso, "nav": nav_txt(series[iso]) if iso in series else None, "role": c["role"]})
        kind = p["kind"]
        chk = (ratio - 1) if kind == "abs" else ratio ** (Decimal(365) / Decimal(int(p["days"].replace(",", "")))) - 1
        assert abs(chk - Decimal(row["value"])) < Decimal("1e-12"), (code, m, chk, row["value"])
        ret.append(
            {
                "metric": m,
                "kind": kind,
                "label": p["label"],
                "value": val,
                "reason": row["reason"] or None,
                "check": {"value": plain(Decimal(exp["expert"])), "relDiff": f"{exp['rel']:.1e}"} if exp else None,
                "working": {
                    "asked": asked,
                    "startDate": used,
                    "startNav": nav_txt(sn),
                    "endDate": end,
                    "endNav": nav_txt(endnav),
                    "days": int(p["days"].replace(",", "")),
                    "ratio": plain(ratio),
                    "calendar": cal,
                },
            }
        )
        # the display the prototype showed must equal ours
    sip = {}
    for y, n in (("1", 12), ("3", 36), ("5", 60)):
        row = metrics[code][f"sip_xirr_{y}y"]
        e = d2(end)
        months = [(e.year * 12 + e.month - 1 - k) for k in range(n)][::-1]
        inst = []
        for mm in months:
            first = dt.date(mm // 12, mm % 12 + 1, 1).isoformat()
            buy = min(x for x in dates if x >= first)
            inst.append({"date": buy, "nav": nav_txt(series[buy]), "units": plain(Decimal(10000) / series[buy], 10)})
        units = sum(Decimal(i["units"]) for i in inst)
        fv = Decimal(row["final_value"]) if row["final_value"] else None
        if fv is not None:
            print(code, y, "units*endnav - final_value =", units * endnav - fv, file=sys.stderr)
        sip[y] = {
            "n": n,
            "monthlyAmount": "10000",
            "invested": plain(Decimal(row["total_invested"])),
            "finalValue": plain(Decimal(row["final_value"])),
            "gain": plain(Decimal(row["gain"])),
            "units": plain(units, 6),
            "xirr": plain(Decimal(row["value"])) if row["value"] else None,
            "reason": row["reason"] or None,
            "instalments": inst,
        }
    # weekly NAV line for the SIP chart
    wk = {}
    for x in dates:
        wk[d2(x).isocalendar()[:2]] = x
    wdates = sorted(wk.values())
    if wdates[-1] != end:
        wdates.append(end)
    # month-end growth of 100 for the fund page chart windows
    me = {}
    for x in dates:
        me[x[:7]] = x
    mends = sorted(me.values())
    growth = {}
    for lab, yrs in (("1Y", 1), ("3Y", 3), ("5Y", 5), ("Max", None)):
        if yrs is None:
            start = mends[0]
        else:
            cut = d2(end).replace(year=d2(end).year - yrs).isoformat()
            ok = [x for x in mends if x <= cut]
            start = ok[-1] if ok else mends[0]
        pts = [x for x in mends if x >= start]
        if pts[-1] != end:
            pts.append(end)
        growth[lab] = [[x, plain(Decimal(100) * series[x] / series[pts[0]], 2)] for x in pts]
    return {
        "schema": 1,
        "code": code,
        "name": dd["name"],
        "amc": dd["amc"],
        "category": dd["cat"],
        "plan": "Direct · Growth",
        "nav": nav_txt(endnav),
        "navDate": end,
        "asOf": end,
        "metricsVersion": "1.3.0",
        "computedAt": "2026-12-18",
        "inactive": False,
        "sample": True,
        "returns": ret,
        "sip": sip,
        "series": [[x, nav_txt(series[x])] for x in wdates],
        "growth100": growth,
    }


funds = [fund_payload(f) for f in inter["funds"]]
run = inter["run"]
out = [
    {
        "key": "status",
        "payload": {
            "schema": 1,
            "sample": True,
            "runDate": "2026-12-17",
            "runTime": "23:00 IST",
            "computedAt": "2026-12-18",
            "metricsVersion": "1.3.0",
            "amfiComparison": "pending",
            "rules": {"tolerance": "1e-7", "maxStepBackDays": 7},
            "run": {k: run[k] for k in ("read", "loaded", "unchanged", "corrected", "held")},
            "heldExamples": inter["held"],
            "featured": [f["code"] for f in funds],
        },
    },
    {
        "key": "index",
        "payload": {
            "schema": 1,
            "sample": True,
            "asOf": "2026-12-17",
            "funds": [
                {"code": f["code"], "name": f["name"], "amc": f["amc"], "category": f["category"]} for f in funds
            ],
        },
    },
] + [{"key": "fund:" + f["code"], "payload": f} for f in funds]
json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
