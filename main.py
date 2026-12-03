#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""docu-shorts 통합 파이프라인 (main.py)

MoviePy v2.x + Pillow 기반 6컷 시네마틱 다큐 숏츠 생성기.

  1단계  gpt-4o-mini → 제목 + 6컷(나레이션 45~55자 / 영어 이미지 프롬프트) JSON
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

TOTAL_CHARS_RANGE = (340, 420)     # 대본 전체 나레이션 목표 분량 (약 45초)
CUT_CHARS_RANGE = (55, 70)         # 컷당 나레이션 목표 분량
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


# ---------------------------------------------------------------- 대본
SCRIPT_PROMPT = (
    "한국어 유튜브 쇼츠(9:16 세로, 약 45초)용 실화 미스터리 다큐 대본을 6컷으로 써라.\n"
    "주제: {topic}\n\n"
    "말투(가장 중요):\n"
    "- 유튜브 미스터리 다큐 내레이터가 시청자에게 조용히 이야기해 주듯 쓴다. 구어체\n"
    "- '~했습니다. ~였습니다.' 보고서체 나열은 금지. 컷 1부터 6까지 하나의 이야기로 이어져야 한다\n"
    "- 앞 컷에서 남긴 궁금증을 다음 컷이 이어받게 쓴다 "
    "(예: '~했는데요', '~였죠', '그런데 이상한 점이 있었습니다', '도대체 그날 무슨 일이 있었던 걸까요?')\n"
    "- 문장은 짧게 끊되 말하듯 자연스럽게. 감정은 절제하고 사실만. 추측은 추측이라고만 말한다\n"
    "- narration은 자막으로도 나간다: 한글·숫자·기본 문장부호만 쓴다. "
    "영문·한자·괄호 병기·따옴표·이모지·번호·불릿 금지. 외국 이름은 한글 표기만\n\n"
    "첫 3초 훅 (컷 1) — 스크롤을 멈추게 하는 한 문장:\n"
    "- 뉴스 리포트식 도입은 금지. '2024년 3월, 부산에서 한 남성이 실종되었습니다'처럼 "
    "날짜·연도·장소·인물을 차례로 나열하며 시작하지 마라\n"
    "- 사건에서 가장 충격적인 순간이나 기이한 의문을 첫 문장에 바로 던진다 "
    "(예: '아버지 차를 대신 탔을 뿐인데, 시동이 걸리자마자 폭발했습니다.', "
    "'그 남자는 12년 동안 죽은 아내와 저녁을 먹었습니다.')\n"
    "- 컷 1은 장면 하나로 끝낸다. 날짜·지명·경위는 컷 2 이후에 풀어라\n\n"
    "마무리 (컷 6) — 댓글을 부르는 질문:\n"
    "- '우리는 앞으로 어떤 이야기를 알게 될까요?', '진실은 무엇일까요?', "
    "'여러분의 생각은 어떠신가요?' 같은 추상적·번역투 마무리는 금지\n"
    "- 사건에 남은 두 가지 가설이나 쟁점을 한 문장으로 짚고, "
    "'여러분은 어느 쪽이라고 보시나요?'처럼 구체적인 양자택일 질문으로 끝낸다 "
    "(예: '경찰은 사고라고 했지만 유족은 누군가 일부러 그랬다고 봅니다. "
    "여러분은 어느 쪽이라고 보시나요?')\n\n"
    "형식:\n"
    "- title: 한국어 제목(24자 이내). 클릭을 부르는 한 문장. 따옴표·이모지·해시태그 금지\n"
    "- cuts: 정확히 6개. 각 컷은 {{\"narration\": 한국어 나레이션, \"image_prompt\": 영어 이미지 묘사}}\n"
    "- 각 narration은 공백 포함 55~70자(6컷은 질문까지 넣느라 60~80자). "
    "6컷 합계 340~420자 (약 45초 분량이다. 짧으면 안 된다)\n"
    "- image_prompt는 실존 인물의 얼굴이 아닌 장면·공간·분위기 위주 영어 묘사 1~2문장. "
    "실존 인물·정치인·유명인의 얼굴이나 이름을 넣지 말고 익명의 인물만 묘사해라. "
    "화풍·조명·필름그레인·'no text' 같은 문구는 넣지 마라(자동으로 붙는다)\n"
    "- 실제 사건이면 확인된 사실만. 확정되지 않은 내용은 단정하지 마라\n\n"
    "출력은 아래 JSON 하나만:\n"
    "{{\"title\": \"...\", \"cuts\": [{{\"narration\": \"...\", \"image_prompt\": \"...\"}}, "
    "... 총 6개]}}"
)


# 첫 3초 훅 — 날짜·연도·장소를 차례로 나열하는 뉴스 리포트체 도입을 걸러낸다
_DATE_OPENING_RE = re.compile(
    r"^\s*((19|20)\d{2}\s*년|\d{1,2}\s*월\s*\d{1,2}\s*일|지난해|그해\s*\d{1,2}\s*월)"
)

# 엔딩 — 추상적·번역투 마무리 (양자택일 질문으로 바꿔야 하는 표현)
WEAK_ENDINGS = (
    "어떤 이야기를 알게 될까요",
    "진실은 무엇일까요",
    "진실은 무엇이었을까요",
    "여러분의 생각은 어떠신가요",
    "과연 무엇이었을까요",
    "어떤 진실이 숨어",
)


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
    title = _clean_narration(str(data.get("title") or "").strip())
    cuts = []
    for item in (data.get("cuts") or [])[:CUT_COUNT]:
        if not isinstance(item, dict):
            continue
        narration = _clean_narration(str(item.get("narration") or "").strip())
        prompt = str(item.get("image_prompt") or item.get("image") or "").strip()
        if narration and prompt:
            cuts.append({"narration": narration, "image_prompt": prompt})
    return title, cuts


def _script_problems(title, cuts):
    problems = []
    if not title:
        problems.append("제목 없음")
    if len(cuts) != CUT_COUNT:
        problems.append(f"컷 {len(cuts)}개(6개 필요)")
    total = sum(len(c["narration"]) for c in cuts)
    low, high = TOTAL_CHARS_RANGE
    if cuts and not (low - 25 <= total <= high + 25):
        problems.append(f"나레이션 합계 {total}자({low}~{high}자 목표)")
    short = []
    for i, c in enumerate(cuts):
        upper = 88 if i == CUT_COUNT - 1 else 80   # 6컷은 질문까지 넣어 조금 길다
        if not (45 <= len(c["narration"]) <= upper):
            short.append(i + 1)
    if short:
        problems.append(f"{short}번 컷 길이 이탈")
    # 첫 3초 훅 — 날짜·장소 나열로 시작하면 스크롤이 넘어간다
    if cuts and _DATE_OPENING_RE.match(cuts[0]["narration"]):
        problems.append("컷 1이 날짜·장소 나열로 시작(충격 장면 훅 필요)")
    # 엔딩 — 추상적·번역투 마무리 대신 양자택일 질문
    if cuts and any(end in cuts[-1]["narration"] for end in WEAK_ENDINGS):
        problems.append("컷 6이 추상적·번역투 마무리(양자택일 질문 필요)")
    return problems


def generate_docu_script(topic, summary=None):
    """gpt-4o-mini로 제목 + 6컷 대본을 만든다. 형식이 어긋나면 1회 재시도."""
    client = _get_client()
    prompt = SCRIPT_PROMPT.format(topic=topic)
    if summary:
        prompt += (
            "\n\n참고 자료(영어 원문, 확인된 사실만 발췌):\n"
            f"{summary[:700]}\n"
            "위 자료에 있는 사실만 써라. 자료에 없는 내용은 넣지 마라. "
            "고유명사는 한국어로 자연스럽게 옮기고, 처음 나올 때만 원어를 괄호로 붙여라."
        )
    last_problems = []
    fallback = None  # 6컷은 갖췄지만 분량만 어긋난 경우 (무인 실행 보호용)
    for attempt in range(2):
        messages = [{"role": "user", "content": prompt}]
        if attempt:
            messages.append(
                {
                    "role": "user",
                    "content": "직전 출력이 기준에 맞지 않았다: "
                    + ", ".join(last_problems)
                    + ". cuts는 반드시 6개, 각 narration 55~70자(6컷 60~80자), 합계 340~420자로 다시 써라. "
                    "컷 1은 날짜·장소 나열이 아니라 사건의 가장 충격적인 장면으로 시작하고, "
                    "컷 6은 두 가지 가설을 짚은 뒤 '여러분은 어느 쪽이라고 보시나요?' 같은 질문으로 끝내라. "
                    "짧게 줄이지 말고 사건의 경위·분위기를 살려 자연스럽게 늘려라. JSON만 출력.",
                }
            )
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=messages,
            response_format={"type": "json_object"},
            temperature=0.85,
        )
        try:
            data = json.loads(resp.choices[0].message.content)
        except json.JSONDecodeError as exc:
            last_problems = [f"JSON 파싱 실패({exc})"]
            continue
        title, cuts = _normalize_script(data)
        problems = _script_problems(title, cuts)
        if not problems:
            total = sum(len(c["narration"]) for c in cuts)
            print(f"  대본: '{title}' / 6컷 / 나레이션 {total}자")
            return {"title": title, "cuts": cuts}
        if title and len(cuts) == CUT_COUNT:
            fallback = {"title": title, "cuts": cuts}
        last_problems = problems
        print(f"  [재시도 {attempt + 1}] 대본 형식 문제: {', '.join(problems)}")

    if fallback:
        total = sum(len(c["narration"]) for c in fallback["cuts"])
        print(
            "  [경고] 분량이 목표와 달라도 6컷이 완성되어 그대로 진행합니다 "
            f"(나레이션 {total}자, 문제: {', '.join(last_problems)})"
        )
        return fallback

    raise RuntimeError("대본 생성 실패: " + ", ".join(last_problems))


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
            try:
                resp = client.images.generate(
                    model=model,
                    prompt=build_image_prompt(prompt),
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


def fit_subtitle(text, font_path):
    """안전 영역(1080x168)에 들어가도록 글자 크기와 줄 나눔을 정한다.

    기본 46px을 우선하고, 긴 나레이션은 2줄→3줄 순으로 줄을 늘리며
    영역을 넘을 때만 크기를 낮춘다.
    """
    max_height = SUBTITLE_BOTTOM - SUBTITLE_TOP
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))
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
            size, parts, stroke, spacing = fit_subtitle(cut["narration"], font_path)
            subtitle_layer = build_subtitle_overlay(parts, font_path, size, stroke, spacing)
            (zoom, pan) = ZOOM_PATTERN[i % len(ZOOM_PATTERN)]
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
    return {
        "title": title,
        "description": description,
        "tags": tags,
        "source": dict(topic_info or {}),
        "video_path": output_path,
        "case_no": case_no,
        "slot": slot,
        "duration_seconds": probe_duration(output_path),
        "created_at": created.isoformat(timespec="seconds"),
        "cuts": [
            {"index": i + 1, "narration": c["narration"], "image_prompt": c["image_prompt"]}
            for i, c in enumerate(cuts)
        ],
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
    title, cuts = _normalize_script(data)
    if not cuts:
        raise RuntimeError(f"{path} 에서 cuts 를 읽지 못했습니다")
    return {"title": title, "cuts": cuts}


def run_pipeline(topic, case_no="CASE-001", slot="auto", output_path="case_001.mp4",
                 dry_run=False, cuts_json=None, workdir=None, keep_temp=False,
                 topic_info=None, metadata_path=None, history_path=None,
                 update_history=True):
    """대본 → 이미지·TTS → 렌더 → 메타데이터·history → (dry_run 이 아니면) 예약 업로드."""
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
            data = generate_docu_script(topic, summary=(topic_info or {}).get("summary"))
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
    if args.cuts_json:
        topic = args.topic or "cuts-json"
    elif args.auto_topic or not args.topic:
        topic_info = pick_auto_topic(history_path=args.history)
        topic = topic_info["topic"]
    else:
        topic = args.topic
        topic_info = {"topic": topic, "source_title": topic, "source_url": "",
                      "summary": "", "source": "manual"}

    try:
        run_pipeline(
            topic, case_no=args.case_no, slot=args.slot, output_path=args.output,
            dry_run=args.dry_run, cuts_json=args.cuts_json, workdir=args.workdir,
            keep_temp=args.keep_temp, topic_info=topic_info,
            metadata_path=args.metadata, history_path=args.history,
            update_history=not args.no_history,
        )
    except (RuntimeError, FileNotFoundError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
