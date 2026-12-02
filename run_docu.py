import os
import json
import asyncio
import requests
import edge_tts
from openai import OpenAI
from moviepy.editor import ImageClip, AudioFileClip, CompositeVideoClip, TextClip, concatenate_videoclips

client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY", "YOUR_OPENAI_API_KEY"))

def generate_docu_script(topic):
    prompt = "너는 넷플릭스 범죄/미스터리 실화 다큐멘터리 작가다. 주제 " + topic + "에 대해 50초 분량 숏츠 대본과 AI 이미지 프롬프트 6개를 JSON으로 작성하라."
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}]
    )
    return json.loads(response.choices[0].message.content)

async def make_tts(text, output_audio="voice.mp3"):
    comm = edge_tts.Communicate(text, "ko-KR-InJoonNeural", rate="+0%", pitch="-2Hz")
    await comm.save(output_audio)

def render_short(case_no, title, script, img_paths, output_path="case_001.mp4"):
    audio = AudioFileClip("voice.mp3")
    total_duration = audio.duration
    duration_per_img = total_duration / len(img_paths)

    clips = []
    for path in img_paths:
        clip = (ImageClip(path)
                .set_duration(duration_per_img)
                .resize(height=1920)
                .crop(x_center=540, y_center=960, width=1080, height=1920))
        clip = clip.resize(lambda t: 1.0 + 0.03 * t)
        clips.append(clip)

    base_video = concatenate_videoclips(clips, method="compose").set_audio(audio)
    header_text = "📁 " + case_no + " ｜ " + title
    header_clip = (TextClip(header_text, font='NanumGothicBold.ttf', fontsize=36, color='#E2E8F0', bg_color='rgba(15, 23, 42, 0.8)')
                   .set_position(('center', 140))
                   .set_duration(total_duration))

    sub_clip = (TextClip(script, font='NanumGothicBold.ttf', fontsize=42, color='#FFFFFF', 
                         stroke_color='#000000', stroke_width=2.5, method='caption', size=(920, 340))
                .set_position(('center', 1460))
                .set_duration(total_duration))

    final = CompositeVideoClip([base_video, header_clip, sub_clip])
    final.write_videofile(output_path, fps=30, codec="libx264", audio_codec="aac")

if __name__ == "__main__":
    print("1분 다큐 숏츠 파이프라인 준비 완료")
