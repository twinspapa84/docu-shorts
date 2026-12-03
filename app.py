# -*- coding: utf-8 -*-
"""1분 다큐 실화 스튜디오 (Streamlit) — main.run_pipeline 실제 연결.

실행:  streamlit run app.py
영상만 미리 뽑아 보려면 '영상만 생성' 을 켜 두면 된다(유튜브 업로드 생략).
"""

import os
import sys
import tempfile

import streamlit as st

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

st.set_page_config(page_title="1분 다큐 실화 스튜디오", layout="centered")

st.title("🎬 1분 다큐 실화 스튜디오")
st.caption("6컷 시네마틱 다큐 숏츠 제작 → 유튜브 자동 예약(11:30 / 19:30 KST)")

SLOTS = {
    "다음 골든타임 자동 (11:30 / 19:30)": "auto",
    "오전 11:30": "morning",
    "저녁 19:30": "evening",
}

with st.sidebar:
    st.header("설정")
    api_key_input = st.text_input(
        "OPENAI_API_KEY",
        type="password",
        value=os.environ.get("OPENAI_API_KEY", ""),
        help="대본(gpt-4o-mini)과 이미지(DALL-E 3) 생성에 사용합니다.",
    )
    st.caption(
        "무인 업로드는 `client_secret.json` → `python youtube_uploader.py --authorize` "
        "로 만든 `token.json`(또는 YOUTUBE_TOKEN_JSON)이 있어야 동작합니다."
    )

topic = st.text_input("소재 주제", value="알카트라즈 감옥 탈출 미스터리")
case_no = st.text_input("CASE 번호", value="CASE-001")
slot_label = st.radio("예약 발행 타겟", list(SLOTS.keys()))
dry_run = st.checkbox("영상만 생성 (유튜브 업로드 안 함)", value=True)

if st.button("🚀 숏츠 제작 시작", use_container_width=True):
    if not topic.strip():
        st.error("소재 주제를 입력하세요.")
        st.stop()

    if api_key_input.strip():
        os.environ["OPENAI_API_KEY"] = api_key_input.strip()
    if not os.environ.get("OPENAI_API_KEY", "").strip():
        st.error("OPENAI_API_KEY 가 필요합니다. 사이드바에 입력하거나 환경변수로 설정하세요.")
        st.stop()

    import main as pipeline  # 무거운 의존성은 클릭 시점에 로드

    workdir = tempfile.mkdtemp(prefix="docu_ui_")
    output_path = os.path.join(workdir, f"{case_no.strip() or 'CASE-001'}.mp4")
    progress = st.progress(0.0, text="대본 생성 중...")

    try:
        progress.progress(0.15, text="① 대본·장면 프롬프트 생성")
        progress.progress(0.35, text="② 컷별 TTS · DALL-E 이미지")
        result = pipeline.run_pipeline(
            topic.strip(),
            case_no=case_no.strip() or "CASE-001",
            slot=SLOTS[slot_label],
            output_path=output_path,
            dry_run=dry_run,
            workdir=workdir,
            keep_temp=True,
        )
        progress.progress(0.9, text="③ 렌더링·업로드")
    except Exception as exc:  # 사용자에게 원인을 그대로 보여 준다
        progress.empty()
        st.error(f"실패: {exc}")
        st.exception(exc)
        st.stop()

    progress.progress(1.0, text="완료")
    st.success(f"영상 생성 완료 — {result.get('title', '')}")

    video_path = result.get("video")
    if video_path and os.path.exists(video_path):
        st.video(video_path)
        with open(video_path, "rb") as handle:
            st.download_button(
                "MP4 다운로드",
                handle.read(),
                file_name=os.path.basename(video_path),
                mime="video/mp4",
                use_container_width=True,
            )

    if result.get("youtube_id"):
        st.markdown(f"예약 업로드: https://youtu.be/{result['youtube_id']}")
    elif dry_run:
        st.info("영상만 생성했습니다. 업로드하려면 '영상만 생성' 을 끄고 다시 실행하세요.")

    with st.expander("대본 6컷 보기"):
        for index, cut in enumerate(result.get("cuts", []), start=1):
            st.markdown(f"**{index}컷** — {cut['narration']}")
            st.caption(cut["image_prompt"])
