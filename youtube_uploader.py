import os
from datetime import datetime, timedelta
import pytz
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

def get_next_publish_time():
    kst = pytz.timezone("Asia/Seoul")
    now = datetime.now(kst)
    
    t_morning = now.replace(hour=11, minute=30, second=0, microsecond=0)
    t_evening = now.replace(hour=19, minute=30, second=0, microsecond=0)
    
    if now < t_morning:
        target = t_morning
    elif now < t_evening:
        target = t_evening
    else:
        target = t_morning + timedelta(days=1)
        
    utc_time = target.astimezone(pytz.utc)
    return utc_time.strftime("%Y-%m-%dT%H:%M:%SZ"), target.strftime("%Y-%m-%d %H:%M KST")

def upload_auto_scheduled(file_path, title, description, tags):
    publish_at_iso, target_str = get_next_publish_time()
    print("예약 발행 목표 시간: " + target_str)
    
    flow = InstalledAppFlow.from_client_secrets_file("client_secret.json", SCOPES)
    credentials = flow.run_local_server(port=0)
    youtube = build("youtube", "v3", credentials=credentials)

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": "27"
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_at_iso,
            "selfDeclaredMadeForKids": False
        }
    }

    media = MediaFileUpload(file_path, chunksize=-1, resumable=True, mimetype="video/*")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print("업로드 진행률: " + str(int(status.progress() * 100)) + "%")

    print("✅ 유튜브 자동 예약 완료 (" + target_str + "): https://youtu.be/" + response["id"])
    return response

if __name__ == "__main__":
    next_iso, next_kst = get_next_publish_time()
    print("다음 예약 시간 확인: " + next_kst)
