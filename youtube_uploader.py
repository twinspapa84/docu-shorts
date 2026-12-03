#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YouTube 예약 업로드 (무인 실행 지원).

무인 업로드 경로
  YOUTUBE_TOKEN_JSON  환경변수에 OAuth 토큰 JSON 문자열을 넣거나,
  token.json 파일을 이 스크립트 옆에 둔다.
  → Credentials.from_authorized_user_info + creds.refresh(Request()) 로
    브라우저 창(run_local_server) 없이 바로 예약 업로드한다.

최초 1회만
  client_secret.json (또는 YOUTUBE_CLIENT_SECRET_JSON) 을 두고
      python youtube_uploader.py --authorize
  로 브라우저 인증을 한 번 통과하면 token.json 이 저장된다.
  토큰이 전혀 없을 때만 로컬 브라우저 인증으로 넘어간다.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta

import pytz

# 구글 패키지가 없어도 모듈은 살아 있게 두고, 실제 인증/업로드 시점에 안내한다.
GOOGLE_IMPORT_ERROR = None
try:
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
except ImportError as exc:  # pragma: no cover
    GOOGLE_IMPORT_ERROR = exc


def _require_google():
    if GOOGLE_IMPORT_ERROR is not None:
        raise RuntimeError(
            "구글 API 패키지가 없습니다. `pip install -r requirements.txt` 로 설치하세요 "
            f"(원인: {GOOGLE_IMPORT_ERROR})"
        )

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.environ.get("YOUTUBE_TOKEN_FILE") or os.path.join(BASE_DIR, "token.json")
CLIENT_SECRET_FILE = os.environ.get("YOUTUBE_CLIENT_SECRET_FILE") or os.path.join(
    BASE_DIR, "client_secret.json"
)
CHUNK_RETRIES = 5

AUTHORIZE_HELP = (
    "YouTube 무인 업로드 준비물:\n"
    "  1) Google Cloud Console > API 및 서비스 > 사용자 인증 정보 > "
    "OAuth 클라이언트 ID(데스크톱 앱) JSON 을 client_secret.json 으로 저장\n"
    "  2) python youtube_uploader.py --authorize  (브라우저 인증 1회) → token.json 생성\n"
    "  3) 이후 실행에서는 token.json(또는 YOUTUBE_TOKEN_JSON) 만 있으면 브라우저 없이 예약 업로드\n"
)


# ---------------------------------------------------------------- 예약 시간
def get_next_publish_time(now=None):
    """다음 11:30 / 19:30 KST 를 (UTC ISO, KST 표시) 로 돌려준다."""
    kst = pytz.timezone("Asia/Seoul")
    now = now or datetime.now(kst)
    if now.tzinfo is None:
        now = kst.localize(now)

    morning = now.replace(hour=11, minute=30, second=0, microsecond=0)
    evening = now.replace(hour=19, minute=30, second=0, microsecond=0)

    if now < morning:
        target = morning
    elif now < evening:
        target = evening
    else:
        target = morning + timedelta(days=1)

    utc_time = target.astimezone(pytz.utc)
    return utc_time.strftime("%Y-%m-%dT%H:%M:%SZ"), target.strftime("%Y-%m-%d %H:%M KST")


# ---------------------------------------------------------------- 인증
def save_token(credentials):
    """토큰을 token.json 에 저장(소유자만 읽기)."""
    data = credentials.to_json()
    with open(TOKEN_FILE, "w", encoding="utf-8") as handle:
        handle.write(data)
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass
    return TOKEN_FILE


def _client_config():
    """client_secret.json 경로 또는 YOUTUBE_CLIENT_SECRET_JSON(dict) 을 돌려준다."""
    raw = os.environ.get("YOUTUBE_CLIENT_SECRET_JSON", "").strip()
    if raw:
        try:
            return json.loads(raw), None
        except json.JSONDecodeError as exc:
            raise RuntimeError("YOUTUBE_CLIENT_SECRET_JSON 이 올바른 JSON 이 아닙니다.") from exc
    if os.path.exists(CLIENT_SECRET_FILE):
        return None, CLIENT_SECRET_FILE
    raise RuntimeError("client_secret.json(또는 YOUTUBE_CLIENT_SECRET_JSON)이 필요합니다.\n" + AUTHORIZE_HELP)


def run_authorize_flow(port=0):
    """최초 1회 브라우저 인증 → token.json 저장."""
    _require_google()
    config, path = _client_config()
    if path:
        flow = InstalledAppFlow.from_client_secrets_file(path, SCOPES)
    else:
        flow = InstalledAppFlow.from_client_config(config, SCOPES)
    print("브라우저에서 Google 계정 인증을 완료하세요 (채널: 숏츠 업로드용 계정)...")
    credentials = flow.run_local_server(port=port, open_browser=True)
    print("토큰 저장: " + save_token(credentials))
    return credentials


def _credentials_from_env_or_file():
    raw = os.environ.get("YOUTUBE_TOKEN_JSON", "").strip()
    if raw:
        try:
            info = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("YOUTUBE_TOKEN_JSON 값이 올바른 JSON 이 아닙니다.") from exc
        try:
            return Credentials.from_authorized_user_info(info, SCOPES)
        except (ValueError, KeyError) as exc:
            raise RuntimeError(
                "YOUTUBE_TOKEN_JSON 에 refresh_token/client_id/client_secret 이 빠졌습니다. "
                "`python youtube_uploader.py --authorize` 로 만든 token.json 내용을 그대로 넣으세요."
            ) from exc
    if os.path.exists(TOKEN_FILE):
        return Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    return None


def get_credentials(allow_interactive=False):
    """저장된 토큰을 갱신해 쓰고, 토큰이 전혀 없을 때만 브라우저 인증."""
    _require_google()
    credentials = _credentials_from_env_or_file()
    from_env = bool(os.environ.get("YOUTUBE_TOKEN_JSON", "").strip())

    if credentials is not None:
        if credentials.expired and credentials.refresh_token:
            try:
                credentials.refresh(Request())
            except RefreshError as exc:
                raise RuntimeError(
                    "토큰 자동 갱신 실패(만료/취소). "
                    "`python youtube_uploader.py --authorize` 로 다시 인증해 "
                    f"token.json 을 새로 만드세요. (원인: {exc})"
                ) from exc
            if not from_env:
                try:
                    save_token(credentials)
                except OSError:
                    pass
        if credentials.valid:
            return credentials
        if not allow_interactive:
            raise RuntimeError(
                "저장된 토큰이 유효하지 않고 refresh_token 도 없습니다. 재인증이 필요합니다.\n"
                + AUTHORIZE_HELP
            )

    if not allow_interactive:
        raise RuntimeError(
            "YouTube 인증 정보가 없습니다(token.json / YOUTUBE_TOKEN_JSON).\n" + AUTHORIZE_HELP
        )
    return run_authorize_flow()


# ---------------------------------------------------------------- 업로드
def _build_youtube(credentials=None):
    credentials = credentials or get_credentials(allow_interactive=False)
    return build("youtube", "v3", credentials=credentials, cache_discovery=False)


def upload_auto_scheduled(file_path, title, description, tags,
                          publish_at_iso=None, publish_at_str=None, credentials=None):
    """영상을 비공개로 올리고 publishAt 예약을 건다 (브라우저 불필요)."""
    _require_google()
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"영상 파일이 없습니다: {file_path}")

    if publish_at_iso is None:
        publish_at_iso, publish_at_str = get_next_publish_time()
    print("예약 발행 목표 시간: " + publish_at_str)

    youtube = _build_youtube(credentials)

    body = {
        "snippet": {
            "title": (title or "다큐 숏츠")[:100],
            "description": (description or "")[:4900],
            "tags": [t for t in (tags or []) if t][:30],
            "categoryId": "27",
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_at_iso,
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(file_path, chunksize=-1, resumable=True, mimetype="video/*")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    attempt = 0
    while response is None:
        try:
            status, response = request.next_chunk()
        except HttpError as exc:
            if exc.resp.status in (500, 502, 503, 504) and attempt < CHUNK_RETRIES:
                attempt += 1
                print(f"업로드 재시도 {attempt}/{CHUNK_RETRIES} (HTTP {exc.resp.status})")
                continue
            raise
        if status:
            print("업로드 진행률: " + str(int(status.progress() * 100)) + "%")

    print("유튜브 예약 완료 (" + publish_at_str + "): https://youtu.be/" + response["id"])
    return response


# ---------------------------------------------------------------- CLI
def main():
    parser = argparse.ArgumentParser(description="YouTube 예약 업로드 도우미")
    parser.add_argument("--authorize", action="store_true",
                        help="최초 1회 브라우저 인증으로 token.json 생성")
    parser.add_argument("--check", action="store_true",
                        help="저장된 토큰으로 인증 상태와 다음 예약 시간만 확인")
    args = parser.parse_args()

    try:
        if args.authorize:
            run_authorize_flow()
            print("인증 완료. 이제 YOUTUBE_TOKEN_JSON 없이 token.json 만으로 업로드됩니다.")
            return

        iso, kst = get_next_publish_time()
        print("다음 예약 시간: " + kst + " (" + iso + ")")
        if args.check:
            get_credentials(allow_interactive=False)
            print("인증 정보 확인 완료: 무인 업로드 가능")
    except RuntimeError as exc:  # 사용자에게 안내문만 보여 준다
        print("\n[오류] " + str(exc), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
