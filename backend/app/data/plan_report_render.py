"""史璟轩早盘和盘中分享页。只渲染发送时保存的字段，不查询新计划或从报告正文反推状态。"""
from __future__ import annotations

from base64 import b64encode
from datetime import datetime
from functools import lru_cache
from html import escape
from pathlib import Path


# 原图由站点提供。内嵌后不需要放宽分享页 CSP，也不会向第三方请求图片。
@lru_cache(maxsize=1)
def _logo() -> str:
    return b64encode(Path(__file__).with_name("six-rabbits-logo.png").read_bytes()).decode("ascii")


_CSS = """
*{box-sizing:border-box}
:root{color-scheme:dark;--gold:#efcf90;--dim:#a4a5ad;--muted:#8c8d96;--border:#2a2b2f;--slab:#131416;--mint:#80dbc5}
body{margin:0;overflow-wrap:anywhere;background:#080809;color:#f4f3f0;font:14px/1.55 "Microsoft YaHei UI","PingFang SC","Noto Sans CJK SC",sans-serif;-webkit-font-smoothing:antialiased;font-variant-numeric:tabular-nums}
main{margin:auto;max-width:478px;background:#000;min-height:100vh;padding:0 17px 20px}
header,.row,.brand,.line,.tag,.date{display:flex;align-items:center;justify-content:space-between}
header{height:76px}
.brand{gap:8px;margin-left:-3px;font-size:19px;font-weight:650;letter-spacing:1.2px}
.brand img{width:49px;height:49px;display:block;object-fit:contain}
.date,small{font-size:11.5px;color:var(--dim);letter-spacing:.1px}
.date{gap:8px;color:#c2c2c8;font-size:12px}
.date span{color:#e5c98f;padding-left:8px;border-left:1px solid #504638;line-height:13px}
.hero{isolation:isolate;overflow:hidden;position:relative;border-radius:16px;padding:18px 17px 15px;background:linear-gradient(115deg,#201c15 0%,#121212 62%,#1b1916 100%);border:1px solid #594a32}
.hero svg{position:absolute;top:0;right:0;width:100%;height:140px;z-index:-1}
.tag{justify-content:flex-start;gap:8px;font-size:12px;color:#f1d69f;letter-spacing:1px;font-weight:600}
.tag span{letter-spacing:.4px;display:inline-flex;gap:5px;align-items:center;font-weight:400;color:#c9c8c4;font-size:11px}
.tag span:before{content:"";display:inline-block;border-radius:50%;width:5px;height:5px;background:var(--mint);box-shadow:0 0 8px #42dbc68c}
.tag>i{display:inline-block;width:1px;background:#706045;height:11px}
h1{font-size:30px;line-height:1.3;letter-spacing:1px;margin:11px 0 6px;color:#ffe1a5;font-weight:650}
.sub{font-size:12.5px;color:#dedbd4;letter-spacing:.1px}
.stats{margin-top:17px;padding-top:13px;border-top:1px solid #e3cb922e;display:grid;grid-template-columns:repeat(3,1fr)}
.stats div{display:flex;gap:11px;align-items:center;justify-content:center;color:#c9c6be;font-size:12px}
.stats div+div{border-left:1px solid #e3cb922b}
.stats b,.num{font-family:"Segoe UI","Helvetica Neue",sans-serif;line-height:1.05;font-size:24px;color:#fbf9f5;font-weight:600;letter-spacing:-.35px}
.stats div:last-child b{color:#ffdea0}
section{padding-top:21px}
.line+.line,.notice+.notice{border-top:1px solid var(--border)}
.row{margin:0 1px 9px}
h2{font-size:16px;letter-spacing:.6px;line-height:25px;margin:0;font-weight:600}
.panel{background:var(--slab);border:1px solid var(--border);border-radius:14px;padding:0 14px;overflow:hidden}
summary{gap:10px;cursor:pointer;min-height:56px;list-style:none;user-select:none}
summary:focus-visible{outline:2px solid var(--gold);outline-offset:-2px;border-radius:8px}
summary::-webkit-details-marker{display:none}
.arrow{width:7px;height:7px;border-right:1.6px solid #a3a5ac;border-bottom:1.6px solid #a3a5ac;transform:rotate(45deg);margin:0 3px 3px 3px;transition:transform .18s}
details[open] .arrow{transform:rotate(225deg);margin-top:6px}
.line{padding:12px 0;gap:6px}
.line b{font-size:14px;display:block;font-weight:550}
.line small{display:block;margin-top:2px}
.num{font-size:21px;font-weight:520;color:#f7d89d;white-space:nowrap}
.num i{font-size:11px;color:#c9b48e;font-style:normal}
footer{color:#898991;margin:16px 0 0;font-size:10.5px;text-align:center;letter-spacing:.3px}
@media(prefers-reduced-motion:reduce){.arrow{transition:none}}
.pending .tag span:before{background:var(--gold);box-shadow:none}
.pending .sub{color:#ffe1a5}
.hero h1{max-width:76%;font-size:clamp(25px,7.6vw,30px)}
.hero h1.long{font-size:23px}
.sub,h1{text-shadow:0 1px 4px #171512}
.up{--tone:#ff9d91;--tint:#311f1f}
.down{--tone:var(--mint);--tint:#142925}
.flat{--tone:#c9c9cf;--tint:#242428}
.move{font:600 14px/1.65 "Segoe UI",sans-serif;letter-spacing:.15px;color:var(--tone);background:var(--tint);border:1px solid #ffffff0d;padding:2px 6px;min-width:73px;text-align:center;border-radius:7px}
.line>div:first-child{flex:1}
.line .num{margin-right:6px}
.notice{font-size:13px;line-height:1.75;padding:11px 0;color:#f1dfbe}
summary{display:block;padding:12px 0}
.summary-top,.breadth,.bar{display:flex;align-items:center}
.summary-top{gap:8px}
.summary-top b{font-size:15px;letter-spacing:.6px}
.summary-top small{margin-left:auto}
summary .less,details[open] .more{display:none}
details[open] .less{display:inline}
.breadth{font-size:12px;margin-top:9px;justify-content:space-between;gap:4px;color:var(--dim)}
.breadth b{font-weight:500;color:var(--tone)}
.bar{gap:3px;height:4px;border-radius:2px;overflow:hidden;margin:7px 0 3px}
.bar i{height:100%;background:var(--tone)}
table{border-collapse:collapse;width:100%;table-layout:fixed;font-size:13px;text-align:right}
th{font-size:11.5px;color:var(--dim);font-weight:400}
td,th{padding:10px 0;border-top:1px solid var(--border)}
td:first-child,th:first-child{width:29%;text-align:left}
td small{display:block;font-size:10.5px}
td:not(:first-child){color:var(--tone);font-family:"Segoe UI",sans-serif}
.table-note{margin:3px 0 11px;display:block}
a.plan-link{display:flex;align-items:center;justify-content:space-between;color:var(--gold);background:#191611;border:1px solid #413727;border-radius:12px;text-decoration:none;padding:13px 14px;margin-top:17px;font-size:13px;font-weight:550}
.plan-link span{margin-left:auto;color:#c3b498;font-weight:400;font-size:11px}
.plan-link .arrow{transform:rotate(-45deg);border-color:var(--gold);margin:0 2px 0 7px}
footer{line-height:1.9}
.order-counts div{display:grid;gap:6px;text-align:center}
.order-counts div b{font-size:19px}
.stats .held-total{grid-column:1/-1;display:block;color:#ffdfa4;font-size:16px;text-align:center}
.check{padding:14px;border-color:#5e4d32;background:#211d16;margin-bottom:10px}
.check b{font-size:15px}
.check p{margin:9px 0;color:#f7ebd1}
.check small{color:#dac49e}
.links{display:flex;gap:10px;margin-top:12px}
.links a,.ready-link{flex:1;border-radius:9px;background:#ffe0a2;color:#19150e;font-weight:600;text-align:center;padding:11px 0;text-decoration:none}
.links a+a,.ready-link{display:block;background:#17181b;color:var(--gold);border:1px solid #514938}
.ready-link{font-size:12px;margin-top:10px}
.prior-note{margin:6px 0 14px;font-size:13px;color:#cbc6bd}
.line .side{color:#f4d89d}.line .buy{color:var(--mint)}
.account .line{padding:0 0 12px}.account .line+.line{padding-top:12px}
.account .line b{font-size:13px}
body{border-top:0}
.account summary,.fold>summary{display:flex;align-items:center;gap:9px}
.account+.account{border-top:1px solid var(--border)}
.acct{flex:1;font-weight:500;font-size:14px}
.monogram{font-size:12px;border:1px solid #554834;display:grid;place-items:center;color:#f0cf92;border-radius:8px;width:28px;height:28px;background:linear-gradient(135deg,#393124,#201d18);font-weight:bold}
.badge{font-size:11.5px;color:var(--mint);background:#142925;border:1px solid #214039;border-radius:6px;padding:2px 8px}
.badge.action{color:#f0cf92;background:#292316;border-color:#554834}
.account .note{border-left:2px solid #75603e;margin:0 0 14px 4px;padding-left:10px;color:#cbccd0;font-size:13px;line-height:1.85}
.account .note b{color:#f0cf92;display:block;font-weight:500}
.fold{margin-top:15px;background:#191611;border-color:#413727}
.fold>summary{color:var(--gold);font-size:13px;min-height:48px;font-weight:550}
.fold>summary small{margin-left:auto}
.fold .report{padding-bottom:14px}
.fold .report summary{min-height:0}
.fold .report table{table-layout:auto}
.fold .report td:first-child,.fold .report th:first-child{width:auto}
.fold .report summary,.fold .report td{font-family:inherit}
.fold .report .table-wrap{overflow-x:auto}
.fold .report tr:last-child{border-bottom:0}
.test{color:var(--gold);font-size:12px;text-align:center;margin-bottom:12px}
@media(max-width:355px){.account summary{gap:6px}.acct{font-size:13px}.badge{padding:2px 5px}}
@media(max-width:355px){
 main{padding-inline:12px}.date{font-size:11px;gap:5px}.brand{font-size:17px;gap:5px}.brand img{width:43px;height:43px}
 header{height:64px}.hero{padding-inline:13px}.sub,small{font-size:11px}.stats div{gap:7px}
 .panel{padding:0 10px}.num{font-size:19px}.line .num{margin-right:2px}
 .move{font-size:13px;min-width:65px;padding:2px 4px}table{font-size:12px}th{font-size:10.5px}
}
"""

_LANDSCAPE = """
<svg viewBox="0 0 360 140" preserveAspectRatio="none" aria-hidden="true">
<defs>
<radialGradient id="light"><stop stop-color="#c28336" stop-opacity=".39"/><stop offset="1" stop-color="#b37529" stop-opacity="0"/></radialGradient>
<linearGradient id="disc" x2="0" y2="1"><stop stop-color="#ffeab4"/><stop offset=".8" stop-color="#d7994b"/></linearGradient>
<linearGradient id="fade"><stop stop-color="white" stop-opacity="0"/><stop offset=".46" stop-color="white" stop-opacity=".14"/><stop offset=".77" stop-color="white"/></linearGradient>
<linearGradient id="base" x2="0" y2="1"><stop stop-color="#825f37" stop-opacity=".55"/><stop offset="1" stop-color="#231f1a" stop-opacity="0"/></linearGradient>
<mask id="edge"><rect width="360" height="140" fill="url(#fade)"/></mask>
</defs>
<ellipse cx="302" cy="52" rx="121" ry="105" fill="url(#light)"/>
<g mask="url(#edge)">
<circle cx="302" cy="51" r="25" fill="url(#disc)"/>
<g fill="none" stroke="#edca8d" stroke-width=".6" opacity=".32">
<circle cx="302" cy="51" r="32"/><circle cx="302" cy="51" r="43"/><circle cx="302" cy="51" r="57"/>
</g>
<g stroke="#ffdfa8" stroke-width=".8" fill="none" opacity=".84">
<path d="M240 42h46m-34 4h18m45-9h37m-14 4h15M321 18h22M231 69h71"/>
<path d="m229 33q6-2 9 2q3-6 10-6m4-9q3-1 7 2q2-4 7-4"/></g>
<path d="M149 89l28-12 9 3 14-6 13 2 10-6 13-3 24-13 19 13 17-6 11 1 13-8 23-8 18 8v74H149Z" fill="#56442f"/>
<path d="M159 105l64-23 10 3 15-6 9-7 16-5 17 5 7 2 21-10 17 1 25-9v70H159Z" fill="#2d2820"/>
<path d="M142 110l47-21 20 3 9-4 13-3 8-7 20-3 21 7 11-4 9 3 17-5 20-11 13 1 12-7v71H142Z" fill="#1b1a18"/>
<g fill="none" stroke="#e8b465" stroke-width=".65" opacity=".77">
<path d="M220 72l18-6 22-12 19 13 17-6 11 1 13-8 23-8 18 8M256 72l17-5 17 5 7 2 21-10 17 1 25-9M238 79l21-4 21 7 11-4 9 3 17-5 20-11 13 1 12-7"/>
</g>
<path fill="url(#base)" d="M179 112C231 112 260 78 302 87S343 72 360 72v52H179Z"/>
<g fill="none" stroke="#dbac64" stroke-width=".55"><path opacity="0.76" d="M180 109 C225 114 270 77 302 87 S340 77 360 72"/>
<path opacity="0.70" d="M180 110 C225 115 270 81 302 90 S340 80 360 75"/>
<path opacity="0.63" d="M180 111 C225 116 270 85 302 93 S340 83 360 78"/>
<path opacity="0.56" d="M180 112 C225 117 270 89 302 96 S340 86 360 81"/>
<path opacity="0.50" d="M180 113 C225 118 270 93 302 99 S340 89 360 84"/>
<path opacity="0.43" d="M180 114 C225 119 270 97 302 102 S340 92 360 87"/>
<path opacity="0.37" d="M180 115 C225 120 270 101 302 105 S340 95 360 90"/>
<path opacity="0.30" d="M180 116 C225 121 270 105 302 108 S340 98 360 93"/>
<path opacity="0.24" d="M180 117 C225 122 270 109 302 111 S340 101 360 96"/>
<path opacity="0.18" d="M180 118 C225 123 270 113 302 114 S340 104 360 99"/></g>
</g></svg>
"""


def _tone(value: str) -> str:
    if value in ("—", "", "+0.00%", "-0.00%", "+0.00", "-0.00"):
        return "flat"
    return "up" if value.startswith("+") else "down"


def _focus_row(row: dict, mixed: bool) -> str:
    base = escape(row["base"]) if mixed else "上轮"
    previous = f' · {base} {escape(row["previous"])}' if row["previous"] else (" · 较昨收" if mixed else "")
    volume = f'<small>{escape(row["volume"])}</small>' if row["volume"] else ""
    return (
        f'<div class="line"><div><b>{escape(row["name"])}</b>'
        f'<small>{escape(row["code"])}{previous}</small>{volume}</div>'
        f'<span class="num">{escape(row["price"])} <i>元</i></span>'
        f'<span class="move {_tone(row["move"])}">{escape(row["move"]) or "—"}</span></div>'
    )


def _highlights(view: dict) -> str:
    notes = "".join(f'<div class="notice">{escape(note)}</div>' for note in view["notices"])
    parts = []
    if notes:
        parts.append(f'<section><div class="row"><h2>本轮提醒</h2></div><div class="panel">{notes}</div></section>')
    focus = view["focus"]
    if focus:
        bases = {row["base"] for row in focus}
        mixed = len(bases) > 1
        label = "现价 · 涨跌幅" if mixed else next(iter(bases))
        rows = "".join(_focus_row(row, mixed) for row in focus)
        parts.append(f'<section><div class="row"><h2>本轮变化</h2><small>{escape(label)}</small></div>'
                     f'<div class="panel">{rows}</div></section>')
    return "".join(parts)


def _holdings(view: dict) -> str:
    quotes = view["quotes"]
    if not quotes:
        return ""
    counts = {"up": 0, "flat": 0, "down": 0}
    rows = []
    for q in quotes:
        pct, delta = q["day_pct"], q["delta"]
        if pct != "—":
            counts[_tone(pct)] += 1
        rows.append(
            f'<tr><td>{escape(q["name"])}<small>{escape(q["code"])}</small></td><td>{escape(q["price"])}</td>'
            f'<td class="{_tone(pct)}">{escape(pct)}</td><td class="{_tone(delta)}">{escape(delta)}</td></tr>'
        )
    labels = {"up": "涨", "flat": "平", "down": "跌"}
    breadth = "".join(f'<b class="{k}">{n} {labels[k]}</b>' for k, n in counts.items())
    unknown = len(quotes) - sum(counts.values())
    if unknown:
        breadth += f'<span>{unknown} 待更新</span>'
    bar = "".join(f'<i class="{k}" style="flex:{n}"></i>' for k, n in counts.items() if n)
    chart = f'<div class="bar" aria-hidden="true">{bar}</div>' if bar else ""
    previous = view["previous_time"]
    note = f'上轮为 {escape(previous)}，价差单位为元。' if previous else "首轮暂无上轮价差。"
    return (
        '<section><details class="panel"><summary><div class="summary-top">'
        f'<b>持仓行情</b><small>{len(quotes)} 只 · <span class="more">展开明细</span>'
        '<span class="less">收起明细</span></small><i class="arrow"></i></div>'
        f'<div class="breadth"><span>今日涨跌</span>{breadth}</div>{chart}</summary>'
        '<table><thead><tr><th>股票</th><th>现价</th><th>今日涨跌</th><th>较上轮</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table><small class="table-note">{note}</small></details></section>'
    )


def _morning(view: dict, article: str, history: str) -> str:
    if view.get("incomplete"):
        return '<section class="panel check">计划或明细尚未核齐，请查看最新报告。</section>'
    active = view.get("ready") or view.get("waiting")
    heading = "现在可挂" if active else "分账户安排"
    prompt = "有操作的账户默认展开" if active else "点开查看详情"
    parts = [f'<section><div class="row"><h2>{heading}</h2><small>{prompt}</small></div><div class="panel">']
    for group in view["accounts"]:
        label = group["label"]
        actions = group["actions"]
        lines = []
        rows = [r for r in view.get("ready", []) if r["label"] == label]
        for row in rows:
            buy = row["side"] == "buy"
            source = "本户已有可用资金" if buy else "独立卖出"
            side = "买入" if buy else "卖出"
            lines.append(f'<div class="line"><div><b>{escape(row["name"])}</b>'
                         f'<small>{escape(row["trigger"])} {escape(row["price"])} 元 · {source}</small></div>'
                         f'<b class="side {"buy" if buy else ""}">{side} {int(row["quantity"])} 股</b></div>')
        if not rows:
            lines.extend(f'<div class="note">{escape(line)}</div>' for line in actions)
        lines.extend(f'<div class="note">{escape(line)}</div>' for line in group.get("other", []))
        if group["held"]:
            lines.append('<div class="note">持有 · ' + "、".join(escape(name) for name in group["held"]) + '</div>')
        if not lines:
            continue
        badge = f'{len(actions)} 笔可挂' if actions else ('请核对' if group.get("other") else '持有不动')
        parts.append(
            f'<details class="account"{" open" if actions or group.get("other") else ""}><summary>'
            f'<span class="monogram">{escape(label[:1])}</span><span class="acct">{escape(label)}</span>'
            f'<span class="badge{" action" if actions else ""}">{badge}</span><i class="arrow"></i></summary>'
            f'{"".join(lines)}</details>'
        )
    parts.append('</div></section>')
    if active:
        url = '/?plan_review=' + escape(view["plan_id"])
        if view["ready"]:
            parts.append(f'<a class="ready-link" href="{url}">查看、复制或导出可挂清单</a>')
        if view["waiting"]:
            title = "等卖出，先别挂" if view["counts"]["wait"] else "条件复核"
            parts.append(f'<section><div class="row"><h2>{title}</h2><small>不计入合计、复制和导出</small></div>')
            for w in view["waiting"]:
                parts.append(f'<div class="panel check"><div class="row"><b>{escape(w["label"])} · {escape(w["name"])}</b>'
                             f'<small>{escape(w["status"])}</small></div><p>{escape(w["message"])}</p>')
                if w.get("until"):
                    parts.append(f'<small>{escape(w["until"])} 截止</small>')
                detail = f'{url}&amp;item={int(w["id"])}'
                if w["editable"] and not w.get("satisfied"):
                    label = "核对旧账" if w.get("prior_only") else "核对卖出"
                    parts.append(f'<div class="links"><a href="{detail}">{label}</a>'
                                 f'<a href="{detail}&amp;skip=1">今天跳过</a></div>')
                elif w.get("satisfied"):
                    parts.append(f'<a class="ready-link" href="{detail}">登录查看最新状态</a>')
                parts.append('</div>')
            parts.append('</section>')
    if view.get("prior"):
        prior = view["prior"]
        parts.append(f'<details class="panel fold"><summary>昨日对账<small>{escape(prior["summary"])}</small>'
                     '<i class="arrow"></i></summary>')
        parts.extend(f'<p class="prior-note">{escape(line)}</p>' for line in prior["lines"])
        parts.append(f'<article class="report">{history}</article></details>')
        history = ""
    if view["watches"]:
        parts.append('<section><div class="row"><h2>今日观察价</h2><small>仅供观察</small></div><div class="panel">')
        for watch in view["watches"]:
            parts.append(f'<div class="line"><div><b>{escape(watch["name"])}</b><small>{escape(watch["code"])}</small>'
                         f'</div><span class="num">{escape(watch["price"])} <i>元</i></span></div>')
        parts.append('</div></section>')
    # article 和 history 均由 share_render.render_markdown 过滤。绝不插入原始 Markdown 或模型 HTML。
    for label, note, body in (("昨日对账", "历史记录", history), ("早盘原文", "查看完整分析", article)):
        if body:
            parts.append(f'<details class="panel fold"><summary>{label}<small>{note}</small>'
                         f'<i class="arrow"></i></summary><article class="report">{body}</article></details>')
    return "".join(parts)


def render_plan_report(meta: dict, generated: datetime | None, expires_on: str, *,
                       article: str = "", history: str = "", report_css: str = "") -> str:
    morning = "morning" in meta
    view = meta["morning" if morning else "intraday"]
    title = ("午盘计划" if view.get("midday") else "早盘计划") if morning else "盘中提醒"
    time_note = "北京时间" if not morning or view.get("incomplete") else "已生效"
    if view.get("archived"):
        time_note = "当时计划"
    content = _morning(view, article, history) if morning else _highlights(view) + _holdings(view)
    replay = '<div class="test">测试回放 · 仅展示当时记录</div>' if meta.get("test_replay") else ""
    observed = datetime.strptime(view["observed_at"], "%Y-%m-%d %H:%M")
    weekday = "一二三四五六日"[observed.weekday()]
    version = escape(view.get("plan_version", ""))
    strip = link = ""
    if version:
        stats = meta["plan_stats"]
        cells = "".join(f'<div>{label}<b>{int(stats[key])}</b></div>'
                        for key, label in (("buy", "买入"), ("sell", "卖出"), ("hold", "持有")))
        strip = f'<div class="stats">{cells}</div>'
        if view.get("counts"):
            numbers = view["counts"]
            if view.get("hold_only"):
                strip = f'<div class="stats"><div class="held-total">{escape(view["holdings"])}</div></div>'
            else:
                cells = "".join(f'<div>{label}<b>{int(numbers[key])} 笔</b></div>'
                                for key, label in (("buy", "现在可买"), ("sell", "现在可卖"), ("wait", "等卖出")))
                strip = f'<div class="stats order-counts">{cells}</div>'
        url = str(meta.get("plan_url") or "")
        if url.startswith(("https://", "http://")):
            link = (f'<a class="plan-link" href="{escape(url)}">查看计划进度'
                    f'<span>版本 {version}</span><i class="arrow"></i></a>')
    stamp = f"计划版本 {version} · " if version and not link else ""
    made = f"生成于 {generated:%m-%d %H:%M} · " if generated else ""
    size = "long" if len(view["headline"]) > 7 else ""
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow"><meta name="theme-color" content="#000000">
<title>史璟轩 · {title} | {observed:%Y-%m-%d %H:%M}</title><style>{report_css}{_CSS}</style></head>
<body><main>
<header><div class="brand"><img alt="" width="49" height="49" src="data:image/png;base64,{_logo()}">史璟轩</div>
<div class="date">{observed.year} 年 {observed.month} 月 {observed.day} 日<span>周{weekday}</span></div></header>
{replay}<div class="hero {'' if version else 'pending'}">{_LANDSCAPE}
<div class="tag">{title}<i></i><span>{observed:%H:%M} {time_note}</span></div>
<h1 class="{size}">{escape(view['headline'])}</h1><div class="sub">{escape(view['caption'])}</div>{strip}</div>
{content}{link}
<footer>{stamp}{made}链接有效期至 {escape(expires_on)}<br>仅供研究与复盘，不构成投资建议</footer>
</main></body></html>"""
