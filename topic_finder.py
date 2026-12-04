#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1단계 — 다큐·미스터리 실화 소재 자동 서칭 (topic_finder.py)

외부 API 키 없이 **공개 피드만**으로 50초 다큐 숏츠에 쓸 소재 후보를 모으고,
`history.json`(이미 다룬 소재)과 대조해 아직 안 쓴 1건을 골라 돌려준다.

모으는 곳
  1) 위키백과 분류        미제 살인·미제 사망·설명 안 되는 실종·미해결 사건·미스터리
                          → 문서별 최근 조회수(Wikimedia Pageviews API)로 인기 순위를 매긴다
  2) 위키백과 검색 시드   '답이 있는' 반전 실화 — DNA 오염·오인 수사·거짓 자백·무죄 판결·
                          뒤늦게 해결된 사건·표류 생존·미스터리로 남았다가 밝혀진 사건.
                          미제만 긁으면 결말(반전)이 없어 50초 쇼츠의 마지막 한 줄을 못 만든다.
                          요약에 반전·대조 표지어가 있는 문서에 점수를 더한다(_twist_score).
  3) Google News RSS      미제사건·실종·미스터리·뒤늦게 해결된 사건 기사 (한국어/영어, 503이면 짧게 재시도)
  4) Reddit               r/UnresolvedMysteries, r/mystery, r/creepy, r/todayilearned
                          (클라우드 IP에서 403이 잦아 실패하면 조용히 건너뛴다)

소재 필터
  - 목록 항목 제목은 설명 맨 앞의 주인공 링크에서만 뽑는다 (지명·기차역 같은 링크로
    제목과 내용이 엇갈리는 것을 막는다)
  - 실종·변사·미제 같은 사건 신호가 없는 문서는 뺀다
  - 혁명가·정치인·군인 인물 문서, 나치·독재자와 엮인 민감 문서는 제외
  - 작가·배우·선수처럼 직업이 앞세워진 유명인 사망 문서는 감점
  - 한국어 문서가 있는 사건, 실종·미제 키워드가 강한 사건에 높은 가중치

대본 재료(source_detail)
  고른 1건에 대해서만 본문을 받아 온다 — 목록 문서의 두세 문장 요약만 넘기면
  숫자·증언·물증이 사라져 대본이 추상적인 말로 채워지기 때문
  - 위키: prop=extracts&explaintext 로 본문을 받아 도입부 + 사건 관련 문단을
    약 2,500자로 줄인다 (비면 REST summary 폴백)
  - 뉴스: 원문 기사 문단 → (비면) 헤드라인으로 찾은 위키 본문. 구글뉴스 링크는
    JS 리다이렉트라 원문 본문을 받을 수 없다
  - 레딧: 글 본문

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
# 구글뉴스 RSS 는 봇 UA 에 503 을 잘 돌려줘서 브라우저 UA 를 따로 쓴다
GNEWS_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
GNEWS_RETRIES = 2          # 503/타임아웃 대비 짧은 백오프 재시도 횟수
GNEWS_BACKOFF = 1.5        # 재시도 간격 기준 초 (1.5s → 3.0s)
TIMEOUT = 20
MAX_SUMMARY = 900          # 목록 문서에서 뽑는 요약 길이
MAX_PAGEVIEW_LOOKUPS = 16  # 조회수 조회 요청 수 제한

# 대본 프롬프트에 넘길 '본문 발췌' — 요약 두 문장만으로는 숫자·증언·물증이 다 사라진다
WIKI_DETAIL_CHARS = 2500   # 위키백과 본문 발췌 길이
NEWS_DETAIL_CHARS = 1800   # 기사 본문 발췌 길이
# 본문에서 사건 경위·의문점이 담긴 문단을 골라내는 신호
DETAIL_KEYWORDS = (
    "death", "died", "dead", "body", "remains", "corpse", "found", "police",
    "investigat", "detective", "wound", "injur", "evidence", "missing", "disappear",
    "vanished", "trial", "witness", "testif", "statement", "autopsy", "coroner",
    "gunshot", "stab", "poison", "strangl", "scene", "fingerprint", "dna",
    "suspicious", "theor", "alibi", "suspect", "identif", "unidentified",
    "unknown", "unexplained", "mystery", "note", "letter", "phone", "suitcase",
    "money", "clue", "search", "reward", "claimed", "contradict",
)

# 위키백과 '미제 사건' 목록 문서 — 사건마다 두세 문장 설명이 붙어 있다
WIKI_LIST_PAGES = [
    "List of unsolved murders (1900–1979)",
    "List of unsolved murders (1980–1999)",
    "List of unsolved murders (2000–present)",
    "List of unsolved deaths",
]

# '답이 있는' 반전 실화를 끌어오는 위키백과 검색 시드.
#   미제 사건만 모으면 결말이 없어서 50초 쇼츠의 엔딩(리프레이밍 한 줄)을 쓸 재료가 없다.
#   벤치마킹(철멍뭉·미로테일·파아아란생각)에서 30만~170만 회가 나온 편은 전부
#   '어긋난 두 사실 → 밝혀진 진상' 구조였다.
TWIST_SEED_QUERIES = [
    ("DNA contamination cotton swabs serial killer", "dna"),
    ("DNA found at many crime scenes contamination", "dna"),
    ("mistaken identity police investigation", "mistaken"),
    ("false confession murder case", "confession"),
    ("wrongful conviction DNA exoneration", "exonerated"),
    ("cold case solved decades later DNA", "solved"),
    ("survival stranded at sea", "survival"),
    ("medical mystery doctors could not explain", "medical"),
    ("unidentified body identified DNA genealogy", "identified"),
    ("mistaken death declaration found alive", "alive"),
    ("forensic science error case", "forensic"),
]
TWIST_SEED_HITS = 6        # 시드 하나당 살펴볼 검색 결과 수
TWIST_SUMMARY_LOOKUPS = 60  # 요약 조회(네트워크 1회/건) 총량 제한
TWIST_POOL_TARGET = 14     # 이만큼 후보가 모이면 남은 시드는 건너뛴다

# 검색으로 걸러야 하는 '개념 문서' — 사건이 아니라 용어 설명이라 대본 재료가 없다
WIKI_CONCEPT_TITLES = {
    "exoneration", "contaminated evidence", "touch dna", "miscarriage of justice",
    "false confession", "dna", "dna profiling", "forensic science", "evidence",
    "cold case", "missing person", "survival", "search and rescue", "identification",
    "wrongful conviction", "police misconduct", "eyewitness identification",
    "forensic identification", "investigation", "crime scene", "autopsy",
    "investigative genetic genealogy", "genetic genealogy", "serial killer",
}

# 반전이 '있다'는 표지 — 이 문서는 결말을 줄 수 있다
_TWIST_RESOLUTION = re.compile(
    r"turned out|it was later|later revealed|subsequent(?:ly)? (?:investigation|testing)|"
    r"investigators (?:concluded|determined|found)|was actually|were actually|in fact|"
    r"was found to be|were found to be|confessed|admitted to|\bsolved\b|\bcleared\b|exonerat|"
    r"acquitted|contaminat|traced (?:back )?to|identified (?:as|through)|\bmatched\b|mismatch|"
    r"mistaken|mistake|error|wrongly|falsely|fabricat|hoax|debunked|reversed|overturned|"
    r"never existed|no such|had never|did not exist|rescued?\b|found alive|\badrift\b|"
    r"stranded|washed ashore|\brecovered\b",
    re.IGNORECASE)
# 모순·대조 표지 — 두 사실이 부딪히는 문장
_TWIST_CONTRAST = re.compile(
    r"\bbut\b|however|although|despite|even though|until\b|only (?:connection|clue|link)|"
    r"could not explain|no trace|never (?:been )?(?:found|solved|caught|identified)|"
    r"at the same time|coincidence|contradict|inconsistent|discrepan|"
    r"believed to be|thought to be|presumed",
    re.IGNORECASE)
# 검색 시드 결과에서 '사건'인지 확인하는 최소 신호
_SEED_STORY_SIGNAL = re.compile(
    r"disappear|missing|murder|killed|death|died|body|remains|corpse|crime|robbery|"
    r"burglar|attacked|victim|suspect|convict|trial|prison|surviv|stranded|rescued|"
    r"hospital|patient|disease|diagnos|forensic|police|investigat|identified|unidentified",
    re.IGNORECASE)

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

# '(2025 film)', '(TV series)' 처럼 작품 동명이인 구분이 붙은 문서는 사건이 아니다
WIKI_WORK_PATTERN = re.compile(
    r"\((?:[^)]*\b)?(?:film|films|movie|movies|novel|book|song|album|ep|tv series|"
    r"television series|miniseries|video game|play|musical|documentary|band|magazine|"
    r"podcast|series)\b[^)]*\)\s*$",
    re.IGNORECASE,
)

GNEWS_QUERIES = [
    ("ko", "미제사건"),
    ("ko", "실종 미스터리 실화"),
    ("ko", "무죄 판결 DNA 재심"),
    ("en", "unsolved mystery case"),
    ("en", "cold case solved decades later"),
    ("en", "DNA error wrongful conviction"),
    ("en", "survived stranded rescued"),
]

# 구글뉴스에서 걸러 낼 것: 정책·통계·행정 기사
NEWS_POLICY_PATTERN = re.compile(
    r"검찰|공소청|국회|정부|예산|법안|통계|대책|정책|선거|경찰청|지침|개정|"
    r"증가|감소|적체|위원회|장관|"
    r"netflix|series|episode|podcast|streaming|documentary|trailer|season|"
    r"true story|inside the|what really happened|explained|tv show", re.IGNORECASE)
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
    if WIKI_WORK_PATTERN.search(title):
        return True
    return bool(WIKI_META_PATTERN.search(title))


def _entry_subject_link(item, text):
    """목록 항목에서 '사건의 주인공' 링크를 골라 (문서 경로, 제목) 으로 돌려준다.

    목록 항목은 보통 '이름 (나이) ...' 로 시작한다. 이름이 링크로 안 걸려 있고
    설명 중간의 지명(예: London, Ontario)만 링크돼 있으면 주인공이 아니므로
    None 을 돌려 그 항목을 버린다 (제목과 내용이 다른 소재가 되지 않게).
    """
    links = re.findall(r'<a href="/wiki/([^"#]+)"[^>]*?>(.*?)</a>', item, re.S)
    if not links:
        return None
    # 목록 항목은 '이름 (나이) ...' 로 시작한다. 지명으로 시작하면(쿡 카운티 등)
    # 주인공 링크가 없어 제목이 지명이 되어 버리므로 버린다.
    if not re.match(r"^.{3,60}?\s*\(\s*\d{1,3}", text):
        return None
    lead = re.match(r"^[^,(]{3,70}", text)
    subject = lead.group(0).strip() if lead else ""
    best = None
    for href, anchor in links:
        name = _clean(anchor)
        if not name or len(name) < 4:
            continue
        pos = text.find(name)
        if pos < 0:
            continue
        if pos <= 5 and len(name) >= max(4, 0.5 * len(subject)):
            return href, name
        if subject.startswith(name) and len(name) >= max(4, 0.6 * len(subject)):
            if not best or len(name) > len(best[1]):
                best = (href, name)
    return best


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
        link = _entry_subject_link(item, text)
        if not link:
            continue
        href, title = link
        if _wiki_meta(title):
            continue
        if _mystery_flavor(text) < 0.25:
            continue
        if not _CRIME_SIGNAL.search(text[:300]):
            # 실종·살해·변사 같은 사건 신호가 없으면 '인물 사망 사건'이라 소재로 안 쓴다
            continue
        if not _ad_safe(text):
            continue
        entries.append({
            "title": title,
            # "X (missing person)" 처럼 붙은 동명이인 구분 괄호는 화면·제목에서 뗀다
            "display": re.sub(r"\s*\([^)]*\)$", "", title).strip() or title,
            "url": "https://en.wikipedia.org/wiki/" + href,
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


# ---------------------------------------------------------------- 본문 발췌
#  요약(목록 문서의 두세 문장)만 프롬프트에 넣으면 고유명사·숫자·증언이 사라져
#  대본이 '의문점이 많다' 같은 추상적인 말로 채워진다. 그래서 고른 소재 하나에
#  대해서만 본문을 받아 와 source_detail 로 넘긴다 (요청 1~2회).
def _trim_sentences(text, limit):
    """limit 자 근처에서 문장 경계로 자른다 (문장 중간에서 끊기지 않게)."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    best = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "), cut.rfind(".\" "))
    if best >= int(limit * 0.55):
        return cut[:best + 1].strip()
    space = cut.rfind(" ")
    return (cut[:space] if space > 0 else cut).strip() + " ..."


def _condense_wiki(text, limit=WIKI_DETAIL_CHARS):
    """위키 본문 전체에서 도입부 + 사건 관련 문단을 골라 limit 자로 줄인다.

    앞부분만 자르면 'early life'만 남고 정작 사망·수사·의문점이 빠지므로,
    사건 키워드가 많은 문단을 점수순으로 뽑은 뒤 문서 순서로 다시 붙인다.
    """
    paras = []
    for raw in str(text or "").split("\n"):
        line = re.sub(r"\s+", " ", raw).strip()
        if not line or line.startswith("=="):      # 섹션 제목 줄은 뺀다
            continue
        paras.append(line)
    if not paras:
        return ""

    parts = []
    used = 0
    for para in paras[:2]:                           # 도입부 1~2문단
        piece = _trim_sentences(para, max(320, limit // 3))
        if piece:
            parts.append(piece)
            used += len(piece)

    scored = []
    for idx, para in enumerate(paras[2:]):
        low = para.lower()
        hits = sum(low.count(key) for key in DETAIL_KEYWORDS)
        if hits:
            scored.append((hits, idx, para))
    scored.sort(key=lambda item: (-item[0], item[1]))

    picked = []
    for _hits, idx, para in scored:
        if used >= limit - 120:
            break
        piece = _trim_sentences(para, min(limit - used, 650))
        if len(piece) < 80:
            continue
        picked.append((idx, piece))
        used += len(piece)
    picked.sort()                                    # 이야기 흐름대로 되돌린다
    parts.extend(piece for _idx, piece in picked)
    return "\n".join(parts).strip()[: limit + 200]


def _wiki_extract_text(session, title, limit=WIKI_DETAIL_CHARS):
    """영문 위키백과 문서 본문(사건 경위·수사·의문점)을 발췌한다."""
    params = {"action": "query", "prop": "extracts", "explaintext": "1",
              "titles": title, "format": "json", "formatversion": "2",
              "redirects": "1"}
    try:
        resp = session.get("https://en.wikipedia.org/w/api.php", params=params, timeout=TIMEOUT)
        resp.raise_for_status()
        pages = resp.json().get("query", {}).get("pages", [])
    except (requests.RequestException, ValueError):
        return ""
    for page in pages:
        full = (page.get("extract") or "").strip()
        if full and not page.get("missing"):
            return _condense_wiki(full, limit)
    return ""


def _wiki_rest_summary(session, title):
    """REST summary 폴백 — extracts 가 비었을 때 두세 문장이라도 받아 온다."""
    article = requests.utils.quote(title.replace(" ", "_"), safe="")
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{article}"
    try:
        resp = session.get(url, timeout=TIMEOUT)
        if resp.status_code != 200:
            return ""
        data = resp.json()
        return (data.get("extract") or "").strip()
    except (requests.RequestException, ValueError):
        return ""


def _wiki_search_body(session, headline, limit=WIKI_DETAIL_CHARS):
    """뉴스 헤드라인으로 위키 문서를 찾아 본문을 가져온다 (제목이 겹칠 때만).

    구글뉴스 링크는 원문으로 리다이렉트되지 않아 기사 본문을 못 받는다. 대신
    헤드라인에 문서 제목의 핵심 단어가 거의 다 들어 있을 때만 그 문서를 쓴다
    (엉뚱한 사건 facts 가 섞이지 않게).
    """
    params = {"action": "query", "list": "search", "srsearch": headline,
              "srlimit": "3", "format": "json", "formatversion": "2"}
    try:
        resp = session.get("https://en.wikipedia.org/w/api.php", params=params, timeout=TIMEOUT)
        resp.raise_for_status()
        hits = resp.json().get("query", {}).get("search", [])
    except (requests.RequestException, ValueError):
        return ""
    head = set(_tokens(headline))
    for hit in hits:
        title = hit.get("title") or ""
        if not title or title.lower().startswith("list of"):
            continue
        words = [w for w in _tokens(title) if len(w) > 3]
        if not words:
            continue
        matched = [w for w in words if w in head or any(w in h for h in head)]
        if len(matched) < max(2, int(len(words) * 0.6)):
            continue
        body = _wiki_extract_text(session, title, limit)
        if body:
            return body
    return ""


def _article_text(session, url, limit=NEWS_DETAIL_CHARS):
    """기사 원문에서 문단을 뽑아 발췌한다 (실패하면 빈 문자열)."""
    host = re.sub(r"^https?://", "", str(url or "")).split("/")[0].lower()
    if not host or host.endswith("news.google.com"):
        return ""                                    # 구글뉴스 링크는 JS 리다이렉트라 본문이 없다
    try:
        resp = session.get(url, headers={"User-Agent": GNEWS_USER_AGENT}, timeout=TIMEOUT)
        if resp.status_code != 200 or "html" not in (resp.headers.get("Content-Type") or "").lower():
            return ""
        html = resp.text
    except requests.RequestException:
        return ""
    html = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|aside)[^>]*>.*?</\1>", " ", html)
    paras = []
    for block in re.findall(r"(?is)<p[^>]*>(.*?)</p>", html):
        text = unescape(re.sub(r"<[^>]+>", " ", block))
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) >= 60:
            paras.append(text)
    if not paras:
        return ""
    return _trim_sentences(" ".join(paras), limit)


def _wiki_title_from_url(url):
    """문서 URL 에서 실제 문서 제목을 꺼낸다.

    목록 항목 제목이 동명이인 문서를 가리키는 경우가 있다 ("Lolita" 목록 항목 →
    실제 사건 문서는 Lolita_(Italian_singer)). 제목만으로 본문을 받으면 엉뚱한
    문서(소설 Lolita)를 가져와 사실이 섞이므로 URL 쪽 제목을 우선한다.
    """
    match = re.search(r"/wiki/([^?#]+)", str(url or ""))
    if not match:
        return ""
    return requests.utils.unquote(match.group(1)).replace("_", " ").strip()


def attach_source_detail(candidate, allow_network=True, log=print):
    """고른 소재 하나의 본문 발췌를 붙여 돌려준다 (실패해도 빈 문자열).

    위키: extracts 본문 → (비면) REST summary
    뉴스: 원문 기사 문단 → (비면) 헤드라인으로 찾은 위키 본문
    레딧: 글 본문(selftext)
    """
    if not allow_network or not candidate:
        return ""
    source = candidate.get("source") or ""
    url = candidate.get("source_url") or ""
    title = candidate.get("source_title") or ""
    summary = candidate.get("summary") or ""
    session = _session()
    detail = ""
    try:
        if "wikipedia.org" in url:
            title = _wiki_title_from_url(url) or title
            detail = _wiki_extract_text(session, title)
            if not detail:
                detail = _wiki_rest_summary(session, title)
        elif source == "news":
            detail = _article_text(session, url)
            if not detail:
                detail = _wiki_search_body(session, title)
        elif source == "reddit":
            detail = summary
    except Exception as exc:                          # 본문은 보강일 뿐, 실패해도 대본은 만든다
        log(f"  [warn] 본문 발췌 실패: {exc}")
        detail = ""
    if detail and len(detail) > WIKI_DETAIL_CHARS + 200:
        detail = detail[: WIKI_DETAIL_CHARS + 200]
    return detail.strip()


def topic_info_for(title, allow_network=True, log=print):
    """직접 지정한 소재의 위키 본문까지 붙여 돌려준다 (수동 지정 실행용).

    본문을 못 받으면 빈 문자열을 돌려준다 — 원문 없이 대본을 쓰면 사실을 지어내기 때문이다.
    """
    title = str(title or "").strip()
    if not title:
        return {}
    url = "https://en.wikipedia.org/wiki/" + requests.utils.quote(title.replace(" ", "_"), safe="")
    candidate = {
        "topic": title,
        "source_title": title,
        "source_url": url,
        "summary": "",
        "source": "manual",
    }
    detail = attach_source_detail(candidate, allow_network=allow_network, log=log)
    info = dict(candidate, picked_at=_now_kst())
    if detail:
        info["source_detail"] = detail
        info["wiki_text_2500"] = detail[:2500]
        log(f"  본문 발췌: {len(detail)}자")
    else:
        log("  [warn] 본문 발췌 없음 — 원문 없는 지정 소재입니다")
    return info


# 미스터리 다큐에 어울리는 표현 / 어울리지 않는 표현
_MYSTERY_WORDS = re.compile(
    r"disappear|vanished|no trace|never found|unsolved|unexplained|unidentified|"
    r"mystery|mysterious|unknown|missing|bizarre|strange|no one knows|never identified|"
    r"cold case|never solved|never caught|went missing|missing since|",
    re.IGNORECASE)
# 사건성 표현 (미스터리 키워드보다 약하게 가산)
_CASE_WORDS = re.compile(
    r"murder|killed|homicide|body|remains|corpse|decedent|suspect|abduct|kidnap|"
    r"found dead|assault|attack|stabbed|shot|beaten|strangled",
    re.IGNORECASE)
_NEVER_SOLVED = re.compile(
    r"unsolved|unexplained|cold case|never (?:been )?(?:solved|found|caught|captured|identified)",
    re.IGNORECASE)
_POLITICS_WORDS = re.compile(
    r"politician|minister|president|member of parliament|senator|governor|"
    r"pharaoh|mummy|BCE|ancient|archaeolog|skeleton|remains of|"
    r"activist|singer|musician|rapper|actor|actress|comedian|athlete|footballer|"
    r"novelist|writer|author|poet|model|socialite|businessman|billionaire|royal",
    re.IGNORECASE)
# 나치·독재자 등 역사적 민감 인물과 엮인 문서는 광고·시청자 리스크가 커서 뺀다
_SENSITIVE_SUBJECT = re.compile(
    r"hitler|nazi|gestapo|holocaust|stalin|mussolini|pol pot|mao zedong|"
    r"kim jong|saddam hussein|gaddafi|qaddafi|khomeini|ayatollah|fatwa|rushdie|"
    r"war criminal|ustaše|ustase|chetnik|ss officer|putin|kremlin|ukrain|zelensky|dugin",
    re.IGNORECASE)
# 테러리스트·극단주의 인물/조직 — 요약 어느 위치에 나와도 소재에서 뺀다
# (아부 니달처럼 'was a Palestinian militant'가 첫 문장에 있어도, 조직명이 뒤에 있어도 걸러낸다)
_TERROR_SUBJECT = re.compile(
    r"\bterroris\w*|\bmilitant\w*|\bjihad\w*|\bextremis\w*|\bfundamentalis\w*|"
    r"\bfedayeen\b|\bsuicide bomb\w*|\bguerrilla\b|\bguerilla\b|\bparamilitar\w*|"
    r"\binsurgen\w*|"
    r"\babu nidal\b|\bal[- ]?qaeda\b|\bislamic state\b|\bisis\b|\bhamas\b|"
    r"\bhezbollah\b|\bhizbollah\b|\btaliban\b|\bboko haram\b|\bal[- ]?shabaab\b|"
    r"\blashkar\b|\bjaish\b|\bkilluk\b|\bpkk\b|\beta\b|\bfarc\b",
    re.IGNORECASE)
# 고대사·미라·유골 문서는 '실화 미스터리' 소재가 아니다
_ANCIENT_SUBJECT = re.compile(
    r"\b(?:BCE|BC|ancient|pharaoh|dynasty|archaeolog\w*|mummy|bog bod\w*|skeleton)\b",
    re.IGNORECASE)
# 사건성 신호 — 이게 없으면 '왜 죽었나'만 다룬 인물 사망 문서다
_CRIME_SIGNAL = re.compile(
    r"disappear|vanished|went missing|missing person|missing since|no trace|"
    r"unidentified|never found|murder|homicide|killed|assassinat|body|remains|"
    r"corpse|decedent|abduct|kidnap|found dead|shot|stabbed|beaten|strangled",
    re.IGNORECASE)
# 어린이·청소년 피해 사건은 광고 게재에 불리해 소재로 쓰지 않는다
_CHILD_VICTIM = re.compile(
    r"\b(?:child|children|boy|girl|teen|teenager|toddler|infant|baby|schoolboy|"
    r"schoolgirl|minor|\d{1,2}[- ]year[- ]old|aged \d{1,2}|"
    r"(?:five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen)[- ]year[- ]old)\b",
    re.IGNORECASE)
# 목록형·둘러보기 기사는 사건 하나를 다루지 않아 대본 재료가 안 된다
_NEWS_LISTICLE = re.compile(
    r"^\s*\d{1,3}\s|"
    r"\b\d{1,3}\s+(?:of\s+the\s+)?(?:most|strangest|creepiest|baffling|terrifying|famous|"
    r"notorious|chilling|scariest|haunting|unsettling|disturbing|shocking)\b|"
    r"^(?:top|best)\s+\d+|\btrivia\b|\bquiz\b|"
    r"unsolved mysteries.{0,40}(?:netflix|episode|season|series|vol\.)",
    re.IGNORECASE)


def _news_ad_safe(title, summary):
    """뉴스 기사용 안전 필터 — 민감·어린이 피해·목록형 기사를 걸러 낸다."""
    text = f"{title} {summary}"
    if _NEWS_LISTICLE.search(title):
        return False
    if not _ad_safe(text):
        return False
    # 요약 앞부분만 보면 뒤에 나오는 민감 인물·조직을 놓친다 — 요약 전체를 검사
    if _SENSITIVE_SUBJECT.search(text):
        return False
    if _TERROR_SUBJECT.search(text):
        return False
    if _CHILD_VICTIM.search(text[:300]) and _CRIME_SIGNAL.search(text[:300]):
        return False
    return True

# 혁명·전쟁·정치 인물 문서 판별 — 'Pancho Villa (45) was a Mexican revolutionary
# general ...' 처럼 인물 소개에 직업·계급이 붙으면 채널 톤(한국어 미스터리)과 결이 다르다
_FIGURE_ROLE = re.compile(
    r"\b(?:revolutionar(?:y|ies)|revolution|general|colonel|lieutenant|commander|"
    r"admiral|brigadier|marshal|warlord|military|army|navy|air force|soldier|"
    r"guerrilla|guerilla|rebel|insurgent|paramilitar|militia|militant|"
    r"terrorist|terrorism|jihadist|jihadi|extremist|fundamentalist|fedayeen|"
    r"suicide bomber|\bhijacker\b|"
    r"politician|statesman|president|prime minister|foreign minister|defence minister|"
    r"senator|congressman|congresswoman|member of parliament|mp|governor|mayor|"
    r"diplomat|ambassador|monarch|king|queen|emperor|empress|prince|princess|"
    r"sultan|shah|tsar|dictator|pharaoh|police chief|police commissioner|" 
    r"chief of police|campaign manager|political theorist|political commentator|propagandist|"
    r"activist|nationalist|communist|socialist|fascist|"
    r"independence|freedom fighter|party leader|spy|staffer|campaign aide|aide to)\b",
    re.IGNORECASE)


# 직업·작위가 붙은 '유명인 사망' 문서 — 사건 자체보다 인물이 앞서 채널 톤과 멀어진다
_NOTABLE_PERSON = re.compile(
    r"\b(?:author|writer|novelist|poet|playwright|journalist|columnist|"
    r"actor|actress|singer|musician|rapper|composer|conductor|painter|artist|"
    r"sculptor|photographer|filmmaker|director|producer|"
    r"athlete|footballer|cricketer|boxer|cyclist|racing driver|player|coach|"
    r"champion|chess|sportsperson|wrestler|swimmer|jockey|goalkeeper|midfielder|striker|"
    r"mathematician|philosopher|scientist|professor|physicist|chemist|biologist|"
    r"translator|scholar|historian|explorer|archaeologist|"
    r"economist|lawyer|judge|businessman|businesswoman|billionaire|ceo|"
    r"socialite|model|royal|heiress|celebrity|aristocrat|noble)\b",
    re.IGNORECASE)


def _figure_penalty(title, text):
    """인물 문서 감점 계수.

    정치·군사·혁명 인물이 소개 문장에 나오면 0.0(제외),
    작가·배우·선수처럼 직업이 앞세워진 유명인 사망 문서는 0.45(감점),
    본문 뒤쪽에만 역할어가 스치면 0.45, 아니면 1.0.
    """
    full_text = f"{title or ''} {text or ''}".strip()
    head = full_text[:240]
    # 민감 인물·테러·극단주의는 요약 뒷부분에만 나와도 제외한다
    if _SENSITIVE_SUBJECT.search(full_text):
        return 0.0
    if _TERROR_SUBJECT.search(full_text[:1500]):
        return 0.0
    if _ANCIENT_SUBJECT.search(head):
        return 0.0
    if _FIGURE_ROLE.search(head):
        return 0.0
    if _NOTABLE_PERSON.search(head):
        return 0.45
    if _FIGURE_ROLE.search((text or "")[240:700]):
        return 0.45
    return 1.0


# 수익화(광고 게재)에 불리한 소재는 건너뛴다 — 성폭력·훼손 묘사, 어린이 피해자
_AD_UNSAFE = re.compile(
    r"rape|raped|sexual|prostitut|dismember|mutilat|molest|torture|child porn|"
    r"brothel|sex work|pimp|slavery|trafficking|"
    r"porn|adult video|av actress|stripper|erotic|sex industry|adult film",
    re.IGNORECASE)


def _ad_safe(text):
    if _AD_UNSAFE.search(text[:700]):
        return False
    age = re.search(r"\((\d{1,2})\)", text[:120])   # "JonBenét Ramsey (6), ..."
    if age and int(age.group(1)) < 16:
        return False
    return True


def _twist_score(text):
    """0.0~1.0 — 이 문서가 '어긋난 두 사실 → 밝혀진 진상' 구조인지.

    50초 쇼츠는 마지막 한 줄에 반전(리프레이밍)을 놓아야 하는데, 미제 사건만 모으면
    결말이 없어 '아직 풀리지 않았다'로 끝나게 된다. 요약에 해결·오인·오염 표지어가
    있고 동시에 대조 표지어가 있으면 높게 준다.
    """
    text = str(text or "")[:900]
    if not text:
        return 0.0
    resolution = len(_TWIST_RESOLUTION.findall(text))
    contrast = len(_TWIST_CONTRAST.findall(text))
    mystery = len(_MYSTERY_WORDS.findall(text))
    score = (0.42 * min(resolution, 4)
             + 0.2 * min(contrast, 4)
             + 0.08 * min(mystery, 3)) / 2.2
    # 해결 표지도 대조 표지도 없으면 '그냥 사건'이다
    if resolution == 0 and contrast == 0:
        return 0.0
    return round(max(0.0, min(1.0, score)), 3)


def _mystery_flavor(text):
    """0.0~1.0 — 사건 설명이 '미스터리 다큐'에 얼마나 어울리는지.

    인물 소개 문장(앞부분)에서 실종·변사·미제 표현을 무겁게, 살인·시신 같은
    사건성 단어를 가볍게 본다. 유명인 사망처럼 '왜 죽었나'만 다른 문서는 낮게 나온다.
    """
    head = (text or "")[:260]
    strong = len(_MYSTERY_WORDS.findall(head))                       # 실종·신원미상·흔적없음
    unsolved = len(_NEVER_SOLVED.findall(head))                      # 미제·미해결
    case = len(_CASE_WORDS.findall(head))                            # 살인·시신·피해
    flavor = (1.0 * strong + 0.6 * unsolved + 0.2 * case) / 3.0
    if _POLITICS_WORDS.search(head):
        flavor -= 0.25
    return max(0.0, min(1.0, flavor))


def _wiki_search_titles(session, query, limit=TWIST_SEED_HITS):
    """위키백과 전문 검색으로 문서 제목을 찾는다 (목록 문서에 없는 반전 실화용)."""
    params = {"action": "query", "list": "search", "srsearch": query,
              "srlimit": str(limit), "srnamespace": "0", "format": "json",
              "formatversion": "2"}
    try:
        resp = session.get("https://en.wikipedia.org/w/api.php", params=params, timeout=TIMEOUT)
        resp.raise_for_status()
        hits = resp.json().get("query", {}).get("search", [])
    except (requests.RequestException, ValueError):
        return []
    return [h.get("title") for h in hits if h.get("title")]


def fetch_wikipedia_twist_cases(session, log=print):
    """검색 시드로 '답이 있는' 반전 실화 후보를 모은다.

    검색 결과 → REST 요약(2~3문장) → 안전·인물 필터 → 반전 점수(_twist_score).
    요약만 보고 거르므로 요청 수가 적고, 고른 1건만 본문을 받아 온다.
    """
    pool = []
    seen = set()
    lookups = 0
    for query, tag in TWIST_SEED_QUERIES:
        if lookups >= TWIST_SUMMARY_LOOKUPS or len(pool) >= TWIST_POOL_TARGET:
            break
        titles = _wiki_search_titles(session, query)
        if not titles:
            log(f"  [warn] 위키 검색 '{query}' 결과 없음 — 건너뜀")
            continue
        kept = 0
        for title in titles:
            if lookups >= TWIST_SUMMARY_LOOKUPS:
                break
            key = _norm(title)
            if not key or key in seen:
                continue
            seen.add(key)
            if _wiki_meta(title) or title.strip().lower() in WIKI_CONCEPT_TITLES:
                continue
            summary = _clean(_wiki_rest_summary(session, title), MAX_SUMMARY)
            lookups += 1
            if len(summary) < 120:
                continue
            # 사건 문서는 본문에 연도가 있다 — 개념·인물 소개 문서를 이걸로 걸러 낸다
            if not re.search(r"\b(18|19|20)\d{2}\b", summary):
                continue
            if not _SEED_STORY_SIGNAL.search(summary):
                continue
            if not _ad_safe(summary) or _figure_penalty(title, summary) <= 0:
                continue
            # 어린이·청소년 피해 사건은 광고 게재에 불리해 소재로 쓰지 않는다
            if _CHILD_VICTIM.search(summary[:300]) and _CRIME_SIGNAL.search(summary[:300]):
                continue
            twist = _twist_score(summary)
            flavor = _mystery_flavor(summary)
            # '밝혀진 진상'이 있는 문서만 받는다 — 결말 없는 미제는 엔딩을 못 쓴다
            if not _TWIST_RESOLUTION.search(summary):
                continue
            # 반전도 미스터리 결도 없으면 '그냥 사건 소개'라 대본 재료가 안 된다
            if twist < 0.2 and flavor < 0.45:
                continue
            pool.append({
                "source": "wikipedia_twist",
                "source_title": title,
                "topic": re.sub(r"\s*\([^)]*\)$", "", title).strip() or title,
                "source_url": "https://en.wikipedia.org/wiki/"
                              + requests.utils.quote(title.replace(" ", "_"), safe=""),
                "summary": summary,
                "flavor": flavor,
                "twist": twist,
                "seed": tag,
                "score": (0.35 + 1.5 * flavor + 1.8 * twist),
            })
            kept += 1
        log(f"  위키 검색 '{query}': 후보 {kept}건")
    if not pool:
        return []

    pool.sort(key=lambda c: c["score"], reverse=True)
    ranked = pool[:MAX_PAGEVIEW_LOOKUPS]
    for candidate in ranked:
        views = _wiki_pageviews(session, candidate["source_title"])
        candidate["views"] = views
        base = max(math.log10(1 + (views or 0)), 1.0)
        # 관심도(조회수) × 반전 적합도. 반전이 뚜렷한 사건을 미제보다 위로 올린다.
        candidate["score"] = (0.35 + 1.5 * candidate["flavor"] + 1.8 * candidate["twist"]) * base
        time.sleep(0.05)
    return ranked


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

    sample = rng.sample(entries, min(48, len(entries)))
    ko_map = _wiki_ko_titles(session, [e["title"] for e in sample])
    if ko_map:
        log(f"  한국어 문서가 있는 사건: {len(ko_map)}건")

    pool = []
    skipped = 0
    for entry in sample:
        ko_title = ko_map.get(entry["title"])
        if not _ad_safe(entry["text"]):
            # 성폭력·성인 산업·어린이 피해 문서는 광고 게재에 불리해 소재에서 뺀다
            log(f"  [제외] 광고 부적합 소재: {entry.get('display') or entry['title']}")
            skipped += 1
            continue
        figure = _figure_penalty(entry["title"], entry["text"])
        if figure <= 0:
            # 혁명가·정치인·군인 암살 같은 인물 문서는 채널 톤과 달라 제외
            log(f"  [제외] 정치·군사 인물 문서: {entry.get('display') or entry['title']}")
            skipped += 1
            continue
        pool.append({
            "source": "wikipedia",
            "source_title": entry["title"],
            "topic": ko_title or entry.get("display") or entry["title"],
            "source_url": entry["url"],
            "summary": entry["text"],
            "flavor": _mystery_flavor(entry["text"]),
            "twist": _twist_score(entry["text"]),
            "has_ko": bool(ko_title),
            "figure": figure,
            "score": 0.0,
        })
    if skipped:
        log(f"  인물 문서로 제외한 후보: {skipped}건")
    if not pool:
        return []

    # 한국어 문서가 있는 사건과 미스터리 결이 강한 사건을 먼저 추린 뒤 조회수를 본다
    pool.sort(key=lambda c: (c["has_ko"], c["flavor"]), reverse=True)
    ranked = pool[:MAX_PAGEVIEW_LOOKUPS]
    for candidate in ranked:
        views = _wiki_pageviews(session, candidate["source_title"])
        candidate["views"] = views
        base = max(math.log10(1 + (views or 0)), 1.0)     # 1 ~ 5 안팎
        # 조회수(관심도) × 미스터리 적합도 × 한국어 문서 가중치.
        # 한국어 문서가 있으면 한국 시청자가 바로 알아듣는 소재라 크게 올린다.
        candidate["score"] = (0.15 + 1.7 * candidate["flavor"]
                              + 0.9 * candidate.get("twist", 0.0)) * base \
            * (2.0 if candidate["has_ko"] else 0.6) * candidate["figure"]
        time.sleep(0.05)
    return ranked


# ---------------------------------------------------------------- Google News
def _is_ko(lang):
    return str(lang).lower().startswith("ko")


def _gnews_items(session, query, lang, log=print):
    """구글뉴스 RSS 한 쿼리. 503·타임아웃이면 짧게 쉬었다가 1~2회 더 시도한다."""
    hl = "ko" if _is_ko(lang) else "en-US"
    gl = "KR" if _is_ko(lang) else "US"
    ceid = "KR:ko" if _is_ko(lang) else "US:en"
    url = ("https://news.google.com/rss/search?"
           f"q={requests.utils.quote(query)}&hl={hl}&gl={gl}&ceid={ceid}")
    headers = {
        "User-Agent": GNEWS_USER_AGENT,
        "Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.7",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    last_error = None
    for attempt in range(GNEWS_RETRIES + 1):
        try:
            resp = session.get(url, headers=headers, timeout=TIMEOUT)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"{resp.status_code} {resp.reason}", response=resp)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            items = []
            for node in root.iter("item"):
                title = _clean(node.findtext("title"))
                link = (node.findtext("link") or "").strip()
                description = _clean(node.findtext("description"), 900)
                if not title or not link:
                    continue
                items.append({"title": title, "link": link, "description": description})
            return items
        except (requests.RequestException, ET.ParseError) as exc:
            last_error = exc
            if attempt < GNEWS_RETRIES:
                delay = GNEWS_BACKOFF * (attempt + 1)
                log(f"  [재시도 {attempt + 1}/{GNEWS_RETRIES}] 구글뉴스 '{query}' "
                    f"{exc} — {delay:.1f}s 후 다시 시도")
                time.sleep(delay)
    raise last_error


def fetch_google_news(session, log=print):
    pool = []
    for lang, query in GNEWS_QUERIES:
        try:
            items = _gnews_items(session, query, lang, log=log)
        except (requests.RequestException, ET.ParseError) as exc:
            log(f"  [warn] 구글뉴스 '{query}' 조회 실패: {exc}")
            continue
        log(f"  구글뉴스 '{query}': {len(items)}건")
        for item in items[:10]:
            title = item["title"]
            # "헤드라인 - 언론사" 형태에서 언론사 이름을 떼어낸다
            headline = re.sub(r"\s+-\s+[^-]+$", "", title).strip() or title
            summary = item["description"] or ""
            if len(summary) < 140:
                continue                      # 헤드라인만 반복한 요약으로는 대본 재료가 안 된다
            if NEWS_POLICY_PATTERN.search(headline):
                continue                      # 정책·통계·행정 기사는 소재가 아니다
            if not NEWS_STORY_PATTERN.search(headline + " " + summary):
                continue
            if not _news_ad_safe(headline, summary):
                continue                      # 민감·어린이 피해·목록형 기사 제외
            if _figure_penalty(headline, summary) <= 0:
                continue                      # 정치·군사 인물 기사 제외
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
                            "text": _clean(d.get("selftext"), 1600),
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
            if not _news_ad_safe(item["title"], item.get("text") or ""):
                continue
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
# 위키 요약은 사건 경위가 들어 있어 대본 재료로 가장 좋고, 뉴스 RSS 요약은
# 헤드라인 수준이라 낮게 둔다 (뉴스는 위키 후보가 빈약할 때만 쓰이도록)
# 반전 실화(위키 검색 시드)는 우리 포맷(모순 → 진상 → 리프레이밍 엔딩)에 가장 잘 맞아
# 미제 사건 목록(1.0)보다 살짝 위에 둔다.
SOURCE_WEIGHT = {"wikipedia_twist": 1.1, "wikipedia": 1.0, "reddit": 0.85, "news": 0.35,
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
        for fetcher in (fetch_wikipedia_twist_cases, fetch_wikipedia_cases,
                        fetch_google_news, fetch_reddit):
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
               rng=None, log=print, exclude_urls=None):
    """소재 1건을 골라 {topic, source_title, source_url, summary, source_detail, ...} 로 돌려준다.

    exclude_urls 는 이번 회차에서 이미 대본 검증에 떨어진 소재들이다.
    """
    rng = rng or random.Random()
    history = load_history(history_path) if use_history else {"used": []}
    excluded = {str(u).strip() for u in (exclude_urls or []) if str(u).strip()}

    candidates = collect_candidates(allow_network=allow_network, log=log)
    candidates = [c for c in candidates if c.get("topic") and c.get("source_url")]
    if excluded:
        candidates = [c for c in candidates if c.get("source_url") not in excluded]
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
        if excluded:
            backup = [c for c in backup if c.get("source_url") not in excluded]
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

    # 대본 재료 — 요약만으로는 숫자·증언이 사라지므로 고른 1건의 본문을 받아 온다
    detail = attach_source_detail(chosen, allow_network=allow_network, log=log)
    if detail:
        result["source_detail"] = detail
        result["wiki_text_2500"] = detail[:2500]     # 대본 프롬프트에 그대로 넘기는 원문
        log(f"  본문 발췌: {len(detail)}자")
    else:
        log("  본문 발췌 없음 — 요약만으로 대본을 쓴다")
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
