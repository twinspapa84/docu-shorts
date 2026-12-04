"""오늘의 CASE 번호를 만든다 — 하루에 여러 편을 렌더해도 번호가 겹치지 않게.

history.json 에 오늘(KST) 기록된 소재 수 + 1 을 붙인다.
  12-04 첫 편  → CASE-1204-1
  12-04 두 번째 → CASE-1204-2
  12-05 첫 편  → CASE-1205-1
"""
import datetime
import json
import sys
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")


def next_case_no(history_path="history.json", now=None):
    now = now or datetime.datetime.now(KST)
    today = now.strftime("%Y-%m-%d")
    try:
        with open(history_path, encoding="utf-8") as fp:
            used = json.load(fp).get("used", [])
    except (OSError, ValueError):
        used = []
    count = sum(1 for e in used if str(e.get("used_at", ""))[:10] == today)
    return "CASE-%s-%d" % (now.strftime("%m%d"), count + 1)


if __name__ == "__main__":
    print(next_case_no(sys.argv[1] if len(sys.argv) > 1 else "history.json"))
