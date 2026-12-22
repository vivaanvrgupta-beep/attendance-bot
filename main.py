import json
import os
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import gspread
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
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

DEFAULT_SETTINGS = {
    "attendance_mode": "separate",  # "combined" | "separate"
    "theory_weight": "1",
    "practical_weight": "2",
}


# ---------- Helpers ----------
def get_sheet():
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    creds_json = os.getenv("GOOGLE_CREDENTIALS_JSON")
    if creds_json:
        creds = Credentials.from_service_account_info(json.loads(creds_json), scopes=scopes)
    else:
        creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)
    client = gspread.authorize(creds)
    return client.open_by_key(SHEET_ID)


def get_settings(sheet) -> dict:
    try:
        ws = sheet.worksheet("Settings")
    except gspread.WorksheetNotFound:
        ws = sheet.add_worksheet(title="Settings", rows=20, cols=2)
        ws.update(
            range_name="A1:B4",
            values=[["Key", "Value"]] + [[k, v] for k, v in DEFAULT_SETTINGS.items()],
            value_input_option="RAW",
        )
        return dict(DEFAULT_SETTINGS)

    settings = dict(DEFAULT_SETTINGS)
    for r in ws.get_all_records():
        k = str(r.get("Key", "")).strip()
        v = str(r.get("Value", "")).strip()
        if k:
            settings[k] = v
    return settings


def save_settings(sheet, updates: dict):
    get_settings(sheet)
    ws = sheet.worksheet("Settings")
    ws.clear()
    rows = [["Key", "Value"]] + [[str(k), str(v)] for k, v in updates.items()]
    ws.update(range_name=f"A1:B{len(rows)}", values=rows, value_input_option="RAW")


def resolve_weight(raw_weight, class_type: str, settings: dict) -> int:
    if raw_weight is not None and str(raw_weight).strip() != "":
        try:
            w = int(float(str(raw_weight).strip()))
            if w > 0:
                return w
        except ValueError:
            pass
    is_lab = any(k in class_type.lower() for k in ("lab", "practical"))
    key = "practical_weight" if is_lab else "theory_weight"
    try:
        return max(1, int(settings.get(key) or ("2" if is_lab else "1")))
    except ValueError:
        return 2 if is_lab else 1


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


def send_push_to_all(title: str, body: str, subject: str, class_type: str, sheet=None):
    if sheet is None:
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
    weight: Optional[int] = None


class ClassSlotInput(BaseModel):
    day: str
    start_time: str
    subject: str
    type: str = "Theory"
    weight: Optional[int] = None


class SaveTimetableRequest(BaseModel):
    classes: list[ClassSlotInput]
    attendance_mode: str = "separate"  # "combined" | "separate"
    theory_weight: int = 1
    practical_weight: int = 2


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
    settings = get_settings(sheet)
    rows = sheet.worksheet("Timetable").get_all_records()

    all_classes = []
    for row_num, r in enumerate(rows, start=2):  # Row 1 is header
        subject = str(r.get("Subject", "")).strip()
        if not subject:
            continue
        c_type = str(r.get("Type", "")).strip() or "Theory"
        all_classes.append({
            "row_num": row_num,
            "Day": str(r.get("Day", "")).strip(),
            "Start_Time": str(r.get("Start_Time", "")).strip(),
            "Subject": subject,
            "Type": c_type,
            "Weight": resolve_weight(r.get("Weight"), c_type, settings),
        })

    today_classes = [c for c in all_classes if c["Day"].lower() == today_day.lower()]
    today_logs = get_today_logs(sheet, today_str)
    return {
        "day": today_day,
        "time": now.strftime("%H:%M"),
        "classes": today_classes,
        "all_classes": all_classes,
        "today_logs": today_logs,
        "settings": settings,
    }


@app.get("/api/stats")
def get_attendance_stats():
    sheet = get_sheet()
    settings = get_settings(sheet)
    mode = settings.get("attendance_mode", "separate").lower()
    rows = sheet.worksheet("Logs").get_all_records()

    buckets = {}
    overall_attended = 0
    overall_total = 0

    for r in rows:
        subject = str(r.get("Subject", "")).strip()
        class_type = str(r.get("Type", "")).strip() or "Theory"
        status = str(r.get("Status", "")).strip()
        if not subject or status not in {"Present", "Absent", "Cancelled"}:
            continue

        w = resolve_weight(r.get("Weight"), class_type, settings)
        key = subject.lower() if mode == "combined" else f"{subject}|{class_type}".lower()

        if key not in buckets:
            buckets[key] = {
                "subject": subject,
                "type": "Combined" if mode == "combined" else class_type,
                "attended": 0,
                "total": 0,
                "cancelled": 0,
            }

        if status == "Present":
            buckets[key]["attended"] += w
            buckets[key]["total"] += w
            overall_attended += w
            overall_total += w
        elif status == "Absent":
            buckets[key]["total"] += w
            overall_total += w
        else:
            buckets[key]["cancelled"] += w

    items = []
    for b in buckets.values():
        b["percentage"] = round((b["attended"] / b["total"]) * 100, 1) if b["total"] > 0 else 0.0
        items.append(b)

    return {
        "mode": mode,
        "theory_weight": resolve_weight(None, "Theory", settings),
        "practical_weight": resolve_weight(None, "Practical/Lab", settings),
        "overall": {
            "attended": overall_attended,
            "total": overall_total,
            "percentage": round((overall_attended / overall_total) * 100, 1) if overall_total > 0 else 0.0,
        },
        "subjects": sorted(items, key=lambda x: (x["subject"].lower(), x["type"].lower())),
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
    today_str = now.strftime("%Y-%m-%d")
    sheet = get_sheet()
    settings = get_settings(sheet)

    weight = req.weight
    if weight is None or weight < 1:
        tt_rows = sheet.worksheet("Timetable").get_all_records()
        matched = next(
            (
                r for r in tt_rows
                if str(r.get("Day", "")).strip().lower() == now.strftime("%A").lower()
                and str(r.get("Subject", "")).strip().lower() == subject.lower()
                and (str(r.get("Type", "")).strip() or "Theory").lower() == class_type.lower()
            ),
            None,
        )
        weight = resolve_weight(matched.get("Weight") if matched else None, class_type, settings)

    row = [
        today_str,
        now.strftime("%A"),
        subject,
        class_type,
        req.status,
        now.strftime("%Y-%m-%d %H:%M:%S"),
        weight,
    ]

    ws = sheet.worksheet("Logs")
    headers = ws.row_values(1)
    if len(headers) < 7:
        ws.update(range_name="G1", values=[["Weight"]], value_input_option="RAW")

    existing_rows = ws.get_all_records()
    target_row = None
    for row_num, r in enumerate(existing_rows, start=2):
        date_val = str(r.get("Date", "")).strip()
        ts_val = str(r.get("Timestamp", "")).strip()
        if not (date_val.startswith(today_str) or ts_val.startswith(today_str)):
            continue
        r_subj = str(r.get("Subject", "")).strip().lower()
        r_type = (str(r.get("Type", "")).strip() or "Theory").lower()
        if r_subj == subject.lower() and r_type == class_type.lower():
            target_row = row_num

    if target_row:
        ws.update(range_name=f"A{target_row}:G{target_row}", values=[row], value_input_option="RAW")
        return {"status": "updated", "row_num": target_row, "row": row}

    ws.append_row(row, value_input_option="RAW")
    return {"status": "logged", "row": row}


@app.delete("/api/logs/today")
def delete_today_log(subject: str = Query(...), class_type: str = Query("Theory")):
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    ws = get_sheet().worksheet("Logs")
    rows = ws.get_all_records()

    for idx in range(len(rows) - 1, -1, -1):
        r = rows[idx]
        date_val = str(r.get("Date", "")).strip()
        ts_val = str(r.get("Timestamp", "")).strip()
        if not (date_val.startswith(today_str) or ts_val.startswith(today_str)):
            continue
        r_subj = str(r.get("Subject", "")).strip().lower()
        r_type = (str(r.get("Type", "")).strip() or "Theory").lower()
        if r_subj == subject.strip().lower() and r_type == class_type.strip().lower():
            ws.delete_rows(idx + 2)
            return {"status": "deleted", "subject": subject, "class_type": class_type}

    raise HTTPException(status_code=404, detail="No log found for today matching this class.")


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
                sheet=sheet,
            )
            SENT_TODAY.add(key)
            triggered.append(f"{subject} ({class_type}) at {normalized_time}")

    return {"checked_at": now.strftime("%Y-%m-%d %H:%M IST"), "triggered": triggered}


# ---------- 2-Step Universal Gemini Upload ----------
@app.post("/api/parse-timetable")
async def parse_timetable(file: UploadFile = File(...)):
    if not GEMINI_API_KEY or "APNI_GEMINI_KEY" in GEMINI_API_KEY:
        raise HTTPException(status_code=400, detail="Add your GEMINI_API_KEY in Render/env first!")

    img_bytes = await file.read()
    client = genai.Client(api_key=GEMINI_API_KEY)

    prompt = """
    Extract EVERY class option from this college timetable image.
    Do NOT drop batches or electives yet; separate them into distinct objects so the user can choose.

    Rules:
    - Split multi-batch cells (e.g., "SE Lab Batch A / OS Lab Batch B") into separate objects with "batch": "A" or "B". If common for all, use "batch": "All".
    - Split parallel elective cells (e.g., "OE 2 EM / OE 2 EPM", "DDPA / CNS") into separate objects with the shared choice label in "elective_group" (e.g., "OE 2", "DDPA / CNS"). If compulsory core, use "elective_group": null.
    - If a single lab/practical spans 2 consecutive hour rows (e.g., 11:00–13:00), output ONLY ONE object with its start_time (e.g., "11:00") — do NOT duplicate it per hour.
    - Skip lunch breaks, free slots, and empty cells.

    Return ONLY valid JSON matching this schema:
    {
      "classes": [
        {
          "day": "Monday",
          "start_time": "09:00",
          "subject": "DM",
          "type": "Theory",
          "batch": "All",
          "elective_group": "OE 1"
        }
      ],
      "batches": ["A", "B"],
      "electives": [
        {"group": "OE 1", "subject": "DM"},
        {"group": "OE 2", "subject": "EM"},
        {"group": "OE 2", "subject": "EPM"}
      ]
    }
    Use "type": "Practical/Lab" if marked Lab/Practical/PR/P, else "Theory".
    Keep "subject" concise (e.g., "SE", "MAD", "OS", "CN", "DDPA", "CNS", "EM", "EPM", "DM").
    """

    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[
                types.Part.from_bytes(data=img_bytes, mime_type=file.content_type or "image/jpeg"),
                prompt,
            ],
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        data = json.loads((response.text or "").strip())
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Timetable parsing failed: {str(e)}")

    classes = data.get("classes", []) if isinstance(data, dict) else []
    batches = data.get("batches", []) if isinstance(data, dict) else []
    electives = data.get("electives", []) if isinstance(data, dict) else []

    if not isinstance(classes, list) or len(classes) == 0:
        raise HTTPException(status_code=400, detail="Could not extract classes from this image.")

    return {
        "classes": classes,
        "batches": batches if isinstance(batches, list) else [],
        "electives": electives if isinstance(electives, list) else [],
    }


@app.post("/api/save-timetable")
def save_timetable(req: SaveTimetableRequest):
    if req.attendance_mode not in {"combined", "separate"}:
        raise HTTPException(status_code=400, detail="attendance_mode must be 'combined' or 'separate'")
    if req.theory_weight < 1 or req.practical_weight < 1:
        raise HTTPException(status_code=400, detail="Weights must be >= 1")
    if not req.classes:
        raise HTTPException(status_code=400, detail="No classes selected to save.")

    sheet = get_sheet()
    save_settings(sheet, {
        "attendance_mode": req.attendance_mode,
        "theory_weight": str(req.theory_weight),
        "practical_weight": str(req.practical_weight),
    })

    ws = sheet.worksheet("Timetable")
    ws.clear()
    rows = [["Day", "Start_Time", "Subject", "Type", "Weight"]]
    for c in req.classes:
        subject = c.subject.strip()
        day = c.day.strip()
        start_time = c.start_time.strip()
        if not (day and start_time and subject):
            continue
        c_type = c.type.strip() or "Theory"
        default_w = req.practical_weight if any(k in c_type.lower() for k in ("lab", "practical")) else req.theory_weight
        w = c.weight if (c.weight and c.weight > 0) else default_w
        rows.append([day, start_time, subject, c_type, w])

    if len(rows) == 1:
        raise HTTPException(status_code=400, detail="No valid classes to save.")

    ws.update(range_name=f"A1:E{len(rows)}", values=rows, value_input_option="RAW")
    return {"status": "saved", "count": len(rows) - 1, "attendance_mode": req.attendance_mode}


# ---------- Manual Timetable Add / Edit / Delete ----------
@app.post("/api/timetable/class")
def add_timetable_class(slot: ClassSlotInput):
    day = slot.day.strip()
    start_time = slot.start_time.strip()
    subject = slot.subject.strip()
    if not (day and start_time and subject):
        raise HTTPException(status_code=400, detail="Day, Start_Time, and Subject are required")

    sheet = get_sheet()
    settings = get_settings(sheet)
    ws = sheet.worksheet("Timetable")
    headers = ws.row_values(1)
    if len(headers) < 5:
        ws.update(range_name="E1", values=[["Weight"]], value_input_option="RAW")

    c_type = slot.type.strip() or "Theory"
    w = resolve_weight(slot.weight, c_type, settings)
    row = [day, start_time, subject, c_type, w]
    ws.append_row(row, value_input_option="RAW")
    return {"status": "added", "row": row}


@app.put("/api/timetable/class/{row_num}")
def update_timetable_class(row_num: int, slot: ClassSlotInput):
    if row_num < 2:
        raise HTTPException(status_code=400, detail="Invalid row number")
    day = slot.day.strip()
    start_time = slot.start_time.strip()
    subject = slot.subject.strip()
    if not (day and start_time and subject):
        raise HTTPException(status_code=400, detail="Day, Start_Time, and Subject are required")

    sheet = get_sheet()
    settings = get_settings(sheet)
    ws = sheet.worksheet("Timetable")
    total_rows = len(ws.get_all_values())
    if row_num > total_rows:
        raise HTTPException(status_code=404, detail="Class row not found")

    headers = ws.row_values(1)
    if len(headers) < 5:
        ws.update(range_name="E1", values=[["Weight"]], value_input_option="RAW")

    c_type = slot.type.strip() or "Theory"
    w = resolve_weight(slot.weight, c_type, settings)
    row = [day, start_time, subject, c_type, w]
    ws.update(range_name=f"A{row_num}:E{row_num}", values=[row], value_input_option="RAW")
    return {"status": "updated", "row_num": row_num, "row": row}


@app.delete("/api/timetable/class/{row_num}")
def delete_timetable_class(row_num: int):
    if row_num < 2:
        raise HTTPException(status_code=400, detail="Invalid row number")
    ws = get_sheet().worksheet("Timetable")
    total_rows = len(ws.get_all_values())
    if row_num > total_rows:
        raise HTTPException(status_code=404, detail="Class row not found")

    ws.delete_rows(row_num)
    return {"status": "deleted", "row_num": row_num}


# ---------- Legacy Upload Endpoint (backwards compatibility) ----------
@app.post("/api/upload-timetable")
async def upload_timetable(file: UploadFile = File(...)):
    if not GEMINI_API_KEY or "APNI_GEMINI_KEY" in GEMINI_API_KEY:
        raise HTTPException(status_code=400, detail="Add your GEMINI_API_KEY in Render/env first!")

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

    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[
                types.Part.from_bytes(data=img_bytes, mime_type=file.content_type or "image/jpeg"),
                prompt,
            ],
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        slots = json.loads((response.text or "").strip())
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Timetable parsing failed: {str(e)}")

    if not isinstance(slots, list) or len(slots) == 0:
        raise HTTPException(status_code=400, detail="Could not extract classes from this image.")

    sheet = get_sheet()
    ws = sheet.worksheet("Timetable")
    ws.resize(rows=1)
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