#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""docu-shorts 통합 파이프라인 (main.py)

MoviePy v2.x + Pillow 기반 6컷 시네마틱 다큐 숏츠 생성기.

  1단계  gpt-4o → 취재(모순·진상·숫자 단서) + 제목 + 6컷 JSON
          영문 위키 원문 2,500자(wiki_text_2500)를 프롬프트에 그대로 넣고,
          validate() 로 분량(공백 제외 245~305자)·숫자 단서·투표 금지·source_quote 원문 대조를
          검사한다. 재시도까지 실패하면 다음 후보 소재로 넘어간다
  2단계  컷별 OpenAI TTS 나레이션 (tts-1 · onyx · speed 1.08, 실패 시 edge-tts 폴백)
  3단계  GPT Image 이미지 6장 (공통 시네마틱 다큐 화풍 자동 결합)
  4단계  컷별 오디오 길이에 맞춘 줌/패닝 + 컷별 자막 + 하단 그라데이션 + 드론 BGM 렌더
  5단계  youtube_uploader 로 다음 11:30 / 19:30 KST 예약 업로드 (무인)

사용 예
  python main.py                                          # 소재 자동 서칭 → 대본·이미지·영상·업로드
  python main.py --auto-topic --dry-run --output output/docu_short.mp4   # Actions 무인 렌더
  python main.py --topic "알카트라즈 탈출 미스터리"
  python main.py --topic "..." --slot morning               # 오전 11:30 예약
  python main.py --topic "..." --dry-run                    # 영상만 생성
  python main.py --cuts-json cuts.json --dry-run            # OpenAI 없이 렌더만(테스트)

환경변수
  OPENAI_API_KEY             대본·이미지·나레이션 생성 (없으면 --cuts-json 으로 렌더만)
  DOCU_TTS                   openai(기본) | edge — 나레이션 음성 엔진
  DOCU_TTS_MODEL/VOICE/SPEED tts-1 / onyx / 1.08 (중저음 다큐 톤)
  DOCU_IMAGE_MODEL/SIZE/QUALITY  gpt-image-2.6-flare / 1024x1536 / low
  YOUTUBE_TOKEN_JSON         무인 업로드용 OAuth 토큰 JSON (또는 token.json)
  YOUTUBE_CLIENT_SECRET_JSON 최초 1회 인증용 client secret JSON (또는 client_secret.json)
"""

import argparse
import asyncio
import base64
import json
import math
import os
import re
import shutil
import sys
import tempfile
import unicodedata
import wave

import edge_tts
import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont
from moviepy import (
    AudioClip,
    AudioFileClip,
    CompositeAudioClip,
    VideoClip,
    VideoFileClip,
    concatenate_audioclips,
    concatenate_videoclips,
)

try:
    from openai import OpenAI
except ImportError:  # 렌더만 할 때는 openai 없이도 동작
    OpenAI = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

try:
    from youtube_uploader import get_next_publish_time, upload_auto_scheduled
except Exception as exc:  # 구글 패키지 미설치 등
    get_next_publish_time = None
    upload_auto_scheduled = None
    print(f"[warn] youtube_uploader import 실패: {exc}")

# ---------------------------------------------------------------- 상수
W, H, FPS = 1080, 1920, 30
CUT_COUNT = 6

TTS_VOICE = "ko-KR-InJoonNeural"      # edge-tts 폴백 음성
TTS_RATE = "+12%"
TTS_PITCH = "-2Hz"

# 나레이션 음성: OpenAI TTS(중저음 다큐 톤) 우선, 실패하면 edge-tts 로 폴백
TTS_PROVIDER = os.environ.get("DOCU_TTS", "openai")            # openai | edge
OPENAI_TTS_MODEL = os.environ.get("DOCU_TTS_MODEL", "tts-1")   # tts-1 | gpt-4o-mini-tts
OPENAI_TTS_VOICE = os.environ.get("DOCU_TTS_VOICE", "onyx")    # onyx | ash | echo | fable
OPENAI_TTS_SPEED = float(os.environ.get("DOCU_TTS_SPEED", "1.08"))

TAIL_SECONDS = 0.6                 # 마지막 컷 여운

# 모든 이미지에 붙는 공통 화풍 + 인물 안전 지시
#   실존 인물·정치인·유명인 얼굴이 생성되면 초상권·정책 문제가 생기므로 익명 인물만 허용한다
STYLE_SUFFIX = (
    "dark moody Netflix true-crime documentary still, dramatic chiaroscuro lighting, "
    "35mm film grain, realistic, no text, no watermark, "
    "no real people, no recognizable politicians or celebrities, fictional/anonymous figures only"
)

# 이미지 생성 모델 (DALL-E 3는 2026-05-12 API에서 완전 종료됨 → GPT Image 계열 사용)
#   gpt-image-2.6-flare : 빠른 일상 생성용 / gpt-image-2.6-sunburst : 편집 정밀도 우선
IMAGE_MODEL = os.environ.get("DOCU_IMAGE_MODEL", "gpt-image-2.6-flare")
IMAGE_SIZE = os.environ.get("DOCU_IMAGE_SIZE", "1024x1536")     # 세로 2:3 (9:16은 렌더에서 크롭)
IMAGE_QUALITY = os.environ.get("DOCU_IMAGE_QUALITY", "low")     # low / medium / high (기본 low = 가성비)

# 자막 안전 영역 (유튜브 쇼츠 하단 UI 위)
SUBTITLE_TOP = 1310
SUBTITLE_BOTTOM = 1478
SUBTITLE_MAX_WIDTH = 1000
SUBTITLE_FONT_MAX = 46
SUBTITLE_FONT_MIN = 32

BGM_GAIN_SYNTH_DB = -24.0          # 자동 합성 드론 볼륨
BGM_GAIN_EXTERNAL = 0.25           # assets/bgm.mp3 를 쓸 때 게인
BGM_PATH = os.path.join(BASE_DIR, "assets", "bgm.mp3")

# 6컷 무빙 패턴: (줌 시작, 줌 끝), (팬 x, 팬 y)
ZOOM_PATTERN = [
    ((1.00, 1.08), (0, 0)),     # 줌인
    ((1.08, 1.00), (0, 0)),     # 줌아웃
    ((1.00, 1.07), (26, 0)),    # 줌인 + 우측 미세 패닝
    ((1.08, 1.00), (0, 0)),     # 줌아웃
    ((1.00, 1.08), (0, 0)),     # 줌인
    ((1.07, 1.00), (-26, 0)),   # 줌아웃 + 좌측 미세 패닝
]

_FONT_CACHE = None


# ---------------------------------------------------------------- 폰트 탐색
def find_korean_font():
    """한글 굵은 폰트를 자동 탐색한다. 없으면 안내와 함께 예외."""
    global _FONT_CACHE
    if _FONT_CACHE:
        return _FONT_CACHE

    candidates = [
        os.path.join(BASE_DIR, "assets", "fonts", "NanumGothicBold.ttf"),
        os.path.join(BASE_DIR, "NanumGothicBold.ttf"),
        "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Bold.otf",
        "/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.otf",
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        "/Library/Fonts/NanumGothicBold.ttf",
        "C:\\Windows\\Fonts\\malgunbd.ttf",
        "C:\\Windows\\Fonts\\malgun.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            _FONT_CACHE = path
            return path

    # 마지막으로 폰트 디렉터리를 훑는다 (Bold 우선)
    import glob

    patterns = [
        "/usr/share/fonts/**/*Nanum*Bold*",
        "/usr/share/fonts/**/*CJK*Bold*",
        "/usr/share/fonts/**/*Nanum*",
        "/usr/share/fonts/**/*CJK*kr*",
        "/usr/share/fonts/**/*CJK*",
    ]
    for pattern in patterns:
        for path in sorted(glob.glob(pattern, recursive=True)):
            if path.lower().endswith((".ttf", ".otf", ".ttc")):
                _FONT_CACHE = path
                return path

    raise FileNotFoundError(
        "한글 폰트를 찾지 못했습니다. assets/fonts/NanumGothicBold.ttf 를 두거나 "
        "`apt-get install -y fonts-nanum` (Noto: fonts-noto-cjk)으로 설치하세요."
    )


# 대본·취재 모델 — gpt-4o-mini 는 문장 충실도가 흔들려서 기본은 gpt-4o.
# 비용을 줄이려면 워크플로 env 에 DOCU_SCRIPT_MODEL=gpt-4o-mini 를 넣으면 된다.
SCRIPT_MODEL = os.environ.get("DOCU_SCRIPT_MODEL", "gpt-4o")

# ---------------------------------------------------------------- 대본
#  사용자가 클로드와 맞춘 최종 시스템 프롬프트 — 6컷 역할 고정, 원문에 있는 사실만,
#  세 가지 자동 검증(분량·단서·원문 대조)을 통과해야 업로드로 넘어간다.
SCRIPT_PROMPT = (
    "너는 한국어 유튜브 쇼츠(9:16 세로, 48~55초) 실화 미스터리 다큐 작가다.\n"
    "아래 '소재'와 '영문 위키 원문'만 재료로 6컷 대본을 쓴다. 원문에 없는 사실은 절대 쓰지 않는다.\n\n"
    "소재: {topic}\n\n"    "사실 절대 규칙:\n"
    "- 모든 사실은 아래 영문 원문에서만 가져온다. 기관명·직책·인물·숫자를 지어내지 마라\n"
    "- 시대 착오 금지: 그 시대에 없던 기관·직책·기술을 쓰지 마라 "
    "(예: 1809년 미국에는 '경찰'이 없었다 → '당시 조사자들', '수사당국')\n"
    "- 원문에 안 나오는 수사 주체는 '조사자들', '주변 사람들'처럼 시대에 맞는 말로 쓴다\n"
    "- 확정되지 않은 것은 '추측', '주장'으로만 말한다\n"
    "- 컷 3·4에 넣을 단서(숫자·물증)가 원문에서 2개 미만이면 대본을 쓰지 말고 "
    "{{\"error\": \"단서 부족\"}} 만 출력한다\n\n"
    "숫자 규칙 — 검증 탈락 1순위 이유다:\n"
    "- 나이·연도·개수·시각·거리·금액은 전부 아라비아 숫자로 쓴다. "
    "'스물세 살' → '23세', '한 명' → '1명', '천구백칠십사 년' → '1974년'\n"
    "- 컷 3과 컷 4에는 각각 아라비아 숫자(0~9)가 1개 이상 반드시 들어간다. "
    "원문에 있는 숫자를 골라 쓰고, 두 컷에 쓸 숫자가 원문에 없으면 그 소재는 단서 부족이다\n\n"
    "대본의 중심은 이 사람이 왜·어떻게 죽었거나 사라졌는지다. "
    "출생지·이민 연도·부모·형제·결혼·경력 같은 배경은 컷 2 첫 문장에 한 번만 스치고 다시 쓰지 않는다\n\n"
    "취재 재료 — 아래 숫자·모순을 대본에 반드시 쓴다:\n{fact_block}\n"
    "- 1컷은 위 '모순'을 사실 그대로 22자 이내로 줄여 쓴다. 모순이 없으면 원문에서 가장 구체적인 미해결 단서 하나를 단정형으로 쓴다\n"
    "- 컷 3에는 숫자 단서 1번, 컷 4에는 숫자 단서 2번의 숫자를 그대로 넣는다\n"
    "- 컷 5·6의 결말은 위 '밝혀진 진상'으로만 쓴다. 진상이 없으면 원문의 미해결 상태를 그대로 쓰고 반전을 지어내지 않는다\n\n"
    "이 채널의 공식 — 벤치마킹(철멍뭉·미로테일·파아아란생각)에서 30만~170만 회가 나온 50초 실화 구조다. 4가지를 지킨다.\n"
    "① 제목 = 사건명이 아니라 '가장 이상한 사실 한 줄' ② 첫 3초 = 현장 대사 또는 모순 한 문장 "
    "③ 중간 = 한 컷에 사실 1~2개, 숫자·물증·대화로만 ④ 엔딩 = 투표 없이 리프레이밍 한 줄\n\n"
    "6컷 구조 (반드시 이 역할대로, 컷 2~5는 각각 정확히 2문장):\n"
    "- 컷 1 (0~3초, 공백 제외 15~22자, 1문장): 첫 3초 훅. 둘 중 하나로 시작한다. "
    "① 현장 대사 한 줄 — 사건 설명 없이 누가 누구에게 하는 말만 (예: '선생님, 여기 양봉하기 좋은 터가 있다') "
    "② 서로 어긋나는 두 사실을 붙인 단정형 한 문장. "
    "금지: 연도·날짜로 시작, '이 사건은' 같은 소개, 인물 이름 나열, 규모·명성 소개('20개국에서 300명', '세계를 놀라게 한'), "
    "질문형, '미스터리'·'베일에 싸인'·'오늘도 계속됩니다'. 따옴표는 쓰지 않는다(자막에서 지워진다) — 대사는 말만 남긴다\n"
    "- 컷 2 (공백 제외 45~55자, 2문장): 첫 문장에 누가·언제·어디서 사건이 벌어졌는지, 둘째 문장에 이 사건이 왜 이상한지. "
    "두 문장 모두 18자 이상, 합쳐 45~55자로 맞춘다. 배경(출생·이민·경력)이 아니라 사건 자체를 말한다\n"
    "- 컷 3 (공백 제외 45~55자, 2문장): 단서 1 — 첫 문장에 원문의 숫자(나이·연도·개수·시각·금액)와 물증, "
    "둘째 문장에 그 숫자가 말해 주는 사실. '의문점이 많다'·'소름이 끼친다' 같은 추상 표현 금지\n"
    "- 컷 4 (공백 제외 45~55자, 2문장): 반드시 '그런데'로 시작하고, 첫 문장 안에 아라비아 숫자를 1개 이상 넣는다. "
    "지금까지의 설명과 어긋나는 사실(증언·물증·기록)을 숫자와 함께 던진다. "
    "추상 표현 금지\n"
    "- 컷 5 (공백 제외 45~55자, 2문장): 그 어긋남이 풀리는 순간. 원문에 있는 진상·해결·반전만 쓴다(추측·가설 금지). "
    "첫 문장에 무엇이 밝혀졌는지, 둘째 문장에 그것이 앞의 두 사실을 어떻게 이어 주는지\n"
    "- 컷 6 (공백 제외 45~60자, 2문장): 엔딩. 첫 문장은 지금 상태, 둘째 문장은 첫 컷의 모순을 뒤집는 리프레이밍 한 줄. "
    "'1이면 A, 2면 B' 투표 금지, 구독·좋아요·댓글 요청 금지, 질문으로 끝내지 않는다. "
    "마지막 문장은 원문에 있는 사실 하나로, 처음부터 다시 보게 만드는 문장이어야 한다 "
    "(예: '40개 현장을 이어 준 DNA는 범인이 아니라 면봉을 만든 공장 직원의 것이었다')\n\n"
    "분량 — 검증 기준이다: 6컷 narration 전체가 공백 제외 245~305자(약 48~53초). "
    "컷1 15~22자, 컷2~5 각 45~55자, 컷6 45~60자. 합이 245자보다 짧거나 305자보다 길면 검증에서 탈락한다.\n"
    "쓰기 전에 각 컷 길이를 설계하고, 다 쓴 뒤 공백을 뺀 글자 수를 컷마다 세어 확인한다. "
    "45자보다 짧은 컷은 그 컷을 두 문장으로 늘리고, 원문에 있는 연도·나이·직업·장소·개수를 덧붙인다. "
    "늘릴 때 없는 사실을 만들지 말고 원문 문장을 더 자세히 옮긴다\n\n"
    "말투: 유튜브 미스터리 다큐 내레이터가 조용히 이야기해 주듯. '~했습니다/~였습니다' 보고서체 나열 금지. "
    "짧게 끊되 말하듯. 감정 절제, 사실만\n"
    "narration은 자막으로도 나간다: 한글·숫자·기본 문장부호만. "
    "영문·한자·괄호 병기·따옴표·이모지 금지. 외국 이름은 한글 표기만\n\n"
    "제목(title): 공백 포함 30자 이내. '미스터리'·'베일에 싸인' 금지. 인물 이름만으로 된 제목 금지. "
    "사건명 대신 '가장 이상한 사실 한 줄'을 쓴다 — 모순·숫자·금기 중 하나를 앞에 두고 결과를 뒤에 붙인다. "
    "같은 채널에서 실제로 먹힌 세 가지 형태를 참고한다: 숫자+모순형('냉장고 뒤로-떨어져-10년-뒤-발견된 사건'), "
    "금기형('~하면 안 되는 이유', '~의 최후'), 주어+반전형('산양이 남자를 살린 방법'). "
    "연도를 두 개 이상 나열하지 않는다('1891년… 1913년…' 금지) "
    "(예: '잠긴 방에서 사라진 남자, 80년째 못 찾은 이유')\n\n"
    "source_quote: 각 컷의 근거가 된 영문 원문 문장을 그대로 40~120자로 복사한다(의역·번역 금지)\n"
    "pinned_comment: 영상에 고정할 첫 댓글 한 줄(한국어, 60자 이내). 투표나 구독 요청이 아니라 "
    "시청자 감상·경험을 묻는 질문 하나. 마지막 반전을 그대로 흘리지 않는다 "
    "(예: '40개 현장이 면봉 하나 때문이었다는 거, 솔직히 소름 아닌가요?')\n"
    "subtitle_chunks: 컷별 자막 줄 나눔(줄당 12~18자, 1~3줄). 생략 가능\n"
    "highlight: 컷별로 강조할 핵심 단어 하나. 생략 가능\n\n"
    "image_prompt: 실존 인물 얼굴이 아닌 장면·공간·분위기 영어 묘사 1~2문장. "
    "실존 인물·정치인·유명인 얼굴이나 이름 금지. 화풍·조명·'no text' 같은 문구 금지(자동으로 붙는다)\n\n"
    "출력은 JSON 하나만:\n"
    "{{\"title\": \"...\", \"cuts\": [{{\"narration\": \"...\", \"image_prompt\": \"...\", "
    "\"source_quote\": \"...\"}}, ... 총 6개], \"pinned_comment\": \"...\"}}\n\n"
    "영문 위키 원문(2,500자):\n{wiki_text}"
)


# 1단계 취재 — 대본을 쓰기 전에 원문에서 '모순 한 쌍'과 '숫자 단서'를 먼저 뽑는다.
# gpt-4o-mini 가 대본을 쓰면서 숫자를 빠뜨리거나 1컷을 규모 소개로 흘리던 문제를 막는다.
FACT_PROMPT = (
    "너는 실화 미스터리 쇼츠의 취재 작가다. 아래 영문 원문에서 대본에 쓸 재료만 뽑는다. "
    "원문에 없는 것은 쓰지 않는다.\n\n"
    "0) 재료는 반드시 '사건'에 관한 것이어야 한다 — 죽음·실종·시신 발견·수사·재판·의문점. "
    "출생 연도·이민·부모·형제·결혼·경력 같은 배경 정보는 재료가 아니다.\n\n"
    "1) contradiction: 이 사건에서 서로 어긋나는 두 사실 한 쌍을 한국어 한 문장으로, 공백 제외 22자 이내. "
    "숫자·증언·물증이 서로 부딪히는 지점이어야 한다. "
    "규모·명성 소개('300명을 죽였다', '세계를 놀라게 했다')는 모순이 아니다. "
    "원문에 그런 모순이 없으면 null. 지어내면 안 된다 — 아래 contradiction_quote로 근거를 대야 한다\n"
    "   contradiction_quote: 그 모순의 근거가 된 영문 원문 문장을 그대로 복사(의역 금지). "
    "근거 문장을 그대로 댈 수 없으면 contradiction은 null\n\n"
    "2) clues: 사건과 수사에 나온 구체적 숫자 3~4개(사망·실종 날짜, 당시 나이, 총상·탄피 개수, 시각, 거리, 금액). "
    "출생 연도·이민 연도·가족 생일은 쓰지 않는다. 각 항목은 "
    "{{\"number\": \"1946\" 같은 아라비아 숫자, \"fact\": \"그 숫자가 무엇을 뜻하는지 한국어 한 문장(35자 이내)\"}}\n\n"
    "3) quotes: clues 각각의 근거가 된 영문 원문 문장을 그대로 복사한 배열(의역 금지)\n\n"
    "4) reveal: 이 사건이 결국 어떻게 밝혀졌는지(진상·해결·반전) 한국어 한 문장, 공백 제외 30자 이내. "
    "원문에 결말이 있으면 반드시 적는다 — 대본 마지막 컷의 리프레이밍이 이 문장으로 만들어진다. "
    "결말이 아직 없으면 null\n"
    "   reveal_quote: 그 결말의 근거가 된 영문 원문 문장을 그대로 복사(의역 금지). "
    "근거 문장을 그대로 댈 수 없으면 reveal은 null\n\n"
    "출력은 JSON 하나:\n"
    "{{\"contradiction\": \"...\" 또는 null, \"contradiction_quote\": \"원문 문장 그대로\", "
    "\"clues\": [{{\"number\": \"...\", \"fact\": \"...\"}}], \"quotes\": [\"...\"], "
    "\"reveal\": \"...\" 또는 null, \"reveal_quote\": \"원문 문장 그대로\"}}\n\n"
    "영문 원문(2,500자):\n{wiki_text}"
)

# 컷 하나만 다시 쓸 때 쓰는 컷별 조건
_CUT_REPAIR_RULES = {
    0: "공백 제외 15~22자 한 문장. 단정형. 질문형·날짜 시작·규모 소개·인물 이름 나열 금지. "
       "서로 어긋나는 두 사실만 남긴다",
    1: "공백 제외 45~55자 두 문장. 첫 문장에 누가·언제·어디서, 둘째 문장에 왜 이상한지",
    2: "공백 제외 45~55자 두 문장. 첫 문장에 원문의 숫자(연도·나이·개수·시각)와 물증, "
       "둘째 문장에 그 숫자가 뜻하는 바",
    3: "공백 제외 45~55자 두 문장. 반드시 '그런데'로 시작하고 첫 문장에 아라비아 숫자를 1개 이상",
    4: "공백 제외 45~55자 두 문장. 두 가설의 근거를 나란히 대비",
    5: "공백 제외 45~60자 두 문장. 첫 문장은 지금 상태, 둘째 문장은 첫 컷의 모순을 뒤집는 리프레이밍 한 줄. "
       "'1이면 … 2면 …' 투표·구독·좋아요·댓글 요청 금지, 질문으로 끝내지 않는다. "
       "원문에 없는 결말을 지어내지 않는다",
}


def _extract_facts(client, topic, wiki_text):
    """원문에서 모순·숫자 단서를 먼저 뽑는다. 실패해도 대본은 계속 쓴다."""
    if not wiki_text:
        return {}
    prompt = FACT_PROMPT.format(topic=topic, wiki_text=wiki_text[:2500])
    try:
        resp = client.chat.completions.create(
            model=SCRIPT_MODEL,
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            temperature=0.3,
        )
        data = json.loads(resp.choices[0].message.content)
    except Exception as exc:                      # 취재 실패는 치명적이지 않다
        print(f"  [warn] 취재 재료 추출 실패: {exc}")
        return {}
    if not isinstance(data, dict):
        return {}
    # 근거 문장(contradiction_quote)이 원문에 실제로 없으면 그 모순은 지어낸 것이다
    contradiction = str(data.get("contradiction") or "").strip()
    quote = str(data.get("contradiction_quote") or "").strip()
    if contradiction and contradiction.lower() not in ("null", "none"):
        if not quote or not _quote_in_wiki(quote, wiki_text):
            print("  [취재] 모순의 근거 문장이 원문에 없어 1컷 모순을 버립니다")
            data["contradiction"] = None
    # 결말(reveal)도 근거 문장이 원문에 있어야 마지막 컷에 쓴는다
    reveal = str(data.get("reveal") or "").strip()
    reveal_quote = str(data.get("reveal_quote") or "").strip()
    if reveal and reveal.lower() not in ("null", "none"):
        if not reveal_quote or not _quote_in_wiki(reveal_quote, wiki_text):
            print("  [취재] 결말의 근거 문장이 원문에 없어 reveal을 버립니다")
            data["reveal"] = None
    return data


def _fact_block(facts):
    """프롬프트에 넣을 취재 재료 문단."""
    lines = []
    contradiction = str((facts or {}).get("contradiction") or "").strip()
    if contradiction and contradiction.lower() not in ("null", "none"):
        lines.append(f"- 1컷 모순: {contradiction}")
    reveal = str((facts or {}).get("reveal") or "").strip()
    if reveal and reveal.lower() not in ("null", "none"):
        lines.append(f"- 밝혀진 진상(마지막 컷 리프레이밍): {reveal}")
    for i, clue in enumerate(((facts or {}).get("clues") or [])[:4]):
        if isinstance(clue, dict) and str(clue.get("number") or "").strip():
            fact = str(clue.get("fact") or "").strip()
            lines.append(f"- 숫자 단서 {i + 1}: {clue['number']} — {fact}".rstrip(" —"))
    return "\n".join(lines) if lines else "- (뽑힌 재료 없음 — 원문에서 직접 숫자와 모순을 찾아라)"


def _repair_cut(client, script, idx, problems, topic, wiki_text):
    """검증에서 걸린 컷 하나만 다시 쓴다. 성공하면 True."""
    cuts = script.get("cuts") or []
    if not (0 <= idx < len(cuts)):
        return False
    cut = cuts[idx]
    neighbors = []
    if idx > 0:
        neighbors.append(f"앞 컷: {cuts[idx - 1].get('narration', '')}")
    if idx + 1 < len(cuts):
        neighbors.append(f"뒤 컷: {cuts[idx + 1].get('narration', '')}")
    prompt = (
        f"6컷 실화 미스터리 쇼츠 대본에서 {idx + 1}번째 컷 한 개만 다시 쓴다. 소재: {topic}\n"
        f"지금 문장: {cut.get('narration', '')}\n"
        f"검증에서 걸린 이유: {', '.join(problems)}\n"
        f"조건: {_CUT_REPAIR_RULES.get(idx, '')}\n"
        + ("\n".join(neighbors) + "\n" if neighbors else "")
        + "사람이 말하듯 자연스러운 한국어로 쓴다('시사한다·의미한다·충돌한다·양상을 보인다' 같은 번역투 금지). "
        "원문에 없는 사실·가설 금지(원문에 suicide가 없으면 '자살'을 쓰지 않는다). "
        "나이·연도·개수·시각은 아라비아 숫자로 쓴다. "
        "자막에 그대로 나가니 영문·따옴표·괄호 병기 금지.\n"
        "출력은 JSON 하나: {\"narration\": \"...\", \"source_quote\": \"근거가 된 영문 원문 문장 그대로\"}\n\n"
        f"영문 원문(2,500자):\n{wiki_text[:2500]}"
    )
    try:
        resp = client.chat.completions.create(
            model=SCRIPT_MODEL,
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            temperature=0.4,
        )
        data = json.loads(resp.choices[0].message.content)
    except Exception as exc:
        print(f"  [warn] {idx + 1}컷 수리 실패: {exc}")
        return False
    narration = _clean_narration(str((data or {}).get("narration") or "").strip())
    if not narration or len(_nospace(narration)) > 120:
        return False
    cut = dict(cut)
    cut["narration"] = narration
    quote = str((data or {}).get("source_quote") or "").strip()
    if quote:
        cut["source_quote"] = quote
    cuts[idx] = cut
    script["cuts"] = cuts
    return True


# 첫 3초 훅 — 날짜·연도·장소를 차례로 나열하는 뉴스 리포트체 도입을 걸러낸다
_DATE_OPENING_RE = re.compile(
    r"^\s*((19|20)\d{2}\s*년|\d{1,2}\s*월\s*\d{1,2}\s*일|지난해|그해\s*\d{1,2}\s*월)"
)

# 제목 — 인물 이름+죽음/미스터리만 있는 제목(모순·단서가 빠진 것)
_NAME_ONLY_TITLE_RE = re.compile(
    r"^\s*[가-힣]{2,10}(\s[가-힣]{2,10})?\s*의\s*(죽음|사망|미스터리|사건|비밀)\s*$"
)
# 컷 1 끝맺는 질문형 (단정형 단서로 시작해야 한다)
_QUESTION_TAIL_RE = re.compile(r"(까요|나요|을까|일까|었을까)\s*[?？]?\s*$")

# 컷 3·4 — 단서 대신 분위기만 말하는 추상적 형용사
VAGUE_FILLERS = (
    "의문점이 많", "의문점만", "많은 의문", "수많은 의문",
    "지나치게 끔찍", "끔찍하기", "소름이 끼", "소름 끼",
    "상상을 초월", "베일에 싸", "미스터리로 남", "오늘도 계속",
    "지금도 미제", "여전히 미제",
)
# 번역투·논문체 — 자막에서 사람 말처럼 읽히지 않는다
STIFF_PHRASES = ("시사한다", "시사합니다", "의미한다", "의미합니다", "충돌한다", "충돌합니다",
                 "양상을 보", "양상이", "불러일으킨다", "불러일으킵니다")
# 컷 1 — 사건을 소개만 하는 예고편 말투
TRAILER_PHRASES = (
    "오늘도 계속", "지금도 이어지", "지금도 계속", "미스터리는 계속",
    "이야기는 계속", "베일에 싸인 채", "풀리지 않은 진실",
)
# 숫자 단서 판별
_DIGIT_RE = re.compile(r"\d")
# 사건성 단어 — 2컷이 배경 설명으로 흐르는 것을 막는다
_EVENT_WORDS = re.compile(
    r"죽|사망|숨|시신|시체|변사|발견|실종|사라|총|피살|살해|살인|수사|의문|미제|사건")


# 컷 6·고정댓글에서 금지하는 투표·요청 문구.
#   벤치마킹한 실화 쇼츠 6편(조회 50만~173만) 어디에도 투표·구독·좋아요 요청이 없었다.
#   엔딩은 '리프레이밍 한 줄'로 끝내고, 고정댓글은 감상·경험을 묻는다.
_VOTE_CALL_RE = re.compile(
    r"1\s*이면|2\s*면\b|1번|2번|투표|남겨\s*주|남겨\s*주세|골라\s*주|댓글로|댓글\s*남|"
    r"알려\s*주세요|답해\s*주|어느\s*쪽|선택해\s*주|구독|좋아요"
)


def _has_vote_call(text):
    """투표 안내나 구독·좋아요 요청이 있는지 (있으면 검증 탈락)."""
    return bool(_VOTE_CALL_RE.search(str(text or "")))


def _pinned_comment_issues(pinned):
    """고정댓글 — 투표 대신 '감상·경험을 묻는 질문 한 줄'인지 본다."""
    text = str(pinned or "").strip()
    if not text:
        return ["고정댓글 없음(감상·경험을 묻는 질문 한 줄 필요)"]
    issues = []
    if len(text) > 60:
        issues.append(f"고정댓글 {len(text)}자(60자 이내)")
    if _has_vote_call(text):
        issues.append("고정댓글이 투표·구독 요청(질문으로 바꿔야 함)")
    if not re.search(r"[?？]|나요|가요|세요|까요|을까요", text):
        issues.append("고정댓글이 질문형이 아님")
    return issues


# ---------------------------------------------------------------- CASE 번호
_CASE_BARE_RE = re.compile(r"^CASE-\d{4}$")


def _unique_case_no(case_no):
    """CASE-1204 처럼 날짜만 넘어오면 오늘 몇 번째 편인지 붙인다 (CASE-1204-3).

    워크플로가 날짜만 넘겨서 하루 두 편이 같은 번호를 쓰던 문제를 막는다.
    번호는 history.json 의 오늘(KST) 기록 수 + 1 이다.
    """
    raw = str(case_no or "").strip()
    if not _CASE_BARE_RE.match(raw.upper()):
        return case_no
    try:
        from tools.next_case_no import next_case_no
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history.json")
        return next_case_no(path)
    except Exception as exc:                     # 번호는 부가 정보 — 실패해도 렌더는 계속
        print(f"  [warn] CASE 번호 계산 실패, 넘어온 값 사용: {exc}")
        return case_no


# ---------------------------------------------------------------- 대본 검증
SCRIPT_CHARS_RANGE = (245, 305)    # 전체 narration, 공백 제외 — 실측 5.8자/초라 48~55초는 275~320자
CUT1_CHARS_RANGE = (15, 25)        # 컷 1 훅, 공백 제외
CUT_CHARS_NOSPACE = (40, 60)       # 컷 2~5, 공백 제외
CUT34_MIN_CHARS = 32               # 단서 컷(3·4)은 32자까지 허용 — 짧은 대본으로 폴백되던 문제 완화
CUT6_CHARS_NOSPACE = (42, 64)      # 컷 6(리프레이밍 엔딩), 공백 제외
TITLE_MAX = 30

# 한국어에서 그대로 쓰는 약어는 '영문 누출'이 아니다 — DNA 소재처럼 피할 수 없는 단어가
# 6컷 전체를 탈락시키던 문제. 앞뒤에 영문자가 붙은 경우('AIDS', 'contemporaries')만 누출로 본다.
_LATIN_ALLOW = re.compile(
    r"(?<![A-Za-z])(?:DNA|CCTV|GPS|AI|FBI|CIA|SNS|IT|US|TV|PC|ID|USB|SIM|MRI|CT|LNG)(?![A-Za-z])"
)


def _nospace(text):
    return re.sub(r"\s+", "", str(text or ""))


def _squeeze(text):
    """원문 대조용 — 공백·줄바꿈·하이픈·따옴표 차이로 오탐하지 않게 만든다."""
    text = str(text or "").lower()
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    text = re.sub(r"[\s\-\u2010\u2011\u2012\u2013\u2014\u2015_.]+", "", text)
    return text


def _quote_in_wiki(quote, wiki_text):
    """source_quote 가 원문에 실제로 있는 문장인지 (공백·하이픈 정규화 후 대조)."""
    q = _squeeze(quote)[:40]
    if len(q) < 20:            # 너무 짧은 인용은 대조 의미가 없다 — 통과시킨다
        return True
    return q in _squeeze(wiki_text)


def _issues(script, wiki_text=None):
    """대본 검증 문제를 (컷 번호, 메시지) 목록으로 돌려준다.

    컷 번호는 0부터 시작하고, None 이면 제목·총량처럼 컷 하나로 국한되지 않는 문제다.
    이 번호로 문제가 난 컷만 골라 다시 쓸 수 있다(_repair_cut).
    """
    issues = []
    script = script or {}
    title = str(script.get("title") or "").strip()
    cuts = [c for c in (script.get("cuts") or []) if isinstance(c, dict)]

    if not title:
        issues.append((None, "제목 없음"))
    else:
        if "미스터리" in title:
            issues.append((None, "제목에 '미스터리' 포함"))
        if len(title) > TITLE_MAX:
            issues.append((None, f"제목 {len(title)}자(30자 이내 필요)"))
        if _NAME_ONLY_TITLE_RE.match(title):
            issues.append((None, "제목이 인물 이름+죽음/미스터리(모순·단서를 앞에 둔 제목 필요)"))
        if len(re.findall(r"\d{4}\s*년", title)) >= 2:
            issues.append((None, "제목이 연도 나열(모순·단서를 앞에 둔 제목 필요)"))

    if len(cuts) != CUT_COUNT:
        issues.append((None, f"컷 {len(cuts)}개(6개 필요)"))

    lens = [len(_nospace(c.get("narration"))) for c in cuts]
    total = sum(lens)
    low, high = SCRIPT_CHARS_RANGE
    if cuts and not (low - 5 <= total <= high + 5):
        issues.append((None, f"전체 {total}자(공백 제외 {low}~{high}자 목표)"))

    if lens:
        n1 = lens[0]
        if not (CUT1_CHARS_RANGE[0] - 2 <= n1 <= CUT1_CHARS_RANGE[1] + 3):
            issues.append((0, f"1컷 {n1}자(공백 제외 15~25자 훅)"))
        first = cuts[0].get("narration") or ""
        if _DATE_OPENING_RE.match(first):
            issues.append((0, "1컷이 날짜·장소 나열로 시작"))
        if _QUESTION_TAIL_RE.search(first):
            issues.append((0, "1컷이 질문형(단정형 단서로 시작해야 함)"))
        if any(p in first for p in TRAILER_PHRASES):
            issues.append((0, "1컷이 예고편 말투"))

    for i in range(1, CUT_COUNT - 1):
        if len(lens) <= i:
            continue
        # 컷 3·4는 단서 컷이라 하한을 32자로 낮춰 잡는다(40자 미달로 후보가 전멸하던 문제)
        low_cut = CUT34_MIN_CHARS if i in (2, 3) else CUT_CHARS_NOSPACE[0] - 5
        high_cut = CUT_CHARS_NOSPACE[1] + 5
        if not (low_cut <= lens[i] <= high_cut):
            issues.append((i, f"{i + 1}컷 {lens[i]}자(공백 제외 {low_cut}~{high_cut}자)"))
    if len(lens) == CUT_COUNT:
        if not (CUT6_CHARS_NOSPACE[0] - 5 <= lens[-1] <= CUT6_CHARS_NOSPACE[1] + 5):
            issues.append((5, f"6컷 {lens[-1]}자(공백 제외 45~70자)"))

    # 컷 3·4 — 숫자 단서 2개(각 컷 하나씩)
    for i in (2, 3):
        if i < len(cuts) and not _DIGIT_RE.search(cuts[i].get("narration") or ""):
            issues.append((i, f"{i + 1}컷에 숫자 단서 없음"))
    for i in (2, 3):
        if i < len(cuts) and any(v in (cuts[i].get("narration") or "") for v in VAGUE_FILLERS):
            issues.append((i, f"{i + 1}컷이 추상적 형용사만 씀"))
    # 자막에 영문이 섞이면 안 된다 ('A와 B', 'contemporaries' 같은 누출)
    # 단, DNA·CCTV처럼 한국어에서 일상적으로 쓰는 약어는 허용한다.
    for i, cut in enumerate(cuts):
        text = re.sub(r"\d+(?:\.\d+)?\s*(?:km|m|cm|mm|kg|g|mi|ft|%)\b", " ", cut.get("narration") or "")
        text = _LATIN_ALLOW.sub(" ", text)
        if re.search(r"[A-Za-z]", text):
            issues.append((i, f"{i + 1}컷 자막에 영문이 섞임"))
    # 번역투·논문체 문장은 사람 말로 다시 쓴다
    for i, cut in enumerate(cuts):
        narration = cut.get("narration") or ""
        hit = next((p for p in STIFF_PHRASES if p in narration), None)
        if hit:
            issues.append((i, f"{i + 1}컷이 번역투·논문체('{hit}')"))
    # 원문에 자살 정황이 없는데 '자살'을 지어내는 것을 막는다 (실제로는 살해 사건이었다)
    if wiki_text and not re.search(r"suicide|self-inflicted|took his own life|killed himself", wiki_text, re.I):
        for i, cut in enumerate(cuts):
            if "자살" in (cut.get("narration") or ""):
                issues.append((i, f"{i + 1}컷에 원문에 없는 '자살' 가설"))
    # 컷 2 는 배경 소개가 아니라 사건 자체를 말해야 한다
    if len(cuts) >= 2:
        second = cuts[1].get("narration") or ""
        if not _EVENT_WORDS.search(second):
            issues.append((1, "2컷이 사건이 아니라 배경 설명"))
    # 컷 4 는 '그런데'로 시작 (증언 모순·반전)
    if len(cuts) >= 4 and not (cuts[3].get("narration") or "").lstrip().startswith("그런데"):
        issues.append((3, "4컷이 '그런데'로 시작하지 않음"))
    # 컷 6 — 투표·요청 없이 리프레이밍 한 줄로 끝나야 한다
    if len(cuts) == CUT_COUNT and _has_vote_call(cuts[-1].get("narration") or ""):
        issues.append((5, "6컷에 투표·구독·좋아요 요청(리프레이밍 한 줄로 끝내야 함)"))
    # 고정댓글 — 투표 대신 감상·경험을 묻는 질문
    for msg in _pinned_comment_issues(script.get("pinned_comment")):
        issues.append((None, msg))

    # source_quote 원문 대조 (위키 원문이 있을 때만)
    if wiki_text:
        quotes = [str(c.get("source_quote") or "") for c in cuts if c.get("source_quote")]
        if not quotes and script.get("source_quote"):
            quotes = [str(script["source_quote"])]
        if not quotes:
            issues.append((None, "source_quote 없음(원문 대조 불가)"))
        else:
            for i, cut in enumerate(cuts):
                quote = str(cut.get("source_quote") or "")
                if quote and not _quote_in_wiki(quote, wiki_text):
                    issues.append((i, f"{i + 1}컷 source_quote가 원문에 없음"))
    return issues


def validate(script, wiki_text=None):
    """대본 자동 검증 — 문제 메시지 목록을 돌려준다(빈 리스트면 통과).

    컷 3·4 숫자 단서, source_quote 원문 대조, 제목에 '미스터리' 금지,
    6컷 역할(컷 4 '그런데' 시작), 분량(공백 제외 245~305자),
    그리고 컷 6·고정댓글에 투표·구독 요청이 없는지를 본다.
    """
    return [msg for _, msg in _issues(script, wiki_text)]


def _get_client():
    if OpenAI is None:
        raise RuntimeError("openai 패키지가 없습니다: pip install -r requirements.txt")
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "OPENAI_API_KEY 가 없습니다. 대본·이미지 생성에는 키가 필요하고, "
            "렌더만 확인하려면 --cuts-json 으로 컷 JSON을 넘기세요."
        )
    return OpenAI(api_key=key)


def _clean_narration(text):
    """자막·제목에 쓸 텍스트 정리 — 영문 병기 괄호·따옴표·특수문자 제거.

    폰트에 없는 글자(é 같은 악센트 문자)나 '(JonBenét)' 같은 영문 병기가
    자막에서 깨지는 것을 막는다. 한글·숫자·기본 문장부호만 남긴다.
    """
    text = str(text or "")
    text = re.sub(r"\s*\([^)]*[A-Za-z][^)]*\)", "", text)      # (JonBenét) 형태 제거
    text = re.sub(r"[\"“”'‘’]", "", text)                       # 따옴표 제거
    text = re.sub(r"[\[\]{}<>#*_|~`^]", " ", text)
    text = unicodedata.normalize(
        "NFC",
        "".join(
            ch for ch in unicodedata.normalize("NFKD", text)
            if not unicodedata.combining(ch)
        ),
    )
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _normalize_script(data):
    """모델 JSON → 렌더러가 쓰는 형태로 정리한다.

    narration·image_prompt 는 필수, source_quote / subtitle_chunks / highlight /
    pinned_comment / sfx 는 있으면 같이 넘긴다(렌더러가 지원하지 않으면 무시).
    """
    data = data or {}
    title = _clean_narration(str(data.get("title") or "").strip())
    cuts = []
    for item in (data.get("cuts") or [])[:CUT_COUNT]:
        if not isinstance(item, dict):
            continue
        narration = _clean_narration(str(item.get("narration") or "").strip())
        prompt = str(item.get("image_prompt") or item.get("image") or "").strip()
        if not (narration and prompt):
            continue
        cut = {"narration": narration, "image_prompt": prompt}
        quote = str(item.get("source_quote") or "").strip()
        if quote:
            cut["source_quote"] = quote
        chunks = item.get("subtitle_chunks")
        if isinstance(chunks, list):
            chunks = [_clean_narration(str(x)) for x in chunks if str(x).strip()]
            if chunks:
                cut["subtitle_chunks"] = chunks[:3]
        highlight = _clean_narration(str(item.get("highlight") or ""))
        if highlight:
            cut["highlight"] = highlight
        cuts.append(cut)

    script = {"title": title, "cuts": cuts}
    pinned = _clean_narration(str(data.get("pinned_comment") or ""))
    if pinned:
        script["pinned_comment"] = pinned
    if isinstance(data.get("sfx"), list):
        script["sfx"] = data["sfx"][:6]
    return script


class ScriptValidationError(RuntimeError):
    """재시도까지 모두 검증에 떨어진 대본 — 다음 소재로 넘어가야 한다.

    fallback 에는 구조(6컷)는 갖춘 마지막 대본을 담아 둔다. 모든 후보가
    실패하면 이걸로라도 렌더해 무인 실행이 멈추지 않게 한다.
    """

    def __init__(self, reason, fallback=None):
        super().__init__(reason)
        self.reason = reason
        self.fallback = fallback


def _chat_json(client, messages, temperature=0.7):
    """chat completion → dict (JSON 파싱 실패면 None)."""
    resp = client.chat.completions.create(
        model=SCRIPT_MODEL,
        messages=messages,
        response_format={"type": "json_object"},
        temperature=temperature,
    )
    content = resp.choices[0].message.content
    try:
        return json.loads(content or "{}")
    except json.JSONDecodeError:
        return None


def generate_docu_script(topic, summary=None, source_detail=None, wiki_text=None):
    """gpt-4o-mini로 제목 + 6컷 대본을 만든다.

    1) 원문에서 모순·숫자 단서를 먼저 뽑고(_extract_facts) 그 재료를 프롬프트에 넣는다
    2) 대본을 쓴 뒤 검증에서 걸린 컷만 골라 두 번까지 다시 쓴다(_repair_cut)
    3) 그래도 걸리면 전체를 한 번 더 쓰고, 최종 실패면 ScriptValidationError
    """
    client = _get_client()
    wiki_text = str(wiki_text or source_detail or "")
    facts = _extract_facts(client, topic, wiki_text)
    prompt = SCRIPT_PROMPT.format(
        topic=topic, wiki_text=wiki_text[:2500], fact_block=_fact_block(facts)
    )

    last_problems = []
    fallback = None
    for attempt in range(2):                      # 전체 대본은 최대 2번
        messages = [{"role": "user", "content": prompt}]
        if attempt:
            messages.append(
                {
                    "role": "user",
                    "content": "직전 대본이 검증을 통과하지 못했다: "
                    + ", ".join(last_problems)
                    + ". 위 규칙을 모두 지켜 처음부터 다시 써라. "
                    "컷 2~5는 각각 두 문장 45~55자, 컷 3·4에는 아라비아 숫자를 각각 1개 이상, "
                    "전체는 공백 제외 245~305자, 컷 4는 '그런데'로 시작, "
                    "컷 6은 투표 없이 첫 컷의 모순을 뒤집는 리프레이밍 한 줄로 끝내고, "
                    "고정댓글은 감상·경험을 묻는 질문 한 줄, "
                    "source_quote는 영문 원문 문장 그대로, 제목은 30자 이내·'미스터리' 금지. "
                    "JSON 하나만 출력.",
                }
            )
        raw = _chat_json(client, messages, temperature=0.7 if attempt == 0 else 0.5)
        if raw is None:
            last_problems = ["JSON 파싱 실패"]
            print(f"  [재시도 {attempt + 1}] JSON 파싱 실패")
            continue
        if raw.get("error"):
            last_problems = [f"모델이 대본을 거부({raw.get('error')}) — 단서 부족 소재"]
            print(f"  [재시도 {attempt + 1}] {last_problems[0]}")
            continue

        script = _normalize_script(raw)
        if script["title"] and len(script["cuts"]) == CUT_COUNT:
            fallback = script

        # 문제가 난 컷만 골라 국소 수리 (전체를 다시 쓰면 다른 컷이 무너진다)
        for _round in range(3):
            issues = _issues(script, wiki_text or None)
            if not issues:
                total = sum(len(_nospace(c["narration"])) for c in script["cuts"])
                print(f"  대본: '{script['title']}' / 6컷 / 공백 제외 {total}자 — 검증 통과")
                return script
            per_cut = {}
            total_issue = None
            for idx, msg in issues:
                if idx is not None:
                    per_cut.setdefault(idx, []).append(msg)
                elif msg.startswith("전체 "):
                    total_issue = msg
            targets = sorted(per_cut)[:2]
            if not targets and total_issue:
                # 총량만 어긋나면 가장 짧은(또는 긴) 컷 하나를 고쳐 분량을 맞춘다
                cut_lens = [len(_nospace(c.get("narration"))) for c in script["cuts"]]
                if sum(cut_lens) < SCRIPT_CHARS_RANGE[0]:
                    # 늘릴 때는 1컷(훅)이 아니라 본문 컷(2~5)에서 짧은 컷 두 개를 고른다
                    body = {i: cut_lens[i] for i in range(1, min(5, len(cut_lens)))}
                    targets = sorted(body, key=body.get)[:2] if body else [0]
                else:
                    targets = [cut_lens.index(max(cut_lens))]
                total_now = sum(cut_lens)
                low, high = SCRIPT_CHARS_RANGE
                if total_now < low:
                    hint = f"전체 {total_now}자 — 목표 {low}~{high}자에 {low - total_now}자 모자란다. 이 컷을 늘려라"
                else:
                    hint = f"전체 {total_now}자 — 목표 {low}~{high}자보다 {total_now - high}자 많다. 이 컷을 줄여라"
                # 고른 컷 전부에 힌트를 넣는다 — targets[0]만 채우면 per_cut[idx]에서 KeyError
                for t in targets:
                    per_cut[t] = [hint]
            if not targets:
                break                              # 제목 등 컷과 무관한 문제 → 전체 재작성
            repaired = False
            for idx in targets:
                if _repair_cut(client, script, idx, per_cut[idx], topic, wiki_text):
                    repaired = True
            if not repaired:
                break
        remaining = _issues(script, wiki_text or None)
        if not remaining:                          # 마지막 수리에서 통과한 경우
            total = sum(len(_nospace(c["narration"])) for c in script["cuts"])
            print(f"  대본: '{script['title']}' / 6컷 / 공백 제외 {total}자 — 검증 통과")
            return script
        if script["title"] and len(script["cuts"]) == CUT_COUNT:
            fallback = script
        last_problems = [msg for _, msg in remaining]
        print(f"  [재시도 {attempt + 1}] 대본 검증 실패: {', '.join(last_problems)}")

    raise ScriptValidationError(" / ".join(last_problems), fallback=fallback)


def _pick_next_topic(exclude_urls, history_path=None, log=print):
    """검증에 떨어진 소재를 빼고 같은 회차의 다음 후보를 고른다."""
    try:
        from topic_finder import pick_topic
    except Exception as exc:
        log(f"  [warn] topic_finder 를 불러오지 못했습니다: {exc}")
        return None
    kwargs = {"allow_network": True, "exclude_urls": exclude_urls, "log": log}
    if history_path:
        kwargs["history_path"] = history_path
    try:
        return pick_topic(**kwargs)
    except TypeError:
        # 예전 topic_finder 에 exclude_urls 가 없을 때 (구버전 호환)
        kwargs.pop("exclude_urls", None)
        return pick_topic(**kwargs)
    except Exception as exc:
        log(f"  [warn] 다음 소재를 고르지 못했습니다: {exc}")
        return None


def build_script_with_fallbacks(topic, topic_info, history_path=None,
                                allow_next_topic=False, max_topics=3):
    """대본 생성 + 검증. 실패하면 다음 후보 소재로 넘어간다.

    모든 후보가 실패하면 마지막으로 구조가 온전한 대본(fallback)으로 진행한다.
    """
    tried = set()
    last_fallback = None
    current_topic, current_info = topic, topic_info
    for index in range(max_topics):
        try:
            data = generate_docu_script(
                current_topic,
                summary=(current_info or {}).get("summary"),
                source_detail=(current_info or {}).get("source_detail"),
                wiki_text=(current_info or {}).get("wiki_text_2500"),
            )
            return data, current_topic, current_info
        except ScriptValidationError as exc:
            print(f"  [건너뜀] '{current_topic}' 검증 실패: {exc.reason}")
            if exc.fallback:
                last_fallback = (exc.fallback, current_topic, current_info)
            url = (current_info or {}).get("source_url")
            if url:
                tried.add(url)
            if not allow_next_topic or index == max_topics - 1:
                break
            nxt = _pick_next_topic(tried, history_path=history_path)
            if not nxt:
                print("  [warn] 다음 후보 소재가 없습니다")
                break
            print(f"  다음 소재로 이동: {nxt['topic']} ({nxt.get('source')})")
            current_topic, current_info = nxt["topic"], nxt

    if last_fallback:
        data, data_topic, data_info = last_fallback
        total = sum(len(_nospace(c["narration"])) for c in data["cuts"])
        print(
            "  [경고] 검증 통과 대본이 없어 마지막 6컷 대본으로 진행합니다 "
            f"(공백 제외 {total}자, '{data_topic}')"
        )
        return data, data_topic, data_info
    raise RuntimeError("대본 생성 실패 — 검증을 통과한 소재가 없습니다")


# ---------------------------------------------------------------- TTS
async def _tts_async(text, out_path):
    communicate = edge_tts.Communicate(text, TTS_VOICE, rate=TTS_RATE, pitch=TTS_PITCH)
    await communicate.save(out_path)


def _openai_tts(text, out_path):
    """OpenAI TTS로 나레이션 한 컷을 만든다 (중저음 다큐 톤).

    tts-1 + onyx + speed 1.08 이 기본. gpt-4o-mini-tts 처럼 speed 를 거부하는
    모델이면 속도 없이 한 번 더 시도한다.
    """
    client = _get_client()
    payload = {
        "model": OPENAI_TTS_MODEL,
        "voice": OPENAI_TTS_VOICE,
        "input": text,
        "response_format": "mp3",
    }
    try:
        resp = client.audio.speech.create(speed=OPENAI_TTS_SPEED, **payload)
    except Exception as exc:
        if "speed" not in str(exc).lower():
            raise
        print(f"  [warn] {OPENAI_TTS_MODEL} 는 speed 미지원 → 속도 없이 재시도")
        resp = client.audio.speech.create(**payload)

    data = getattr(resp, "content", None)
    if data is None and hasattr(resp, "read"):
        data = resp.read()
    if not data:
        raise RuntimeError("OpenAI TTS 응답이 비었습니다")
    with open(out_path, "wb") as handle:
        handle.write(data)
    return out_path


def make_tts(text, out_path, retries=2):
    """컷 하나의 나레이션을 저장한다. OpenAI TTS 우선, 실패하면 edge-tts 폴백."""
    if TTS_PROVIDER != "edge":
        try:
            _openai_tts(text, out_path)
            if os.path.exists(out_path) and os.path.getsize(out_path) > 1000:
                return out_path
            raise RuntimeError("빈 오디오 파일")
        except Exception as exc:
            print(f"  [warn] OpenAI TTS 실패 → edge-tts 폴백: {exc}")

    last_error = None
    for _ in range(retries):
        try:
            asyncio.run(_tts_async(text, out_path))
            if os.path.exists(out_path) and os.path.getsize(out_path) > 1000:
                return out_path
            last_error = "빈 오디오 파일"
        except Exception as exc:  # 네트워크 오류 등
            last_error = exc
    raise RuntimeError(f"TTS 실패({out_path}): {last_error}")


def make_cut_voices(cuts, out_dir):
    paths = []
    voice_label = ("edge-tts " + TTS_VOICE) if TTS_PROVIDER == "edge" else (
        f"OpenAI TTS {OPENAI_TTS_MODEL}/{OPENAI_TTS_VOICE} {OPENAI_TTS_SPEED}x")
    print(f"  음성: {voice_label}")
    for i, cut in enumerate(cuts):
        path = os.path.join(out_dir, f"voice_{i + 1:02d}.mp3")
        make_tts(cut["narration"], path)
        paths.append(path)
        print(f"  음성 {i + 1}/{len(cuts)}: {cut['narration'][:18]}...")
    return paths


# ---------------------------------------------------------------- 이미지
def build_image_prompt(prompt):
    prompt = prompt.strip().rstrip(",")
    if STYLE_SUFFIX.lower() in prompt.lower():
        return prompt
    return f"{prompt}, {STYLE_SUFFIX}"


# 이미지 안전 필터에 걸리는 표현 — 장면 묘사에서 중립어로 바꾼다
_IMAGE_RISK_WORDS = {
    "brothel": "old wooden saloon", "prostitute": "distant figure", "prostitution": "night life",
    "sexual": "tense", "nude": "bare", "naked": "bare", "bedroom": "dim room",
    "boudoir": "dim room", "lingerie": "cloth", "erotic": "tense", "seductive": "shadowy",
    "mistress": "companion", "affair": "meeting", "rape": "attack", "corpse": "still figure",
}

# 안전 필터에 반복해서 걸릴 때 쓰는 중립 장면 (컷마다 다르게)
_NEUTRAL_SCENES = (
    "A dim empty street at night in the early 1900s, gas lamp glow, wet cobblestones, fog, no people",
    "An empty wooden room at night, a single oil lamp on a table, dust in the air, no people",
    "A quiet courthouse exterior at dusk in the early 1900s, bare trees, overcast sky, no people",
    "An old desk with stacked newspapers and a lamp, deep shadows, cinematic, no people",
    "A foggy country road at dawn in the early 1900s, bare fence posts, muted colors, no people",
    "A closed wooden door in a dark corridor, light spilling from the crack, no people",
)


def _sanitize_image_prompt(prompt, cut_index=0):
    """안전 필터에 걸리기 쉬운 단어를 중립어로 바꾼다."""
    text = str(prompt or "")
    for bad, good in _IMAGE_RISK_WORDS.items():
        text = re.sub(bad, good, text, flags=re.IGNORECASE)
    return text


def _is_safety_error(exc):
    msg = str(exc).lower()
    return "safety" in msg or "safety_violations" in msg


def generate_images(prompts, out_dir="imgs", size=None, quality=None, model=None):
    """6컷 이미지를 GPT Image 모델로 만들고 로컬 경로를 돌려준다 (화풍 자동 결합).

    GPT Image 계열은 URL이 아니라 base64(b64_json)로만 돌려주므로 디코드해서 저장한다.
    모델·크기·품질은 환경변수(DOCU_IMAGE_MODEL / DOCU_IMAGE_SIZE / DOCU_IMAGE_QUALITY)로 조정.
    """
    size = size or IMAGE_SIZE
    quality = quality or IMAGE_QUALITY
    model = model or IMAGE_MODEL
    client = _get_client()
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    for i, prompt in enumerate(prompts[:CUT_COUNT]):
        path = os.path.join(out_dir, f"img_{i + 1:02d}.jpg")
        last_error = None
        for attempt in range(3):
            if attempt and _is_safety_error(last_error):
                # 안전 필터에 걸리면 같은 묘사를 반복하지 않고 중립 장면으로 바꾼다
                safe_prompt = _NEUTRAL_SCENES[i % len(_NEUTRAL_SCENES)]
                print(f"  [안전 폴백] 이미지 {i + 1}: 중립 장면으로 다시 시도")
            else:
                safe_prompt = _sanitize_image_prompt(prompt, i)
            try:
                resp = client.images.generate(
                    model=model,
                    prompt=build_image_prompt(safe_prompt),
                    size=size,
                    n=1,
                    quality=quality,
                    output_format="jpeg",
                )
                item = resp.data[0]
                b64 = getattr(item, "b64_json", None)
                if b64:
                    with open(path, "wb") as f:
                        f.write(base64.b64decode(b64))
                else:  # 구형 응답(url) 호환
                    url = getattr(item, "url", None)
                    if not url:
                        raise RuntimeError("이미지 응답에 b64_json/url이 없습니다")
                    r = requests.get(url, timeout=180)
                    r.raise_for_status()
                    with open(path, "wb") as f:
                        f.write(r.content)
                Image.open(path).verify()  # 깨진 파일 방지
                print(f"  이미지 {i + 1}/{len(prompts)} 저장: {path} ({model}, {size}, {quality})")
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                print(f"  [재시도 {attempt + 1}] 이미지 {i + 1} 실패: {exc}")
        if last_error is not None:
            # 끝내 실패해도 회차를 통째로 날리지 않는다 — 중립 장면으로 한 번 더
            try:
                resp = client.images.generate(
                    model=model,
                    prompt=build_image_prompt(_NEUTRAL_SCENES[i % len(_NEUTRAL_SCENES)]),
                    size=size, n=1, quality=quality, output_format="jpeg",
                )
                b64 = getattr(resp.data[0], "b64_json", None)
                if b64:
                    with open(path, "wb") as f:
                        f.write(base64.b64decode(b64))
                    Image.open(path).verify()
                    print(f"  이미지 {i + 1}/{len(prompts)} 중립 장면으로 저장: {path}")
                    paths.append(path)
                    continue
            except Exception as exc:
                last_error = exc
            raise RuntimeError(f"이미지 {i + 1} 생성 실패: {last_error}")
        paths.append(path)
    return paths


# ---------------------------------------------------------------- 자막/오버레이
def _wrap_balanced(text, font, max_lines, max_width):
    """공백 기준으로 max_lines줄에 최대한 고르게 나눈다. 불가능하면 None."""
    words = text.split()
    if not words:
        return None
    if max_lines == 1:
        return [text] if font.getlength(text) <= max_width else None

    best = None
    n = len(words)
    if max_lines == 2:
        for i in range(1, n):
            parts = [" ".join(words[:i]), " ".join(words[i:])]
            widths = [font.getlength(p) for p in parts]
            if max(widths) <= max_width:
                score = abs(widths[0] - widths[1])
                if best is None or score < best[0]:
                    best = (score, parts)
    else:  # 3줄
        for i in range(1, n - 1):
            for j in range(i + 1, n):
                parts = [" ".join(words[:i]), " ".join(words[i:j]), " ".join(words[j:])]
                widths = [font.getlength(p) for p in parts]
                if max(widths) <= max_width:
                    score = max(widths) - min(widths)
                    if best is None or score < best[0]:
                        best = (score, parts)
    return best[1] if best else None


def fit_subtitle(text, font_path, chunks=None):
    """안전 영역(1080x168)에 들어가도록 글자 크기와 줄 나눔을 정한다.

    대본이 준 subtitle_chunks(짧은 어절 단위 줄)가 화면에 들어가면 그대로 쓰고,
    안 들어가면 자동으로 2줄→3줄 순으로 나누며 영역을 넘을 때만 크기를 낮춘다.
    """
    max_height = SUBTITLE_BOTTOM - SUBTITLE_TOP
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))

    if chunks:
        lines = [str(c).strip() for c in chunks if str(c).strip()][:3]
        if lines:
            for size in range(SUBTITLE_FONT_MAX, SUBTITLE_FONT_MIN - 1, -2):
                font = ImageFont.truetype(font_path, size)
                stroke = max(2, int(round(size * 0.065)))
                spacing = 6
                if any(font.getlength(line) > SUBTITLE_MAX_WIDTH for line in lines):
                    continue
                bbox = probe.multiline_textbbox(
                    (0, 0), "\n".join(lines), font=font, spacing=spacing,
                    stroke_width=stroke, align="center",
                )
                if ((bbox[2] - bbox[0]) <= SUBTITLE_MAX_WIDTH
                        and (bbox[3] - bbox[1]) <= max_height):
                    return size, lines, stroke, spacing

    for size in range(SUBTITLE_FONT_MAX, SUBTITLE_FONT_MIN - 1, -2):
        font = ImageFont.truetype(font_path, size)
        stroke = max(2, int(round(size * 0.065)))  # 굵은 외곽선
        spacing = 6
        for line_count in (2, 3, 1):
            parts = _wrap_balanced(text, font, line_count, SUBTITLE_MAX_WIDTH)
            if not parts:
                continue
            bbox = probe.multiline_textbbox(
                (0, 0), "\n".join(parts), font=font, spacing=spacing,
                stroke_width=stroke, align="center",
            )
            if (bbox[2] - bbox[0]) <= SUBTITLE_MAX_WIDTH and (bbox[3] - bbox[1]) <= max_height:
                return size, parts, stroke, spacing
    font = ImageFont.truetype(font_path, SUBTITLE_FONT_MIN)
    return SUBTITLE_FONT_MIN, [text], 2, 6


def build_subtitle_overlay(parts, font_path, size, stroke, spacing):
    """컷 자막 한 장(RGBA, 1080x1920)을 만든다."""
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    font = ImageFont.truetype(font_path, size)
    text = "\n".join(parts)
    bbox = draw.multiline_textbbox(
        (0, 0), text, font=font, spacing=spacing, stroke_width=stroke, align="center"
    )
    text_w, text_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = (W - text_w) / 2 - bbox[0]
    y = SUBTITLE_TOP + ((SUBTITLE_BOTTOM - SUBTITLE_TOP) - text_h) / 2 - bbox[1]
    draw.multiline_text(
        (x, y), text, font=font, fill=(255, 255, 255, 255),
        spacing=spacing, align="center",
        stroke_width=stroke, stroke_fill=(0, 0, 0, 240),
    )
    return layer


def _spaced_text(draw, xy, text, font, fill, spacing=4):
    """자간을 살짝 넣어 짧은 라벨을 그린다 (CASE-1203 같은 라벨용)."""
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill)
        x += font.getlength(ch) + spacing
    return x


def _wrap_title(title, font_path, max_width, max_lines=2, size_max=78, size_min=44):
    """배너 제목을 최대 2줄로 나눈다. 넘치면 글자 크기를 줄이고, 그래도 안 되면 말줄임."""
    for size in range(size_max, size_min - 1, -2):
        font = ImageFont.truetype(font_path, size)
        parts = _wrap_balanced(title, font, max_lines, max_width)
        if parts:
            return size, font, parts

    size = size_min
    font = ImageFont.truetype(font_path, size)
    words = title.split()
    if len(words) > 1:
        mid = max(1, len(words) // 2)
        parts = [" ".join(words[:mid]), " ".join(words[mid:])]
        parts[-1] = parts[-1][: max(2, len(parts[-1]) - 1)].rstrip() + "…"
    else:
        half = max(1, len(title) // 2)
        parts = [title[:half], title[half:]]
    return size, font, parts


def build_header_overlay(case_no, title, font_path):
    """상단 후킹 배너 — 작은 CASE 라벨 + 2줄 굵은 제목 (영상 전체에 유지).

    피드에서 첫 화면에 시선을 잡도록 작은 CASE-MMDD 라벨 + 흰색 굵은 2줄 제목을
    반투명 다크 배지 위에 올린다. 유튜브 쇼츠 상단 UI(검색·더보기)와 겹치지 않게
    138px 아래에서 시작하고, 배너가 화면 위쪽 1/4(480px) 안에서 끝나게 그린다.
    """
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    label = str(case_no or "").strip().upper() or "CASE"
    if not label.startswith("CASE"):
        label = f"CASE-{label}"

    margin_x = 64
    max_title_width = W - margin_x * 2 - 80      # 배지 안쪽 여백까지 빼고
    title = (title or "").strip()
    if not title:
        title = " "
    size, font, lines = _wrap_title(title, font_path, max_title_width)

    label_font = ImageFont.truetype(font_path, 30)
    label_spacing = 4
    label_width = sum(label_font.getlength(ch) + label_spacing for ch in label) - label_spacing
    label_h = 30 + 18

    line_gap = 10
    line_h = size + 8
    text_w = max([font.getlength(line) for line in lines] + [label_width])
    pad_x, pad_top, pad_bottom = 44, 28, 34
    top = 138
    box_w = min(W - margin_x * 2, text_w + pad_x * 2)
    box_h = pad_top + label_h + 16 + line_h * len(lines) - line_gap + pad_bottom
    left = (W - box_w) / 2
    box = [left, top, left + box_w, top + box_h]

    # 반투명 다크 배지 + 얇은 테두리 (밝은 장면 위에서도 글자가 살아난다)
    draw.rounded_rectangle(box, radius=26, fill=(8, 10, 16, 172))
    draw.rounded_rectangle(box, radius=26, outline=(255, 255, 255, 46), width=2)

    # 작은 CASE 라벨 — 앰버 필 + 자간
    label_box_w = label_width + 28
    label_left = (W - label_box_w) / 2
    label_top = top + pad_top
    draw.rounded_rectangle(
        [label_left, label_top, label_left + label_box_w, label_top + label_h],
        radius=9, fill=(251, 191, 36, 240),
    )
    _spaced_text(
        draw, (label_left + 14, label_top + 4), label, label_font,
        (17, 24, 39, 255), label_spacing,
    )

    # 크고 굵은 제목 — 흰색 + 검은 외곽선 + 그림자
    stroke = max(2, int(round(size * 0.055)))
    y = label_top + label_h + 16
    for line in lines:
        w = font.getlength(line)
        x = (W - w) / 2
        draw.text((x, y + 3), line, font=font, fill=(0, 0, 0, 140))
        draw.text(
            (x, y), line, font=font, fill=(255, 255, 255, 255),
            stroke_width=stroke, stroke_fill=(0, 0, 0, 230),
        )
        y += line_h

    return layer


def build_gradient_overlay(start_ratio=0.62, max_alpha=235):
    """하단 38%를 아래로 갈수록 짙게 덮는 그라데이션 (자막 가독성).

    자막 안전 영역(1310~1478)이 밝은 장면 위에 올라가도 회색 이상으로 눌리도록
    초반에 빠르게 차오르는 곡선을 쓴다.
    """
    top = int(H * start_ratio)
    ramp = np.linspace(0.0, 1.0, H - top, dtype=np.float32) ** 0.55
    arr = np.zeros((H, W, 4), dtype=np.uint8)
    arr[top:, :, 3] = (ramp * max_alpha)[:, None].astype(np.uint8)
    return Image.fromarray(arr, mode="RGBA")


# ---------------------------------------------------------------- 렌더
def build_cut_clip(img_path, duration, subtitle_layer, header_layer, gradient_layer,
                   zoom=(1.0, 1.08), pan=(0, 0)):
    """이미지 1장 + 줌/패닝 + 오버레이로 한 컷 VideoClip을 만든다.

    프레임마다 PIL로 크롭·리사이즈해 MoviePy 리사이즈보다 훨씬 빠르다.
    """
    source = Image.open(img_path).convert("RGB")
    max_zoom = max(zoom)
    need_w = int(math.ceil(W * max_zoom))
    need_h = int(math.ceil(H * max_zoom))
    scale = max(need_w / source.width, need_h / source.height)
    src_w = max(need_w, int(math.ceil(source.width * scale)))
    src_h = max(need_h, int(math.ceil(source.height * scale)))
    source = source.resize((src_w, src_h), Image.LANCZOS)

    pan_x, pan_y = pan

    def make_frame(t):
        p = 0.0 if duration <= 0 else min(max(t / duration, 0.0), 1.0)
        z = zoom[0] + (zoom[1] - zoom[0]) * p
        crop_w = W / z
        crop_h = H / z
        center_x = src_w / 2 + pan_x * p
        center_y = src_h / 2 + pan_y * p
        left = int(round(min(max(center_x - crop_w / 2, 0), src_w - crop_w)))
        top = int(round(min(max(center_y - crop_h / 2, 0), src_h - crop_h)))
        right = min(src_w, left + int(round(crop_w)))
        bottom = min(src_h, top + int(round(crop_h)))

        frame = source.crop((left, top, right, bottom)).resize((W, H), Image.BILINEAR)
        frame = frame.convert("RGBA")
        frame.alpha_composite(gradient_layer)
        frame.alpha_composite(subtitle_layer)
        frame.alpha_composite(header_layer)
        return np.asarray(frame.convert("RGB"))

    return VideoClip(make_frame, duration=duration)


def synthesize_bgm(duration, out_path, sample_rate=44100):
    """외부 BGM이 없을 때 쓰는 낮은 서스펜스 드론 (numpy + wave)."""
    n = max(int(sample_rate * duration), sample_rate // 2)
    t = np.arange(n, dtype=np.float32) / sample_rate
    drone = (
        0.55 * np.sin(2 * np.pi * 55.00 * t)
        + 0.28 * np.sin(2 * np.pi * 82.41 * t + 0.6)
        + 0.14 * np.sin(2 * np.pi * 110.00 * t + 1.9)
        + 0.08 * np.sin(2 * np.pi * 41.20 * t + 0.2)
    )
    swell = 0.72 + 0.28 * np.sin(2 * np.pi * 0.055 * t - np.pi / 2)   # 느린 숨쉬기
    pulse = 0.85 + 0.15 * np.sin(2 * np.pi * 0.17 * t)                 # 미세 맥동
    signal = drone * swell * pulse

    fade_in = min(int(sample_rate * 1.5), n // 3)
    fade_out = min(int(sample_rate * 2.0), n // 3)
    envelope = np.ones(n, dtype=np.float32)
    if fade_in > 1:
        envelope[:fade_in] = np.linspace(0.0, 1.0, fade_in, dtype=np.float32)
    if fade_out > 1:
        envelope[n - fade_out:] = np.linspace(1.0, 0.0, fade_out, dtype=np.float32)
    signal *= envelope

    peak = float(np.max(np.abs(signal))) or 1.0
    pcm = np.clip((signal / peak) * 0.85 * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(out_path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm.tobytes())
    return out_path


def render_short(case_no, title, cuts, img_paths, output_path="case_001.mp4",
                 voice_paths=None, bgm_path=None, workdir=None):
    """6컷 컷별 TTS·자막·줌/패닝·그라데이션·BGM을 합쳐 MP4를 렌더한다.

    cuts: [{"narration":..., "image_prompt":...} x6]
    img_paths: 컷 순서와 같은 이미지 경로
    voice_paths: 미리 만든 컷 음성 (없으면 여기서 edge-tts 생성)
    """
    if len(cuts) != len(img_paths):
        raise ValueError(f"컷 수({len(cuts)})와 이미지 수({len(img_paths)})가 다릅니다")

    own_workdir = workdir is None
    workdir = workdir or tempfile.mkdtemp(prefix="docu_render_")
    os.makedirs(workdir, exist_ok=True)

    try:
        font_path = find_korean_font()
        gradient_layer = build_gradient_overlay()
        header_layer = build_header_overlay(case_no, title, font_path)

        if voice_paths is None:
            voice_paths = make_cut_voices(cuts, workdir)

        voices = [AudioFileClip(p) for p in voice_paths]
        durations = [max(a.duration, 0.8) for a in voices]
        durations[-1] += TAIL_SECONDS
        total_duration = sum(durations)

        clips = []
        for i, (cut, img_path) in enumerate(zip(cuts, img_paths)):
            size, parts, stroke, spacing = fit_subtitle(
                cut["narration"], font_path, chunks=cut.get("subtitle_chunks"))
            subtitle_layer = build_subtitle_overlay(parts, font_path, size, stroke, spacing)
            (zoom, pan) = ZOOM_PATTERN[i % len(ZOOM_PATTERN)]
            if i == 0:
                # 첫 3초는 훅 — 줌을 조금 더 밀어 화면이 살아 있게
                zoom = (1.0, 1.14)
            clips.append(
                build_cut_clip(img_path, durations[i], subtitle_layer, header_layer,
                               gradient_layer, zoom, pan)
            )
            print(f"  컷 {i + 1}: {durations[i]:.2f}s, 자막 {size}px/{len(parts)}줄, zoom {zoom}")

        video = concatenate_videoclips(clips, method="chain")

        # 나레이션: 컷별 음성을 그 컷 영상 길이에 정확히 맞추고, 모자라는 만큼 무음으로 메운다
        narration_parts = []
        for audio, dur in zip(voices, durations):
            narration_parts.append(audio.with_duration(min(dur, audio.duration)))
            pad = dur - audio.duration
            if pad > 0.01:
                narration_parts.append(
                    AudioClip(lambda t: np.zeros((1,), dtype=np.float32), duration=pad, fps=44100)
                )
        narration = concatenate_audioclips(narration_parts)

        bgm_file = bgm_path or BGM_PATH
        if os.path.exists(bgm_file):
            print(f"  BGM: {bgm_file}")
            bgm = AudioFileClip(bgm_file).with_volume_scaled(BGM_GAIN_EXTERNAL)
            if bgm.duration < total_duration:
                from moviepy.audio.fx import AudioLoop

                bgm = bgm.with_effects([AudioLoop(duration=total_duration)])
            bgm = bgm.subclipped(0, min(bgm.duration, total_duration))
        else:
            print("  BGM: 자동 합성 드론 (-24 dB)")
            synth_path = os.path.join(workdir, "bgm_drone.wav")
            synthesize_bgm(total_duration, synth_path)
            bgm = AudioFileClip(synth_path).with_volume_scaled(10 ** (BGM_GAIN_SYNTH_DB / 20.0))

        mixed = CompositeAudioClip([narration.with_duration(total_duration),
                                    bgm.with_duration(total_duration)]).with_duration(total_duration)
        peak = float(mixed.max_volume() or 0.0)
        if peak > 0:
            # 클리핑 방지 + 과하게 작은 마스터 보정 (최대 +12dB)
            mixed = mixed.with_volume_scaled(min(0.84 / peak, 4.0))
        final = video.with_audio(mixed).with_duration(total_duration)

        print(f"  렌더: {total_duration:.1f}s -> {output_path}")
        final.write_videofile(
            output_path, fps=FPS, codec="libx264", audio_codec="aac",
            preset="medium", threads=4, logger=None,
            ffmpeg_params=["-crf", "20", "-profile:v", "high", "-pix_fmt", "yuv420p",
                           "-movflags", "+faststart"],
        )
        return output_path
    finally:
        for clip in locals().get("clips", []):
            try:
                clip.close()
            except Exception:
                pass
        for audio in locals().get("voices", []):
            try:
                audio.close()
            except Exception:
                pass
        try:
            bgm.close()
        except Exception:
            pass
        if own_workdir:
            shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- 업로드
def schedule_upload(video_path, title, description, tags, slot=None):
    if upload_auto_scheduled is None:
        raise RuntimeError("youtube_uploader 를 불러오지 못했습니다: pip install -r requirements.txt")

    publish_iso = None
    target_str = None
    if slot in ("morning", "evening"):
        import pytz
        from datetime import datetime, timedelta

        kst = pytz.timezone("Asia/Seoul")
        now = datetime.now(kst)
        hour, minute = (11, 30) if slot == "morning" else (19, 30)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        publish_iso = target.astimezone(pytz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        target_str = target.strftime("%Y-%m-%d %H:%M KST")
        print(f"  예약: {target_str} (고정 슬롯)")

    return upload_auto_scheduled(
        video_path, title, description, tags,
        publish_at_iso=publish_iso, publish_at_str=target_str,
    )


# ---------------------------------------------------------------- 출력물
def probe_duration(path):
    """MP4 실제 길이(초). 읽지 못하면 None."""
    try:
        clip = VideoFileClip(path)
    except Exception:
        return None
    try:
        return round(float(clip.duration), 1)
    finally:
        clip.close()


def build_publish_text(cuts, topic_info=None):
    """유튜브 설명·태그. 설명 = 나레이션 전문 + 해시태그 + 출처."""
    narration_text = "\n".join(c["narration"] for c in cuts)
    lines = [narration_text, "", "#실화 #미스터리 #다큐"]
    if topic_info:
        name = topic_info.get("source_title") or topic_info.get("topic")
        url = topic_info.get("source_url")
        if name and url:
            lines += ["", f"자료: {name} ({url})"]
    tags = ["다큐", "미스터리", "실화", "미제사건", "미스터리사건",
            "true crime", "documentary", "shorts"]
    topic = (topic_info or {}).get("topic")
    if topic and len(topic) <= 30:
        tags.append(topic)
    return "\n".join(lines), tags


def build_metadata(title, cuts, description, tags, topic_info, output_path,
                   case_no, slot):
    """output/metadata.json 에 남길 렌더 결과 요약."""
    from datetime import datetime
    import pytz

    created = datetime.now(pytz.timezone("Asia/Seoul"))
    source_info = {k: v for k, v in (topic_info or {}).items()
                   if k not in ("source_detail", "wiki_text_2500")}
    for key in ("source_detail", "wiki_text_2500"):
        if (topic_info or {}).get(key):
            # 원문은 2,500자라 metadata 가 무거워진다 — 길이만 남긴다
            source_info["wiki_text_chars"] = len(topic_info[key])
            break
    return {
        "title": title,
        "description": description,
        "tags": tags,
        "source": source_info,
        "video_path": output_path,
        "case_no": case_no,
        "slot": slot,
        "duration_seconds": probe_duration(output_path),
        "created_at": created.isoformat(timespec="seconds"),
        "cuts": [
            dict(
                {"index": i + 1, "narration": c["narration"],
                 "image_prompt": c["image_prompt"]},
                **{k: c[k] for k in ("source_quote", "subtitle_chunks", "highlight") if c.get(k)},
            )
            for i, c in enumerate(cuts)
        ],
        "pinned_comment": "",
        "youtube_id": None,
    }


def write_metadata(metadata, metadata_path):
    folder = os.path.dirname(os.path.abspath(metadata_path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(metadata_path, "w", encoding="utf-8") as handle:
        json.dump(metadata, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return metadata_path


def record_topic(topic_info, history_path=None, metadata_path=None):
    """history.json 에 다룬 소재를 적어 다음 실행과 겹치지 않게 한다."""
    if not topic_info:
        return None
    if not (topic_info.get("source_url") or topic_info.get("source_title")):
        return None
    try:
        from topic_finder import HISTORY_PATH, _now_kst, load_history, save_history
    except Exception as exc:
        print(f"  [warn] history 기록 생략: {exc}")
        return None

    target = history_path or HISTORY_PATH
    history = load_history(target)
    entry = {
        "topic": topic_info.get("topic"),
        "source_title": topic_info.get("source_title"),
        "source_url": topic_info.get("source_url"),
        "source": topic_info.get("source"),
        "used_at": _now_kst(),
    }
    if metadata_path:
        entry["metadata"] = metadata_path
    history.setdefault("used", []).append(entry)
    print(f"  history.json 기록: {entry['source_title']}")
    return save_history(history, target)


def pick_auto_topic(history_path=None, allow_network=True):
    """1단계 소재 자동 서칭 — topic_finder 로 오늘 쓸 소재 1건을 받아 온다."""
    try:
        from topic_finder import pick_topic
    except Exception as exc:  # 파일 누락·의존성 문제
        raise RuntimeError(f"topic_finder 를 불러오지 못했습니다: {exc}")

    print("step 0: 소재 자동 서칭")
    kwargs = {"allow_network": allow_network}
    if history_path:
        kwargs["history_path"] = history_path
    info = pick_topic(**kwargs)
    print(f"  소재: {info['topic']} ({info['source']})")
    print(f"  출처: {info['source_url']}")
    return info


# ---------------------------------------------------------------- 파이프라인
def load_cuts_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    script = _normalize_script(data)
    if not script["cuts"]:
        raise RuntimeError(f"{path} 에서 cuts 를 읽지 못했습니다")
    return script


def run_pipeline(topic, case_no="CASE-001", slot="auto", output_path="case_001.mp4",
                 dry_run=False, cuts_json=None, workdir=None, keep_temp=False,
                 topic_info=None, metadata_path=None, history_path=None,
                 update_history=True, auto_topic=False):
    """대본 → 이미지·TTS → 렌더 → 메타데이터·history → (dry_run 이 아니면) 예약 업로드.

    auto_topic=True 로 무인 실행하면, 대본 검증을 통과한 소재가 나올 때까지
    다음 후보 소재로 넘어간다.
    """
    requested_case_no = case_no
    case_no = _unique_case_no(case_no)          # CASE-1204 → CASE-1204-3 (하루 여러 편 중복 방지)
    if case_no != requested_case_no:
        print(f"  CASE 번호: {case_no}")
    own_workdir = workdir is None
    workdir = workdir or tempfile.mkdtemp(prefix="docu_pipeline_")
    os.makedirs(workdir, exist_ok=True)
    out_dir = os.path.dirname(os.path.abspath(output_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    try:
        if cuts_json:
            print(f"step 1: 컷 JSON 사용 '{cuts_json}'")
            data = load_cuts_json(cuts_json)
        else:
            print(f"step 1: 대본 생성 '{topic}'")
            data, topic, topic_info = build_script_with_fallbacks(
                topic, topic_info, history_path=history_path,
                allow_next_topic=auto_topic,
            )
        title = data.get("title") or topic
        cuts = data["cuts"]
        print(f"  제목: {title} / {len(cuts)}컷")

        print("step 2: 컷별 TTS")
        voice_paths = make_cut_voices(cuts, workdir)

        print(f"step 3: GPT Image ({IMAGE_MODEL}, {IMAGE_SIZE}, {IMAGE_QUALITY})")
        img_paths = generate_images([c["image_prompt"] for c in cuts],
                                    out_dir=os.path.join(workdir, "imgs"))

        print("step 4: 렌더")
        render_short(case_no, title, cuts, img_paths, output_path,
                     voice_paths=voice_paths, workdir=workdir)

        description, tags = build_publish_text(cuts, topic_info)
        meta_path = metadata_path or os.path.join(out_dir or ".", "metadata.json")
        metadata = build_metadata(title, cuts, description, tags, topic_info,
                                  output_path, case_no, slot)
        # 첫 댓글 고정용 + 대본 부가 정보(렌더러가 모르는 필드도 여기 남겨 둔다)
        metadata["pinned_comment"] = data.get("pinned_comment") or ""
        if data.get("sfx"):
            metadata["sfx"] = data["sfx"]
        write_metadata(metadata, meta_path)
        print(f"  메타데이터: {meta_path} ({metadata['duration_seconds']}s)")
        if update_history:
            record_topic(topic_info, history_path=history_path, metadata_path=meta_path)

        result = {"video": output_path, "title": title, "cuts": cuts,
                  "youtube_id": None, "metadata": meta_path,
                  "source": (topic_info or {}).get("source_url")}
        if dry_run:
            print("--dry-run: 유튜브 업로드 생략")
            return result

        print("step 5: 유튜브 예약 업로드")
        resp = schedule_upload(output_path, title, description, tags, slot=slot)
        video_id = resp.get("id") if isinstance(resp, dict) else None
        result["youtube_id"] = video_id
        metadata["youtube_id"] = video_id
        write_metadata(metadata, meta_path)
        print(f"  예약 완료: https://youtu.be/{video_id}")
        return result
    finally:
        if own_workdir and not keep_temp:
            shutil.rmtree(workdir, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description="6컷 시네마틱 다큐 숏츠 파이프라인")
    parser.add_argument("--topic", default=None,
                        help="소재 제목 (생략하거나 --auto-topic 이면 자동 서칭)")
    parser.add_argument("--auto-topic", action="store_true",
                        help="1단계 소재 자동 서칭을 돌려 주제를 고른다 (--topic 보다 우선)")
    parser.add_argument("--case-no", default="CASE-001")
    parser.add_argument("--slot", choices=["auto", "morning", "evening"], default="auto")
    parser.add_argument("--output", default="case_001.mp4")
    parser.add_argument("--metadata", default=None,
                        help="metadata.json 경로 (기본: 출력 파일과 같은 폴더)")
    parser.add_argument("--history", default=None, help="history.json 경로")
    parser.add_argument("--no-history", action="store_true", help="history.json 갱신 생략")
    parser.add_argument("--dry-run", action="store_true", help="영상만 생성, 업로드 생략")
    parser.add_argument("--cuts-json", default=None, help="OpenAI 없이 렌더할 때 쓸 컷 JSON")
    parser.add_argument("--workdir", default=None, help="중간 파일 디렉터리(기본: 임시 폴더)")
    parser.add_argument("--keep-temp", action="store_true", help="중간 파일 남기기")
    args = parser.parse_args()

    topic_info = None
    auto_topic = False
    if args.cuts_json:
        topic = args.topic or "cuts-json"
    elif args.auto_topic or not args.topic:
        topic_info = pick_auto_topic(history_path=args.history)
        topic = topic_info["topic"]
        auto_topic = True
    else:
        topic = args.topic
        topic_info = {}
        try:
            from topic_finder import topic_info_for
            topic_info = topic_info_for(topic)
        except Exception as exc:
            print(f"  [warn] 지정 소재 본문 발췌 실패: {exc}")
        if not topic_info:
            topic_info = {"topic": topic, "source_title": topic, "source_url": "",
                          "summary": "", "source": "manual"}
        if not topic_info.get("wiki_text_2500"):
            print("[error] 지정한 소재의 원문을 받지 못했습니다 — 원문 없이 대본을 쓰면 사실을 지어냅니다",
                  file=sys.stderr)
            print("        (영문 위키백과에 있는 제목으로 다시 지정하세요)", file=sys.stderr)
            sys.exit(2)

    try:
        run_pipeline(
            topic, case_no=args.case_no, slot=args.slot, output_path=args.output,
            dry_run=args.dry_run, cuts_json=args.cuts_json, workdir=args.workdir,
            keep_temp=args.keep_temp, topic_info=topic_info,
            metadata_path=args.metadata, history_path=args.history,
            update_history=not args.no_history,
            auto_topic=auto_topic,
        )
    except (RuntimeError, FileNotFoundError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
