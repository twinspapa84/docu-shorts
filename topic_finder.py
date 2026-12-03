#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1단계 — 다큐·미스터리 실화 소재 자동 서칭 (topic_finder.py)

외부 API 키 없이 **공개 피드만**으로 50초 다큐 숏츠에 쓸 소재 후보를 모으고,
`history.json`(이미 다룬 소재)과 대조해 아직 안 쓴 1건을 골라 돌려준다.

모으는 곳
  1) 위키백과 분류        미제 살인·미제 사망·설명 안 되는 실종·미해결 사건·미스터리
                          → 문서별 최근 조회수(Wikimedia Pageviews API)로 인기 순위를 매긴다
  2) Google News RSS      미제사건·실종·미스터리 실화 기사 (한국어/영어)
  3) Reddit               r/UnresolvedMysteries, r/mystery, r/creepy, r/todayilearned
                          (클라우드 IP에서 403이 잦아 실패하면 조용히 건너뛴다)

네트워크가 막히거나 후보가 모자라면 검증된 백업 풀(BACKUP_TOPICS)에서 고른다.
어느 경우든 `history.json` 과 제목·URL·단어 겹침으로 중복을 걸러 낸다.

사용 예
  python topic_finder.py                 # 오늘의 소재 1건 (JSON 한 줄)
  python topic_finder.py --top 5          # 후보 상위 5건 미리보기
  python topic_finder.py --offline        # 네트워크 없이 백업 풀에서만
  python topic_finder.py --no-history     # 중복 검사 없이 (테스트용)
  python topic_finder.py --history /tmp/h.json
"""

import argparse
import json
import math
import os
import random
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html import unescape

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_PATH = os.path.join(BASE_DIR, "history.json")

USER_AGENT = "docu-shorts-topic-finder/1.0 (+https://github.com/twinspapa84/docu-shorts)"
TIMEOUT = 20
MAX_SUMMARY = 900          # 대본 프롬프트에 넣을 요약 길이
MAX_PAGEVIEW_LOOKUPS = 16  # 조회수 조회 요청 수 제한

# 위키백과 '미제 사건' 목록 문서 — 사건마다 두세 문장 설명이 붙어 있다
WIKI_LIST_PAGES = [
    "List of unsolved murders (1900–1979)",
    "List of unsolved murders (1980–1999)",
    "List of unsolved murders (2000–present)",
    "List of unsolved deaths",
]

# 목록에 섞여 들어오는 목록·단체·작품 문서는 소재가 아니다
WIKI_META_PATTERN = re.compile(
    r"^(list of|lists of|outline of|index of)|"
    r"(project|foundation|organization|organisation|society|museum|"
    r"television series|film|novel|video game|podcast|documentary film)$",
    re.IGNORECASE,
)
WIKI_META_TITLES = {
    "cold case", "missing person", "unidentified decedent", "disappearance",
    "murder", "kidnapping", "unsolved mysteries", "true crime",
}

GNEWS_QUERIES = [
    ("ko", "미제사건"),
    ("ko", "실종 미스터리 실화"),
    ("en", "unsolved mystery case"),
    ("en", "cold case solved decades later"),
]

# 구글뉴스에서 걸러 낼 것: 정책·통계·행정 기사
NEWS_POLICY_PATTERN = re.compile(
    r"검찰|공소청|국회|정부|예산|법안|통계|대책|정책|선거|경찰청|지침|개정|"
    r"증가|감소|적체|위원회|장관|"
    r"netflix|series|episode|podcast|streaming|documentary|trailer|season", re.IGNORECASE)
# 그리고 실제 사건 기사인지 확인할 표현
NEWS_STORY_PATTERN = re.compile(
    r"미제|실종|의문사|변사|미스터리|행방|발견|사건|용의자|피해자|"
    r"unsolved|mystery|disappear|cold case|found dead|vanished|remains|remains identified|identif",
    re.IGNORECASE)

REDDIT_SUBS = ["UnresolvedMysteries", "mystery", "creepy", "todayilearned"]

STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "was", "were", "has",
    "have", "its", "his", "her", "their", "after", "before", "into", "case",
    "사건", "미스터리", "실화", "다큐",
}

# ---------------------------------------------------------------- 백업 풀
# 네트워크가 없거나 후보가 바닥났을 때 쓰는 검증된 실화 소재.
# 나레이션은 gpt-4o-mini 가 쓰므로, 여기서는 사실 관계만 짧게 적는다.
BACKUP_TOPICS = [
    {
        "source_title": "Somerton Man",
        "source_url": "https://en.wikipedia.org/wiki/Somerton_Man",
        "summary": "1948년 오스트레일리아 애들레이드 서머턴 해변에서 신원 미상 남성의 시신이 발견됐다. "
                   "주머니에서 'Tamám Shud'라고 적힌 쪽지 조각이 나왔고, 2022년 유전자 분석으로 "
                   "칼 웹(Carl Webb)일 가능성이 제기됐지만 공식적으로 확정되지는 않았다.",
    },
    {
        "source_title": "Dyatlov Pass incident",
        "source_url": "https://en.wikipedia.org/wiki/Dyatlov_Pass_incident",
        "summary": "1959년 우랄산맥 댜틀로프 고개에서 등산객 9명이 텐트를 찢고 나간 채로 숨진 채 발견됐다. "
                   "부상과 방사능 흔적, 당시 조사 기록의 결함이 겹쳐 원인이 지금도 정리되지 않았다.",
    },
    {
        "source_title": "Mary Celeste",
        "source_url": "https://en.wikipedia.org/wiki/Mary_Celeste",
        "summary": "1872년 대서양에서 메리 셀레스트호가 항해 중인 채로 발견됐지만 선원 10명은 사라졌다. "
                   "배는 멀쩡했고 구명보트만 없어졌다. 실종 이유는 아직 설명되지 않는다.",
    },
    {
        "source_title": "Flannan Isles Lighthouse mystery",
        "source_url": "https://en.wikipedia.org/wiki/Flannan_Isles",
        "summary": "1900년 스코틀랜드 플래넌 제도 등대의 등대지기 3명이 흔적도 없이 사라졌다. "
                   "등대 불은 꺼진 채였고 식사는 남아 있었다.",
    },
    {
        "source_title": "D. B. Cooper",
        "source_url": "https://en.wikipedia.org/wiki/D._B._Cooper",
        "summary": "1971년 미국에서 여객기를 납치해 몸값을 받고 낙하산으로 뛰어내린 남성. "
                   "이후 신원도 생사도 확인되지 않았고, FBI는 2016년 수사를 종결했다.",
    },
    {
        "source_title": "Isdal Woman",
        "source_url": "https://en.wikipedia.org/wiki/Isdal_Woman",
        "summary": "1970년 노르웨이 베르겐 인근 이스달 계곡에서 신원 미상 여성의 시신이 발견됐다. "
                   "옷의 라벨이 모두 잘려 있었고 여러 개의 위장 신분을 쓴 흔적이 남아 있었다.",
    },
    {
        "source_title": "Voynich manuscript",
        "source_url": "https://en.wikipedia.org/wiki/Voynich_manuscript",
        "summary": "15세기 무렵 제작된 것으로 추정되는 필사본. 알려진 어떤 문자와도 맞지 않는 글과 "
                   "정체불명의 그림이 가득하지만, 지금까지 해독에 성공한 사람은 없다.",
    },
    {
        "source_title": "Yuba County Five",
        "source_url": "https://en.wikipedia.org/wiki/Yuba_County_Five",
        "summary": "1978년 캘리포니아에서 농구 경기를 보고 돌아오던 남성 5명이 실종됐다. "
                   "몇 달 뒤 차량과 유해가 눈 덮인 산에서 발견됐지만 경위는 설명되지 않았다.",
    },
    {
        "source_title": "Springfield Three",
        "source_url": "https://en.wikipedia.org/wiki/Springfield_Three",
        "summary": "1992년 미국 미주리주 스프링필드의 한 집에서 여성 3명이 한밤중에 사라졌다. "
                   "차는 집 앞에 그대로 있었고 30년이 넘도록 행방이 확인되지 않았다.",
    },
    {
        "source_title": "Boy in the Box",
        "source_url": "https://en.wikipedia.org/wiki/Boy_in_the_Box",
        "summary": "1957년 미국 필라델피아 외곽에서 상자에 담긴 남자아이 시신이 발견됐다. "
                   "2022년 유전자 계보 분석으로 조지프 자렐리(Joseph Zarelli)로 신원이 확인됐지만 "
                   "누가 왜 그를 버렸는지는 밝혀지지 않았다.",
    },
    {
        "source_title": "Hinterkaifeck murders",
        "source_url": "https://en.wikipedia.org/wiki/Hinterkaifeck_murders",
        "summary": "1922년 독일 바이에른의 외딴 농장에서 가족과 하인 5명이 살해됐다. "
                   "범인은 며칠 동안 그 집에 머문 흔적을 남겼고, 사건은 미제로 남았다.",
    },
    {
        "source_title": "Setagaya family murder",
        "source_url": "https://en.wikipedia.org/wiki/Setagaya_family_murder",
        "summary": "2000년 일본 도쿄 세타가야의 한 집에서 가족 4명이 살해됐다. "
                   "범인의 DNA와 소지품이 남았지만 25년이 지나도록 검거되지 않았다.",
    },
    {
        "source_title": "Lady of the Dunes",
        "source_url": "https://en.wikipedia.org/wiki/Lady_of_the_Dunes",
        "summary": "1974년 미국 매사추세츠 케이프코드의 모래언덕에서 신원 미상 여성의 시신이 발견됐다. "
                   "2022년 루스 마리 테리(Ruth Marie Terry)로 신원이 확인됐고 사건은 수사 중이다.",
    },
    {
        "source_title": "MV Joyita",
        "source_url": "https://en.wikipedia.org/wiki/MV_Joyita",
        "summary": "1955년 태평양에서 조이타호가 승객과 선원 25명이 사라진 채로 발견됐다. "
                   "배는 반쯤 가라앉은 상태였지만 구조 신호는 없었고, 아무도 돌아오지 않았다.",
    },
    {
        "source_title": "개구리 소년 실종 사건",
        "source_url": "https://ko.wikipedia.org/wiki/개구리_소년",
        "summary": "1991년 대구에서 도롱뇽 알을 찾으러 간다고 집을 나선 초등학생 5명이 실종됐다. "
                   "2002년 유해가 발견됐지만 사고인지 범죄인지 결론이 나지 않은 채 미제로 남아 있다.",
    },
    {
        "source_title": "이형호 군 유괴 사건",
        "source_url": "https://ko.wikipedia.org/wiki/이형호_유괴_사건",
        "summary": "1991년 서울에서 초등학생 이형호 군이 학원에 다녀오던 중 사라졌다. "
                   "협박 전화와 몸값 요구가 이어졌지만 아이는 돌아오지 않았고 사건은 미제다.",
    },
]


# ---------------------------------------------------------------- 공통 유틸
def _session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept-Language": "ko,en;q=0.8",
    })
    return session


def _clean(text, limit=None):
    """HTML 태그·엔티티를 걷어내고 공백을 정리한다."""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", str(text))
    text = unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",.") + "…"
    return text


def _norm(text):
    """비교용 정규화: 소문자 + 문자·숫자만 (한글 유지)."""
    return re.sub(r"[\W_]+", "", (text or "").lower())


def _tokens(text):
    words = re.findall(r"[0-9a-z가-힣]+", (text or "").lower())
    return {w for w in words if len(w) > 1 and w not in STOPWORDS}


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


KST = timezone(timedelta(hours=9))


def _now_kst():
    return datetime.now(KST).isoformat(timespec="seconds")


# ---------------------------------------------------------------- history.json
def load_history(path=HISTORY_PATH):
    """history.json 을 읽는다. 없거나 깨졌으면 빈 기록을 돌려준다."""
    if not path or not os.path.exists(path):
        return {"updated_at": None, "used": []}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[warn] history.json 을 읽지 못했습니다({exc}) — 빈 기록으로 시작합니다.", file=sys.stderr)
        return {"updated_at": None, "used": []}
    if not isinstance(data, dict):
        return {"updated_at": None, "used": []}
    used = data.get("used")
    if not isinstance(used, list):
        used = []
    return {"updated_at": data.get("updated_at"), "used": [u for u in used if isinstance(u, dict)]}


def save_history(history, path=HISTORY_PATH):
    history["updated_at"] = _now_kst()
    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(history, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return path


def is_used(candidate, history):
    """이미 다룬 소재인가 — URL 일치, 제목 일치, 단어 겹침(0.6) 세 가지로 본다."""
    url = (candidate.get("source_url") or "").strip()
    title_key = _norm(candidate.get("source_title") or candidate.get("topic"))
    topic_key = _norm(candidate.get("topic"))
    cand_tokens = _tokens(f"{candidate.get('source_title') or ''} {candidate.get('topic') or ''}")

    for entry in history.get("used", []):
        if url and url == (entry.get("source_url") or "").strip():
            return True
        if title_key and title_key == _norm(entry.get("source_title")):
            return True
        if topic_key and topic_key == _norm(entry.get("topic")):
            return True
        entry_tokens = _tokens(f"{entry.get('source_title') or ''} {entry.get('topic') or ''}")
        if _jaccard(cand_tokens, entry_tokens) >= 0.6:
            return True
    return False


# ---------------------------------------------------------------- 위키백과
def _wiki_meta(title):
    title = (title or "").strip()
    if not title or len(title) > 80:
        return True
    if title.lower() in WIKI_META_TITLES:
        return True
    return bool(WIKI_META_PATTERN.search(title))


def _wiki_list_entries(session, page, log=print):
    """'List of unsolved ...' 문서의 <li> 항목을 (제목, 문서 URL, 설명) 으로 뽑는다.

    이 목록들은 사건마다 두세 문장 설명이 붙어 있어서, 대본 재료로 그대로 쓸 수 있다.
    """
    params = {"action": "parse", "page": page, "prop": "text", "format": "json",
              "formatversion": "2", "redirects": "1"}
    resp = session.get(f"https://en.wikipedia.org/w/api.php", params=params, timeout=60)
    resp.raise_for_status()
    html = resp.json().get("parse", {}).get("text", "")
    if not html:
        return []
    entries = []
    for item in re.findall(r"<li>(.*?)</li>", html, re.S):
        body = re.sub(r"<sup.*?</sup>", "", item, flags=re.S)
        text = _clean(body, MAX_SUMMARY)
        if len(text) < 180:
            continue
        # 사건의 주인공(피해자·실종자)이 문장 맨 앞에 링크돼 있다
        link = re.search(r'<a href="/wiki/([^"#]+)"[^>]*title="([^"]+)"', item)
        if not link or link.start() > 40:
            continue
        title = _clean(link.group(2))
        if _wiki_meta(title):
            continue
        if _mystery_flavor(text) < 0.25:
            continue
        if not _ad_safe(text):
            continue
        entries.append({
            "title": title,
            # "X (missing person)" 처럼 붙은 동명이인 구분 괄호는 화면·제목에서 뗀다
            "display": re.sub(r"\s*\([^)]*\)$", "", title).strip() or title,
            "url": "https://en.wikipedia.org/wiki/" + link.group(1),
            "text": text,
        })
    return entries


def _wiki_ko_titles(session, titles):
    """영문 문서 제목 여러 개를 한 번에 보내 한국어 문서 제목을 받아 온다."""
    mapping = {}
    for i in range(0, len(titles), 40):
        chunk = titles[i:i + 40]
        params = {"action": "query", "titles": "|".join(chunk), "prop": "langlinks",
                  "lllang": "ko", "lllimit": "500", "format": "json", "formatversion": "2",
                  "redirects": "1"}
        try:
            resp = session.get("https://en.wikipedia.org/w/api.php", params=params, timeout=TIMEOUT)
            pages = resp.json().get("query", {}).get("pages", [])
        except (requests.RequestException, ValueError):
            continue
        for page in pages:
            links = page.get("langlinks") or []
            if links:
                mapping[page.get("title", "")] = _clean(links[0].get("title"))
    return mapping


def _wiki_pageviews(session, title):
    """최근 60일 조회수 합계. 실패하면 None."""
    end = datetime.now(timezone.utc).date() - timedelta(days=1)
    start = end - timedelta(days=60)
    article = requests.utils.quote(title.replace(" ", "_"), safe="")
    url = (f"https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/"
           f"en.wikipedia/all-access/user/{article}/monthly/"
           f"{start.strftime('%Y%m%d')}/{end.strftime('%Y%m%d')}")
    try:
        resp = session.get(url, timeout=TIMEOUT)
        if resp.status_code != 200:
            return None
        items = resp.json().get("items", [])
        return sum(int(i.get("views", 0)) for i in items) or None
    except (requests.RequestException, ValueError):
        return None


# 미스터리 다큐에 어울리는 표현 / 어울리지 않는 표현
_MYSTERY_WORDS = re.compile(
    r"disappear|vanished|no trace|never found|unsolved|unexplained|unidentified|"
    r"mystery|mysterious|unknown|missing|bizarre|strange|no one knows|never identified",
    re.IGNORECASE)
_POLITICS_WORDS = re.compile(
    r"politician|minister|president|member of parliament|senator|governor|"
    r"pharaoh|mummy|BCE|ancient|archaeolog|skeleton|remains of|"
    r"activist|singer|musician|rapper|actor|actress|comedian|athlete|footballer|"
    r"novelist|writer|author|poet|model|socialite|businessman|billionaire|royal",
    re.IGNORECASE)


# 수익화(광고 게재)에 불리한 소재는 건너뛴다 — 성폭력·훼손 묘사, 어린이 피해자
_AD_UNSAFE = re.compile(
    r"rape|raped|sexual|prostitut|dismember|mutilat|molest|torture|child porn",
    re.IGNORECASE)


def _ad_safe(text):
    if _AD_UNSAFE.search(text[:700]):
        return False
    age = re.search(r"\((\d{1,2})\)", text[:120])   # "JonBenét Ramsey (6), ..."
    if age and int(age.group(1)) < 16:
        return False
    return True


def _mystery_flavor(text):
    """0.0~1.0 — 사건 설명이 '미스터리 다큐'에 얼마나 어울리는지."""
    hits = len(_MYSTERY_WORDS.findall(text[:600]))
    if _POLITICS_WORDS.search(text[:300]):
        hits -= 3
    return max(0.0, min(1.0, hits / 4.0))


def fetch_wikipedia_cases(session, rng, log=print):
    """위키백과 '미제 사건' 목록 문서에서 실화 사건 후보를 모은다.

    각 항목 설명을 그대로 요약으로 쓰고, 최근 조회수로 인기 순위를 매긴다.
    한국어 문서가 있는 사건은 한국어 제목을 붙여 시청자에게 익숙한 쪽을 우선한다.
    """
    entries = []
    seen = set()
    for page in WIKI_LIST_PAGES:
        try:
            found = _wiki_list_entries(session, page, log=log)
        except (requests.RequestException, ValueError) as exc:
            log(f"  [warn] 위키 목록 '{page}' 조회 실패: {exc}")
            continue
        log(f"  위키 목록 '{page}': 사건 {len(found)}건")
        for entry in found:
            key = _norm(entry["title"])
            if key in seen:
                continue
            seen.add(key)
            entries.append(entry)
    if not entries:
        return []

    sample = rng.sample(entries, min(24, len(entries)))
    ko_map = _wiki_ko_titles(session, [e["title"] for e in sample])
    if ko_map:
        log(f"  한국어 문서가 있는 사건: {len(ko_map)}건")

    pool = []
    for entry in sample:
        ko_title = ko_map.get(entry["title"])
        pool.append({
            "source": "wikipedia",
            "source_title": entry["title"],
            "topic": ko_title or entry.get("display") or entry["title"],
            "source_url": entry["url"],
            "summary": entry["text"],
            "flavor": _mystery_flavor(entry["text"]),
            "has_ko": bool(ko_title),
            "score": 0.0,
        })

    pool.sort(key=lambda c: c["flavor"], reverse=True)
    ranked = pool[:MAX_PAGEVIEW_LOOKUPS]
    for candidate in ranked:
        views = _wiki_pageviews(session, candidate["source_title"])
        candidate["views"] = views
        base = max(math.log10(1 + (views or 0)), 1.0)     # 1 ~ 5 안팎
        # 조회수(관심도) × 미스터리 적합도. 정치·유명인 암살처럼 결이 다른 사건은 뒤로 밀린다
        candidate["score"] = (0.25 + candidate["flavor"]) * base \
            * (1.35 if candidate["has_ko"] else 1.0)
        time.sleep(0.05)
    return ranked


# ---------------------------------------------------------------- Google News
def _is_ko(lang):
    return str(lang).lower().startswith("ko")


def _gnews_items(session, query, lang):
    hl = "ko" if _is_ko(lang) else "en-US"
    gl = "KR" if _is_ko(lang) else "US"
    ceid = "KR:ko" if _is_ko(lang) else "US:en"
    url = ("https://news.google.com/rss/search?"
           f"q={requests.utils.quote(query)}&hl={hl}&gl={gl}&ceid={ceid}")
    resp = session.get(url, timeout=TIMEOUT)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    items = []
    for node in root.iter("item"):
        title = _clean(node.findtext("title"))
        link = (node.findtext("link") or "").strip()
        description = _clean(node.findtext("description"), 400)
        if not title or not link:
            continue
        items.append({"title": title, "link": link, "description": description})
    return items


def fetch_google_news(session, log=print):
    pool = []
    for lang, query in GNEWS_QUERIES:
        try:
            items = _gnews_items(session, query, lang)
        except (requests.RequestException, ET.ParseError) as exc:
            log(f"  [warn] 구글뉴스 '{query}' 조회 실패: {exc}")
            continue
        log(f"  구글뉴스 '{query}': {len(items)}건")
        for item in items[:10]:
            title = item["title"]
            # "헤드라인 - 언론사" 형태에서 언론사 이름을 떼어낸다
            headline = re.sub(r"\s+-\s+[^-]+$", "", title).strip() or title
            summary = item["description"] or ""
            if len(summary) < 60:
                continue                      # 본문 요약이 없으면 대본 재료가 안 된다
            if NEWS_POLICY_PATTERN.search(headline):
                continue                      # 정책·통계·행정 기사는 소재가 아니다
            if not NEWS_STORY_PATTERN.search(headline + " " + summary):
                continue
            pool.append({
                "source": "news",
                "source_title": headline,
                "topic": headline,
                "source_url": item["link"],
                "summary": summary,
                "score": 1.0,
            })
    return pool


# ---------------------------------------------------------------- Reddit
def _reddit_headers():
    return {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*"}


def fetch_reddit(session, log=print):
    pool = []
    for sub in REDDIT_SUBS:
        data = None
        for url in (f"https://www.reddit.com/r/{sub}/top.json?t=week&limit=25",
                    f"https://rss.reddit.com/r/{sub}/top/.rss?t=week"):
            try:
                resp = session.get(url, headers=_reddit_headers(), timeout=TIMEOUT)
                if resp.status_code != 200:
                    continue
                if url.endswith(".json"):
                    data = resp.json().get("data", {}).get("children", [])
                    items = []
                    for child in data:
                        d = child.get("data", {})
                        if d.get("stickied") or d.get("over_18"):
                            continue
                        title = _clean(d.get("title"))
                        if not title or len(title) < 12:
                            continue
                        items.append({
                            "title": title,
                            "link": "https://www.reddit.com" + d.get("permalink", ""),
                            "text": _clean(d.get("selftext"), 600),
                            "score": int(d.get("score") or 0),
                            "comments": int(d.get("num_comments") or 0),
                        })
                    data = items
                else:
                    root = ET.fromstring(resp.content)
                    ns = {"a": "http://www.w3.org/2005/Atom"}
                    items = []
                    for node in root.findall("a:entry", ns):
                        title = _clean(node.findtext("a:title", namespaces=ns))
                        link = ""
                        for link_node in node.findall("a:link", ns):
                            link = link_node.get("href") or ""
                        if title and len(title) >= 12:
                            items.append({"title": title, "link": link, "text": "",
                                          "score": 0, "comments": 0})
                    data = items
            except (requests.RequestException, ValueError, ET.ParseError):
                data = None
            if data:
                break
        if not data:
            log(f"  [warn] 레딧 r/{sub} 접근 차단/실패 — 건너뜀")
            continue
        log(f"  레딧 r/{sub}: {len(data)}건")
        for item in data[:8]:
            pool.append({
                "source": "reddit",
                "source_title": item["title"],
                "topic": item["title"],
                "source_url": item["link"],
                "summary": item.get("text") or item["title"],
                "score": float(item.get("score", 0)) + 2 * float(item.get("comments", 0)),
                "subreddit": sub,
            })
    return pool


# ---------------------------------------------------------------- 선택
SOURCE_WEIGHT = {"wikipedia": 1.0, "reddit": 0.85, "news": 0.55,
                 "backup": 0.6, "backup_recycled": 0.4}


def _normalize_scores(candidates):
    """소스마다 점수 단위가 달라서, 소스 안에서 0~1 로 정규화한 뒤 가중치를 곱한다."""
    groups = {}
    for cand in candidates:
        groups.setdefault(cand.get("source"), []).append(cand)
    for source, group in groups.items():
        top = max((c.get("score") or 0.0) for c in group) or 1.0
        weight = SOURCE_WEIGHT.get(source, 0.6)
        for cand in group:
            cand["rank_score"] = weight * (0.35 + 0.65 * ((cand.get("score") or 0.0) / top))
    return candidates


def collect_candidates(allow_network=True, log=print):
    """모든 소스에서 후보를 모아 점수순으로 돌려준다 (중복 제거 전)."""
    candidates = []
    if allow_network:
        session = _session()
        log("step 1: 공개 피드 수집")
        for fetcher in (fetch_wikipedia_cases, fetch_google_news, fetch_reddit):
            try:
                if fetcher is fetch_wikipedia_cases:
                    candidates.extend(fetcher(session, random.Random(), log=log))
                else:
                    candidates.extend(fetcher(session, log=log))
            except Exception as exc:  # 한 소스가 터져도 나머지로 계속 간다
                log(f"  [warn] {fetcher.__name__} 실패: {exc}")
    return _normalize_scores(candidates)


def _backup_candidates():
    pool = []
    for item in BACKUP_TOPICS:
        pool.append({
            "source": "backup",
            "source_title": item["source_title"],
            "topic": item["source_title"],
            "source_url": item["source_url"],
            "summary": item["summary"],
            "score": 1.0,
        })
    return _normalize_scores(pool)


def _pick(candidates, rng):
    """상위 5건 안에서 점수 비례로 뽑는다 (매번 같은 소재가 나오지 않게)."""
    top = candidates[:5]
    weights = [max(c.get("rank_score", 0.1), 0.01) for c in top]
    return rng.choices(top, weights=weights, k=1)[0]


def pick_topic(history_path=HISTORY_PATH, allow_network=True, use_history=True,
               rng=None, log=print):
    """소재 1건을 골라 {topic, source_title, source_url, summary, ...} 로 돌려준다."""
    rng = rng or random.Random()
    history = load_history(history_path) if use_history else {"used": []}

    candidates = collect_candidates(allow_network=allow_network, log=log)
    candidates = [c for c in candidates if c.get("topic") and c.get("source_url")]
    candidates.sort(key=lambda c: c.get("rank_score", 0), reverse=True)

    if use_history:
        fresh = [c for c in candidates if not is_used(c, history)]
    else:
        fresh = candidates
    log(f"  수집 후보 {len(candidates)}건 / 미사용 {len(fresh)}건")

    if fresh:
        chosen = _pick(fresh, rng)
    else:
        log("  [fallback] 백업 풀에서 고릅니다")
        backup = _backup_candidates()
        unused = [c for c in backup if not use_history or not is_used(c, history)]
        if unused:
            chosen = _pick(unused, rng)
        else:
            # 백업까지 다 쓴 경우 — 가장 오래전에 쓴 소재를 재활용한다
            used_urls = {u.get("source_url"): u.get("used_at") or "" for u in history.get("used", [])}
            backup.sort(key=lambda c: used_urls.get(c["source_url"], ""))
            chosen = backup[0]
            chosen = dict(chosen, source="backup_recycled")
            log("  [fallback] 백업 풀도 모두 사용됨 — 가장 오래된 소재를 재활용합니다")

    result = {
        "topic": chosen["topic"],
        "source_title": chosen["source_title"],
        "source_url": chosen["source_url"],
        "summary": chosen.get("summary", ""),
        "source": chosen.get("source", "unknown"),
        "score": round(float(chosen.get("score", 0.0)), 1),
        "picked_at": _now_kst(),
    }
    if chosen.get("description"):
        result["source_description"] = chosen["description"]
    log(f"  선택: {result['source_title']} ({result['source']})")
    return result


# ---------------------------------------------------------------- CLI
def main(argv=None):
    parser = argparse.ArgumentParser(description="50초 다큐 숏츠용 미스터리 실화 소재 서칭")
    parser.add_argument("--history", default=HISTORY_PATH, help="history.json 경로")
    parser.add_argument("--offline", action="store_true", help="네트워크 없이 백업 풀에서만 고르기")
    parser.add_argument("--no-history", action="store_true", help="중복 검사 없이 (테스트용)")
    parser.add_argument("--top", type=int, default=0, help="선택 대신 상위 N건 후보만 출력")
    parser.add_argument("--seed", type=int, default=None, help="난수 시드 (재현용)")
    parser.add_argument("--json", action="store_true", help="결과를 JSON 한 줄로 출력 (기본)")
    args = parser.parse_args(argv)

    rng = random.Random(args.seed)
    if args.top:
        candidates = collect_candidates(allow_network=not args.offline)
        if not candidates:
            candidates = _backup_candidates()
        candidates.sort(key=lambda c: c.get("rank_score", 0), reverse=True)
        for idx, cand in enumerate(candidates[: args.top], 1):
            print(f"{idx}. [{cand['source']}] {cand['source_title']} "
                  f"(score {cand.get('score', 0):.0f}) {cand['source_url']}")
        return 0

    topic = pick_topic(history_path=args.history, allow_network=not args.offline,
                       use_history=not args.no_history, rng=rng)
    print(json.dumps(topic, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
