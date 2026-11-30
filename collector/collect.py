"""지역순환경제 자료 수집기.

매일 GitHub Actions에서 실행되어 docs/data/items.json 을 갱신합니다.
- 국내/해외 뉴스: Google 뉴스 RSS 검색
- 학술자료: OpenAlex API
- 해외(비한국어) 자료 제목 번역:
    기본: 구글 번역 비공식 주소(무료, 키 불필요, 제목만 번역)
    DEEPL_API_KEY 가 있으면 DeepL(무료 API, 제목만 번역)
    ANTHROPIC_API_KEY 가 있으면 Claude(제목 번역 + 논문 한국어 요약, 유료)

외부 패키지는 Claude 번역용 anthropic 하나뿐이며, 없으면 Claude 번역만 건너뜁니다.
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
import urllib.error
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
    if os.environ.get("DEEPL_API_KEY"):
        return translate_deepl(items)
    if os.environ.get("ANTHROPIC_API_KEY"):
        return translate_claude(items)
    return translate_google_free(items)


def translate_google_free(items: list[dict]) -> int:
    """구글 번역 비공식 주소로 제목만 무료 번역 (키 불필요).

    공식 서비스가 아니라 언제든 막히거나 형식이 바뀔 수 있습니다.
    실패한 자료는 '번역 대기'로 남고 다음 실행 때 다시 시도합니다.
    """
    done = 0
    fails = 0
    for it in items:
        q = urllib.parse.quote(it["title"])
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=ko&dt=t&q={q}"
        raw = fetch(url, timeout=20)
        try:
            data = json.loads(raw)
            text = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
        except Exception:
            text = ""
        if text and text != it["title"]:
            it["title_ko"] = text
            it["summary_ko"] = ""
            done += 1
            fails = 0
        else:
            fails += 1
            if fails >= 10:  # 연속 실패 = 막힌 것으로 보고 오늘은 중단
                log("  구글 번역 연속 실패 → 오늘은 번역 중단")
                break
        time.sleep(0.5)
    return done


def translate_deepl(items: list[dict]) -> int:
    """DeepL API로 제목만 한국어로 번역 (무료 키는 월 50만 자까지)."""
    key = os.environ["DEEPL_API_KEY"].strip()
    # 무료 키는 ':fx'로 끝나며 api-free 주소를 씀
    host = "api-free.deepl.com" if key.endswith(":fx") else "api.deepl.com"
    done = 0
    for start in range(0, len(items), 50):  # 한 번에 최대 50개
        batch = items[start:start + 50]
        body = json.dumps({"text": [it["title"] for it in batch], "target_lang": "KO"}).encode("utf-8")
        req = urllib.request.Request(
            f"https://{host}/v2/translate",
            data=body,
            headers={
                "Authorization": f"DeepL-Auth-Key {key}",
                "Content-Type": "application/json",
                "User-Agent": UA,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 403:
                log("  DeepL 키가 올바르지 않음 → 번역 중단")
                break
            if e.code == 456:
                log("  DeepL 이번 달 무료 한도 초과 → 번역 중단 (다음 달에 자동 재개)")
                break
            log(f"  DeepL 오류 {e.code}, 이 묶음 건너뜀")
            time.sleep(5)
            continue
        except Exception as e:
            log(f"  DeepL 연결 오류: {e}")
            continue
        for it, tr in zip(batch, data.get("translations", [])):
            text = (tr.get("text") or "").strip()
            if text:
                it["title_ko"] = text
                it["summary_ko"] = ""
                done += 1
        time.sleep(1)
    return done


def translate_claude(items: list[dict]) -> int:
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
