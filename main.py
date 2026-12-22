import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import gspread
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from google import genai
from google.genai import types
from google.oauth2.service_account import Credentials
from pydantic import BaseModel
from pywebpush import WebPushException, webpush

load_dotenv()

app = FastAPI(title="Attendance Bot AI")

IST = ZoneInfo("Asia/Kolkata")
SHEET_ID = os.getenv("SHEET_ID")
VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY")
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY")
VAPID_EMAIL = os.getenv("VAPID_EMAIL", "mailto:admin@example.com")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

# Tracks notifications already sent today so cron does not send duplicates
SENT_TODAY: set[tuple[str, str, str, str]] = set()


def get_sheet():
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    creds_json = os.getenv("GOOGLE_CREDENTIALS_JSON")
    if creds_json:
        creds = Credentials.from_service_account_info(json.loads(creds_json), scopes=scopes)
    else:
        creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)
    client = gspread.authorize(creds)
    return client.open_by_key(SHEET_ID)


def get_today_logs(sheet, today_str: str) -> dict:
    rows = sheet.worksheet("Logs").get_all_records()
    today_logs = {}
    for r in rows:
        date_val = str(r.get("Date", "")).strip()
        ts_val = str(r.get("Timestamp", "")).strip()
        if not (date_val.startswith(today_str) or ts_val.startswith(today_str)):
            continue
        subject = str(r.get("Subject", "")).strip()
        class_type = str(r.get("Type", "")).strip() or "Theory"
        status = str(r.get("Status", "")).strip()
        if not subject or status not in {"Present", "Absent", "Cancelled"}:
            continue
        time_part = ts_val.split(" ", 1)[1][:5] if " " in ts_val else "--:--"
        today_logs[f"{subject}|{class_type}".lower()] = {"status": status, "at": time_part}
    return today_logs


def send_push_to_all(title: str, body: str, subject: str, class_type: str):
    sheet = get_sheet()
    subs = sheet.worksheet("Subscriptions").get_all_records()
    payload = json.dumps({
        "title": title,
        "body": body,
        "subject": subject,
        "class_type": class_type,
    })

    sent = 0
    errors = []
    for sub in subs:
        if not sub.get("Endpoint"):
            continue
        sub_info = {
            "endpoint": sub["Endpoint"],
            "keys": {"p256dh": sub["P256dh"], "auth": sub["Auth"]},
        }
        try:
            webpush(
                subscription_info=sub_info,
                data=payload,
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": VAPID_EMAIL},
            )
            sent += 1
        except WebPushException as e:
            errors.append(str(e))
    return {"sent": sent, "errors": errors}


# ---------- Pydantic Models ----------
class SubscriptionKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscription(BaseModel):
    endpoint: str
    keys: SubscriptionKeys


class MarkAttendanceRequest(BaseModel):
    subject: str
    class_type: str = "Theory"
    status: str  # Present | Absent | Cancelled


# ---------- Static / PWA Routes ----------
@app.get("/")
def serve_home():
    return FileResponse("static/index.html")


@app.get("/sw.js")
def serve_sw():
    return FileResponse("static/sw.js", media_type="application/javascript")


@app.get("/manifest.json")
def serve_manifest():
    return FileResponse("static/manifest.json", media_type="application/manifest+json")


# ---------- API Routes ----------
@app.get("/api/config")
def get_config():
    return {
        "vapid_public_key": VAPID_PUBLIC_KEY,
        "sheet_url": f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit",
    }


@app.post("/api/subscribe")
def subscribe(sub: PushSubscription):
    sheet = get_sheet()
    ws = sheet.worksheet("Subscriptions")
    existing = ws.col_values(1)
    if sub.endpoint not in existing:
        ws.append_row([sub.endpoint, sub.keys.p256dh, sub.keys.auth], value_input_option="RAW")
    return {"status": "subscribed"}


@app.get("/api/schedule")
def get_today_schedule():
    now = datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    today_day = now.strftime("%A")
    sheet = get_sheet()
    rows = sheet.worksheet("Timetable").get_all_records()
    today_classes = [r for r in rows if str(r.get("Day", "")).strip().lower() == today_day.lower()]
    today_logs = get_today_logs(sheet, today_str)
    return {
        "day": today_day,
        "time": now.strftime("%H:%M"),
        "classes": today_classes,
        "all_classes": rows,
        "today_logs": today_logs,
    }


@app.post("/api/mark")
def mark_attendance(req: MarkAttendanceRequest):
    if req.status not in {"Present", "Absent", "Cancelled"}:
        raise HTTPException(status_code=400, detail="Invalid status")

    subject = req.subject.strip()
    class_type = req.class_type.strip() or "Theory"
    if not subject:
        raise HTTPException(status_code=400, detail="Subject is required")

    now = datetime.now(IST)
    row = [
        now.strftime("%Y-%m-%d"),
        now.strftime("%A"),
        subject,
        class_type,
        req.status,
        now.strftime("%Y-%m-%d %H:%M:%S"),
    ]
    sheet = get_sheet()
    sheet.worksheet("Logs").append_row(row, value_input_option="RAW")
    return {"status": "logged", "row": row}


@app.post("/api/test-push")
def test_push():
    result = send_push_to_all(
        title="DBMS (Theory) • Mark Attendance",
        body="Class is starting! Tap Present, Absent, or Cancelled.",
        subject="DBMS",
        class_type="Theory",
    )
    if result["sent"] == 0:
        raise HTTPException(status_code=400, detail="No active subscriptions found. Click 'Enable Notifications' first!")
    return result


@app.get("/api/check-classes")
def check_classes():
    """Called every 5 minutes by cron-job.org to trigger class notifications."""
    now = datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    today_day = now.strftime("%A")
    now_minutes = now.hour * 60 + now.minute

    sheet = get_sheet()
    rows = sheet.worksheet("Timetable").get_all_records()
    triggered = []

    for r in rows:
        if str(r.get("Day", "")).strip().lower() != today_day.lower():
            continue
        start_time = str(r.get("Start_Time", "")).strip()
        subject = str(r.get("Subject", "")).strip()
        if not subject:
            continue
        parts = start_time.split(":")
        if len(parts) < 2:
            continue
        try:
            h, m = int(parts[0]), int(parts[1])
        except ValueError:
            continue

        class_minutes = h * 60 + m
        diff = now_minutes - class_minutes
        class_type = str(r.get("Type", "")).strip() or "Theory"
        normalized_time = f"{h:02d}:{m:02d}"
        key = (today_str, normalized_time, subject, class_type)

        # Trigger within 0–9 minutes of class start time, once per class per day
        if 0 <= diff < 10 and key not in SENT_TODAY:
            send_push_to_all(
                title=f"{subject} ({class_type}) • {normalized_time}",
                body="Class started! Mark your attendance now.",
                subject=subject,
                class_type=class_type,
            )
            SENT_TODAY.add(key)
            triggered.append(f"{subject} ({class_type}) at {normalized_time}")

    return {"checked_at": now.strftime("%Y-%m-%d %H:%M IST"), "triggered": triggered}


@app.post("/api/upload-timetable")
async def upload_timetable(file: UploadFile = File(...)):
    if not GEMINI_API_KEY or "APNI_GEMINI_KEY" in GEMINI_API_KEY:
        raise HTTPException(status_code=400, detail="Add your GEMINI_API_KEY in .env first!")

    img_bytes = await file.read()
    client = genai.Client(api_key=GEMINI_API_KEY)

    prompt = """
    Extract every class slot from this college timetable image.
    Return ONLY a valid JSON array of objects with these exact keys:
    - "Day": Full day name ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
    - "Start_Time": 24-hour HH:MM format (e.g., "09:00", "14:30")
    - "Subject": Concise subject name (e.g., "DBMS", "Python", "OS")
    - "Type": Either "Theory" or "Practical/Lab" (use "Practical/Lab" if marked Lab/Practical/PR/P, else "Theory")
    Skip lunch breaks, free slots, or empty cells.
    """

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=[
            types.Part.from_bytes(data=img_bytes, mime_type=file.content_type or "image/jpeg"),
            prompt,
        ],
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )

    slots = json.loads(response.text)
    if not isinstance(slots, list) or len(slots) == 0:
        raise HTTPException(status_code=400, detail="Could not extract classes from this image.")

    sheet = get_sheet()
    ws = sheet.worksheet("Timetable")
    ws.resize(rows=1)  # Keeps Row 1 headers, clears old rows
    new_rows = [
        [
            str(s.get("Day", "")).strip(),
            str(s.get("Start_Time", "")).strip(),
            str(s.get("Subject", "")).strip(),
            str(s.get("Type", "")).strip() or "Theory",
        ]
        for s in slots
    ]
    ws.append_rows(new_rows, value_input_option="RAW")
    return {"status": "updated", "count": len(new_rows), "classes": slots}