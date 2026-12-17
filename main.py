from fastapi import FastAPI, HTTPException, BackgroundTasks, Form
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel
from typing import Optional
import sqlite3
import random
import time
from datetime import datetime
import os

try:
    from twilio.rest import Client  # type: ignore[import-not-found]
except ImportError:
    Client = None

app = FastAPI(title="Dududu Clinic Drone Delivery API")
DB_NAME = "dududu_clinic.db"
OPERATOR_PASSCODE = "2026"
AUTO_RETURN_DELAY_SECONDS = 10

TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_PHONE_NUMBER = os.environ.get("TWILIO_PHONE_NUMBER", "")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://onrender.com")

twilio_client = None
if Client and TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN:
    twilio_client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)

STATIC_DIR = "static" if os.path.isdir("static") else "."
app.mount("/app", StaticFiles(directory=STATIC_DIR), name="static")

def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def clean_id_number(id_num: str) -> str:
    return "".join(ch for ch in id_num if ch.isdigit())

def normalize_sa_phone(phone: str) -> list[str]:
    """Returns +27..., 0..., and 27... variants of a South African mobile number."""
    clean = "".join(ch for ch in phone if ch.isdigit() or ch == "+")
    if not clean:
        return [phone.strip()]
    if clean.startswith("+27") and len(clean) == 12:
        return [clean, "0" + clean[3:], clean[1:]]
    if clean.startswith("27") and len(clean) == 11:
        return ["+" + clean, "0" + clean[2:], clean]
    if clean.startswith("0") and len(clean) == 10:
        return [clean, "+27" + clean[1:], "27" + clean[1:]]
    return [clean]

def to_e164_sa(phone: str) -> str:
    """Converts 0721234567 -> +27721234567."""
    clean = "".join(ch for ch in phone if ch.isdigit() or ch == "+")
    if clean.startswith("0") and len(clean) == 10:
        return "+27" + clean[1:]
    if clean.startswith("27") and len(clean) == 11:
        return "+" + clean
    return clean

def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS patients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            id_number TEXT UNIQUE NOT NULL,
            phone_number TEXT NOT NULL,
            email TEXT DEFAULT '',
            login_secret TEXT NOT NULL DEFAULT '1234',
            clinic_file_no TEXT UNIQUE NOT NULL,
            yard_gps_lat REAL NOT NULL,
            yard_gps_lon REAL NOT NULL,
            registered_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id INTEGER NOT NULL,
            medication_notes TEXT NOT NULL,
            scheduled_date TEXT NOT NULL,
            time_window TEXT NOT NULL,
            otp_pin TEXT NOT NULL,
            status TEXT NOT NULL,
            preflight_checked TEXT DEFAULT 'NO',
            cooler_temp REAL DEFAULT 4.5,
            created_at TEXT NOT NULL,
            confirmed_home_at TEXT,
            launched_at TEXT,
            above_yard_at TEXT,
            arrived_yard_at TEXT,
            unlocked_at TEXT,
            returned_base_at TEXT,
            updated_at TEXT NOT NULL
        )
    """)
    cursor.execute("PRAGMA table_info(patients)")
    pat_cols = [c[1] for c in cursor.fetchall()]
    if "email" not in pat_cols:
        cursor.execute("ALTER TABLE patients ADD COLUMN email TEXT DEFAULT ''")
    if "login_secret" not in pat_cols:
        cursor.execute("ALTER TABLE patients ADD COLUMN login_secret TEXT NOT NULL DEFAULT '1234'")
    if "id_number" not in pat_cols:
        cursor.execute("ALTER TABLE patients ADD COLUMN id_number TEXT DEFAULT ''")

    cursor.execute("PRAGMA table_info(deliveries)")
    del_cols = [c[1] for c in cursor.fetchall()]
    if "above_yard_at" not in del_cols:
        cursor.execute("ALTER TABLE deliveries ADD COLUMN above_yard_at TEXT")

    conn.commit()
    conn.close()

init_db()

class OperatorLogin(BaseModel):
    operator_id_number: str
    passcode: str

class PatientLogin(BaseModel):
    identifier: str
    secret: str

class PatientRecover(BaseModel):
    id_number: str
    phone_number: str
    new_secret: str

class PatientCreate(BaseModel):
    full_name: str
    id_number: str
    phone_number: str
    email: Optional[str] = ""
    login_secret: str
    clinic_file_no: str
    yard_gps_lat: float
    yard_gps_lon: float

class DeliverySchedule(BaseModel):
    patient_id: int
    medication_notes: str
    scheduled_date: str
    time_window: str

class PinVerify(BaseModel):
    delivery_id: int
    entered_pin: str

class TelemetryUpdate(BaseModel):
    delivery_id: int
    cooler_temp: float

class SmsReplyWebhook(BaseModel):
    phone_number: str
    message_text: str

class VoiceKeypress(BaseModel):
    phone_number: str
    digit_pressed: str

def send_sms_alert(phone: str, message: str):
    e164_phone = to_e164_sa(phone)
    print(f"\n[SMS SENT TO {e164_phone}]: {message}\n")
    if twilio_client and TWILIO_PHONE_NUMBER:
        try:
            msg = twilio_client.messages.create(
                body=message,
                from_=TWILIO_PHONE_NUMBER,
                to=e164_phone,
            )
            print(f"[TWILIO SMS SID]: {msg.sid}")
        except Exception as e:
            print(f"[TWILIO SMS ERROR]: {e}")
    return {"recipient": e164_phone, "sms_body": message}

def trigger_outbound_voice_call(phone: str, voice_script: str):
    e164_phone = to_e164_sa(phone)
    print(f"\n[OUTBOUND VOICE CALL TO {e164_phone}]: '{voice_script}'\n")
    if twilio_client and TWILIO_PHONE_NUMBER:
        try:
            call = twilio_client.calls.create(
                url=f"{PUBLIC_BASE_URL}/twilio/voice/webhook",
                to=e164_phone,
                from_=TWILIO_PHONE_NUMBER,
            )
            print(f"[TWILIO CALL SID]: {call.sid}")
        except Exception as e:
            print(f"[TWILIO VOICE ERROR]: {e}")
    return {"calling": e164_phone, "voice_script": voice_script}

def auto_return_to_base_task(delivery_id: int):
    time.sleep(AUTO_RETURN_DELAY_SECONDS)
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT status FROM deliveries WHERE id = ?", (delivery_id,))
    row = cursor.fetchone()
    if row and row[0] == "DELIVERED_UNLOCKED":
        ts = now_str()
        cursor.execute(
            "UPDATE deliveries SET status = 'RETURNED_TO_BASE', returned_base_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, delivery_id),
        )
        conn.commit()
        print(f"\n[DRONE TELEMETRY]: Delivery #{delivery_id} automatically returned to Dududu Clinic base at {ts}.\n")
    conn.close()

def process_patient_sms_logic(sender_phone: str, message_text: str, background_tasks: BackgroundTasks):
    reply = message_text.strip().upper()
    variants = normalize_sa_phone(sender_phone)
    placeholders = ",".join("?" for _ in variants)

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        f"""
        SELECT d.id, d.status, d.otp_pin, p.full_name, p.phone_number FROM deliveries d
        JOIN patients p ON d.patient_id = p.id
        WHERE p.phone_number IN ({placeholders}) AND d.status IN ('SCHEDULED', 'LANDED_AT_YARD')
        ORDER BY d.id DESC LIMIT 1
        """,
        variants,
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail=f"No pending delivery found for {sender_phone}.")

    delivery_id, status, real_pin, full_name, registered_phone = row
    ts = now_str()

    if status == "SCHEDULED" and reply in ["1", "YES", "YEBO", "HOME"]:
        cursor.execute(
            "UPDATE deliveries SET status = 'CONFIRMED_HOME', confirmed_home_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, delivery_id),
        )
        conn.commit()
        conn.close()
        send_sms_alert(registered_phone, f"Dududu Clinic: Siyabonga {full_name}! Home confirmed via SMS. Drone preparing for launch.")
        return {"delivery_id": delivery_id, "status": "CONFIRMED_HOME", "confirmed_via": "SMS_REPLY"}

    if status == "LANDED_AT_YARD" and reply == real_pin:
        cursor.execute(
            "UPDATE deliveries SET status = 'DELIVERED_UNLOCKED', unlocked_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, delivery_id),
        )
        conn.commit()
        conn.close()
        background_tasks.add_task(auto_return_to_base_task, delivery_id)
        return {"delivery_id": delivery_id, "status": "DELIVERED_UNLOCKED", "esp32_command": "UNLOCK_SOLENOID"}

    conn.close()
    raise HTTPException(status_code=400, detail="Reply '1' when scheduled to confirm home, or reply your 4-digit PIN after landing.")

def process_voice_digit_logic(caller_phone: str, digit: str, background_tasks: BackgroundTasks):
    variants = normalize_sa_phone(caller_phone)
    placeholders = ",".join("?" for _ in variants)

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        f"""
        SELECT d.id, d.status, p.full_name FROM deliveries d
        JOIN patients p ON d.patient_id = p.id
        WHERE p.phone_number IN ({placeholders}) AND d.status IN ('SCHEDULED', 'LANDED_AT_YARD')
        ORDER BY d.id DESC LIMIT 1
        """,
        variants,
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        return None

    delivery_id, status, full_name = row
    ts = now_str()

    if digit == "1" and status == "SCHEDULED":
        cursor.execute(
