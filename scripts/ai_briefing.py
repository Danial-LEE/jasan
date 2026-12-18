"""AI 주식 비서 — 매일 GitHub Actions에서 실행되어 data/briefing.json을 만듭니다.

1) 시세: 국내 종목은 pykrx(실패하면 yfinance .KS/.KQ), 해외 종목은 yfinance
2) 뉴스: 국내 종목은 네이버 뉴스 검색 API(없으면 구글 뉴스 RSS), 해외 종목은 yfinance 뉴스(없으면 구글 뉴스 RSS)
   오늘(한국 시간) 기사를 국내 3개·해외 3개 고릅니다. 보유 비중이 큰 종목부터 한 개씩 돌아가며 고릅니다.
3) 번역·브리핑: 영어 기사는 한국어로 번역(deep-translator), ANTHROPIC_API_KEY가 있으면 Claude가 브리핑을 씁니다.

필요한 비밀값(GitHub 저장소 Settings → Secrets and variables → Actions):
  NAVER_HUB_ID / NAVER_HUB_SECRET     NAVER API HUB(네이버 클라우드) 애플리케이션 Client ID/Secret   ← 권장
  NAVER_CLIENT_ID / NAVER_CLIENT_SECRET  기존 네이버 개발자센터 키(아직 동작하면 사용)
  ANTHROPIC_API_KEY (선택)            있으면 Claude가 브리핑을 작성, 없으면 정해진 틀로 작성
"""
import datetime as dt
import email.utils
import html
import json
import os
import re
import sys
import traceback
import urllib.parse
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import requests

KST = ZoneInfo("Asia/Seoul")
NOW = dt.datetime.now(KST)
TODAY = NOW.date()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NEWS_PER_SIDE = int(os.getenv("NEWS_PER_SIDE", "3"))
UA = {"User-Agent": "Mozilla/5.0 (jasan-ai-briefing)"}
LOG = []


def log(msg):
    print(msg)
    LOG.append(msg)


def clean(s):
    s = html.unescape(re.sub(r"<[^>]+>", "", s or ""))
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------- 종목 목록
def load_watchlist():
    p = os.path.join(ROOT, "watchlist.json")
    if not os.path.exists(p):
        log("watchlist.json이 없습니다. 앱의 AI 주식 비서 탭에서 ‘종목 목록 만들기’를 눌러 만드세요.")
        return []
    with open(p, encoding="utf-8") as f:
        data = json.load(f)
    items = data.get("items", data) if isinstance(data, dict) else data
    out = []
    for it in items:
        code = str(it.get("code", "")).strip()
        name = str(it.get("name", "")).strip() or code
        if not code or code.startswith("CASH:"):
            continue
        out.append(parse_code(code, name))
    return [x for x in out if x]


def parse_code(code, name):
    c = code.upper()
    if c.startswith(("KRX:", "KOSDAQ:")) or re.fullmatch(r"[0-9][0-9A-Z]{5}", c):
        six = c.split(":")[-1]
        return {"code": code, "name": name, "side": "kr", "six": six, "kosdaq": c.startswith("KOSDAQ:")}
    if c.startswith("CURRENCY:"):
        pair = c.split(":")[1]
        return {"code": code, "name": name, "side": "us", "yf": f"{pair[:3]}-{pair[3:]}"}
    return {"code": code, "name": name, "side": "us", "yf": c.split(":")[-1].replace(".", "-")}


# ---------------------------------------------------------------- 시세
def last_two(closes):
    closes = [float(x) for x in closes if x == x and float(x) > 0]
    if not closes:
        return None, None
    p = closes[-1]
    chg = (p / closes[-2] - 1) * 100 if len(closes) > 1 else None
    return p, chg


def price_kr(w):
    start = (TODAY - dt.timedelta(days=14)).strftime("%Y%m%d")
    end = TODAY.strftime("%Y%m%d")
    try:
        from pykrx import stock
        df = stock.get_market_ohlcv(start, end, w["six"])
        if df is None or df.empty:
            df = stock.get_etf_ohlcv_by_date(start, end, w["six"])
        if df is not None and not df.empty and "종가" in df.columns:
            p, chg = last_two(df["종가"].tolist())
            if p:
                return {"price": round(p), "chg": chg, "cur": "KRW", "date": str(df.index[-1])[:10], "src": "pykrx"}
    except Exception as e:  # 거래소 정책 변경 등으로 실패할 수 있음
        log(f"pykrx 실패({w['name']}): {e.__class__.__name__}: {e}")
    for suf in ([".KQ", ".KS"] if w.get("kosdaq") else [".KS", ".KQ"]):
        r = price_yf(w["six"] + suf)
        if r:
            r["src"] = "yfinance"
            return r
    return None


def price_yf(sym):
    try:
        import yfinance as yf
        h = yf.Ticker(sym).history(period="7d", auto_adjust=False)
        if h is None or h.empty:
            return None
        p, chg = last_two(h["Close"].tolist())
        if not p:
            return None
        cur = "KRW" if sym.endswith((".KS", ".KQ")) else "USD"
        return {"price": round(p) if cur == "KRW" else round(p, 2), "chg": chg, "cur": cur, "date": str(h.index[-1])[:10], "src": "yfinance"}
    except Exception as e:
        log(f"yfinance 시세 실패({sym}): {e.__class__.__name__}: {e}")
        return None


# ---------------------------------------------------------------- 뉴스
def to_kst(d):
    if d is None:
        return None
    if isinstance(d, (int, float)):
        return dt.datetime.fromtimestamp(d, KST)
    s = str(d)
    try:
        return email.utils.parsedate_to_datetime(s).astimezone(KST)
    except Exception:
        pass
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(KST)
    except Exception:
        return None


def naver_news(q):
    hub = (os.getenv("NAVER_HUB_ID"), os.getenv("NAVER_HUB_SECRET"))
    dev = (os.getenv("NAVER_CLIENT_ID"), os.getenv("NAVER_CLIENT_SECRET"))
    tries = []
    if all(hub):
        tries.append(("https://naverapihub.apigw.ntruss.com/search/v1/news", {"X-NCP-APIGW-API-KEY-ID": hub[0], "X-NCP-APIGW-API-KEY": hub[1]}, {"format": "json"}))
    if all(dev):
        tries.append(("https://openapi.naver.com/v1/search/news.json", {"X-Naver-Client-Id": dev[0], "X-Naver-Client-Secret": dev[1]}, {}))
    for url, hd, extra in tries:
        try:
            r = requests.get(url, headers=hd, params={"query": q, "display": 20, "sort": "date", **extra}, timeout=15)
            if r.status_code != 200:
                log(f"네이버 뉴스 {r.status_code} ({url.split('/')[2]}): {r.text[:120]}")
                continue
            out = []
            for it in r.json().get("items", []):
                out.append({"title": clean(it.get("title")), "summary": clean(it.get("description")), "link": it.get("originallink") or it.get("link"),
                            "source": urllib.parse.urlparse(it.get("originallink") or it.get("link") or "").netloc.replace("www.", ""), "at": to_kst(it.get("pubDate")), "via": "naver"})
            return out
        except Exception as e:
            log(f"네이버 뉴스 실패({q}): {e}")
    return None  # 키가 없거나 실패 → 구글 뉴스 RSS로


def google_rss(q, lang):
    hl, gl, ceid = ("ko", "KR", "KR:ko") if lang == "ko" else ("en-US", "US", "US:en")
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(q + ' when:1d')}&hl={hl}&gl={gl}&ceid={ceid}"
    try:
        r = requests.get(url, headers=UA, timeout=15)
        root = ET.fromstring(r.content)
        out = []
        for it in root.iter("item"):
            src = it.find("source")
            out.append({"title": clean(it.findtext("title")), "summary": "", "link": it.findtext("link"), "source": src.text if src is not None else "Google News",
                        "at": to_kst(it.findtext("pubDate")), "via": "google-rss"})
        return out
    except Exception as e:
        log(f"구글 뉴스 RSS 실패({q}): {e}")
        return []


def yf_news(sym):
    try:
        import yfinance as yf
        out = []
        for n in yf.Ticker(sym).news or []:
            c = n.get("content") or n  # yfinance 형식이 바뀐 뒤에는 content 안에 있음
            link = ((c.get("canonicalUrl") or {}).get("url") or (c.get("clickThroughUrl") or {}).get("url") or c.get("link") or n.get("link"))
            out.append({"title": clean(c.get("title")), "summary": clean(c.get("summary") or c.get("description")), "link": link,
                        "source": (c.get("provider") or {}).get("displayName") or c.get("publisher") or "Yahoo Finance",
                        "at": to_kst(c.get("pubDate") or c.get("displayTime") or n.get("providerPublishTime")), "via": "yfinance"})
        return out
    except Exception as e:
        log(f"yfinance 뉴스 실패({sym}): {e}")
        return []


def pick(per_stock, n):
    """보유 비중 순서대로 종목마다 한 개씩 돌아가며 n개. 오늘(KST) 기사 우선, 모자라면 최근 24시간."""
    def ok_today(a):
        return a["at"] and a["at"].date() == TODAY
    def ok_24h(a):
        return a["at"] and a["at"] >= NOW - dt.timedelta(hours=24)
    chosen, seen = [], set()
    for rule in (ok_today, ok_24h):
        queues = [[a for a in arts if rule(a)] for _, arts in per_stock]
        while len(chosen) < n and any(queues):
            for (w, _), q in zip(per_stock, queues):
                while q:
                    a = q.pop(0)
                    key = re.sub(r"\W", "", a["title"])[:40]
                    if key and key not in seen:
                        seen.add(key)
                        chosen.append({**a, "stock": w["name"], "code": w["code"], "today": rule is ok_today})
                        break
                if len(chosen) >= n:
                    break
        if len(chosen) >= n:
            break
    return chosen


# ---------------------------------------------------------------- 번역·브리핑
def translate(texts):
    try:
        from deep_translator import GoogleTranslator
        tr = GoogleTranslator(source="auto", target="ko")
        return [tr.translate(t[:900]) if t else "" for t in texts]
    except Exception as e:
        log(f"번역 실패: {e}")
        return texts


def claude_brief(prices, kr, us):
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        return None
    model = os.getenv("BRIEF_MODEL", "claude-haiku-5-5")
    data = {"date": str(TODAY), "prices": prices, "kr_news": [{k: a[k] for k in ("stock", "title", "summary", "source")} for a in kr],
            "us_news": [{"stock": a["stock"], "title": a.get("title_ko") or a["title"], "summary": a.get("summary_ko") or a["summary"], "source": a["source"]} for a in us]}
    prompt = ("아래는 개인 투자자의 보유 종목 시세와 오늘자 관련 뉴스입니다. 한국어로 깔끔한 아침 브리핑을 써 주세요.\n"
              "형식: 첫 줄은 한 문장 요약. 이어서 '## 시세' (오른 종목·내린 종목 요점), '## 국내 뉴스', '## 해외 뉴스' 각 3줄 이내 불릿('- [종목] 내용').\n"
              "규칙: 주어진 자료에 있는 사실만 쓰고, 매수·매도 권유나 예측은 하지 마세요. 마지막 줄에 '투자 판단은 본인 몫입니다.'를 붙이세요.\n\n"
              + json.dumps(data, ensure_ascii=False))
    try:
        r = requests.post("https://api.anthropic.com/v1/messages", timeout=60,
                          headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json={"model": model, "max_tokens": 1200, "messages": [{"role": "user", "content": prompt}]})
        r.raise_for_status()
        return "".join(b.get("text", "") for b in r.json().get("content", [])).strip()
    except Exception as e:
        log(f"Claude 브리핑 실패: {e}")
        return None


def template_brief(prices, kr, us):
    lines = []
    mv = [(v["name"], v["chg"]) for v in prices.values() if v.get("chg") is not None]
    up = sorted([m for m in mv if m[1] > 0], key=lambda m: -m[1])
    dn = sorted([m for m in mv if m[1] < 0], key=lambda m: m[1])
    head = f"{TODAY.month}월 {TODAY.day}일 브리핑 · 보유 {len(prices)}종목 중 상승 {len(up)}, 하락 {len(dn)}"
    lines.append(head)
    lines.append("## 시세")
    if up:
        lines.append("- 상승: " + ", ".join(f"{n} {c:+.1f}%" for n, c in up[:3]))
    if dn:
        lines.append("- 하락: " + ", ".join(f"{n} {c:+.1f}%" for n, c in dn[:3]))
    if not mv:
        lines.append("- 시세를 받지 못했습니다.")
    for title, arts, ko in (("## 국내 뉴스", kr, False), ("## 해외 뉴스", us, True)):
        lines.append(title)
        if not arts:
            lines.append("- 오늘자 관련 기사가 없습니다.")
        for a in arts:
            t = a.get("title_ko") if ko else a["title"]
            s = (a.get("summary_ko") if ko else a["summary"]) or ""
            s = re.split(r"(?<=[.!?다])\s", s)[0][:90] if s else ""
            lines.append(f"- [{a['stock']}] {t or a['title']}" + (f" — {s}" if s else ""))
    lines.append("투자 판단은 본인 몫입니다.")
    return "\n".join(lines)


# ---------------------------------------------------------------- 실행
def main():
    wl = load_watchlist()
    prices = {}
    for w in wl:
        r = price_kr(w) if w["side"] == "kr" else price_yf(w["yf"])
        if r:
            prices[w["code"]] = {"name": w["name"], **{k: (round(v, 2) if k == "chg" and v is not None else v) for k, v in r.items()}}
        else:
            log(f"시세 없음: {w['name']} ({w['code']})")

    kr_stocks = [w for w in wl if w["side"] == "kr"]
    us_stocks = [w for w in wl if w["side"] == "us"]
    kr_raw = []
    for w in kr_stocks:
        arts = naver_news(w["name"])
        if arts is None:
            arts = google_rss(w["name"], "ko")
        kr_raw.append((w, arts))
    us_raw = []
    for w in us_stocks:
        arts = yf_news(w["yf"]) or google_rss(w["name"] if w["name"] != w["code"] else w["yf"], "en")
        us_raw.append((w, arts))
    kr = pick(kr_raw, NEWS_PER_SIDE)
    us = pick(us_raw, NEWS_PER_SIDE)
    if us:
        tt = translate([a["title"] for a in us])
        ss = translate([a["summary"] for a in us])
        for a, t, s in zip(us, tt, ss):
            a["title_ko"], a["summary_ko"] = t, s

    text = claude_brief(prices, kr, us)
    by = "claude" if text else "template"
    if not text:
        text = template_brief(prices, kr, us)

    def ser(a):
        return {**a, "at": a["at"].isoformat() if a.get("at") else None}

    out = {"at": NOW.isoformat(timespec="seconds"), "date": str(TODAY), "count": len(wl), "prices": prices, "fx": fx_usdkrw(),
           "news": {"kr": [ser(a) for a in kr], "us": [ser(a) for a in us]}, "briefing": {"text": text, "by": by}, "log": LOG[-30:]}
    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    with open(os.path.join(ROOT, "data", "briefing.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"완료: 종목 {len(wl)} · 시세 {len(prices)} · 국내 뉴스 {len(kr)} · 해외 뉴스 {len(us)} · 브리핑 {by}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
