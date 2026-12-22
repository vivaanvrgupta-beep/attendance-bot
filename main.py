import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from google import genai
from google.genai import types
from pydantic import BaseModel
from pywebpush import WebPushException, webpush

load_dotenv()

app = FastAPI(title="Attendance Bot AI v2 (Supabase)")

IST = ZoneInfo("Asia/Kolkata")


def _normalize_supabase_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/")
    for suffix in ("/rest/v1", "/auth/v1"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    return url


SUPABASE_URL = _normalize_supabase_url(os.getenv("SUPABASE_URL", ""))
SUPABASE_PUBLISHABLE_KEY = os.getenv("SUPABASE_PUBLISHABLE_KEY", "").strip()
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY", "").strip()

VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY", "").strip()
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "").strip()
VAPID_EMAIL = os.getenv("VAPID_EMAIL", "mailto:admin@example.com").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "").strip()

# Optional controls via Render/env (no code change needed to toggle)
INVITE_CODE = os.getenv("INVITE_CODE", "").strip()
CRON_SECRET = os.getenv("CRON_SECRET", "").strip()
PUSH_ACTION_SECRET = os.getenv("PUSH_ACTION_SECRET", "").strip()
DAILY_AI_SCANS_LIMIT = max(0, int(os.getenv("DAILY_AI_SCANS_LIMIT", "3") or "3"))
MAX_UPLOAD_BYTES = 8 * 1024 * 1024  # 8 MB

# In-memory dedupe per day: (date_str, user_id, HH:MM, subject, class_type)
SENT_TODAY: set[tuple[str, str, str, str, str]] = set()

VALID_STATUSES = {"Present", "Absent", "Cancelled"}
DEFAULT_SETTINGS = {
    "mode": "separate",
    "theory_weight": 1,
    "practical_weight": 2,
    "threshold": 80,
    "ai_scans_date": None,
    "ai_scans_count": 0,
}

HTTP_CLIENT = httpx.Client(timeout=20.0)


# ---------- Config / Header Helpers ----------
def _ensure_supabase_configured(require_secret: bool = False):
    if not SUPABASE_URL or not SUPABASE_PUBLISHABLE_KEY:
        raise HTTPException(
            status_code=500,
            detail="SUPABASE_URL or SUPABASE_PUBLISHABLE_KEY missing in environment variables.",
        )
    if require_secret and not SUPABASE_SECRET_KEY:
        raise HTTPException(
            status_code=500,
            detail="SUPABASE_SECRET_KEY missing in environment variables.",
        )


def _auth_headers(user_token: Optional[str] = None) -> dict:
    _ensure_supabase_configured()
    headers = {
        "apikey": SUPABASE_PUBLISHABLE_KEY,
        "Content-Type": "application/json",
    }
    if user_token:
        headers["Authorization"] = f"Bearer {user_token}"
    return headers


def _user_db_headers(user_token: str, extra: Optional[dict] = None) -> dict:
    headers = _auth_headers(user_token)
    if extra:
        headers.update(extra)
    return headers


def _admin_db_headers(extra: Optional[dict] = None) -> dict:
    _ensure_supabase_configured(require_secret=True)
    headers = {
        "apikey": SUPABASE_SECRET_KEY,
        "Content-Type": "application/json",
    }
    # Legacy JWT service_role keys need Authorization Bearer; opaque sb_secret_ keys use apikey alone
    if SUPABASE_SECRET_KEY.count(".") == 2 and SUPABASE_SECRET_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {SUPABASE_SECRET_KEY}"
    if extra:
        headers.update(extra)
    return headers


def _extract_error(res: httpx.Response, fallback: str = "Request failed") -> str:
    try:
        body = res.json()
        if isinstance(body, dict):
            return str(
                body.get("error_description")
                or body.get("msg")
                or body.get("message")
                or body.get("error")
                or fallback
            )
    except Exception:
        pass
    return res.text[:200] if res.text else fallback


def _sb_fetch_all(table: str, headers: dict, params: dict) -> list[dict]:
    """Fetches all matching rows from PostgREST with safe pagination."""
    rows: list[dict] = []
    offset = 0
    page_size = 1000
    while True:
        req_headers = dict(headers)
        req_headers["Range-Unit"] = "items"
        req_headers["Range"] = f"{offset}-{offset + page_size - 1}"
        res = HTTP_CLIENT.get(
            f"{SUPABASE_URL}/rest/v1/{table}",
            headers=req_headers,
            params=params,
        )
        if res.status_code not in (200, 206):
            raise HTTPException(
                status_code=502,
                detail=f"Database read failed ({table}): {_extract_error(res)}",
            )
        batch = res.json()
        if not isinstance(batch, list) or not batch:
            break
        rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return rows


# ---------- Signed Push Action Tokens ----------
def _action_secret_bytes() -> bytes:
    secret = PUSH_ACTION_SECRET or SUPABASE_SECRET_KEY
    if not secret:
        raise RuntimeError("Missing secret for push action tokens")
    return secret.encode("utf-8")


def create_action_token(user_id: str, subject: str, class_type: str, date_str: str, ttl_seconds: int = 64800) -> str:
    payload = {
        "u": user_id,
        "s": subject,
        "t": class_type,
        "d": date_str,
        "exp": int(time.time()) + ttl_seconds,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_action_secret_bytes(), b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{b64}.{sig_b64}"


def verify_action_token(token: str) -> dict:
    try:
        b64, sig_b64 = token.split(".", 1)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid push token format")

    expected_sig = hmac.new(_action_secret_bytes(), b64.encode("ascii"), hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
    if not hmac.compare_digest(sig_b64, expected_b64):
        raise HTTPException(status_code=401, detail="Invalid push token signature")

    pad = "=" * ((4 - len(b64) % 4) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=401, detail="Corrupt push token")

    if int(payload.get("exp", 0)) < int(time.time()):
        raise HTTPException(status_code=401, detail="Push notification expired — open app to mark.")
    if not all(payload.get(k) for k in ("u", "s", "t", "d")):
        raise HTTPException(status_code=401, detail="Incomplete push token")
    return payload


# ---------- Auth Dependency ----------
def get_current_user(authorization: Optional[str] = Header(default=None)) -> dict:
    _ensure_supabase_configured()
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Please log in first.")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing access token.")

    res = HTTP_CLIENT.get(
        f"{SUPABASE_URL}/auth/v1/user",
        headers=_auth_headers(token),
    )
    if res.status_code != 200:
        raise HTTPException(status_code=401, detail="Session expired. Please log in again.")
    data = res.json()
    return {
        "id": data["id"],
        "email": data.get("email", ""),
        "token": token,
    }


# ---------- Settings & Domain Helpers ----------
def _format_settings(row: dict) -> dict:
    mode = str(row.get("mode") or "separate").lower()
    if mode not in {"separate", "combined"}:
        mode = "separate"
    return {
        "mode": mode,
        "attendance_mode": mode,
        "theory_weight": max(1, int(row.get("theory_weight") or 1)),
        "practical_weight": max(1, int(row.get("practical_weight") or 2)),
        "threshold": max(1, min(99, int(row.get("threshold") or 80))),
        "ai_scans_date": row.get("ai_scans_date"),
        "ai_scans_count": max(0, int(row.get("ai_scans_count") or 0)),
    }


def get_or_create_settings(user_id: str, headers: dict) -> dict:
    res = HTTP_CLIENT.get(
        f"{SUPABASE_URL}/rest/v1/settings",
        headers=headers,
        params={"user_id": f"eq.{user_id}", "select": "*"},
    )
    if res.status_code != 200:
        raise HTTPException(status_code=502, detail=f"Settings read error: {_extract_error(res)}")
    rows = res.json()
    if rows:
        return _format_settings(rows[0])

    # Insert default row safely (ignore duplicate race)
    upsert_headers = dict(headers)
    upsert_headers["Prefer"] = "resolution=ignore-duplicates,return=representation"
    payload = {"user_id": user_id, **DEFAULT_SETTINGS}
    ins = HTTP_CLIENT.post(
        f"{SUPABASE_URL}/rest/v1/settings",
        headers=upsert_headers,
        params={"on_conflict": "user_id"},
        json=payload,
    )
    if ins.status_code in (200, 201):
        created = ins.json()
        if isinstance(created, list) and created:
            return _format_settings(created[0])

    # Re-fetch if another request created it concurrently
    res2 = HTTP_CLIENT.get(
        f"{SUPABASE_URL}/rest/v1/settings",
        headers=headers,
        params={"user_id": f"eq.{user_id}", "select": "*"},
    )
    if res2.status_code == 200 and res2.json():
        return _format_settings(res2.json()[0])
    return _format_settings(DEFAULT_SETTINGS)


def upsert_settings(user_id: str, headers: dict, updates: dict) -> dict:
    current = get_or_create_settings(user_id, headers)
    payload = {
        "user_id": user_id,
        "mode": updates.get("mode", current["mode"]),
        "theory_weight": updates.get("theory_weight", current["theory_weight"]),
        "practical_weight": updates.get("practical_weight", current["practical_weight"]),
        "threshold": updates.get("threshold", current["threshold"]),
        "ai_scans_date": updates["ai_scans_date"] if "ai_scans_date" in updates else current["ai_scans_date"],
        "ai_scans_count": updates.get("ai_scans_count", current["ai_scans_count"]),
        "updated_at": datetime.now(IST).isoformat(),
    }
    upsert_headers = dict(headers)
    upsert_headers["Prefer"] = "resolution=merge-duplicates,return=representation"
    res = HTTP_CLIENT.post(
        f"{SUPABASE_URL}/rest/v1/settings",
        headers=upsert_headers,
        params={"on_conflict": "user_id"},
        json=payload,
    )
    if res.status_code not in (200, 201):
        raise HTTPException(status_code=502, detail=f"Settings save error: {_extract_error(res)}")
    data = res.json()
    return _format_settings(data[0] if isinstance(data, list) and data else payload)


def is_lab_type(class_type: str) -> bool:
    s = str(class_type or "").lower()
    return any(k in s for k in ("lab", "practical"))


def normalize_type(class_type: str) -> str:
    raw = str(class_type or "").strip()
    if not raw:
        return "Theory"
    return "Practical/Lab" if is_lab_type(raw) else raw


def resolve_weight(raw_weight, class_type: str, settings: dict) -> int:
    if raw_weight is not None and str(raw_weight).strip() != "":
        try:
            w = int(float(str(raw_weight).strip()))
            if w > 0:
                return w
        except ValueError:
            pass
    key = "practical_weight" if is_lab_type(class_type) else "theory_weight"
    return max(1, int(settings.get(key) or (2 if is_lab_type(class_type) else 1)))


def _format_ist_time(iso_str: str) -> str:
    if not iso_str:
        return "--:--"
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        return dt.astimezone(IST).strftime("%H:%M")
    except Exception:
        return "--:--"


def _upsert_log_for_date(
    user_id: str,
    headers: dict,
    date_str: str,
    day_name: str,
    subject: str,
    class_type: str,
    status: str,
    requested_weight: Optional[int] = None,
) -> dict:
    settings = get_or_create_settings(user_id, headers)

    # Match timetable slot to resolve timetable_id and default weight
    tt_rows = _sb_fetch_all(
        "timetable",
        headers,
        {"user_id": f"eq.{user_id}", "select": "id,day,subject,type,weight"},
    )
    matched = next(
        (
            r for r in tt_rows
            if str(r.get("day", "")).strip().lower() == day_name.lower()
            and str(r.get("subject", "")).strip().lower() == subject.lower()
            and (str(r.get("type", "")).strip() or "Theory").lower() == class_type.lower()
        ),
        None,
    )
    weight = (
        requested_weight
        if (requested_weight is not None and requested_weight >= 1)
        else resolve_weight(matched.get("weight") if matched else None, class_type, settings)
    )
    timetable_id = matched["id"] if matched else None

    # Check if log already exists for this (user, date, subject, type)
    today_rows = _sb_fetch_all(
        "logs",
        headers,
        {"user_id": f"eq.{user_id}", "date": f"eq.{date_str}", "select": "*"},
    )
    existing = next(
        (
            r for r in today_rows
            if str(r.get("subject", "")).strip().lower() == subject.lower()
            and (str(r.get("type", "")).strip() or "Theory").lower() == class_type.lower()
        ),
        None,
    )

    payload = {
        "user_id": user_id,
        "timetable_id": timetable_id,
        "date": date_str,
        "day": day_name,
        "subject": subject,
        "type": class_type,
        "status": status,
        "weight": weight,
    }
    write_headers = dict(headers)
    write_headers["Prefer"] = "return=representation"

    if existing:
        res = HTTP_CLIENT.patch(
            f"{SUPABASE_URL}/rest/v1/logs",
            headers=write_headers,
            params={"id": f"eq.{existing['id']}", "user_id": f"eq.{user_id}"},
            json={
                "timetable_id": timetable_id,
                "day": day_name,
                "subject": subject,
                "type": class_type,
                "status": status,
                "weight": weight,
                "created_at": datetime.now(IST).isoformat(),
            },
        )
        if res.status_code not in (200, 204):
            raise HTTPException(status_code=502, detail=f"Log update failed: {_extract_error(res)}")
        data = res.json() if res.content else [payload]
        return {"status": "updated", "row": data[0] if isinstance(data, list) and data else payload}

    res = HTTP_CLIENT.post(
        f"{SUPABASE_URL}/rest/v1/logs",
        headers=write_headers,
        json=payload,
    )
    if res.status_code not in (200, 201):
        raise HTTPException(status_code=502, detail=f"Log insert failed: {_extract_error(res)}")
    data = res.json()
    return {"status": "logged", "row": data[0] if isinstance(data, list) and data else payload}


def _send_push_to_subscriptions(
    subs: list[dict],
    user_id: str,
    title: str,
    body: str,
    subject: str,
    class_type: str,
    date_str: str,
) -> dict:
    if not VAPID_PRIVATE_KEY or not VAPID_PUBLIC_KEY:
        return {"sent": 0, "errors": ["VAPID keys missing in environment variables."]}

    action_token = create_action_token(user_id, subject, class_type, date_str)
    payload = json.dumps({
        "title": title,
        "body": body,
        "subject": subject,
        "class_type": class_type,
        "action_token": action_token,
    })

    sent = 0
    errors: list[str] = []
    dead_endpoints: list[str] = []

    for row in subs:
        sub_info = row.get("subscription")
        endpoint = row.get("endpoint")
        if not sub_info or not isinstance(sub_info, dict):
            continue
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
            status_code = getattr(getattr(e, "response", None), "status_code", None)
            if status_code in (404, 410) and endpoint:
                dead_endpoints.append(endpoint)
        except Exception as e:
            errors.append(str(e))

    # Clean up expired browser subscriptions
    if dead_endpoints and SUPABASE_SECRET_KEY:
        admin_h = _admin_db_headers()
        for ep in dead_endpoints:
            try:
                HTTP_CLIENT.delete(
                    f"{SUPABASE_URL}/rest/v1/push_subscriptions",
                    headers=admin_h,
                    params={"endpoint": f"eq.{ep}"},
                )
            except Exception:
                pass

    return {"sent": sent, "errors": errors}


# ---------- Pydantic Models ----------
class AuthCredentials(BaseModel):
    email: str
    password: str
    invite_code: Optional[str] = None


class RefreshRequest(BaseModel):
    refresh_token: str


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


class PushMarkRequest(BaseModel):
    action_token: str
    status: str  # Present | Absent | Cancelled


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


class UpdateSettingsRequest(BaseModel):
    attendance_mode: str = "separate"
    theory_weight: int = 1
    practical_weight: int = 2
    threshold: int = 80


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


@app.get("/api/config")
def get_config():
    return {
        "vapid_public_key": VAPID_PUBLIC_KEY,
        "invite_required": bool(INVITE_CODE),
        "ai_scan_limit": DAILY_AI_SCANS_LIMIT,
    }


# ---------- Auth Routes ----------
@app.post("/api/auth/signup")
def auth_signup(creds: AuthCredentials):
    email = creds.email.strip().lower()
    password = creds.password
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Valid email address daal bhai.")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password kam se kam 6 characters ka rakh.")

    if INVITE_CODE:
        provided = (creds.invite_code or "").strip()
        if not hmac.compare_digest(provided, INVITE_CODE):
            raise HTTPException(status_code=403, detail="Invalid invite code.")

    res = HTTP_CLIENT.post(
        f"{SUPABASE_URL}/auth/v1/signup",
        headers=_auth_headers(),
        json={"email": email, "password": password},
    )
    if res.status_code not in (200, 201):
        raise HTTPException(status_code=400, detail=_extract_error(res, "Signup failed"))

    data = res.json()
    access_token = data.get("access_token")
    if access_token:
        return {
            "email_confirmation_required": False,
            "access_token": access_token,
            "refresh_token": data.get("refresh_token"),
            "expires_in": data.get("expires_in", 3600),
            "user": data.get("user") or {"email": email},
        }
    return {
        "email_confirmation_required": True,
        "message": "Account ban gaya! Apna email inbox check karke confirm link click kar, phir login kar.",
    }


@app.post("/api/auth/login")
def auth_login(creds: AuthCredentials):
    email = creds.email.strip().lower()
    res = HTTP_CLIENT.post(
        f"{SUPABASE_URL}/auth/v1/token",
        headers=_auth_headers(),
        params={"grant_type": "password"},
        json={"email": email, "password": creds.password},
    )
    if res.status_code != 200:
        raise HTTPException(status_code=401, detail=_extract_error(res, "Invalid email or password"))

    data = res.json()
    return {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token"),
        "expires_in": data.get("expires_in", 3600),
        "user": data.get("user") or {"email": email},
    }


@app.post("/api/auth/refresh")
def auth_refresh(req: RefreshRequest):
    res = HTTP_CLIENT.post(
        f"{SUPABASE_URL}/auth/v1/token",
        headers=_auth_headers(),
        params={"grant_type": "refresh_token"},
        json={"refresh_token": req.refresh_token},
    )
    if res.status_code != 200:
        raise HTTPException(status_code=401, detail="Session expired. Please log in again.")
    data = res.json()
    return {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token") or req.refresh_token,
        "expires_in": data.get("expires_in", 3600),
        "user": data.get("user"),
    }


@app.post("/api/auth/logout")
def auth_logout(user: dict = Depends(get_current_user)):
    try:
        HTTP_CLIENT.post(
            f"{SUPABASE_URL}/auth/v1/logout",
            headers=_auth_headers(user["token"]),
        )
    except Exception:
        pass
    return {"status": "logged_out"}


@app.get("/api/auth/me")
def auth_me(user: dict = Depends(get_current_user)):
    return {"id": user["id"], "email": user["email"]}


# ---------- Settings ----------
@app.put("/api/settings")
def update_settings(req: UpdateSettingsRequest, user: dict = Depends(get_current_user)):
    if req.attendance_mode not in {"combined", "separate"}:
        raise HTTPException(status_code=400, detail="attendance_mode must be 'combined' or 'separate'")
    if req.theory_weight < 1 or req.practical_weight < 1:
        raise HTTPException(status_code=400, detail="Weights must be >= 1")
    if req.threshold < 1 or req.threshold > 99:
        raise HTTPException(status_code=400, detail="Threshold must be between 1 and 99")

    headers = _user_db_headers(user["token"])
    saved = upsert_settings(
        user["id"],
        headers,
        {
            "mode": req.attendance_mode,
            "theory_weight": req.theory_weight,
            "practical_weight": req.practical_weight,
            "threshold": req.threshold,
        },
    )
    return {"status": "saved", "settings": saved}


# ---------- Push Subscriptions ----------
@app.post("/api/subscribe")
def subscribe(sub: PushSubscription, user: dict = Depends(get_current_user)):
    # Use admin headers after user auth so switching accounts on the same browser updates endpoint owner cleanly
    admin_h = _admin_db_headers({"Prefer": "resolution=merge-duplicates,return=minimal"})
    payload = {
        "user_id": user["id"],
        "endpoint": sub.endpoint,
        "subscription": sub.model_dump(),
    }
    res = HTTP_CLIENT.post(
        f"{SUPABASE_URL}/rest/v1/push_subscriptions",
        headers=admin_h,
        params={"on_conflict": "endpoint"},
        json=payload,
    )
    if res.status_code not in (200, 201, 204):
        raise HTTPException(status_code=502, detail=f"Subscription save failed: {_extract_error(res)}")
    return {"status": "subscribed"}


# ---------- Schedule & Stats ----------
@app.get("/api/schedule")
def get_today_schedule(user: dict = Depends(get_current_user)):
    now = datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    today_day = now.strftime("%A")
    headers = _user_db_headers(user["token"])

    settings = get_or_create_settings(user["id"], headers)
    tt_rows = _sb_fetch_all(
        "timetable",
        headers,
        {"user_id": f"eq.{user['id']}", "select": "*", "order": "start_time.asc"},
    )

    all_classes = []
    for r in tt_rows:
        subject = str(r.get("subject", "")).strip()
        if not subject:
            continue
        c_type = str(r.get("type", "")).strip() or "Theory"
        all_classes.append({
            "id": r["id"],
            "Day": str(r.get("day", "")).strip(),
            "Start_Time": str(r.get("start_time", "")).strip(),
            "Subject": subject,
            "Type": c_type,
            "Weight": resolve_weight(r.get("weight"), c_type, settings),
        })

    today_classes = [c for c in all_classes if c["Day"].lower() == today_day.lower()]

    log_rows = _sb_fetch_all(
        "logs",
        headers,
        {"user_id": f"eq.{user['id']}", "date": f"eq.{today_str}", "select": "*"},
    )
    today_logs = {}
    for r in log_rows:
        subject = str(r.get("subject", "")).strip()
        class_type = str(r.get("type", "")).strip() or "Theory"
        status = str(r.get("status", "")).strip()
        if not subject or status not in VALID_STATUSES:
            continue
        today_logs[f"{subject}|{class_type}".lower()] = {
            "status": status,
            "at": _format_ist_time(r.get("created_at", "")),
        }

    return {
        "day": today_day,
        "time": now.strftime("%H:%M"),
        "classes": today_classes,
        "all_classes": all_classes,
        "today_logs": today_logs,
        "settings": settings,
    }


@app.get("/api/stats")
def get_attendance_stats(user: dict = Depends(get_current_user)):
    headers = _user_db_headers(user["token"])
    settings = get_or_create_settings(user["id"], headers)
    mode = settings["mode"]
    rows = _sb_fetch_all(
        "logs",
        headers,
        {"user_id": f"eq.{user['id']}", "select": "subject,type,status,weight"},
    )

    buckets: dict[str, dict] = {}
    overall_attended = 0
    overall_total = 0

    for r in rows:
        subject = str(r.get("subject", "")).strip()
        class_type = str(r.get("type", "")).strip() or "Theory"
        status = str(r.get("status", "")).strip()
        if not subject or status not in VALID_STATUSES:
            continue

        w = resolve_weight(r.get("weight"), class_type, settings)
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
        "theory_weight": settings["theory_weight"],
        "practical_weight": settings["practical_weight"],
        "threshold": settings["threshold"],
        "overall": {
            "attended": overall_attended,
            "total": overall_total,
            "percentage": round((overall_attended / overall_total) * 100, 1) if overall_total > 0 else 0.0,
        },
        "subjects": sorted(items, key=lambda x: (x["subject"].lower(), x["type"].lower())),
    }


# ---------- Attendance Logging ----------
@app.post("/api/mark")
def mark_attendance(req: MarkAttendanceRequest, user: dict = Depends(get_current_user)):
    if req.status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid status")
    subject = req.subject.strip()
    class_type = req.class_type.strip() or "Theory"
    if not subject:
        raise HTTPException(status_code=400, detail="Subject is required")

    now = datetime.now(IST)
    return _upsert_log_for_date(
        user_id=user["id"],
        headers=_user_db_headers(user["token"]),
        date_str=now.strftime("%Y-%m-%d"),
        day_name=now.strftime("%A"),
        subject=subject,
        class_type=class_type,
        status=req.status,
        requested_weight=req.weight,
    )


@app.post("/api/mark-from-push")
def mark_from_push(req: PushMarkRequest):
    if req.status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid status")
    payload = verify_action_token(req.action_token)
    date_str = payload["d"]
    try:
        day_name = datetime.strptime(date_str, "%Y-%m-%d").strftime("%A")
    except ValueError:
        day_name = datetime.now(IST).strftime("%A")

    result = _upsert_log_for_date(
        user_id=payload["u"],
        headers=_admin_db_headers(),
        date_str=date_str,
        day_name=day_name,
        subject=payload["s"],
        class_type=payload["t"],
        status=req.status,
    )
    return {
        "status": result["status"],
        "subject": payload["s"],
        "class_type": payload["t"],
    }


@app.delete("/api/logs/today")
def delete_today_log(
    subject: str = Query(...),
    class_type: str = Query("Theory"),
    user: dict = Depends(get_current_user),
):
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    headers = _user_db_headers(user["token"])
    today_rows = _sb_fetch_all(
        "logs",
        headers,
        {"user_id": f"eq.{user['id']}", "date": f"eq.{today_str}", "select": "id,subject,type"},
    )
    target = next(
        (
            r for r in today_rows
            if str(r.get("subject", "")).strip().lower() == subject.strip().lower()
            and (str(r.get("type", "")).strip() or "Theory").lower() == class_type.strip().lower()
        ),
        None,
    )
    if not target:
        raise HTTPException(status_code=404, detail="No log found for today matching this class.")

    res = HTTP_CLIENT.delete(
        f"{SUPABASE_URL}/rest/v1/logs",
        headers=headers,
        params={"id": f"eq.{target['id']}", "user_id": f"eq.{user['id']}"},
    )
    if res.status_code not in (200, 204):
        raise HTTPException(status_code=502, detail=f"Delete failed: {_extract_error(res)}")
    return {"status": "deleted", "subject": subject, "class_type": class_type}


@app.get("/api/logs")
def get_all_logs(user: dict = Depends(get_current_user)):
    headers = _user_db_headers(user["token"])
    rows = _sb_fetch_all(
        "logs",
        headers,
        {
            "user_id": f"eq.{user['id']}",
            "select": "id,date,day,subject,type,status,weight,created_at",
            "order": "date.desc,created_at.desc",
        },
    )
    items = []
    for r in rows:
        subject = str(r.get("subject", "")).strip()
        status = str(r.get("status", "")).strip()
        if not subject or status not in VALID_STATUSES:
            continue
        items.append({
            "id": r["id"],
            "date": str(r.get("date", "")).strip(),
            "day": str(r.get("day", "")).strip(),
            "subject": subject,
            "type": str(r.get("type", "")).strip() or "Theory",
            "status": status,
            "weight": max(1, int(r.get("weight") or 1)),
            "at": _format_ist_time(r.get("created_at", "")),
        })
    return {"logs": items}


@app.delete("/api/logs/{log_id}")
def delete_log_by_id(log_id: str, user: dict = Depends(get_current_user)):
    headers = _user_db_headers(user["token"])
    write_headers = dict(headers)
    write_headers["Prefer"] = "return=representation"
    res = HTTP_CLIENT.delete(
        f"{SUPABASE_URL}/rest/v1/logs",
        headers=write_headers,
        params={"id": f"eq.{log_id}", "user_id": f"eq.{user['id']}"},
    )
    if res.status_code not in (200, 204):
        raise HTTPException(status_code=502, detail=f"Delete failed: {_extract_error(res)}")
    data = res.json() if res.content else []
    if not data:
        raise HTTPException(status_code=404, detail="Log not found.")
    return {"status": "deleted", "id": log_id}


# ---------- Notifications & Cron ----------
@app.post("/api/test-push")
def test_push(user: dict = Depends(get_current_user)):
    now = datetime.now(IST)
    headers = _user_db_headers(user["token"])
    subs = _sb_fetch_all(
        "push_subscriptions",
        headers,
        {"user_id": f"eq.{user['id']}", "select": "endpoint,subscription"},
    )
    if not subs:
        raise HTTPException(
            status_code=400,
            detail="No active subscriptions found. Click 'Enable Notifs' first!",
        )
    result = _send_push_to_subscriptions(
        subs=subs,
        user_id=user["id"],
        title="DBMS (Theory) • Mark Attendance",
        body="Class is starting! Tap Present, Absent, or Cancelled.",
        subject="DBMS",
        class_type="Theory",
        date_str=now.strftime("%Y-%m-%d"),
    )
    if result["sent"] == 0:
        raise HTTPException(status_code=400, detail="Push delivery failed. Re-enable notifications and retry.")
    return result


@app.get("/api/check-classes")
def check_classes(
    secret: Optional[str] = Query(default=None),
    x_cron_secret: Optional[str] = Header(default=None),
):
    """Called every 5 minutes by cron-job.org to trigger per-user class reminders."""
    if CRON_SECRET:
        provided = (x_cron_secret or secret or "").strip()
        if not hmac.compare_digest(provided, CRON_SECRET):
            raise HTTPException(status_code=403, detail="Invalid cron secret.")

    now = datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    today_day = now.strftime("%A")
    now_minutes = now.hour * 60 + now.minute

    # Prune stale keys from previous days
    stale_keys = {k for k in SENT_TODAY if k[0] != today_str}
    if stale_keys:
        SENT_TODAY.difference_update(stale_keys)

    admin_h = _admin_db_headers()
    tt_rows = _sb_fetch_all("timetable", admin_h, {"select": "user_id,day,start_time,subject,type"})
    sub_rows = _sb_fetch_all("push_subscriptions", admin_h, {"select": "user_id,endpoint,subscription"})

    subs_by_user: dict[str, list[dict]] = {}
    for s in sub_rows:
        subs_by_user.setdefault(s["user_id"], []).append(s)

    triggered = []
    for r in tt_rows:
        if str(r.get("day", "")).strip().lower() != today_day.lower():
            continue
        user_id = r.get("user_id")
        if not user_id or user_id not in subs_by_user:
            continue

        start_time = str(r.get("start_time", "")).strip()
        subject = str(r.get("subject", "")).strip()
        if not subject or ":" not in start_time:
            continue
        parts = start_time.split(":")
        try:
            h, m = int(parts[0]), int(parts[1])
        except ValueError:
            continue

        diff = now_minutes - (h * 60 + m)
        class_type = str(r.get("type", "")).strip() or "Theory"
        normalized_time = f"{h:02d}:{m:02d}"
        key = (today_str, user_id, normalized_time, subject, class_type)

        if 0 <= diff < 10 and key not in SENT_TODAY:
            res = _send_push_to_subscriptions(
                subs=subs_by_user[user_id],
                user_id=user_id,
                title=f"{subject} ({class_type}) • {normalized_time}",
                body="Class started! Mark your attendance now.",
                subject=subject,
                class_type=class_type,
                date_str=today_str,
            )
            if res["sent"] > 0:
                SENT_TODAY.add(key)
                triggered.append(f"{subject} ({class_type}) at {normalized_time}")

    return {"checked_at": now.strftime("%Y-%m-%d %H:%M IST"), "triggered_count": len(triggered)}


# ---------- 2-Step Universal Gemini Upload ----------
def _is_transient_gemini_error(err: Exception) -> bool:
    msg = str(err).lower()
    markers = (
        "503", "unavailable", "high demand", "overloaded",
        "504", "deadline_exceeded", "timed out", "timeout",
        "500", "internal", "429", "resource_exhausted",
    )
    return any(m in msg for m in markers)


def _call_gemini_parse(img_bytes: bytes, mime_type: str) -> dict:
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

    models_to_try = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL not in models_to_try:
        models_to_try.append(GEMINI_FALLBACK_MODEL)

    last_err: Optional[Exception] = None
    for model_name in models_to_try:
        for attempt in range(3):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[
                        types.Part.from_bytes(data=img_bytes, mime_type=mime_type),
                        prompt,
                    ],
                    config=types.GenerateContentConfig(response_mime_type="application/json"),
                )
                raw = (response.text or "").strip()
                if raw.startswith("```"):
                    raw = raw.strip("`")
                    if raw.lower().startswith("json"):
                        raw = raw[4:].strip()
                return json.loads(raw)
            except Exception as e:
                last_err = e
                if _is_transient_gemini_error(e):
                    if attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    break  # move to fallback model if set
                raise

    if last_err:
        raise last_err
    raise RuntimeError("Gemini parsing failed without response.")


@app.post("/api/parse-timetable")
async def parse_timetable(file: UploadFile = File(...), user: dict = Depends(get_current_user)):
    if not GEMINI_API_KEY or "APNI_GEMINI_KEY" in GEMINI_API_KEY:
        raise HTTPException(status_code=400, detail="Add your GEMINI_API_KEY in Render/env first!")

    mime_type = file.content_type or "image/jpeg"
    if not mime_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Please upload a timetable image (PNG/JPG/WEBP).")

    img_bytes = await file.read()
    if len(img_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Image too large (max 8 MB).")

    headers = _user_db_headers(user["token"])
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    settings = await asyncio.to_thread(get_or_create_settings, user["id"], headers)

    used_today = settings["ai_scans_count"] if settings["ai_scans_date"] == today_str else 0
    if DAILY_AI_SCANS_LIMIT > 0 and used_today >= DAILY_AI_SCANS_LIMIT:
        raise HTTPException(
            status_code=429,
            detail=f"Aaj ki AI scan limit ({DAILY_AI_SCANS_LIMIT}/day) poori ho gayi. Kal try kar ya '+ Add Class' use kar!",
        )

    try:
        data = await asyncio.to_thread(_call_gemini_parse, img_bytes, mime_type)
    except Exception as e:
        if _is_transient_gemini_error(e):
            raise HTTPException(
                status_code=503,
                detail="AI server abhi busy hai. 1–2 minute baad retry kar ya '+ Add Class' se manually add kar le.",
            )
        raise HTTPException(status_code=500, detail=f"Timetable parsing failed: {str(e)}")

    classes = data.get("classes", []) if isinstance(data, dict) else []
    batches = data.get("batches", []) if isinstance(data, dict) else []
    electives = data.get("electives", []) if isinstance(data, dict) else []

    if not isinstance(classes, list) or len(classes) == 0:
        raise HTTPException(status_code=400, detail="Could not extract classes from this image.")

    new_count = used_today + 1
    await asyncio.to_thread(
        upsert_settings,
        user["id"],
        headers,
        {"ai_scans_date": today_str, "ai_scans_count": new_count},
    )

    return {
        "classes": classes,
        "batches": batches if isinstance(batches, list) else [],
        "electives": electives if isinstance(electives, list) else [],
        "scans_used": new_count,
        "scans_limit": DAILY_AI_SCANS_LIMIT,
    }


@app.post("/api/save-timetable")
def save_timetable(req: SaveTimetableRequest, user: dict = Depends(get_current_user)):
    if req.attendance_mode not in {"combined", "separate"}:
        raise HTTPException(status_code=400, detail="attendance_mode must be 'combined' or 'separate'")
    if req.theory_weight < 1 or req.practical_weight < 1:
        raise HTTPException(status_code=400, detail="Weights must be >= 1")
    if not req.classes:
        raise HTTPException(status_code=400, detail="No classes selected to save.")

    new_rows = []
    for c in req.classes:
        subject = c.subject.strip()
        day = c.day.strip()
        start_time = c.start_time.strip()
        if not (day and start_time and subject):
            continue
        c_type = normalize_type(c.type)
        default_w = req.practical_weight if is_lab_type(c_type) else req.theory_weight
        w = c.weight if (c.weight and c.weight > 0) else default_w
        new_rows.append({
            "user_id": user["id"],
            "day": day,
            "start_time": start_time,
            "subject": subject,
            "type": c_type,
            "weight": w,
        })

    if not new_rows:
        raise HTTPException(status_code=400, detail="No valid classes to save.")

    headers = _user_db_headers(user["token"])
    upsert_settings(
        user["id"],
        headers,
        {
            "mode": req.attendance_mode,
            "theory_weight": req.theory_weight,
            "practical_weight": req.practical_weight,
        },
    )

    # Delete user's old timetable rows (logs.timetable_id uses ON DELETE SET NULL, so logs stay safe)
    del_res = HTTP_CLIENT.delete(
        f"{SUPABASE_URL}/rest/v1/timetable",
        headers=headers,
        params={"user_id": f"eq.{user['id']}"},
    )
    if del_res.status_code not in (200, 204):
        raise HTTPException(status_code=502, detail=f"Old timetable cleanup failed: {_extract_error(del_res)}")

    ins_res = HTTP_CLIENT.post(
        f"{SUPABASE_URL}/rest/v1/timetable",
        headers=headers,
        json=new_rows,
    )
    if ins_res.status_code not in (200, 201):
        raise HTTPException(status_code=502, detail=f"Timetable save failed: {_extract_error(ins_res)}")

    return {
        "status": "saved",
        "count": len(new_rows),
        "attendance_mode": req.attendance_mode,
    }


# ---------- Manual Timetable Add / Edit / Delete ----------
@app.post("/api/timetable/class")
def add_timetable_class(slot: ClassSlotInput, user: dict = Depends(get_current_user)):
    day = slot.day.strip()
    start_time = slot.start_time.strip()
    subject = slot.subject.strip()
    if not (day and start_time and subject):
        raise HTTPException(status_code=400, detail="Day, Start_Time, and Subject are required")

    headers = _user_db_headers(user["token"])
    settings = get_or_create_settings(user["id"], headers)
    c_type = normalize_type(slot.type)
    w = resolve_weight(slot.weight, c_type, settings)

    write_headers = dict(headers)
    write_headers["Prefer"] = "return=representation"
    res = HTTP_CLIENT.post(
        f"{SUPABASE_URL}/rest/v1/timetable",
        headers=write_headers,
        json={
            "user_id": user["id"],
            "day": day,
            "start_time": start_time,
            "subject": subject,
            "type": c_type,
            "weight": w,
        },
    )
    if res.status_code not in (200, 201):
        raise HTTPException(status_code=502, detail=f"Add failed: {_extract_error(res)}")
    data = res.json()
    return {"status": "added", "row": data[0] if isinstance(data, list) and data else data}


@app.put("/api/timetable/class/{class_id}")
def update_timetable_class(class_id: str, slot: ClassSlotInput, user: dict = Depends(get_current_user)):
    day = slot.day.strip()
    start_time = slot.start_time.strip()
    subject = slot.subject.strip()
    if not (day and start_time and subject):
        raise HTTPException(status_code=400, detail="Day, Start_Time, and Subject are required")

    headers = _user_db_headers(user["token"])
    settings = get_or_create_settings(user["id"], headers)
    c_type = normalize_type(slot.type)
    w = resolve_weight(slot.weight, c_type, settings)

    write_headers = dict(headers)
    write_headers["Prefer"] = "return=representation"
    res = HTTP_CLIENT.patch(
        f"{SUPABASE_URL}/rest/v1/timetable",
        headers=write_headers,
        params={"id": f"eq.{class_id}", "user_id": f"eq.{user['id']}"},
        json={
            "day": day,
            "start_time": start_time,
            "subject": subject,
            "type": c_type,
            "weight": w,
        },
    )
    if res.status_code not in (200, 204):
        raise HTTPException(status_code=502, detail=f"Update failed: {_extract_error(res)}")
    data = res.json() if res.content else []
    if not data:
        raise HTTPException(status_code=404, detail="Class not found")
    return {"status": "updated", "row": data[0]}


@app.delete("/api/timetable/class/{class_id}")
def delete_timetable_class(class_id: str, user: dict = Depends(get_current_user)):
    headers = _user_db_headers(user["token"])
    write_headers = dict(headers)
    write_headers["Prefer"] = "return=representation"
    res = HTTP_CLIENT.delete(
        f"{SUPABASE_URL}/rest/v1/timetable",
        headers=write_headers,
        params={"id": f"eq.{class_id}", "user_id": f"eq.{user['id']}"},
    )
    if res.status_code not in (200, 204):
        raise HTTPException(status_code=502, detail=f"Delete failed: {_extract_error(res)}")
    data = res.json() if res.content else []
    if not data:
        raise HTTPException(status_code=404, detail="Class not found")
    return {"status": "deleted", "id": class_id}