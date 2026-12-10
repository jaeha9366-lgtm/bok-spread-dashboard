"""저평가 채권 추천 — 금융투자협회 채권정보센터(kofiabond.or.kr) 시가평가수익률 자동 수집·분석.

  python bond_value.py            # 증분 갱신(최근 2주 재조회) → bond_value.xlsx / bond_value.html
  python bond_value.py --full     # 2020년부터 전체 재수집

데이터: 평가사 평균 시가평가수익률(~2023.1.8: 평가사 평균(구), 2023.1.9~: 평가사 평균) — 국고채 대비 스프레드 = 종목 - 국고(같은 만기)
저평가 점수(c) = 0.5 × 과거 대비(a: 최근 1년 평균·표준편차 기준 z) + 0.5 × 동종 대비(b: 같은 만기 공사·공단·특수은행채 대비 z)
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
YIELD_CSV = os.path.join(ROOT, "bond_yields.csv")
OUT_XLSX = os.path.join(ROOT, "bond_value.xlsx")
OUT_HTML = os.path.join(ROOT, "bond_value.html")
URL = "https://www.kofiabond.or.kr/proframeWeb/XMLSERVICES/"
RELAY_URL = "https://foi-trend-relay.jaeha9366.workers.dev/kofia"   # relay/worker.js
_STATE = {"relay": os.environ.get("KOFIA_VIA_RELAY") == "1"}

KTB = ("국고채", "1010000")
BONDS = [  # (표시명, 금투협 채권종류 코드)
    ("한전채", "3110110"), ("가스공사채", "3117110"), ("산금채", "5010110"), ("주금공채", "3124110"),
    ("중벤공채", "3116110"), ("중금채", "5020110"), ("장학재단채", "3111000"), ("도로공사채", "3121110"),
    ("토지주택채", "3126110"), ("국민주택채", "1030000"), ("통안채", "4000000"), ("수자원공사채", "3122110"),
    ("국가철도공단채", "3125110"),
]
QUASI_SOV = {"국민주택채", "통안채"}     # 국채급 — 동종 비교·추천 순위에서 제외
TENORS = [("1Y", "0100"), ("2Y", "0200"), ("3Y", "0300"), ("4Y", "0400"), ("5Y", "0500")]
NEW_BASIS = "20230109"                   # 평가사 평균 기준 변경일
START = "20200101"


# ------------------------------------------------------------------ 수집
def _session():
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (compatible; foi-dashboard)",
                      "Referer": "https://www.kofiabond.or.kr/websquare/websquare.html?w2xPath=/xml/main.xml"})
    return s


def _query(s, items, d1, d2):
    """items: [(code, tenor_code)] 최대 4개 → {(code, tenor_code): {date: yield}} (평가사 평균)."""
    comp = "A20000" if d1 >= NEW_BASIS else "0"
    f = {"creditEstOrgCd": comp, "standardDt1": d1, "standardDt2": d2,
         "val1": "A10002", "val2": "A10003", "val3": "A10004", "val4": "A10005", "val5": "A10006"}
    for i, (code, tcode) in enumerate(items):
        f[f"val{31 + 2 * i}"] = code
        f[f"val{32 + 2 * i}"] = tcode
    body = "".join(f"<{k}>{v}</{k}>" for k, v in f.items())
    msg = ('<?xml version="1.0" encoding="utf-8"?><message><proframeHeader><pfmAppName>BIS-KOFIABOND</pfmAppName>'
           '<pfmSvcName>BISBndSrtPrcSrchSO</pfmSvcName><pfmFnName>selectTrm</pfmFnName></proframeHeader>'
           f'<systemHeader></systemHeader><BISBndSrtPrcTrmDTO>{body}</BISBndSrtPrcTrmDTO></message>')
    for attempt in range(4):
        url = RELAY_URL if _STATE["relay"] else URL
        try:
            r = s.post(url, data=msg.encode("utf-8"), headers={"Content-Type": "text/xml; charset=utf-8"},
                       timeout=(10, 120) if url == URL else 120)
            r.raise_for_status()
            t = r.content.decode("utf-8", "replace")
            if "<proframeHeader>" not in t:
                raise RuntimeError("응답 형식 오류")
            break
        except Exception as e:
            print(f"  조회 실패({attempt + 1}/4, {'중계' if _STATE['relay'] else '직접'}): {str(e)[:160]}")
            if not _STATE["relay"]:
                # 금융투자협회는 해외 IP(GitHub Actions 등) 접속을 막음 → 국내 위치 중계 서버로 전환
                _STATE["relay"] = True
                print("  → 중계 서버(Cloudflare, 서울 인근 실행) 경유로 전환")
                continue
            time.sleep(5 * attempt)
    else:
        raise RuntimeError("금융투자협회 조회 실패")
    out = {it: {} for it in items}
    for rec in re.findall(r"<BISBndSrtPrcTrmDTO>(.*?)</BISBndSrtPrcTrmDTO>", t, re.S):
        d = dict(re.findall(r"<(\w+)>([^<]*)</\1>", rec))
        dt = d.get("standardDt")
        if not dt:
            continue
        for i, it in enumerate(items):
            v = d.get(f"val{7 * i + 6}", "")      # 항목별 7칸 중 6번째 = 평가사 평균
            try:
                fv = float(v)
            except ValueError:
                continue
            if fv != 0:
                out[it][dt] = fv
    return out


def fetch(d1, d2):
    """d1~d2 (YYYYMMDD) 전체 종목·만기 수익률 → long DataFrame."""
    names = [KTB] + BONDS
    items = [(code, tc) for _, code in names for _, tc in TENORS]
    code2name = {c: n for n, c in names}
    tc2t = {tc: t for t, tc in TENORS}
    ranges = []
    if d1 < NEW_BASIS:
        ranges.append((d1, min(d2, "20230108")))
    if d2 >= NEW_BASIS:
        ranges.append((max(d1, NEW_BASIS), d2))
    s = _session()
    rows = []
    for r1, r2 in ranges:
        for k in range(0, len(items), 4):
            chunk = items[k:k + 4]
            res = _query(s, chunk, r1, r2)
            for (code, tc), series in res.items():
                for dt, v in series.items():
                    rows.append((pd.Timestamp(dt), code2name[code], tc2t[tc], v))
            time.sleep(1.0)
        print(f"  {r1}~{r2}: {len(items)}개 시계열 조회")
    return pd.DataFrame(rows, columns=["일자", "채권종류", "만기", "수익률"])


def update(full=False):
    today = datetime.now().strftime("%Y%m%d")
    old = None
    if os.path.exists(YIELD_CSV) and not full:
        old = pd.read_csv(YIELD_CSV, parse_dates=["일자"])
        d1 = (old["일자"].max() - timedelta(days=14)).strftime("%Y%m%d")
    else:
        d1 = START
    print(f"[수집] 금융투자협회 시가평가수익률 {d1} ~ {today}")
    new = fetch(d1, today)
    if old is not None:
        old = old[old["일자"] < pd.Timestamp(d1)]
        new = pd.concat([old, new], ignore_index=True)
    new = new.drop_duplicates(["일자", "채권종류", "만기"], keep="last").sort_values(["일자", "채권종류", "만기"])
    new.to_csv(YIELD_CSV, index=False, encoding="utf-8-sig")
    print(f"  저장: {YIELD_CSV} ({len(new):,}행, {new['일자'].min().date()} ~ {new['일자'].max().date()})")
    return new


# ------------------------------------------------------------------ 분석
def spreads(y):
    w = y.pivot_table(index=["일자", "만기"], columns="채권종류", values="수익률")
    ktb = w[KTB[0]]
    sp = w[[n for n, _ in BONDS if n in w.columns]].sub(ktb, axis=0)      # %p
    raw = sp.stack().rename("s").reset_index().pivot_table(index=["채권종류", "일자"], columns="만기", values="s")
    raw = raw.reindex(columns=[t for t, _ in TENORS]).round(4).reset_index()
    return raw


def analyze(raw):
    base = raw["일자"].max()
    # 최근일에 국고·대부분 종목이 있는 날을 기준일로
    cnt = raw.groupby("일자")["3Y"].count()
    base = cnt[cnt >= len(BONDS) - 2].index.max()
    res, peers_hist = [], {}
    for t, _ in TENORS:
        p = raw.pivot_table(index="일자", columns="채권종류", values=t) * 100   # bp
        p = p[p.index <= base]
        peer_cols = [c for c in p.columns if c not in QUASI_SOV]
        peers_hist[t] = p[peer_cols].mean(axis=1)
        cur = p.loc[base] if base in p.index else None
        if cur is None:
            continue
        for name, _ in BONDS:
            if name not in p.columns or pd.isna(cur.get(name)):
                continue
            s = float(cur[name])
            h = p[name].dropna()
            win = {k: h[h.index >= base - pd.DateOffset(months=m)] for k, m in (("1y", 12), ("2y", 24), ("3y", 36))}
            m1, m2, m3 = (float(win[k].mean()) for k in ("1y", "2y", "3y"))
            sd1 = float(win["1y"].std())
            a = (s - m1) / sd1 if sd1 > 0 else 0.0
            pct = float((win["3y"] < s).mean() * 100)
            row = dict(name=name, tenor=t, s=s, m1=m1, m2=m2, m3=m3, d1=s - m1, d2=s - m2, d3=s - m3,
                       sd1=sd1, a=a, pct3=pct, quasi=name in QUASI_SOV)
            if name in QUASI_SOV:
                row.update(peer=None, dp=None, b=None, c=None)
            else:
                others = cur[[c for c in peer_cols if c != name]].dropna()
                pm, ps = float(others.mean()), float(others.std())
                b = (s - pm) / ps if ps > 0 else 0.0
                row.update(peer=pm, dp=s - pm, b=b, c=0.5 * a + 0.5 * b)
            res.append(row)
    df = pd.DataFrame(res)
    df["rank"] = df[~df.quasi].groupby("tenor")["c"].rank(ascending=False, method="min")
    return base, df, peers_hist


def verdict(c):
    if c is None or (isinstance(c, float) and np.isnan(c)):
        return "동종 비교 제외(국채급)"
    if c >= 1.0:
        return "저평가"
    if c >= 0.5:
        return "다소 저평가"
    if c > -0.5:
        return "적정"
    return "고평가"


# ------------------------------------------------------------------ 엑셀 (1번 파일과 같은 구성 + 추천 시트)
def write_excel(raw, base, df):
    from openpyxl import Workbook
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Alignment, Font, PatternFill, Border, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Raw_Data"
    ws.append(["채권종류", "일자", "1Y", "2Y", "3Y", "4Y", "5Y"])
    order = {n: i for i, (n, _) in enumerate(BONDS)}
    r = raw.copy()
    r["o"] = r["채권종류"].map(order)
    r = r.sort_values(["o", "일자"], ascending=[True, False])
    for row in r.itertuples(index=False):
        vals = [None if pd.isna(v) else round(float(v), 4) for v in (row[2], row[3], row[4], row[5], row[6])]
        ws.append([row[0], row[1].to_pydatetime()] + vals)
    for c in ws["B"][1:]:
        c.number_format = "yyyy-mm-dd"
    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 12
    ws.freeze_panes = "A2"

    head_fill = PatternFill("solid", fgColor="1E3A8A")
    sub_fill = PatternFill("solid", fgColor="DBEAFE")
    top_fill = PatternFill("solid", fgColor="FDE68A")
    thin = Side(style="thin", color="CBD5E1")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)

    d = wb.create_sheet("만기별 스프레드 대시보드(bp)")
    d["B1"] = "만기별(1Y~5Y) 채권 스프레드 및 과거(1년·2년·3년) 평균 대비 비교 대시보드"
    d["B1"].font = Font(bold=True, size=14, color="1E3A8A")
    d["B2"] = "단위: bp (1%p = 100bp) | 금융투자협회 시가평가수익률(평가사 평균) 기준 국고채 대비 스프레드 | Raw_Data 시트 수식 자동 연동"
    d["B2"].font = Font(color="64748B", size=9)
    cols = ["채권종류", "기준일자", "국고채 대비 스프레드", "과거 1년 평균", "1년 대비 차이", "과거 2년 평균", "2년 대비 차이", "과거 3년 평균", "3년 대비 차이"]
    row = 4
    n = len(BONDS)
    for bi, (t, _) in enumerate(TENORS):
        col = "CDEFG"[bi]
        d.cell(row, 2, f"{bi + 1}번. {bi + 1}년 만기 ({t})").font = Font(bold=True, size=12, color="1E3A8A")
        d.cell(row, 5, "국고채 대비 스프레드 평균").font = Font(bold=True, color="475569")
        first, last = row + 2, row + 1 + n
        d.cell(row, 6, f"=AVERAGE(D{first}:D{last})").number_format = "0.0"
        for j, h in enumerate(cols):
            c = d.cell(row + 1, 2 + j, h)
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = head_fill
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            c.border = box
        for k, (name, _) in enumerate(BONDS):
            rr = row + 2 + k
            d.cell(rr, 2, name)
            d.cell(rr, 3, f"=_xlfn.MAXIFS(Raw_Data!B:B, Raw_Data!A:A, B{rr})").number_format = "yyyy-mm-dd"
            d.cell(rr, 4, f'=IFERROR(AVERAGEIFS(Raw_Data!{col}:{col}, Raw_Data!A:A, B{rr}, Raw_Data!B:B, C{rr}) * 100, "")')
            for off, m in ((5, 12), (7, 24), (9, 36)):
                d.cell(rr, off, f'=IFERROR(AVERAGEIFS(Raw_Data!{col}:{col}, Raw_Data!A:A, B{rr}, Raw_Data!B:B, ">="&EDATE(C{rr}, -{m})) * 100, "")')
                d.cell(rr, off + 1, f'=IFERROR(D{rr}-{get_column_letter(off)}{rr}, "")')
            for cc in range(2, 11):
                cell = d.cell(rr, cc)
                cell.border = box
                if cc >= 4:
                    cell.number_format = "0.0"
            d.cell(rr, 2).fill = sub_fill
        for L in "DFHJ":
            rng = f"{L}{first}:{L}{last}"
            d.conditional_formatting.add(rng, FormulaRule(formula=[f"AND(ISNUMBER({L}{first}),{L}{first}>=LARGE(${L}${first}:${L}${last},3))"], fill=top_fill, font=Font(bold=True)))
        row = last + 3
    d.column_dimensions["A"].width = 2
    d.column_dimensions["B"].width = 16
    d.column_dimensions["C"].width = 12
    for L in "DEFGHIJ":
        d.column_dimensions[L].width = 13

    s = wb.create_sheet("저평가 추천")
    s["B1"] = f"저평가 채권 추천 (기준일 {base:%Y-%m-%d})"
    s["B1"].font = Font(bold=True, size=14, color="1E3A8A")
    s["B2"] = "종합점수(c) = 0.5×과거 대비(a) + 0.5×동종 대비(b). a = (현재 스프레드 − 최근 1년 평균) ÷ 1년 표준편차, b = (현재 − 같은 만기 공사·공단·특수은행채 평균) ÷ 표준편차. 국민주택채·통안채는 국채급이라 순위 제외."
    s["B2"].font = Font(color="64748B", size=9)
    hdr = ["만기", "순위", "채권종류", "현재 스프레드(bp)", "종합점수(c)", "판단", "과거 대비(a, σ)", "1년 평균 대비(bp)", "2년 평균 대비(bp)", "3년 평균 대비(bp)", "3년 백분위(%)", "동종 대비(b, σ)", "동종 평균 대비(bp)"]
    rr = 4
    for j, h in enumerate(hdr):
        c = s.cell(rr, 2 + j, h)
        c.font = Font(bold=True, color="FFFFFF"); c.fill = head_fill; c.border = box
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for t, _ in TENORS:
        sub = df[df.tenor == t].sort_values(["quasi", "c"], ascending=[True, False])
        for x in sub.itertuples():
            rr += 1
            vals = [t, None if x.quasi else int(x.rank), x.name, x.s, None if x.quasi else x.c, verdict(None if x.quasi else x.c),
                    x.a, x.d1, x.d2, x.d3, x.pct3, None if x.quasi else x.b, None if x.quasi else x.dp]
            for j, v in enumerate(vals):
                c = s.cell(rr, 2 + j, None if (isinstance(v, float) and np.isnan(v)) else (round(v, 2) if isinstance(v, float) else v))
                c.border = box
                if j >= 3 and isinstance(v, float):
                    c.number_format = "0.00" if j in (4, 6, 11) else "0.0"
            if not x.quasi and x.rank <= 3:
                for j in range(len(vals)):
                    s.cell(rr, 2 + j).fill = top_fill
    s.column_dimensions["A"].width = 2
    for j, w in enumerate([6, 6, 14, 12, 11, 16, 12, 12, 12, 12, 11, 12, 12]):
        s.column_dimensions[get_column_letter(2 + j)].width = w
    s.freeze_panes = "B5"
    wb.move_sheet("저평가 추천", offset=-2)
    wb.active = 0
    wb.save(OUT_XLSX)
    print("  엑셀:", OUT_XLSX)


# ------------------------------------------------------------------ HTML
def write_html(raw, base, df, peers_hist, note):
    hist = {}
    since = base - pd.DateOffset(months=36)
    for t, _ in TENORS:
        p = raw.pivot_table(index="일자", columns="채권종류", values=t) * 100
        p = p[(p.index >= since) & (p.index <= base)]
        hist[t] = {"dates": [d.strftime("%Y-%m-%d") for d in p.index],
                   "peer": [None if pd.isna(v) else round(float(v), 1) for v in peers_hist[t].reindex(p.index)],
                   "series": {c: [None if pd.isna(v) else round(float(v), 1) for v in p[c]] for c in p.columns}}
    rows = []
    for x in df.itertuples():
        g = lambda v: None if v is None or (isinstance(v, float) and np.isnan(v)) else round(float(v), 2)
        rows.append(dict(name=x.name, tenor=x.tenor, s=g(x.s), m1=g(x.m1), m2=g(x.m2), m3=g(x.m3), d1=g(x.d1), d2=g(x.d2), d3=g(x.d3),
                         a=g(x.a), pct3=g(x.pct3), peer=g(x.peer), dp=g(x.dp), b=g(x.b), c=g(x.c), quasi=bool(x.quasi),
                         rank=None if x.quasi or pd.isna(x.rank) else int(x.rank), verdict=verdict(None if x.quasi else x.c)))
    data = {"base": base.strftime("%Y-%m-%d"), "gen": datetime.now().strftime("%Y-%m-%d %H:%M"), "note": note,
            "tenors": [t for t, _ in TENORS], "rows": rows, "hist": hist}
    html = TEMPLATE.replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))
    with open(OUT_HTML, "w", encoding="utf-8") as f:
        f.write(html)
    print("  화면:", OUT_HTML)


TEMPLATE = r"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>저평가 채권 추천</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Outfit:wght@600;700;800&display=swap" rel="stylesheet">
<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
<style>
:root{--bg:#f8fafc;--card:#fff;--bd:#e2e8f0;--tx:#0f172a;--mu:#64748b;--ac:#4f46e5;--good:#dc2626;--bad:#2563eb}
*{box-sizing:border-box}body{margin:0;background:var(--bg);background-image:radial-gradient(circle at 15% 15%,rgba(99,102,241,.08) 0%,transparent 45%),radial-gradient(circle at 85% 85%,rgba(168,85,247,.08) 0%,transparent 50%);color:var(--tx);font-family:'Inter','Malgun Gothic',sans-serif;font-size:14px}
.wrap{max-width:1280px;margin:0 auto;padding:2rem 1.5rem 4rem}
header{display:flex;justify-content:space-between;align-items:flex-end;flex-wrap:wrap;gap:1rem;margin-bottom:1.2rem}
h1{font-family:'Outfit','Malgun Gothic',sans-serif;font-size:2rem;margin:0;background:linear-gradient(90deg,#4f46e5,#9333ea);-webkit-background-clip:text;background-clip:text;color:transparent}
.sub{color:var(--mu);margin-top:.35rem;font-size:.9rem}
.btn{border:1px solid var(--bd);background:#fff;padding:.5rem 1rem;border-radius:9px;font-weight:600;cursor:pointer;font-family:inherit;color:var(--tx);text-decoration:none;display:inline-block}
.btn:hover{border-color:var(--ac);color:var(--ac)}
.card{background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:1.2rem 1.4rem;margin-bottom:1rem;box-shadow:0 1px 2px rgba(15,23,42,.04)}
h2{font-size:1.1rem;margin:0 0 .8rem}
.top{display:grid;grid-template-columns:repeat(5,1fr);gap:.8rem}@media(max-width:1100px){.top{grid-template-columns:repeat(2,1fr)}}
.pick{border:1px solid var(--bd);border-radius:12px;padding:.9rem 1rem;background:linear-gradient(180deg,#fff,#fafaff);cursor:pointer;transition:.15s}
.pick:hover{border-color:var(--ac);transform:translateY(-2px)}
.pick .rk{font-size:.75rem;font-weight:700;color:var(--ac)}.pick .nm{font-size:1.15rem;font-weight:700;margin:.15rem 0}
.pick .sc{font-size:1.6rem;font-weight:800;font-family:'Outfit',sans-serif}.pick .sc small{font-size:.75rem;color:var(--mu);font-weight:500}
.mini{font-size:.76rem;color:var(--mu);line-height:1.6;margin-top:.3rem}
.tag{display:inline-block;padding:.1rem .45rem;border-radius:6px;font-size:.72rem;font-weight:700}
.t-hi{background:#fee2e2;color:#b91c1c}.t-mid{background:#ffedd5;color:#c2410c}.t-ok{background:#f1f5f9;color:#475569}.t-lo{background:#dbeafe;color:#1d4ed8}.t-q{background:#f1f5f9;color:#94a3b8}
.seg{display:flex;gap:.4rem;flex-wrap:wrap;margin-bottom:.8rem}
.seg button{border:1px solid var(--bd);background:#fff;padding:.45rem .95rem;border-radius:9px;font-weight:600;color:var(--mu);cursor:pointer;font-family:inherit}
.seg button.on{background:var(--ac);border-color:var(--ac);color:#fff}
table{width:100%;border-collapse:collapse;font-size:.86rem}
th{background:#f1f5f9;color:#475569;padding:.55rem .5rem;font-weight:600;text-align:right;white-space:nowrap}
td{padding:.55rem .5rem;border-bottom:1px solid #f1f5f9;text-align:right;white-space:nowrap}
th.l,td.l{text-align:left}tr.sel td{background:#eef2ff}tbody tr{cursor:pointer}tbody tr:hover td{background:#f8fafc}
td .mini{margin:0}.pos{color:var(--good)}.neg{color:var(--bad)}.q td{color:#94a3b8}
.bar{display:inline-block;height:8px;border-radius:4px;vertical-align:middle;margin-left:.4rem}
.chartbox{position:relative;height:340px}
.foot{color:var(--mu);font-size:.8rem;line-height:1.8}
.warn{background:#fffbeb;border:1px solid #fde68a;color:#92400e;border-radius:10px;padding:.6rem .9rem;font-size:.84rem;margin-bottom:1rem}
</style></head><body><div class="wrap">
<header><div><h1>💎 저평가 채권 추천</h1><div class="sub" id="sub"></div></div>
<div><a class="btn" href="bond_value.xlsx" download>📥 엑셀 다운로드</a></div></header>
<div id="note"></div>
<div class="card"><h2>🏆 종합 추천 TOP 5 <span class="mini">(종목별 가장 매력적인 만기 기준, 국고채 대비 스프레드가 과거·동종 대비 넓은 순)</span></h2><div class="top" id="top"></div></div>
<div class="card"><h2>📋 만기별 순위</h2><div class="seg" id="seg"></div>
<table><thead><tr><th class="l">순위</th><th class="l">채권</th><th>현재 스프레드</th><th>종합점수(c)</th><th class="l">판단</th><th class="l">과거 대비(a)</th><th class="l">동종 대비(b)</th></tr></thead><tbody id="tb"></tbody></table></div>
<div class="card"><h2 id="ctitle">스프레드 추이</h2><div class="chartbox"><canvas id="ch"></canvas></div></div>
<div class="card foot">
<b>산출 방법</b><br>
· 데이터: 금융투자협회 채권정보센터 시가평가수익률(평가사 평균, 2023.1.8 이전은 평가사 평균(구) 기준) — 국고채 대비 스프레드 = 해당 채권 − 국고채(같은 만기)<br>
· <b>과거 대비(a)</b> = (현재 스프레드 − 최근 1년 평균) ÷ 최근 1년 표준편차. +면 평소보다 스프레드가 넓음(가격 매력↑)<br>
· <b>동종 대비(b)</b> = (현재 스프레드 − 같은 만기 공사·공단·특수은행채 평균) ÷ 표준편차. +면 비슷한 채권보다 금리가 높음<br>
· <b>종합점수(c)</b> = 0.5a + 0.5b → 1.0 이상 저평가, 0.5~1.0 다소 저평가, −0.5~0.5 적정, −0.5 미만 고평가<br>
· 국민주택채·통안채는 국채급이라 동종 비교·순위에서 제외(과거 대비만 표시). 신용·유동성·발행물량 요인은 반영하지 않은 통계적 참고 지표입니다.
</div>
</div>
<script>
(function () {
const D = __DATA__;
const $ = (s) => document.querySelector(s);
const f = (v, d = 1) => v == null ? '-' : Number(v).toFixed(d);
const sg = (v, d = 1, u = '') => v == null ? '-' : `<span class="${v > 0 ? 'pos' : v < 0 ? 'neg' : ''}">${v > 0 ? '+' : ''}${Number(v).toFixed(d)}${u}</span>`;
const tagCls = (v) => v === '저평가' ? 't-hi' : v === '다소 저평가' ? 't-mid' : v === '적정' ? 't-ok' : v === '고평가' ? 't-lo' : 't-q';
let tenor = '3Y', sel = null, chart = null;
$('#sub').textContent = `기준일 ${D.base} · 국고채 대비 스프레드(bp) · 금융투자협회 시가평가수익률 · 갱신 ${D.gen}`;
if (D.note) $('#note').innerHTML = `<div class="warn">${D.note}</div>`;
const miniA = (r) => `과거 ${sg(r.a, 2, 'σ')} · 1년평균 ${f(r.m1)}bp 대비 ${sg(r.d1)}bp`;
const miniB = (r) => r.quasi ? '동종 비교 제외(국채급)' : `동종 ${sg(r.b, 2, 'σ')} · 평균 ${f(r.peer)}bp 대비 ${sg(r.dp)}bp`;
function renderTop() {
  const seen = new Set();
  const list = D.rows.filter((r) => !r.quasi && r.c != null).sort((a, b) => b.c - a.c).filter((r) => !seen.has(r.name) && seen.add(r.name)).slice(0, 5);
  $('#top').innerHTML = list.map((r, i) => `<div class="pick" data-n="${r.name}" data-t="${r.tenor}">
    <div class="rk">#${i + 1} · ${r.tenor}</div><div class="nm">${r.name}</div>
    <div class="sc">${f(r.c, 2)} <small>종합점수</small></div>
    <div><span class="tag ${tagCls(r.verdict)}">${r.verdict}</span> <span class="mini">스프레드 ${f(r.s)}bp</span></div>
    <div class="mini">${miniA(r)}<br>${miniB(r)}</div></div>`).join('');
  document.querySelectorAll('.pick').forEach((el) => el.onclick = () => { tenor = el.dataset.t; sel = el.dataset.n; render(); });
}
function render() {
  $('#seg').innerHTML = D.tenors.map((t) => `<button class="${t === tenor ? 'on' : ''}" data-t="${t}">${t}</button>`).join('');
  document.querySelectorAll('#seg button').forEach((b) => b.onclick = () => { tenor = b.dataset.t; sel = null; render(); });
  const rows = D.rows.filter((r) => r.tenor === tenor).sort((a, b) => (a.quasi - b.quasi) || ((b.c ?? -99) - (a.c ?? -99)) || ((a.rank ?? 99) - (b.rank ?? 99)));
  if (!sel || !rows.find((r) => r.name === sel)) sel = rows[0] && rows[0].name;
  const mx = Math.max(...rows.map((r) => Math.abs(r.c || 0)), 1);
  $('#tb').innerHTML = rows.map((r) => `<tr class="${r.name === sel ? 'sel' : ''} ${r.quasi ? 'q' : ''}" data-n="${r.name}">
    <td class="l">${r.rank ?? '-'}</td><td class="l"><b>${r.name}</b></td><td>${f(r.s)}bp</td>
    <td>${r.c == null ? '-' : sg(r.c, 2)}${r.c == null ? '' : `<span class="bar" style="width:${Math.round(Math.abs(r.c) / mx * 50)}px;background:${r.c > 0 ? '#fca5a5' : '#93c5fd'}"></span>`}</td>
    <td class="l"><span class="tag ${tagCls(r.verdict)}">${r.verdict}</span></td>
    <td class="l"><div class="mini">${miniA(r)}<br>2년 ${sg(r.d2)} · 3년 ${sg(r.d3)}bp · 3년 백분위 ${f(r.pct3, 0)}%</div></td>
    <td class="l"><div class="mini">${miniB(r)}</div></td></tr>`).join('');
  document.querySelectorAll('#tb tr').forEach((tr) => tr.onclick = () => { sel = tr.dataset.n; render(); });
  draw();
}
function draw() {
  const h = D.hist[tenor]; if (!h || !sel) return;
  const r = D.rows.find((x) => x.tenor === tenor && x.name === sel);
  $('#ctitle').textContent = `📈 ${sel} ${tenor} 국고채 대비 스프레드 추이 (최근 3년, bp)`;
  const n = h.dates.length, flat = (v) => Array(n).fill(v);
  const ds = [
    { label: sel, data: h.series[sel] || [], borderColor: '#4f46e5', backgroundColor: 'rgba(79,70,229,.08)', fill: true, borderWidth: 2, pointRadius: 0, tension: .2 },
    { label: '동종(공사·공단·특수은행채) 평균', data: h.peer, borderColor: '#f59e0b', borderWidth: 1.5, pointRadius: 0, borderDash: [4, 3] },
  ];
  if (r) ds.push({ label: `1년 평균 ${f(r.m1)}`, data: flat(r.m1), borderColor: '#94a3b8', borderWidth: 1, pointRadius: 0, borderDash: [2, 2] });
  if (chart) chart.destroy();
  chart = new Chart($('#ch'), { type: 'line', data: { labels: h.dates, datasets: ds },
    options: { responsive: true, maintainAspectRatio: false, interaction: { mode: 'index', intersect: false },
      scales: { x: { ticks: { maxTicksLimit: 10 } }, y: { title: { display: true, text: 'bp' } } },
      plugins: { legend: { position: 'bottom' } } } });
}
renderTop(); render();
})();
</script></body></html>
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="2020년부터 전체 재수집")
    ap.add_argument("--offline", action="store_true", help="수집 없이 저장된 데이터로만 생성")
    a = ap.parse_args()
    note = ""
    if a.offline:
        y = pd.read_csv(YIELD_CSV, parse_dates=["일자"])
    else:
        try:
            y = update(a.full)
        except Exception as e:
            if not os.path.exists(YIELD_CSV):
                raise
            print("  ⚠ 수집 실패, 저장된 데이터 사용:", e)
            y = pd.read_csv(YIELD_CSV, parse_dates=["일자"])
            note = f"금융투자협회 데이터 갱신에 실패해 마지막 저장 데이터({y['일자'].max():%Y-%m-%d})로 표시합니다."
    raw = spreads(y)
    base, df, peers_hist = analyze(raw)
    print(f"[분석] 기준일 {base.date()} — 종목×만기 {len(df)}건")
    for t, _ in TENORS:
        top3 = df[(df.tenor == t) & (~df.quasi)].sort_values("c", ascending=False).head(3)
        print(f"  {t}: " + ", ".join(f"{x.name}({x.c:+.2f})" for x in top3.itertuples()))
    write_excel(raw, base, df)
    write_html(raw, base, df, peers_hist, note)


if __name__ == "__main__":
    main()
