"""지역순환경제 자료 수집기.

매일 GitHub Actions에서 실행되어 docs/data/items.json 을 갱신합니다.
- 국내/해외 뉴스: Google 뉴스 RSS 검색
- 학술자료: OpenAlex API
- 해외(비한국어) 자료: ANTHROPIC_API_KEY 가 있으면 Claude로 제목 번역 + 한국어 요약

외부 패키지는 번역용 anthropic 하나뿐이며, 없으면 번역만 건너뜁니다.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "collector" / "config.json"
DATA_PATH = ROOT / "docs" / "data" / "items.json"

UA = "Mozilla/5.0 (compatible; local-economy-news-collector/1.0)"
NOW = dt.datetime.now(dt.timezone.utc)
TODAY = NOW.date().isoformat()

# 번역 모델: 기본은 저렴한 Haiku 5.5. 더 좋은 번역이 필요하면 CLAUDE_MODEL=claude-opus-5-5
MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5")


# ---------------------------------------------------------------- helpers

def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # network hiccups: retry a couple of times
            log(f"  fetch failed ({attempt + 1}/3): {e}")
            time.sleep(2 * (attempt + 1))
    return b""


def make_id(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def norm_title(t: str) -> str:
    return re.sub(r"[\W_]+", "", t.lower())


def has_hangul(s: str) -> bool:
    return bool(re.search(r"[가-힣]", s or ""))


def clean(s: str) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------- sources

def google_news(query: str, lang: str, limit: int, window: str):
    if lang == "ko":
        params = "hl=ko&gl=KR&ceid=KR:ko"
    else:
        params = "hl=en-US&gl=US&ceid=US:en"
    q = urllib.parse.quote(f"{query} when:{window}")
    url = f"https://news.google.com/rss/search?q={q}&{params}"
    raw = fetch(url)
    if not raw:
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    out = []
    for it in root.iter("item"):
        title = clean(it.findtext("title"))
        link = (it.findtext("link") or "").strip()
        src_el = it.find("source")
        source = clean(src_el.text) if src_el is not None and src_el.text else ""
        if source and title.endswith(" - " + source):
            title = title[: -len(" - " + source)].strip()
        try:
            date = parsedate_to_datetime(it.findtext("pubDate")).date().isoformat()
        except Exception:
            date = TODAY
        if not title or not link:
            continue
        out.append({
            "type": "news",
            "lang": "ko" if (lang == "ko" or has_hangul(title)) else "en",
            "title": title,
            "summary": "",
            "source": source,
            "url": link,
            "date": date,
        })
        if len(out) >= limit:
            break
    return out


def openalex_abstract(inv: dict | None) -> str:
    if not inv:
        return ""
    pos = []
    for word, idxs in inv.items():
        for i in idxs:
            pos.append((i, word))
    pos.sort()
    return " ".join(w for _, w in pos)


def openalex(query: str, limit: int, years: int):
    since = (NOW.date() - dt.timedelta(days=365 * years)).isoformat()
    params = {
        # 제목·초록에서만 찾아야 본문에 한 번 스친 논문이 섞이지 않습니다
        "filter": f"title_and_abstract.search:{query},from_publication_date:{since}",
        "sort": "publication_date:desc",
        "per-page": str(limit),
    }
    # 키가 없으면 같은 IP를 쓰는 모든 사용자가 하루 무료 한도를 나눠 씁니다(무료 키 권장)
    if os.environ.get("OPENALEX_API_KEY"):
        params["api_key"] = os.environ["OPENALEX_API_KEY"]
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
    raw = fetch(url)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out = []
    for w in data.get("results", []):
        title = clean(w.get("title") or w.get("display_name") or "")
        if not title:
            continue
        loc = w.get("primary_location") or {}
        src = (loc.get("source") or {}).get("display_name") or ""
        link = loc.get("landing_page_url") or w.get("doi") or w.get("id")
        authors = [a.get("author", {}).get("display_name", "") for a in (w.get("authorships") or [])[:3]]
        abstract = clean(openalex_abstract(w.get("abstract_inverted_index")))[:1500]
        lang = w.get("language") or ("ko" if has_hangul(title) else "en")
        out.append({
            "type": "paper",
            "lang": "ko" if lang == "ko" or has_hangul(title) else "en",
            "title": title,
            "summary": abstract,
            "source": src,
            "authors": ", ".join(a for a in authors if a),
            "url": link,
            # 미래 날짜(예정 호)는 오늘로 맞춰 최신 기사보다 위로 올라가지 않게 함
            "date": min(w.get("publication_date") or TODAY, TODAY),
        })
    return out


# ---------------------------------------------------------------- translation

SYSTEM = (
    "You translate news headlines and academic paper metadata about local economies "
    "(local currencies, community wealth building, public banking, renewable energy, "
    "social and solidarity economy) into natural Korean for Korean researchers and activists. "
    "Keep proper nouns recognisable (add the original in parentheses when helpful). "
    "Return ONLY a JSON array, no prose."
)


def translate(items: list[dict]) -> int:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log("ANTHROPIC_API_KEY 없음 → 번역 건너뜀")
        return 0
    try:
        import anthropic
    except ImportError:
        log("anthropic 패키지 없음 → 번역 건너뜀")
        return 0

    client = anthropic.Anthropic()
    done = 0
    for start in range(0, len(items), 20):
        batch = items[start:start + 20]
        payload = [
            {"id": it["id"], "title": it["title"], "abstract": it.get("summary", "")[:1200]}
            for it in batch
        ]
        prompt = (
            "For each item, return {\"id\", \"title_ko\", \"summary_ko\"}.\n"
            "- title_ko: Korean translation of the title.\n"
            "- summary_ko: if an abstract is given, a 2-sentence Korean summary of it; otherwise \"\".\n\n"
            + json.dumps(payload, ensure_ascii=False)
        )
        req = dict(
            model=MODEL,
            max_tokens=16000,
            output_config={"effort": "low"},
            system=SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        try:
            if MODEL.startswith("claude-haiku"):
                # Haiku 5.5는 서버 측 대체 모델(fallbacks)을 지원하지 않음
                resp = client.messages.create(**req)
            else:
                resp = client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                    **req,
                )
        except anthropic.RateLimitError:
            log("  rate limited, 60초 대기")
            time.sleep(60)
            continue
        except anthropic.APIStatusError as e:
            log(f"  번역 API 오류 {e.status_code}: {e.message}")
            continue
        except anthropic.APIConnectionError as e:
            log(f"  번역 연결 오류: {e}")
            continue

        if resp.stop_reason == "refusal":
            log("  번역 거절됨, 이 묶음 건너뜀")
            continue
        text = "".join(b.text for b in resp.content if b.type == "text")
        m = re.search(r"\[.*\]", text, re.S)
        if not m:
            log("  번역 응답 해석 실패")
            continue
        try:
            rows = json.loads(m.group(0))
        except json.JSONDecodeError:
            log("  번역 JSON 오류")
            continue
        by_id = {it["id"]: it for it in batch}
        for r in rows:
            it = by_id.get(r.get("id"))
            if it and r.get("title_ko"):
                it["title_ko"] = r["title_ko"].strip()
                it["summary_ko"] = (r.get("summary_ko") or "").strip()
                done += 1
    return done


# ---------------------------------------------------------------- main

def main():
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    old = {"items": []}
    if DATA_PATH.exists():
        old = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    items: dict[str, dict] = {it["id"]: it for it in old.get("items", [])}
    seen_titles = {norm_title(it["title"]): it["id"] for it in items.values()}

    first_run = not items
    window = "30d" if first_run else "3d"
    added = 0

    def add(raw: dict, cat: str):
        nonlocal added
        iid = make_id(raw["url"])
        nt = norm_title(raw["title"])
        existing = items.get(iid) or items.get(seen_titles.get(nt, ""))
        if existing:
            if cat not in existing["cats"]:
                existing["cats"].append(cat)
            return
        raw["id"] = iid
        raw["cats"] = [cat]
        raw["added"] = TODAY
        items[iid] = raw
        seen_titles[nt] = iid
        added += 1

    for c in cfg["categories"]:
        log(f"[{c['id']}] {c['name']}")
        for q in c.get("ko_news", []):
            for r in google_news(q, "ko", cfg["news_per_query"], window):
                add(r, c["id"])
            time.sleep(1)
        for q in c.get("en_news", []):
            for r in google_news(q, "en", cfg["news_per_query"], window):
                add(r, c["id"])
            time.sleep(1)
        for q in c.get("papers", []):
            for r in openalex(q, cfg["papers_per_query"], cfg["paper_years"]):
                add(r, c["id"])
            time.sleep(1)

    # 번역 대기 중인 해외 자료 (이전 실행에서 못 한 것 포함)
    pending = [it for it in items.values() if it["lang"] != "ko" and not it.get("title_ko")]
    pending.sort(key=lambda x: x["date"], reverse=True)
    translated = translate(pending[: cfg["translate_per_run"]])

    # 오래된 자료 정리
    cutoff = (NOW.date() - dt.timedelta(days=cfg["keep_days"])).isoformat()
    kept = [it for it in items.values() if it["type"] == "paper" or it["date"] >= cutoff]
    kept.sort(key=lambda x: (x["date"], x["added"]), reverse=True)
    kept = kept[: cfg["max_items"]]

    out = {
        "updated": NOW.isoformat(timespec="minutes"),
        "categories": [
            {k: c[k] for k in ("id", "name", "short", "desc")} for c in cfg["categories"]
        ],
        "items": kept,
    }
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"완료: 새 자료 {added}건, 번역 {translated}건, 전체 {len(kept)}건")


if __name__ == "__main__":
    main()
