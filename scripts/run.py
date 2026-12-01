#!/usr/bin/env python3
"""Compute bullish D1 signals and rebuild the site.

Usage: python3 scripts/run.py input.json

input.json format:
{
  "run_at": "2026-11-12T16:30:00+08:00",
  "markets": {
    "PSEi": {
      "label": "PSEi (30 stocks)",
      "dates": ["2026-10-14", ..., "2026-11-11"],   (trading dates, oldest first, last = last_date; same calendar as closes)
      "stocks": [
        {"tv": "PSE:SM", "symbol": "SM", "name": "SM Investments",
         "closes": [...closed daily closes, oldest first...],
         "last_date": "2026-11-11", "earnings": "2026-11-12" or null}
      ]
    }
  }
}

Rules (all on closed daily candles):
  MA cross   : simple MA 9 crosses above simple MA 26, and 9 is still above 26 now.
  HMA turn   : slope of the 26-period Hull MA flips from <=0 to >0, and is still rising now.
  Fresh      : the signal is in the last 5 candles (one trading week; it was 3 until the scans became weekly, older scan files keep their own
               value in "fresh_n"). Older = 6 to 12 candles ago.
"""
import datetime as dt
import glob
import hashlib
import html
import json
import os
import sys

FAST, SLOW, HMA_N = 9, 26, 26
FRESH, WINDOW = 5, 12
EARNINGS_DAYS = 7
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def sma(x, p):
    return [None] * (p - 1) + [sum(x[i - p + 1:i + 1]) / p for i in range(p - 1, len(x))]


def wma(x, p):
    out = [None] * len(x)
    w = p * (p + 1) / 2
    for i in range(p - 1, len(x)):
        s = x[i - p + 1:i + 1]
        if None in s:
            continue
        out[i] = sum((j + 1) * s[j] for j in range(p)) / w
    return out


def hma(x, p):
    a, b = wma(x, p // 2), wma(x, p)
    raw = [2 * a[i] - b[i] if a[i] is not None and b[i] is not None else None for i in range(len(x))]
    return wma(raw, int(p ** 0.5))


def analyse(closes):
    n = len(closes)
    if n < 45:
        return None
    f, s, h = sma(closes, FAST), sma(closes, SLOW), hma(closes, HMA_N)
    cross = None
    for i in range(SLOW, n):
        a, b = f[i - 1] - s[i - 1], f[i] - s[i]
        if a <= 0 < b:
            cross = n - 1 - i
    slope = [None] * n
    for i in range(1, n):
        if h[i] is not None and h[i - 1] is not None:
            slope[i] = h[i] - h[i - 1]
    turn = None
    for i in range(2, n):
        if slope[i] is not None and slope[i - 1] is not None and slope[i - 1] <= 0 < slope[i]:
            turn = n - 1 - i
    ma_bull_now = f[-1] > s[-1]
    hma_up_now = slope[-1] is not None and slope[-1] > 0
    signals = []
    if cross is not None and cross < WINDOW and ma_bull_now:
        signals.append({"type": "MA cross", "bars_ago": cross})
    if turn is not None and turn < WINDOW and hma_up_now:
        signals.append({"type": "HMA turn", "bars_ago": turn})
    return {
        "signals": signals,
        "last_cross": cross if ma_bull_now else None,
        "last_turn": turn if hma_up_now else None,
        "ma_bull_now": ma_bull_now,
        "hma_up_now": hma_up_now,
        "above_hma": closes[-1] > h[-1],
        "gap_pct": round((f[-1] / s[-1] - 1) * 100, 2),
        "close": closes[-1],
    }


HKT = dt.timezone(dt.timedelta(hours=8))
FUND_KEYS = ["price_earnings_ttm", "earnings_per_share_diluted_yoy_growth_ttm", "total_revenue_yoy_growth_ttm",
             "net_margin_ttm", "dividends_yield_current", "earnings_release_date", "earnings_release_next_date",
             "eps_surprise_percent_fq", "revenue_surprise_percent_fq", "sector"]


def _ts(v):
    if not v:
        return None
    return dt.datetime.fromtimestamp(v, HKT).date().isoformat()


def fund_clean(f):
    """Raw TradingView columns in, small dict out (None when missing)."""
    if not f:
        return None
    r = lambda k, n=1: None if f.get(k) is None else round(float(f[k]), n)
    return {"pe": r("price_earnings_ttm"), "eps_yoy": r("earnings_per_share_diluted_yoy_growth_ttm"),
            "rev_yoy": r("total_revenue_yoy_growth_ttm"), "margin": r("net_margin_ttm"),
            "yield": r("dividends_yield_current"), "last": _ts(f.get("earnings_release_date")),
            "next": _ts(f.get("earnings_release_next_date")), "eps_surp": r("eps_surprise_percent_fq"),
            "rev_surp": r("revenue_surprise_percent_fq"), "sector": f.get("sector")}


def load_highs():
    f = os.path.join(ROOT, "data", "highs.json")
    return json.load(open(f)).get("high", {}) if os.path.exists(f) else {}


def load_divs():
    f = os.path.join(ROOT, "data", "dividends.json")
    return json.load(open(f)).get("div", {}) if os.path.exists(f) else {}


def raw_adj(divs, tv, date, px):
    """Stored closes before an ex-date are dividend-adjusted. Return (raw price, dividends paid since that date)."""
    raw, amt = px, 0.0
    for d in divs.get(tv, []):
        if date and date < d["ex"]:
            raw = raw * d["prev_close"] / (d["prev_close"] - d["amount"])
            amt += d["amount"]
    return round(raw, 4), round(amt, 4)


MON_FILE = os.path.join(ROOT, "data", "monitor.json")


def load_monitor():
    return json.load(open(MON_FILE)) if os.path.exists(MON_FILE) else {"snapshots": {}}


def prev_members(mon, scan_date, market):
    ds = sorted(d for d in mon["snapshots"] if d < scan_date)
    return mon["snapshots"][ds[-1]].get(market, {}) if ds else {}


def run_scan(inp):
    highs = load_highs()
    mon = load_monitor()
    divs = load_divs()
    all_members = {}
    scan_date = max(st["last_date"] for m in inp["markets"].values() for st in m["stocks"])
    d0 = dt.date.fromisoformat(scan_date)
    out = {"scan_date": scan_date, "run_at": inp.get("run_at", ""), "fresh_n": FRESH, "markets": {}}
    for name, m in inp["markets"].items():
        rows, ma_bull, hma_up, total = [], 0, 0, 0
        prices = {}
        prev = prev_members(mon, scan_date, name)
        members, monitored, removed = {}, [], []
        for st in m["stocks"]:
            if st.get("closes"):
                prices[st["tv"]] = round(st["closes"][-1], 4)
            r = analyse(st["closes"])
            if r is None:
                continue
            total += 1
            ma_bull += r["ma_bull_now"]
            hma_up += r["hma_up_now"]
            cal = m.get("dates") or []
            since = {}
            for key, ago in (("cross", r["last_cross"]), ("turn", r["last_turn"])):
                if ago is not None and len(st["closes"]) > ago:
                    px = round(st["closes"][-1 - ago], 4)
                    dsig = cal[-1 - ago] if len(cal) > ago and cal[-1] == st["last_date"] else None
                    dv = 0.0
                    if dsig:
                        px, dv = raw_adj(divs, st["tv"], dsig, px)
                    since[key] = {"bars_ago": ago, "px": px, "diff": round(r["close"] - px, 4),
                                  "pct": round((r["close"] / px - 1) * 100, 1)}
                    if dsig:
                        since[key]["date"] = dsig
                    if dv:
                        since[key]["div"] = dv
                        since[key]["tr_diff"] = round(r["close"] + dv - px, 4)
                        since[key]["tr_pct"] = round(((r["close"] + dv) / px - 1) * 100, 1)
            was = prev.get(st["tv"])
            active = r["ma_bull_now"] or r["hma_up_now"]
            if was and not active:
                removed.append({"tv": st["tv"], "symbol": st["symbol"], "name": st["name"], "close": r["close"],
                                "entered": was["entered"], "entry_close": was["entry_close"],
                                "pct_since_added": round((r["close"] / was["entry_close"] - 1) * 100, 1),
                                "last": was.get("last", {})})
                continue
            if not r["signals"] and not was:
                continue
            e = st.get("earnings")
            soon = False
            if e:
                days = (dt.date.fromisoformat(e) - d0).days
                soon = 0 <= days <= EARNINGS_DAYS
            for x in r["signals"]:
                if len(st["closes"]) > x["bars_ago"]:
                    x["px"] = round(st["closes"][-1 - x["bars_ago"]], 4)
                if len(cal) > x["bars_ago"] and cal[-1] == st["last_date"]:
                    x["date"] = cal[-1 - x["bars_ago"]]
                    if "px" in x:
                        x["px"] = raw_adj(divs, st["tv"], x["date"], x["px"])[0]
            hi = max([highs[st["tv"]]] + st["closes"]) if st["tv"] in highs else None
            from_high = round((r["close"] / hi - 1) * 100, 1) if hi else None
            base = {
                "tv": st["tv"], "symbol": st["symbol"], "name": st["name"],
                "close": r["close"], "since": since, "above_hma": r["above_hma"], "gap_pct": r["gap_pct"], "from_high": from_high,
                "earnings": e if soon else None,
                "fund": fund_clean(st.get("fund")),
            }
            if r["signals"]:
                best = min(x["bars_ago"] for x in r["signals"])
                rows.append(dict(base, signals=r["signals"], best=best, fresh=best < FRESH))
            else:
                sigs = []
                for key, typ in (("cross", "MA cross"), ("turn", "HMA turn")):
                    if key in since:
                        sg = {"type": typ, "bars_ago": since[key]["bars_ago"], "px": since[key]["px"]}
                        if "date" in since[key]:
                            sg["date"] = since[key]["date"]
                        sigs.append(sg)
                monitored.append(dict(base, signals=sigs, best=min([x["bars_ago"] for x in sigs] or [99]), fresh=False))
            members[st["tv"]] = {"entered": was["entered"] if was else scan_date,
                                 "entry_close": was["entry_close"] if was else r["close"],
                                 "last": {k: {"pct": v["pct"], "px": v["px"]} for k, v in since.items()}}
        rows.sort(key=lambda x: (x["best"], -len(x["signals"]), x["symbol"]))
        monitored.sort(key=lambda x: (x["best"], x["symbol"]))
        all_members[name] = members
        out["markets"][name] = {
            "monitored": monitored, "removed": removed,
            "prices": prices,
            "label": m.get("label", name), "total": total,
            "ma_bull": ma_bull, "hma_up": hma_up, "rows": rows,
        }
    mon["snapshots"][scan_date] = all_members
    with open(MON_FILE, "w") as fh:
        json.dump(mon, fh, indent=1)
    return out


# ---------------------------------------------------------------- site
CSS = """
:root{--bg:#fff;--fg:#1a1d21;--mut:#5b6470;--line:#e3e6ea;--card:#f6f8fa;--acc:#0b6b4f;--warn:#9a5b00;--red:#c62828}
@media(prefers-color-scheme:dark){:root{--bg:#0f1317;--fg:#e8ebee;--mut:#9aa4af;--line:#262d35;--card:#171d23;--acc:#4cc59b;--warn:#e0a84a;--red:#ff6b6b}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.55 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:960px;margin:0 auto;padding:28px 18px 60px}
h1{font-size:1.6rem;margin:0 0 4px}h2{font-size:1.25rem;margin:34px 0 6px}h3{font-size:1rem;margin:20px 0 6px}
p{margin:6px 0}.mut{color:var(--mut)}.small{font-size:.88rem}
.box{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin:14px 0}
table{width:100%;border-collapse:collapse;margin:6px 0 4px;font-size:.95rem}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-weight:600;color:var(--mut);font-size:.82rem;text-transform:uppercase;letter-spacing:.03em}
a{color:var(--acc)}.tag{display:inline-block;border:1px solid var(--line);border-radius:6px;padding:1px 7px;margin:1px 4px 1px 0;font-size:.85rem}
.up{color:var(--acc)}.dn{color:var(--red)}.warn{color:var(--warn)}
.wrap{overflow-x:auto}
tr.f td{padding:4px 10px 10px;border-bottom:1px solid var(--line)}
.fl{display:flex;flex-wrap:wrap;gap:4px 6px;font-size:.82rem}
.fl>span{border:1px solid var(--line);border-radius:6px;padding:1px 7px;background:var(--card);white-space:nowrap}
.fl .g{color:var(--acc)}.fl .r{color:var(--red)}.fl .k{color:var(--mut)}.fl>span>.k{margin-right:2px}
.tabs{display:flex;gap:8px;margin:18px 0 4px;position:sticky;top:0;z-index:5;background:var(--bg);padding:8px 0;border-bottom:1px solid var(--line)}
.tabs button{flex:1;font:inherit;font-weight:600;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px;cursor:pointer;min-height:44px}
.tabs button[aria-selected=true]{background:var(--acc);border-color:var(--acc);color:var(--bg)}
.tabs .n{font-weight:400;font-size:.85rem;opacity:.85;display:block}
table.tr td.up{color:var(--acc)}table.tr td.dn{color:var(--red)}
.subtabs{display:flex;gap:8px;position:sticky;top:var(--tabsh,0px);z-index:4;background:var(--bg);padding:8px 0;margin:6px 0 0;border-bottom:1px solid var(--line)}
.subtabs button{flex:1;font:inherit;font-weight:600;font-size:.95rem;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:10px;padding:8px 10px;cursor:pointer;min-height:44px}
.subtabs button[aria-selected=true]{border-color:var(--acc);color:var(--acc)}
.subtabs .n{font-weight:400;font-size:.8rem;opacity:.85;display:block}
.js .sp{display:none}.js .sp.on{display:block}
table th{position:sticky;top:var(--stack,0px);background:var(--bg);z-index:3;box-shadow:inset 0 -1px 0 var(--line)}
@media(min-width:641px){.wrap{overflow-x:auto;overflow-y:auto;max-height:min(70vh,560px);border-bottom:1px solid var(--line)}.wrap th{top:0}}
@media(min-width:641px){.trwrap{max-height:min(70vh,520px);overflow-y:auto;border-bottom:1px solid var(--line)}.trwrap th{top:0}}
.js .panel{display:none}.js .panel.on{display:block}
@media(max-width:640px){
main{padding:16px 12px 48px}h1{font-size:1.35rem}h2{font-size:1.1rem}
table,tbody,tr,td{display:block;width:100%}
table tr:first-child{display:none}
tr{border:1px solid var(--line);border-radius:10px;background:var(--card);padding:8px 12px;margin:10px 0}
tr.s{margin-bottom:0;border-bottom:0;border-radius:10px 10px 0 0}
tr.f{margin-top:0;border-top:0;border-radius:0 0 10px 10px;padding-top:0}
tr.f td{border:0;padding:0 0 4px;display:block}
td{border:0;padding:3px 0;display:flex;justify-content:space-between;gap:12px;align-items:baseline}
td:first-child{display:block;font-size:1.05rem;font-weight:600;padding-bottom:6px}
td[data-l]::before{content:attr(data-l);color:var(--mut);font-size:.8rem;text-transform:uppercase;letter-spacing:.03em;flex:none}
td.sg{display:block}td.sg::before{display:block;margin-bottom:2px}
table.tr td:first-child::before{display:none}
}
:root{--s1:#2a78d6;--s2:#eb6834;--s3:#1baf7a;--s4:#eda100;--s5:#6250d6;--s6:#e87ba4;--sm:#8b95a1}
@media(prefers-color-scheme:dark){:root{--s1:#3987e5;--s2:#d95926;--s3:#199e70;--s4:#c98500;--s5:#9085e9;--s6:#d55181;--sm:#7d8791}}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px;margin:8px 0 6px}
.chart{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.chart h3{margin:0 0 2px}.chart svg{width:100%;height:auto;display:block;margin-top:6px}
.chart svg.dn-svg{max-width:210px;margin:6px auto 0}
.chart .gr{stroke:var(--line);stroke-width:1}.chart .ax{stroke:var(--mut);stroke-width:1}
.chart .tk{fill:var(--mut);font-size:11px}.chart .vl{fill:var(--fg);font-size:11px;font-weight:600}
.chart .big{fill:var(--fg);font-size:15px;font-weight:700}.chart .cap{fill:var(--mut);font-size:9px}
.lg{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:.85rem;margin:6px 0 0}
.lg i,.vals i{display:inline-block;width:11px;height:11px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.vals{list-style:none;margin:8px 0 0;padding:0;font-size:.9rem}
.vals li{display:flex;align-items:center;padding:2px 0}.vals li span{flex:1}.vals b{font-weight:600}
"""


TABJS = """<script>
(function(){var d=document.documentElement;d.className+=' js';
var b=document.querySelectorAll('.tabs button'),p=document.querySelectorAll('.panel');
function show(i){for(var k=0;k<b.length;k++){var on=k==i;b[k].setAttribute('aria-selected',on);p[k].className='panel'+(on?' on':'');}
try{history.replaceState(null,'','#'+b[i].textContent.split(/\\d/)[0].trim().toLowerCase())}catch(e){}}
for(var k=0;k<b.length;k++)(function(k){b[k].onclick=function(){show(k)}})(k);
var h=location.hash.slice(1).toLowerCase();
for(var k=0;k<b.length;k++){if(b[k].textContent.toLowerCase().indexOf(h)==0&&h){show(k);break}}
})();
</script>"""


def bars_txt(n):
    return "latest candle" if n == 0 else ("1 candle ago" if n == 1 else f"{n} candles ago")


def fmt_date(s):
    return dt.date.fromisoformat(s).strftime("%a %d %b %Y")


def _n(v, suf="%", plus=True, lim=300):
    if v is None:
        return None
    if abs(v) > lim:
        return "n/m"
    return (f"{v:+.1f}" if plus else f"{v:.1f}") + suf


def fund_html(f, scan_date):
    if not f:
        return ""
    ch = []

    def add(label, val, cls=""):
        if val is not None:
            ch.append(f'<span class="{cls}"><span class="k">{label}</span> {val}</span>'.replace('<span class="">', "<span>"))

    def tone(v):
        return "" if v is None else ("g" if v > 0 else ("r" if v < 0 else ""))

    last = f.get("last")
    if last:
        recent = (dt.date.fromisoformat(scan_date) - dt.date.fromisoformat(last)).days <= 21
        ch.append(f'<span class="{"g" if recent else ""}"><span class="k">Last report</span> {fmt_short(last)}{" (new)" if recent else ""}</span>')
    add("EPS vs est.", _n(f.get("eps_surp"), lim=200), tone(f.get("eps_surp")))
    add("Revenue vs est.", _n(f.get("rev_surp"), lim=200), tone(f.get("rev_surp")))
    add("Revenue 12m", _n(f.get("rev_yoy")), tone(f.get("rev_yoy")))
    add("EPS 12m", _n(f.get("eps_yoy")), tone(f.get("eps_yoy")))
    add("Net margin", _n(f.get("margin"), plus=False))
    add("P/E", None if f.get("pe") is None else f'{f["pe"]:.1f}')
    add("Yield", None if not f.get("yield") else f'{f["yield"]:.1f}%')
    if f.get("next"):
        add("Next report", fmt_short(f["next"]))
    if f.get("sector"):
        ch.append(f'<span class="k">{html.escape(f["sector"])}</span>')
    return f'<tr class="f"><td colspan="5"><div class="fl">{"".join(ch)}</div></td></tr>'


def fmt_short(s):
    return dt.date.fromisoformat(s).strftime("%d %b %Y")


def fmt_px(v):
    return f"{v:,.2f}"


def sig_txt(x, close=None):
    t = html.escape(x["type"]) + " &middot; " + bars_txt(x["bars_ago"])
    if x.get("date"):
        t += " (" + fmt_short(x["date"]) + ")"
    if x.get("px"):
        t += " &middot; close " + fmt_px(x["px"])
        if close and x["px"]:
            ch = (close / x["px"] - 1) * 100
            t += f' <span class="{"up" if ch > 0 else ("dn" if ch < 0 else "")}">{ch:+.1f}%</span>'
    return t


def rate(r):
    """Buy score 0-5 (one point each) and a sell-watch note. Rules of thumb, not advice."""
    sn = r.get("since") or {}
    cross, turn = sn.get("cross"), sn.get("turn")
    pts, why = 0, []
    if cross and turn:
        pts += 1; why.append("MA cross and HMA turn both bullish")
    if r.get("fresh"):
        pts += 1; why.append("fresh signal")
    gains = [x["pct"] for x in (cross, turn) if x]
    if gains and max(gains) <= 5:
        pts += 1; why.append("gain since signal 5% or less")
    if r.get("above_hma"):
        pts += 1; why.append("price above HMA 26")
    fh = r.get("from_high")
    if fh is not None and fh <= -10:
        pts += 1; why.append("10% or more below 52-wk high")
    sell = []
    if gains and max(gains) >= 15:
        sell.append("up 15% or more since signal")
    if fh is not None and fh > -3:
        sell.append("within 3% of 52-wk high")
    if not r.get("above_hma"):
        sell.append("below HMA 26")
    return pts, why, sell


def pick_cell(r):
    pts, why, sell = rate(r)
    lab = "Buy first" if pts >= 4 else ("Consider" if pts == 3 else "Wait")
    c = "up" if pts >= 4 else ("" if pts == 3 else "mut")
    out = f'<span class="{c}"><b>{pts}/5</b> {lab}</span>'
    if sell:
        out += '<br><span class="warn small">Sell watch: ' + html.escape("; ".join(sell)) + "</span>"
    return out


def table(rows, scan_date=None):
    rows = sorted(rows, key=lambda r: (-rate(r)[0], r.get("best", 99), r["symbol"]))
    if not rows:
        return '<p class="mut">None.</p>'
    def since_cell(x):
        if not x:
            return "&ndash;"
        c = "up" if x["pct"] > 0 else ("dn" if x["pct"] < 0 else "")
        d = f" ({fmt_short(x['date'])})" if x.get("date") else ""
        df = f' ({x["diff"]:+,.2f})' if x.get("diff") is not None else ""
        dv = (f'<br><span class="small {"up" if x["tr_pct"] > 0 else ("dn" if x["tr_pct"] < 0 else "")}">with dividend {x["tr_pct"]:+.1f}% ({x["tr_diff"]:+,.2f})</span>'
              if x.get("tr_pct") is not None else "")
        return f'<span class="{c}">{x["pct"]:+.1f}%{df}</span>{dv}<br><span class="mut small">{bars_txt(x["bars_ago"])}{d}</span>'
    t = ['<div class="wrap"><table><tr><th>Stock</th><th>Pick</th><th>Signals</th><th>Since MA cross</th><th>Since HMA turn</th><th>Price vs HMA 26</th><th>9 vs 26 SMA</th><th>Distance from 52-wk high</th><th>Earnings</th></tr>']
    for r in rows:
        link = "https://www.tradingview.com/chart/?symbol=" + r["tv"].replace(":", "%3A")
        sig = "".join(f'<span class="tag">{sig_txt(s, r["close"])}</span>' for s in r["signals"])
        vs = '<span class="up">Above</span>' if r["above_hma"] else '<span class="dn">Below</span>'
        fh = (f'{abs(r["from_high"]):.1f}% below high' if r["from_high"] < -0.05 else "At 52-wk high") if r.get("from_high") is not None else "&ndash;"
        e = f'<span class="warn">{html.escape(r["earnings"])}</span>' if r["earnings"] else "&ndash;"
        t.append(
            f'<tr class="s"><td><a href="{link}" target="_blank" rel="noopener">{html.escape(r["symbol"])}</a>'
            f'<br><span class="mut small">{html.escape(r["name"])}</span>'
            f'<br><span class="mut small">Close {dt.date.fromisoformat(scan_date).strftime("%d %b") if scan_date else "last"}: {fmt_px(r["close"])}</span></td>'
            f"<td data-l=\"Pick\">{pick_cell(r)}</td>"
            f"<td class=\"sg\" data-l=\"Signals\">{sig}</td>"
            f"<td data-l=\"Since MA cross\">{since_cell((r.get('since') or {}).get('cross'))}</td>"
            f"<td data-l=\"Since HMA turn\">{since_cell((r.get('since') or {}).get('turn'))}</td>"
            f"<td data-l=\"Price vs HMA 26\">{vs}</td>"
            f"<td data-l=\"9 vs 26 SMA\"><span class=\"{'up' if r['gap_pct'] > 0 else ('dn' if r['gap_pct'] < 0 else '')}\">{r['gap_pct']:+.2f}%</span></td><td data-l=\"Distance from 52-wk high\">{fh}</td><td data-l=\"Earnings\">{e}</td></tr>")
        t.append(fund_html(r.get("fund"), scan_date) if scan_date else "")
    t.append("</table></div>")
    return "".join(t)


HORIZONS = (7, 14, 28)


def removed_html(rem, scan_date):
    if not rem:
        return '<p class="mut">None in this scan.</p>'
    t = ['<div class="wrap"><table><tr><th>Stock</th><th>Reason</th><th>Last close</th><th>Since added</th></tr>']
    for r in rem:
        link = "https://www.tradingview.com/chart/?symbol=" + r["tv"].replace(":", "%3A")
        c = "up" if r["pct_since_added"] > 0 else ("dn" if r["pct_since_added"] < 0 else "")
        t.append(
            f'<tr class="s"><td><a href="{link}" target="_blank" rel="noopener">{html.escape(r["symbol"])}</a>'
            f'<br><span class="mut small">{html.escape(r["name"])}</span></td>'
            '<td data-l="Reason"><span class="tag">Removed from monitoring</span><br><span class="mut small">9 SMA is below the 26 SMA and the Hull MA 26 is falling</span></td>'
            f'<td data-l="Last close">{fmt_px(r["close"])}</td>'
            f'<td data-l="Since added"><span class="{c}">{r["pct_since_added"]:+.1f}%</span><br><span class="mut small">added {fmt_short(r["entered"])} at {fmt_px(r["entry_close"])}</span></td></tr>')
    t.append("</table></div>")
    return "".join(t)


def _scans_asc():
    out = []
    for p in sorted(glob.glob(os.path.join(ROOT, "data", "scans", "*.json"))):
        with open(p) as fh:
            out.append(json.load(fh))
    return out


def track_record(scans):
    """Forward returns of fresh signals. Entry = close on the scan date the stock first
    shows a fresh signal (it was not fresh in the previous scan). Exit = close on the first
    later scan at least H calendar days after entry. Benchmark = equal-weight average of all
    stocks in the same market over the same two scan dates."""
    res = {}
    for mk in dict.fromkeys(k for s in scans for k in s["markets"]):
        events, prev_fresh = [], set()
        for i, s in enumerate(scans):
            m = s["markets"].get(mk)
            if not m:
                continue
            fresh = {r["tv"]: r for r in m["rows"] if r["fresh"]}
            for tv, r in fresh.items():
                if tv in prev_fresh:
                    continue
                ev = {"tv": tv, "symbol": r["symbol"], "name": r["name"], "date": s["scan_date"],
                      "entry": r["close"], "i": i,
                      "types": sorted({x["type"] for x in r["signals"] if x["bars_ago"] < s.get("fresh_n", 3)})}
                events.append(ev)
            prev_fresh = set(fresh)
        for ev in events:
            d0 = dt.date.fromisoformat(ev["date"])
            ev["fw"] = {}
            for j in range(ev["i"] + 1, len(scans)):
                m = scans[j]["markets"].get(mk, {})
                px = m.get("prices", {}).get(ev["tv"])
                if px is None:
                    continue
                days = (dt.date.fromisoformat(scans[j]["scan_date"]) - d0).days
                bench = _bench(scans[ev["i"]]["markets"][mk].get("prices", {}), m.get("prices", {}))
                row = {"days": days, "ret": (px / ev["entry"] - 1) * 100, "bench": bench, "last": px, "to": scans[j]["scan_date"]}
                ev["latest"] = row
                for h in HORIZONS:
                    if days >= h and h not in ev["fw"]:
                        ev["fw"][h] = row
        res[mk] = events
    return res


def _bench(p0, p1):
    r = [(p1[k] / p0[k] - 1) * 100 for k in p0 if k in p1 and p0[k]]
    return sum(r) / len(r) if r else None


def _pct(v):
    return "-" if v is None else f"{v:+.1f}%"


def _cls(v):
    return "" if v is None else (" up" if v > 0 else (" dn" if v < 0 else ""))


def track_html(scans):
    tr = track_record(scans)
    n_scans = len(scans)
    out = ["<h2>Track record</h2>",
           f'<p class="mut">Did fresh signals make money after the signal? {n_scans} scan{"s" if n_scans != 1 else ""} so far. '
           "Results are only meaningful after many signals and several months, so treat early numbers as a preview.</p>"]
    out.append('<div class="subtabs" role="tablist">' + "".join(
        f'<button role="tab" aria-selected="{"true" if i == 0 else "false"}">{html.escape(mk)}'
        f'<span class="n">{len(ev)} signal{"s" if len(ev) != 1 else ""}</span></button>'
        for i, (mk, ev) in enumerate(tr.items())) + "</div>")
    for i, (mk, events) in enumerate(tr.items()):
        out.append(f'<div class="sp{" on" if i == 0 else ""}">')
        out.append(f"<h3>{html.escape(mk)}</h3>")
        out.append(f'<p class="mut small">{len(events)} fresh signal{"s" if len(events) != 1 else ""} recorded.</p>')
        rows = []
        for h, lab in zip(HORIZONS, ("About 1 week", "About 2 weeks", "About 4 weeks")):
            done = [e["fw"][h] for e in events if h in e["fw"]]
            if not done:
                rows.append(f'<tr><td data-l="After">{lab}</td><td data-l="Signals">0</td><td data-l="Average return">-</td>'
                            f'<td data-l="Up">-</td><td data-l="Market avg">-</td><td data-l="Beat market">-</td></tr>')
                continue
            rets = [d["ret"] for d in done]
            avg = sum(rets) / len(rets)
            up = sum(1 for x in rets if x > 0)
            bs = [d["bench"] for d in done if d["bench"] is not None]
            bavg = sum(bs) / len(bs) if bs else None
            beat = sum(1 for d in done if d["bench"] is not None and d["ret"] > d["bench"])
            rows.append(f'<tr><td data-l="After">{lab}</td><td data-l="Signals">{len(done)}</td>'
                        f'<td data-l="Average return" class="{_cls(avg).strip()}">{_pct(avg)}</td>'
                        f'<td data-l="Up">{up} of {len(done)}</td>'
                        f'<td data-l="Market avg" class="{_cls(bavg).strip()}">{_pct(bavg)}</td>'
                        f'<td data-l="Beat market">{beat} of {len(bs)}</td></tr>')
        out.append('<table class="tr"><tr><th>After</th><th>Signals</th><th>Average return</th><th>Up</th>'
                   '<th>Market avg</th><th>Beat market</th></tr>' + "".join(rows) + "</table>")
        live = [e for e in events if "latest" in e]
        if live:
            live.sort(key=lambda e: (e["date"], e["symbol"]), reverse=True)
            body = []
            for e in live:
                L = e["latest"]
                body.append(f'<tr><td data-l="Stock">{html.escape(e["symbol"])} <span class="mut small">{html.escape(e["name"])}</span></td>'
                            f'<td data-l="Signal date">{fmt_short(e["date"])}</td>'
                            f'<td data-l="Signal">{html.escape(" + ".join(e["types"]))}</td>'
                            f'<td data-l="Days">{L["days"]}</td>'
                            f'<td data-l="Return" class="{_cls(L["ret"]).strip()}">{_pct(L["ret"])}</td>'
                            f'<td data-l="Market avg" class="{_cls(L["bench"]).strip()}">{_pct(L["bench"])}</td></tr>')
            out.append("<h3>Each signal since entry</h3>")
            out.append('<div class="trwrap"><table class="tr"><tr><th>Stock</th><th>Signal date</th><th>Signal</th><th>Days</th>'
                       '<th>Return</th><th>Market avg</th></tr>' + "".join(body) + "</table></div>")
        else:
            out.append('<p class="mut">No signal has a later price yet. The first returns appear after the next scan.</p>')
        out.append("</div>")
    out.append('<div class="box small"><p><b>How it is measured:</b> a signal is counted once, on the first scan where the stock is fresh. Fresh means the signal is in the last 5 candles (one trading week); the first scans (13 and 17 Nov) used the last 3. '
               "Entry is that scan's closing price. The return is taken at the first scan at least 7, 14 or 28 days later. "
               "Market avg is the average return of all stocks in the same market over the same days. "
               "Prices are closes only. Costs, spreads and dividends are not included.</p></div>")
    return "".join(out)


FRESHJS = """<script>
(function(){function chk(){try{fetch(location.pathname+'?t='+Date.now(),{cache:'no-store'}).then(function(r){return r.text()}).then(function(t){
var m=t.match(/<meta name="build" content="([^"]*)"/),c=document.querySelector('meta[name=build]');
if(m&&c&&m[1]!==c.content)location.reload()}).catch(function(){})}catch(e){}}
chk();document.addEventListener('visibilitychange',function(){if(!document.hidden)chk()});
window.addEventListener('pageshow',function(e){if(e.persisted)chk()});})();
</script>"""


# ---------- Analysis tab: plain SVG charts (no libraries) ----------
SER = ("var(--s1)", "var(--s2)", "var(--s3)")


def _legend(items):
    return '<div class="lg">' + "".join(
        f'<span><i style="background:{c}"></i>{html.escape(n)}</span>' for n, c in items) + "</div>"


def svg_donut(parts, centre, caption):
    tot = sum(v for _, v, _ in parts)
    if tot <= 0:
        return '<p class="mut">No data yet.</p>'
    r, C = 52, 2 * 3.14159265 * 52
    nz = sum(1 for _, v, _ in parts if v > 0)
    gap = 2 if nz > 1 else 0
    cum, circles = 0.0, []
    for n, v, c in parts:
        if v <= 0:
            continue
        ln = v / tot * C
        circles.append(f'<circle cx="80" cy="80" r="{r}" fill="none" stroke="{c}" stroke-width="22" '
                       f'stroke-dasharray="{max(ln - gap, 0.5):.2f} {C:.2f}" stroke-dashoffset="{-cum:.2f}" '
                       f'transform="rotate(-90 80 80)"><title>{html.escape(n)}: {v}</title></circle>')
        cum += ln
    label = "; ".join(f"{n} {v}" for n, v, _ in parts)
    return (f'<svg viewBox="0 0 160 160" class="dn-svg" role="img" aria-label="{html.escape(caption)}: {html.escape(label)}">'
            + "".join(circles)
            + f'<text x="80" y="82" text-anchor="middle" class="big">{html.escape(str(centre))}</text>'
            + f'<text x="80" y="100" text-anchor="middle" class="cap">{html.escape(caption)}</text></svg>'
            + '<ul class="vals">' + "".join(
                f'<li><i style="background:{c}"></i><span>{html.escape(n)}</span><b>{v}</b></li>' for n, v, c in parts) + "</ul>")


def svg_cols(cats, series, unit="", signed=False):
    """series: [(name, colour, [values per category or None])]"""
    vals = [v for _, _, vs in series for v in vs if v is not None]
    if not vals:
        return '<p class="mut">Not enough data yet.</p>'
    W, H, L, R, T, B = 360, 210, 40, 8, 22, 34
    hi, lo = max(max(vals), 0), min(min(vals), 0)
    if hi == lo:
        hi = 1
    pad = (hi - lo) * 0.15
    hi, lo = (hi + pad if hi > 0 else 0), (lo - pad if lo < 0 else 0)
    pw, ph = W - L - R, H - T - B

    def y(v):
        return T + (hi - v) / (hi - lo) * ph
    gw = pw / len(cats)
    bw = min(34, gw * 0.7 / len(series))
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Column chart: '
           + html.escape("; ".join(f"{n} " + ", ".join(f"{c} {v}" for c, v in zip(cats, vs) if v is not None) for n, _, vs in series))
           + '">']
    for t in sorted({lo, 0, hi}):
        tl = "0" + unit if t == 0 else (f"{t:+.1f}{unit}" if signed else f"{t:.0f}{unit}")
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="{"ax" if t == 0 else "gr"}"/>'
                   f'<text x="{L - 5}" y="{y(t) + 4:.1f}" text-anchor="end" class="tk">{tl}</text>')
    for i, cname in enumerate(cats):
        gx = L + i * gw + gw / 2
        x0 = gx - bw * len(series) / 2
        for j, (n, c, vs) in enumerate(series):
            v = vs[i]
            if v is None:
                continue
            top, bot = (y(v), y(0)) if v >= 0 else (y(0), y(v))
            h = max(bot - top, 1.5)
            lab = f"{v:+.1f}{unit}" if signed else f"{v:g}{unit}"
            ty = top - 4 if v >= 0 else bot + 12
            out.append(f'<rect x="{x0 + j * bw + 1:.1f}" y="{top:.1f}" width="{bw - 2:.1f}" height="{h:.1f}" rx="3" fill="{c}">'
                       f'<title>{html.escape(n)} / {html.escape(cname)}: {lab}</title></rect>'
                       f'<text x="{x0 + j * bw + bw / 2:.1f}" y="{ty:.1f}" text-anchor="middle" class="vl">{lab}</text>')
        out.append(f'<text x="{gx:.1f}" y="{H - 14}" text-anchor="middle" class="tk">{html.escape(cname)}</text>')
    out.append("</svg>")
    return "".join(out)


def svg_lines(xl, series, ymax=100, unit="%"):
    if not xl or not any(v is not None for _, _, vs in series for v in vs):
        return '<p class="mut">Not enough data yet.</p>'
    W, H, L, R, T, B = 360, 200, 40, 16, 16, 30
    pw, ph = W - L - R, H - T - B

    def x(i):
        return L + (pw / 2 if len(xl) == 1 else i * pw / (len(xl) - 1))

    def y(v):
        return T + (ymax - v) / ymax * ph
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Line chart: '
           + html.escape("; ".join(f"{n} " + ", ".join(f"{a} {v:g}{unit}" for a, v in zip(xl, vs) if v is not None) for n, _, vs in series)) + '">']
    for t in (0, ymax / 2, ymax):
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="{"ax" if t == 0 else "gr"}"/>'
                   f'<text x="{L - 5}" y="{y(t) + 4:.1f}" text-anchor="end" class="tk">{t:.0f}{unit}</text>')
    for i, a in enumerate(xl):
        out.append(f'<text x="{x(i):.1f}" y="{H - 10}" text-anchor="middle" class="tk">{html.escape(a)}</text>')
    for k, (n, c, vs) in enumerate(series):
        pts = [(x(i), y(v), v, xl[i]) for i, v in enumerate(vs) if v is not None]
        if len(pts) > 1:
            out.append(f'<polyline points="{" ".join(f"{a:.1f},{b:.1f}" for a, b, _, _ in pts)}" fill="none" stroke="{c}" stroke-width="2" '
                       f'stroke-linejoin="round" stroke-linecap="round"/>')
        for a, b, v, xa in pts:
            out.append(f'<circle cx="{a:.1f}" cy="{b:.1f}" r="4" fill="{c}" stroke="var(--card)" stroke-width="2"><title>{html.escape(n)} {html.escape(xa)}: {v:g}{unit}</title></circle>')
        a, b, v, _ = pts[-1]
        out.append(f'<text x="{a:.1f}" y="{b - 9 - 11 * (k % 2):.1f}" text-anchor="end" class="vl">{v:g}{unit}</text>')
    out.append("</svg>")
    return "".join(out)


def svg_hbars(items, colour):
    if not items:
        return '<p class="mut">No signals yet.</p>'
    W, rowh, L = 360, 24, 150
    mx = max(v for _, v in items)
    H = rowh * len(items) + 6
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Signals by sector: '
           + html.escape(", ".join(f"{n} {v}" for n, v in items)) + '">']
    for i, (n, v) in enumerate(items):
        yy = 3 + i * rowh
        w = (W - L - 30) * v / mx
        out.append(f'<text x="{L - 8}" y="{yy + 16}" text-anchor="end" class="tk">{html.escape(n[:22])}</text>'
                   f'<rect x="{L}" y="{yy + 4}" width="{w:.1f}" height="14" rx="3" fill="{colour}"><title>{html.escape(n)}: {v}</title></rect>'
                   f'<text x="{L + w + 5:.1f}" y="{yy + 16}" class="vl">{v}</text>')
    out.append("</svg>")
    return "".join(out)


def _chart(title, desc, body, legend=""):
    return f'<div class="chart"><h3>{html.escape(title)}</h3><p class="mut small">{html.escape(desc)}</p>{legend}{body}</div>'


def analysis_html(scans):
    if not scans:
        return ""
    latest = scans[-1]
    mks = list(dict.fromkeys(k for s in scans for k in s["markets"]))
    mcol = {k: SER[i % len(SER)] for i, k in enumerate(mks)}
    tr = track_record(scans)
    xl = [dt.date.fromisoformat(s["scan_date"]).strftime("%d %b").lstrip("0") for s in scans]
    out = ["<h2>Analysis</h2>",
           f'<p class="mut">Charts built from all {len(scans)} scan{"s" if len(scans) != 1 else ""} so far. '
           "With few scans the charts are thin. They fill in as more scans arrive.</p>"]

    # 1 Win ratio
    cards = []
    for mk in mks:
        ev = [e for e in tr.get(mk, []) if "latest" in e]
        up = sum(1 for e in ev if e["latest"]["ret"] > 0)
        dn = sum(1 for e in ev if e["latest"]["ret"] <= 0)
        body = svg_donut([("Up since signal", up, "var(--acc)"), ("Down or flat", dn, "var(--red)")],
                         f"{up} of {up + dn}" if up + dn else "-", "signals up")
        cards.append(_chart(f"{mk}: win ratio", "Share of past signals that are above their entry price at the latest scan.", body))
    out.append("<h3>1. Win ratio</h3>" + '<div class="charts">' + "".join(cards) + "</div>")

    # 2 Performance vs market
    ser_sig, ser_mkt = [], []
    for mk in mks:
        ev = [e["latest"] for e in tr.get(mk, []) if "latest" in e]
        ser_sig.append(sum(e["ret"] for e in ev) / len(ev) if ev else None)
        b = [e["bench"] for e in ev if e["bench"] is not None]
        ser_mkt.append(sum(b) / len(b) if b else None)
    body = svg_cols(mks, [("Signals", "var(--s5)", ser_sig), ("Market average", "var(--sm)", ser_mkt)], unit="%", signed=True)
    out.append("<h3>2. Performance against the market</h3>" + '<div class="charts">' + _chart(
        "Average return since signal", "Signals compared with the average of all stocks in the same market over the same days.",
        body, _legend([("Signals", "var(--s5)"), ("Market average", "var(--sm)")])) + "</div>")

    # 3 Return by horizon
    cards = []
    for mk in mks:
        evs = tr.get(mk, [])
        av = []
        for h in HORIZONS:
            d = [e["fw"][h]["ret"] for e in evs if h in e["fw"]]
            av.append(sum(d) / len(d) if d else None)
        bv = []
        for h in HORIZONS:
            d = [e["fw"][h]["bench"] for e in evs if h in e["fw"] and e["fw"][h]["bench"] is not None]
            bv.append(sum(d) / len(d) if d else None)
        body = svg_cols(["1 week", "2 weeks", "4 weeks"], [("Signals", mcol[mk], av), ("Market average", "var(--sm)", bv)], unit="%", signed=True)
        lgd = _legend([("Signals", mcol[mk]), ("Market average", "var(--sm)")])
        if all(v is None for v in av):
            body, lgd = '<p class="mut">No signal is old enough yet. The first 1-week results come with the scan on 20 Nov.</p>', ""
        cards.append(_chart(f"{mk}: return by holding time", "Average return after about 1, 2 and 4 weeks.", body, lgd))
    out.append("<h3>3. Return by holding time</h3>" + '<div class="charts">' + "".join(cards) + "</div>")

    # 4 Market breadth over time
    cards = []
    for mk in mks:
        a, b = [], []
        for s in scans:
            m = s["markets"].get(mk)
            a.append(round(m["ma_bull"] / m["total"] * 100) if m and m["total"] else None)
            b.append(round(m["hma_up"] / m["total"] * 100) if m and m["total"] else None)
        body = svg_lines(xl, [("9 SMA above 26 SMA", "var(--s3)", a), ("Hull MA rising", "var(--s6)", b)])
        cards.append(_chart(f"{mk}: market breadth", "Share of stocks with the 9 SMA above the 26 SMA, and with a rising Hull MA 26. Higher means a broader uptrend.",
                            body, _legend([("9 SMA above 26 SMA", "var(--s3)"), ("Hull MA rising", "var(--s6)")])))
    out.append("<h3>4. Market breadth over time</h3>" + '<div class="charts">' + "".join(cards) + "</div>")

    # 5 Signal count per scan
    body = svg_cols(xl, [(mk, mcol[mk], [sum(1 for r in s["markets"].get(mk, {"rows": []})["rows"] if r["fresh"]) for s in scans]) for mk in mks])
    out.append("<h3>5. Fresh signals per scan</h3>" + '<div class="charts">' + _chart(
        "Fresh signals found", "A rising count means more stocks are turning up at the same time.", body,
        _legend([(mk, mcol[mk]) for mk in mks])) + "</div>")

    # 6 Where the market stands now (donuts) + signal types
    cards = []
    for mk in mks:
        m = latest["markets"].get(mk)
        if not m:
            continue
        fr = sum(1 for r in m["rows"] if r["fresh"])
        old = len(m["rows"]) - fr
        body = svg_donut([("Fresh signal", fr, "var(--s5)"), ("Earlier signal", old, "var(--s4)"), ("No signal", m["total"] - fr - old, "var(--sm)")],
                         f"{fr + old} of {m['total']}", "have a signal")
        cards.append(_chart(f"{mk}: stocks with a signal", f"Latest scan, {fmt_date(latest['scan_date'])}.", body))
    out.append("<h3>6. Where the market stands now</h3>" + '<div class="charts">' + "".join(cards) + "</div>")

    cats = ["MA cross only", "HMA turn only", "Both"]
    sers = []
    for mk in mks:
        m = latest["markets"].get(mk, {"rows": []})
        cnt = [0, 0, 0]
        for r in m["rows"]:
            t = {x["type"] for x in r["signals"]}
            cnt[2 if len(t) > 1 else (0 if "MA cross" in t else 1)] += 1
        sers.append((mk, mcol[mk], cnt))
    out.append("<h3>7. Which signal fires</h3>" + '<div class="charts">' + _chart(
        "Signal type", "Stocks with each type of signal at the latest scan (fresh and earlier). Both means the MA cross and the Hull MA turn.",
        svg_cols(cats, sers), _legend([(mk, mcol[mk]) for mk in mks])) + "</div>")

    # 8 Sectors
    cards = []
    for mk in mks:
        m = latest["markets"].get(mk, {"rows": []})
        cnt = {}
        for r in m["rows"]:
            sct = (r.get("fund") or {}).get("sector") or "Other"
            cnt[sct] = cnt.get(sct, 0) + 1
        items = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:7]
        cards.append(_chart(f"{mk}: sectors with signals", "Where the signals cluster, latest scan.", svg_hbars(items, mcol[mk])))
    out.append("<h3>8. Sectors</h3>" + '<div class="charts">' + "".join(cards) + "</div>")

    out.append('<div class="box small"><p><b>How to read this tab:</b> win ratio and performance show if the signals made money after they appeared. '
               "Breadth shows if the whole market is trending up, which helps judge if signals are working because of the market or on their own. "
               "Early numbers swing a lot. Wait for many scans before drawing any conclusion. Prices only, no costs or dividends.</p></div>")
    return "".join(out)



SUBJS = """<script>
(function(){var d=document,r=d.documentElement,t=d.querySelector('.tabs'),sb=d.querySelector('.subtabs'),bs=sb?sb.querySelectorAll('button'):[],ps=d.querySelectorAll('.sp');
function H(){var a=t?t.offsetHeight:0;r.style.setProperty('--tabsh',a+'px');var q=sb&&sb.offsetHeight?sb.offsetHeight:0;r.style.setProperty('--stack',(a+q)+'px')}
function S(i){for(var k=0;k<bs.length;k++){bs[k].setAttribute('aria-selected',k==i);ps[k].className='sp'+(k==i?' on':'')}H()}
for(var k=0;k<bs.length;k++)(function(k){bs[k].onclick=function(){S(k)}})(k);
H();addEventListener('resize',H);d.addEventListener('click',function(){setTimeout(H,0)});setTimeout(H,300);})();
</script>"""


def page(scan, past, depth):
    scans_all = _scans_asc()
    bid = html.escape(scan["scan_date"] + " " + scan.get("run_at", "") + " " + hashlib.md5((CSS + TABJS + SUBJS).encode()).hexdigest()[:6], quote=True)
    up = "../" * depth
    parts = [f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
             f'<meta http-equiv="Cache-Control" content="no-cache"><meta name="build" content="{bid}"><title>Market Signals: PSEi and HSI</title><style>{CSS}</style></head><body><main>']
    parts.append("<h1>Market Signals: PSEi and HSI</h1>")
    parts.append('<p class="mut">Bullish signals on the daily (D1) chart, from closed candles only. Scanned twice a week, after the Monday and Thursday close.</p>')
    parts.append(f'<div class="box"><b>Scan date: {fmt_date(scan["scan_date"])}</b> (data through that day\'s close)'
                 f'<br><span class="mut small">Generated {html.escape(scan.get("run_at", ""))}</span></div>')
    mk = list(scan["markets"].items())
    parts.append('<div class="tabs" role="tablist">' + "".join(
        f'<button role="tab" id="t{i}" data-t="{i}" aria-selected="{"true" if i == 0 else "false"}">{html.escape(name)}'
        f'<span class="n">{sum(1 for r in m["rows"] if r["fresh"])} fresh &middot; {len(m["rows"])} total</span></button>'
        for i, (name, m) in enumerate(mk)) +
        f'<button role="tab" id="t{len(mk)}" data-t="{len(mk)}" aria-selected="false">Track record'
        f'<span class="n">{len(scans_all)} scan{"s" if len(scans_all) != 1 else ""}</span></button>'
        f'<button role="tab" id="t{len(mk) + 1}" data-t="{len(mk) + 1}" aria-selected="false">Analysis<span class="n">charts</span></button></div>')
    for i, (name, m) in enumerate(mk):
        fresh = [r for r in m["rows"] if r["fresh"]]
        older = [r for r in m["rows"] if not r["fresh"]]
        parts.append(f'<section class="panel{" on" if i == 0 else ""}" id="p{i}" role="tabpanel">')
        parts.append(f"<h2>{html.escape(m['label'])}</h2>")
        parts.append(f'<p class="mut">Market breadth: {m["ma_bull"]} of {m["total"]} stocks have the 9 SMA above the 26 SMA. '
                     f'{m["hma_up"]} of {m["total"]} have a rising Hull MA 26.</p>')
        fn = scan.get("fresh_n", 3)
        cand = sorted((r for r in m["rows"] + (m.get("monitored") or []) if rate(r)[0] >= 4),
                      key=lambda r: (-rate(r)[0], r.get("best", 99), r["symbol"]))[:5]
        if cand:
            items = "".join(f'<li><b>{html.escape(r["symbol"])}</b> {html.escape(r["name"])} &middot; {rate(r)[0]}/5 &middot; '
                            f'{html.escape(", ".join(rate(r)[1]))}</li>' for r in cand)
            parts.append(f'<div class="box small"><p><b>Best candidates to buy now</b> (score 4 or 5 of 5, top 5)</p><ul>{items}</ul></div>')
        else:
            parts.append('<div class="box small"><p><b>Best candidates to buy now:</b> none scores 4 or more today.</p></div>')
        parts.append(f"<h3>Fresh signals (last {fn} candles)</h3>" + table(fresh, scan["scan_date"]))
        parts.append(f"<h3>Earlier signals ({fn + 1} to {WINDOW} candles ago)</h3>" + table(older, scan["scan_date"]))
        mon_rows = m.get("monitored") or []
        if mon_rows:
            parts.append(f"<h3>Still monitored (signal older than {WINDOW} candles, MA or Hull MA still bullish)</h3>" + table(mon_rows, scan["scan_date"]))
        if "removed" in m:
            parts.append("<h3>Removed from monitoring</h3>" + removed_html(m["removed"], scan["scan_date"]))
        parts.append("</section>")
    parts.append(f'<section class="panel" id="p{len(mk)}" role="tabpanel">{track_html(scans_all)}</section>')
    parts.append(f'<section class="panel" id="p{len(mk) + 1}" role="tabpanel">{analysis_html(scans_all)}</section>')
    parts.append('<h2>How the signals work</h2><div class="box small">'
                 "<p><b>MA cross:</b> the simple 9-period average closes above the simple 26-period average, and is still above it at the latest close.</p>"
                 "<p><b>HMA turn:</b> the 26-period Hull MA stops falling and starts rising, and is still rising at the latest close. "
                 "No minimum size is applied, so a turn on a flat line can be weak.</p>"
                 "<p><b>Price vs HMA 26:</b> whether the latest close is above the Hull MA. <b>9 vs 26 SMA:</b> the gap between the two averages. <b>Prices and dividends:</b> gains are plain price differences (the price you would have paid and the price now). Where a stock went ex-dividend after the signal, a second line shows the gain with the dividend added. Signals themselves use dividend-adjusted prices where we have them, so a dividend drop does not create a false signal. We only have dividend data for some stocks so far. <b>Since MA cross / Since HMA turn:</b> price change from the close on the day of the last 9/26 cross, and of the last Hull MA turn up, to the latest close. Shown while the cross or turn is still in force, even if it is older than 12 candles. <b>Distance from 52-wk high:</b> how far the latest close is below the highest price of the last 52 weeks.</p>"
                 "<p><b>Monitoring:</b> a stock is added when it shows a fresh or earlier signal. It stays on the list while the 9 SMA is above the 26 SMA or the Hull MA 26 is rising, even after its signal is older than 12 candles. When the 9 SMA is below the 26 SMA and the Hull MA is falling, it is removed and shown under Removed from monitoring for that scan.</p>"
                 "<p><b>Pick score (buy side):</b> one point each for: MA cross and HMA turn both bullish; fresh signal; gain since signal of 5% or less; price above the Hull MA 26; 10% or more below the 52-week high. 4 or 5 = Buy first, 3 = Consider, 2 or less = Wait. Rows in each table are sorted by this score. <b>Sell watch (sell side):</b> shown when a stock is up 15% or more since its signal, is within 3% of its 52-week high, or has fallen below the Hull MA 26. A stock is removed when both the MA and the Hull MA turn bearish. These are simple rules of thumb for sorting a long list, not financial advice.</p>"
                 "<p><b>Earnings:</b> shown only when results are due within 7 days of the scan date, because signals around earnings are less reliable.</p>"
                 "<p><b>Fundamentals line:</b> numbers from TradingView. EPS and revenue vs est. compare the last report with analyst estimates. "
                 "Revenue 12m and EPS 12m are growth over the last twelve months. n/m means not meaningful (a tiny base gives huge percentages). "
                 "Data can lag a day or two after a company reports, and is shown for reference only.</p>"
                 "<p>Averages are calculated from TradingView daily closes. TradingView's own indicators may differ slightly. "
                 "This page is a signal list for reference, not investment advice.</p></div>")
    parts.append("<h2>Past scans</h2><p>")
    links = [f'<a href="{up}archive/{s["scan_date"]}.html">{fmt_date(s["scan_date"])}</a>' for s in past]
    parts.append(" &middot; ".join(links) if links else "<span class='mut'>None yet.</span>")
    parts.append("</p></main>" + TABJS + SUBJS + (FRESHJS if depth == 0 else "") + "</body></html>")
    return "".join(parts)


def build_site():
    scans = []
    for p in sorted(glob.glob(os.path.join(ROOT, "data", "scans", "*.json")), reverse=True):
        with open(p) as fh:
            scans.append(json.load(fh))
    if not scans:
        return
    os.makedirs(os.path.join(ROOT, "archive"), exist_ok=True)
    with open(os.path.join(ROOT, "index.html"), "w") as fh:
        fh.write(page(scans[0], scans, 0))
    for s in scans:
        with open(os.path.join(ROOT, "archive", f'{s["scan_date"]}.html'), "w") as fh:
            fh.write(page(s, scans, 1))


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    with open(sys.argv[1]) as fh:
        inp = json.load(fh)
    scan = run_scan(inp)
    os.makedirs(os.path.join(ROOT, "data", "scans"), exist_ok=True)
    with open(os.path.join(ROOT, "data", "scans", f'{scan["scan_date"]}.json'), "w") as fh:
        json.dump(scan, fh, indent=1)
    build_site()
    for name, m in scan["markets"].items():
        print(name, "stocks:", m["total"], "signals:", len(m["rows"]), "fresh:", sum(r["fresh"] for r in m["rows"]))


if __name__ == "__main__":
    main()
