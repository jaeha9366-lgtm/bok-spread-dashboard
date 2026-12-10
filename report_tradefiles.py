"""운용사 일일 매매내역(엑셀·PDF) → 거래내역 장부 추출.

  python report_tradefiles.py               # kdicfoi_src/uploads/<일자>/*.enc 중 새 파일만 분석 → 장부 갱신 → report_data/trade_ledger.json
  python report_tradefiles.py --test f.json # 평문 JSON(첨부 포함) 1건 분석 결과만 출력 (개발용)

흐름: kdicfoi.github.io 업로드 사이트 → 중계 서버(relay/worker.js /kdicfoi/upload, 보고서 키로 암호화)
      → kdicfoi/kdicfoi.github.io 저장소 uploads/<YYYYMMDD>/<해시>.enc → bok-spread-dashboard 에 갱신 요청(repository_dispatch)
      → (GitHub Actions) 이 스크립트: kdicfoi 저장소 파일 복호화 → Gemini 로 펀드별 매수/매도 추출 → report_trades_enc/ledger.enc (암호화 장부)
      → dashboard_report.py 가 장부를 읽어 매매 동향·회전율 점검·일일 매매내역 섹션에 반영
원본 파일·장부는 모두 암호화 상태로만 저장소에 있다. 복호화본(report_data/)은 커밋하지 않는다.
"""
import argparse
import base64
import glob
import io
import json
import os
import re
import sys
import time
from datetime import datetime

from report_inputs import MAGIC, decrypt_bytes, encrypt_bytes
from report_protect import _key, _password

RAW_DIR = os.environ.get("TRADEFILE_DIR", os.path.join("kdicfoi_src", "uploads"))
LEDGER = os.path.join("report_trades_enc", "ledger.enc")
OUT_JSON = os.path.join("report_data", "trade_ledger.json")
MODELS = [m.strip() for m in os.environ.get("GEMINI_MAIL_MODELS", "gemini-3.8-flash,gemini-pro-latest,gemini-flash-latest").split(",") if m.strip()]
NO_TRADE_RE = re.compile(r"거래\s*(?:내역|내용)?\s*(?:이\s*)?없|거래없음|매매\s*(?:내역)?\s*없")

PROMPT = """당신은 연기금 위탁운용 담당자의 보조입니다. 아래는 위탁운용사가 보낸 '일일 매매(거래)내역' 자료입니다(엑셀·PDF 파일, 또는 메일 본문).
자료에 나온 펀드별 매매를 빠짐없이 표로 추출하세요. 추측·창작 금지 — 자료에 없는 값은 null.

[출력 JSON]
{"trade_date": "YYYY-MM-DD (거래일. 자료에 적힌 거래일, 없으면 업로드 기준일)",
 "manager": "운용사명 (예: 삼성자산운용)",
 "funds": [{"name": "자료에 적힌 펀드명 그대로", "code": "펀드코드 또는 null", "no_trade": true/false}],
 "trades": [{"fund": "펀드명", "fund_code": "코드 또는 null",
             "category": "채권 | FX | 스왑 | 환전 | 기타",
             "side": "매수 | 매도 | 기타",
             "item": "종목명", "isin": "종목코드(ISIN 등) 또는 null",
             "maturity": "채권 만기일 YYYY-MM-DD 또는 null",
             "rate": "거래금리(%) 숫자 또는 null", "price": "단가·환율 숫자 또는 null",
             "face": "액면·수량 (통화 단위 숫자. '억원'이면 원으로 환산: 1억원=100000000)",
             "amount": "매매금액·결제금액 (통화 단위 숫자) 또는 null",
             "currency": "KRW | USD | ...", "settle_date": "결제일 YYYY-MM-DD 또는 null", "counterparty": "매매처 또는 null"}]}

[규칙]
- '거래내역 없음/없습니다'인 펀드는 funds 에 no_trade=true 로 넣고 trades 에는 넣지 않음. 매수만 없고 매도는 있으면 no_trade=false.
- 채권 매수/매도는 category=채권. 외화채권 'T 4 3/8 11/30/28' 은 만기 2028-11-30. 국고채 '국고03250-3506' 같은 표기는 만기 2035-06-10.
- 현물환·선물환(Spot/FWD) 매매는 category=FX (외화를 사면 매수, 팔면 매도; face=외화 금액, price=환율).
- 환전은 category=환전, FX스왑 계약은 category=스왑.
- 합계·소계 행은 넣지 않음. 숫자는 쉼표 없이 숫자로.
"""


def _client():
    from google import genai
    return genai.Client(api_key=os.environ["GEMINI_API_KEY"])


def html_tables_to_text(html):
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return ""
    soup = BeautifulSoup(html or "", "html.parser")
    out = []
    for ti, tbl in enumerate(soup.find_all("table")):
        rows = []
        for tr in tbl.find_all("tr"):
            cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
            if any(cells):
                rows.append(" | ".join(cells))
        if rows and len(rows) < 400:
            out.append(f"[본문 표 {ti + 1}]\n" + "\n".join(rows))
    return "\n\n".join(out)


def excel_to_text(data, name):
    import pandas as pd
    try:
        sheets = pd.read_excel(io.BytesIO(data), sheet_name=None, header=None)
    except Exception as e:
        return f"[첨부 {name}: 읽기 실패 {e}]"
    parts = []
    for sn, df in sheets.items():
        df = df.dropna(how="all").dropna(axis=1, how="all")
        if len(df):
            parts.append(f"[첨부 {name} / 시트 {sn}]\n" + df.head(300).to_csv(index=False, header=False))
    return "\n".join(parts)


def gemini_extract(msg):
    from google.genai import types
    text = (f"제목: {msg.get('subject', '')}\n보낸사람: {msg.get('from', '')}\n받은날짜: {msg.get('date', '')}\n\n"
            f"[본문]\n{(msg.get('text') or '')[:20000]}\n\n{html_tables_to_text(msg.get('html'))}")
    parts = [types.Part.from_text(text=PROMPT + "\n\n" + text)]
    for a in msg.get("attachments") or []:
        data = base64.b64decode(a["b64"])
        nm = a.get("name", "")
        if nm.lower().endswith(".pdf") or a.get("mime") == "application/pdf":
            parts.append(types.Part.from_text(text=f"[첨부 PDF: {nm}]"))
            parts.append(types.Part.from_bytes(data=data, mime_type="application/pdf"))
        elif re.search(r"\.xlsx?$", nm, re.I):
            parts.append(types.Part.from_text(text=excel_to_text(data, nm)))
    client, last = _client(), None
    for model in MODELS:
        for attempt in range(2):
            try:
                r = client.models.generate_content(model=model, contents=parts, config=types.GenerateContentConfig(
                    temperature=0, response_mime_type="application/json"))
                t = re.sub(r"^```(?:json)?|```$", "", (r.text or "").strip(), flags=re.M).strip()
                return json.loads(t), model
            except Exception as e:
                last = e
                print(f"  Gemini {model} 실패({attempt + 1}): {str(e)[:150]}")
                time.sleep(5)
    raise RuntimeError(f"Gemini 추출 실패: {last}")


def _num(v):
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _date(v):
    if not v:
        return None
    m = re.search(r"(20\d{2})[-./]?\s*(\d{1,2})[-./]?\s*(\d{1,2})", str(v))
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None


def received_date(msg):
    m = re.search(r"받은날짜\s*:\s*(20\d{2}-\d{2}-\d{2})", msg.get("text") or "")
    if m:
        return m.group(1)
    return _date(msg.get("date")) or datetime.now().strftime("%Y-%m-%d")


def parse_message(msg):
    rec = {"id": msg["id"], "subject": msg.get("subject", ""), "received": received_date(msg),
           "mgr": (re.search(r"\[([^\]]*운용[^\]]*)\]", msg.get("subject", "")) or [None, ""])[1],
           "attachments": [a.get("name") for a in msg.get("attachments") or []]}
    try:
        out, model = gemini_extract(msg)
        rec["model"] = model
    except Exception as e:
        # AI 실패 시: '거래내역 없음' 메일만 규칙으로 처리, 나머지는 오류로 남김(다음 실행 때 재시도)
        if NO_TRADE_RE.search((msg.get("subject") or "") + (msg.get("text") or "")) and not msg.get("attachments"):
            names = sorted(set(re.findall(r"[가-힣A-Za-z ]*유니버스\s*\d+호\s*\([가-힣]+\)", msg.get("subject", "") + (msg.get("text") or ""))))
            out = {"trade_date": rec["received"], "manager": rec["mgr"], "funds": [{"name": n.strip(), "no_trade": True} for n in names], "trades": []}
            rec["model"] = "rule"
        else:
            rec.update(status="error", error=str(e)[:300], trade_date=rec["received"], funds=[], trades=[])
            return rec
    rec["trade_date"] = _date(out.get("trade_date")) or rec["received"]
    rec["mgr"] = out.get("manager") or rec["mgr"]
    rec["funds"] = [{"name": str(f.get("name") or "").strip(), "code": (str(f.get("code")).strip() if f.get("code") else None),
                     "no_trade": bool(f.get("no_trade"))} for f in out.get("funds") or [] if f.get("name")]
    trades = []
    for t in out.get("trades") or []:
        cat = str(t.get("category") or "기타").strip()
        side = str(t.get("side") or "기타").strip()
        trades.append({"fund": str(t.get("fund") or "").strip(), "fund_code": (str(t.get("fund_code")).strip() if t.get("fund_code") else None),
                       "cat": cat if cat in ("채권", "FX", "스왑", "환전") else "기타",
                       "side": side if side in ("매수", "매도") else "기타",
                       "item": str(t.get("item") or "").strip(), "isin": t.get("isin"), "mat": _date(t.get("maturity")),
                       "rate": _num(t.get("rate")), "price": _num(t.get("price")), "face": _num(t.get("face")),
                       "amount": _num(t.get("amount")), "ccy": str(t.get("currency") or "KRW").upper()[:3],
                       "settle": _date(t.get("settle_date")), "cp": t.get("counterparty")})
    # 거래가 있는 펀드인데 funds 목록에 없으면 추가
    names = {f["name"] for f in rec["funds"]}
    for t in trades:
        if t["fund"] and t["fund"] not in names:
            rec["funds"].append({"name": t["fund"], "code": t["fund_code"], "no_trade": False})
            names.add(t["fund"])
    rec.update(status="ok", trades=trades)
    return rec


def load_ledger(key):
    if not os.path.exists(LEDGER):
        return {}
    with open(LEDGER, "rb") as f:
        _, data = decrypt_bytes(key, f.read())
    return json.loads(data.decode("utf-8"))


def save_ledger(key, ledger):
    data = json.dumps(ledger, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(LEDGER, "wb") as f:
        f.write(encrypt_bytes(key, "ledger.json", data))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", help="평문 JSON(첨부 포함) 1건 분석(개발용)")
    ap.add_argument("--reparse", action="store_true", help="모든 파일 다시 분석")
    a = ap.parse_args()
    if a.test:
        msg = json.load(open(a.test, encoding="utf-8"))
        print(json.dumps(parse_message(msg), ensure_ascii=False, indent=1))
        return
    key = _key(_password())
    ledger = {} if a.reparse else load_ledger(key)
    files = sorted(glob.glob(os.path.join(RAW_DIR, "*", "*.enc")))
    new = 0
    for f in files:
        day = os.path.basename(os.path.dirname(f))
        mid = f"{day}_{os.path.basename(f)[:-4]}"
        if mid in ledger and ledger[mid].get("status") == "ok":
            continue
        with open(f, "rb") as fh:
            name, data = decrypt_bytes(key, fh.read())
        base = f"{day[:4]}-{day[4:6]}-{day[6:8]}" if re.fullmatch(r"\d{8}", day) else datetime.now().strftime("%Y-%m-%d")
        msg = {"id": mid, "subject": name, "date": base, "text": f"업로드 파일: {name}\n업로드 기준일: {base}", "html": "",
               "attachments": [{"name": name, "mime": "application/pdf" if name.lower().endswith(".pdf") else "application/vnd.ms-excel",
                                "b64": base64.b64encode(data).decode()}]}
        rec = parse_message(msg)
        rec["file"] = name
        ledger[mid] = rec
        new += 1
        print(f"  파일 {new}: {rec['trade_date']} · 펀드 {len(rec['funds'])} · 거래 {len(rec['trades'])}건 · {rec['status']}")  # 내용(펀드명 등)은 공개 로그에 남기지 않음
    os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
    if new:
        save_ledger(key, ledger)
    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(list(ledger.values()), fh, ensure_ascii=False)
    print(f"매매내역 장부: 전체 {len(ledger)}건 (신규 분석 {new}건) → {OUT_JSON}")


if __name__ == "__main__":
    main()
