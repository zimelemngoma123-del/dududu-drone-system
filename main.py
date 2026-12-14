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

# --- TWILIO CONFIGURATION (Set in Render Environment Variables) ---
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
    """Converts 0721234567 -> +27721234567 for Twilio API."""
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

    cursor.execute("PRAGMA table_info(deliveries)")
    del_cols = [c[1] for c in cursor.fetchall()]
    if "above_yard_at" not in del_cols:
        cursor.execute("ALTER TABLE deliveries ADD COLUMN above_yard_at TEXT")

    conn.commit()
    conn.close()

init_db()

class OperatorLogin(BaseModel):
    passcode: str

class PatientLogin(BaseModel):
    identifier: str
    secret: str

class PatientRecover(BaseModel):
    clinic_file_no: str
    phone_number: str
    new_secret: str

class PatientCreate(BaseModel):
    full_name: str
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
    """Places an automated isiZulu/English voice call via Twilio (R0 airtime needed to receive)."""
    e164_phone = to_e164_sa(phone)
    print(f"\n[OUTBOUND VOICE CALL TO {e164_phone}]: 🔊 '{voice_script}'\n")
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
            "UPDATE deliveries SET status = 'CONFIRMED_HOME', confirmed_home_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, delivery_id),
        )
        conn.commit()
        conn.close()
        return {"delivery_id": delivery_id, "status": "CONFIRMED_HOME", "full_name": full_name}

    if digit == "1" and status == "LANDED_AT_YARD":
        cursor.execute(
            "UPDATE deliveries SET status = 'DELIVERED_UNLOCKED', unlocked_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, delivery_id),
        )
        conn.commit()
        conn.close()
        background_tasks.add_task(auto_return_to_base_task, delivery_id)
        return {"delivery_id": delivery_id, "status": "DELIVERED_UNLOCKED", "full_name": full_name}

    conn.close()
    return None

@app.get("/")
def root():
    return RedirectResponse(url="/app/patient.html")

@app.post("/operator/login")
def operator_login(data: OperatorLogin):
    if data.passcode != OPERATOR_PASSCODE:
        raise HTTPException(status_code=401, detail="Invalid Operator Passcode.")
    return {"authenticated": True, "message": "Welcome, Dududu Clinic Flight Operator."}

@app.post("/patient/login")
def patient_login(data: PatientLogin):
    ident = data.identifier.strip()
    sec = data.secret.strip()
    if not ident or not sec:
        raise HTTPException(status_code=400, detail="Enter both your Cell Phone / Email and your Password / PIN.")

    phone_variants = normalize_sa_phone(ident)
    placeholders = ",".join("?" for _ in phone_variants)

    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute(
        f"""
        SELECT * FROM patients
        WHERE (phone_number IN ({placeholders}) OR (email != '' AND LOWER(email) = LOWER(?)))
          AND login_secret = ?
        """,
        (*phone_variants, ident, sec),
    )
    patient = cursor.fetchone()
    conn.close()

    if not patient:
        raise HTTPException(
            status_code=401,
            detail="Invalid Cell Phone / Email or Password / PIN. Check details or use 'Forgot PIN?'.",
        )

    pat_dict = dict(patient)
    pat_dict.pop("login_secret", None)
    return {"authenticated": True, "patient": pat_dict}

@app.post("/patient/recover-pin")
def recover_patient_secret(data: PatientRecover):
    file_no = data.clinic_file_no.strip().upper()
    phone_variants = normalize_sa_phone(data.phone_number)
    placeholders = ",".join("?" for _ in phone_variants)
    new_sec = data.new_secret.strip()

    if len(new_sec) < 4:
        raise HTTPException(status_code=400, detail="New password or PIN must be at least 4 characters.")

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT id, full_name, phone_number FROM patients WHERE UPPER(clinic_file_no) = ? AND phone_number IN ({placeholders})",
        (file_no, *phone_variants),
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(
            status_code=404,
            detail="No matching patient found. Ensure Clinic File Number and Cell Phone match clinic records.",
        )

    patient_id, full_name, registered_phone = row
    cursor.execute("UPDATE patients SET login_secret = ? WHERE id = ?", (new_sec, patient_id))
    conn.commit()
    conn.close()

    send_sms_alert(registered_phone, f"Dududu Clinic Security: Sawubona {full_name}, your Patient Portal password/PIN was reset.")
    return {"reset": True, "message": "Password/PIN updated! You can now sign in."}

@app.post("/patients/register")
def register_patient(patient: PatientCreate):
    if len(patient.login_secret.strip()) < 4:
        raise HTTPException(status_code=400, detail="Login Password/PIN must be at least 4 characters.")

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            INSERT INTO patients (full_name, phone_number, email, login_secret, clinic_file_no, yard_gps_lat, yard_gps_lon, registered_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                patient.full_name.strip(),
                patient.phone_number.strip(),
                (patient.email or "").strip().lower(),
                patient.login_secret.strip(),
                patient.clinic_file_no.strip().upper(),
                patient.yard_gps_lat,
                patient.yard_gps_lon,
                now_str(),
            ),
        )
        conn.commit()
        patient_id = cursor.lastrowid
    except sqlite3.IntegrityError:
        conn.close()
        raise HTTPException(status_code=400, detail="Clinic file number already registered.")
    conn.close()
    return {"message": "Patient registered successfully", "patient_id": patient_id}

@app.get("/patients")
def list_patients():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM patients ORDER BY id DESC")
    rows = []
    for r in cursor.fetchall():
        d = dict(r)
        d["login_secret"] = "****"
        rows.append(d)
    conn.close()
    return rows

@app.post("/deliveries/meds-arrived")
def schedule_delivery(order: DeliverySchedule):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT full_name, phone_number FROM patients WHERE id = ?", (order.patient_id,))
    patient = cursor.fetchone()
    if not patient:
        conn.close()
        raise HTTPException(status_code=404, detail="Patient not found")
    full_name, phone = patient
    otp_pin = str(random.randint(1000, 9999))
    ts = now_str()
    cursor.execute(
        "INSERT INTO deliveries (patient_id, medication_notes, scheduled_date, time_window, otp_pin, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'SCHEDULED', ?, ?)",
        (order.patient_id, order.medication_notes, order.scheduled_date, order.time_window, otp_pin, ts, ts),
    )
    conn.commit()
    delivery_id = cursor.lastrowid
    conn.close()

    sms_text = (
        f"Dududu Clinic: Sawubona {full_name}, your medication is ready ({order.scheduled_date}, {order.time_window}). "
        f"Answer our automated call and press 1, OR reply '1' to this SMS when you are home."
    )
    send_sms_alert(phone, sms_text)
    trigger_outbound_voice_call(
        phone,
        f"Sawubona {full_name}, ucingo oluvela eDududu Clinic. Imithi yakho ilungile. Cindezela u-1 uma usekhaya. / Press 1 if you are at home.",
    )
    return {"delivery_id": delivery_id, "status": "SCHEDULED", "message": "Scheduled, SMS sent & Outbound Voice Call placed."}

# --- JSON WEBHOOK (For Simulator / Custom Forwarders) ---
@app.post("/sms/webhook")
def receive_sms_reply(sms: SmsReplyWebhook, background_tasks: BackgroundTasks):
    return process_patient_sms_logic(sms.phone_number, sms.message_text, background_tasks)

# --- TWILIO INCOMING SMS WEBHOOK (TwiML Response) ---
@app.post("/twilio/sms/webhook")
def twilio_sms_webhook(
    background_tasks: BackgroundTasks,
    From: str = Form(...),
    Body: str = Form(...)
):
    try:
        res = process_patient_sms_logic(From, Body, background_tasks)
        reply_msg = (
            "Dududu Clinic: Siyabonga! Home confirmed. Drone preparing for launch."
            if res["status"] == "CONFIRMED_HOME"
            else "Dududu Clinic: PIN verified! Cooler box unlocked. Please collect your medication."
        )
    except HTTPException as e:
        reply_msg = f"Dududu Clinic: {e.detail}"

    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <Response>
        <Message>{reply_msg}</Message>
    </Response>"""
    return Response(content=twiml, media_type="application/xml")

# --- TWILIO VOICE WEBHOOK (Handles Automated Call + Keypad '1') ---
@app.post("/twilio/voice/webhook")
def twilio_voice_webhook(
    background_tasks: BackgroundTasks,
    To: str = Form(""),
    From: str = Form(""),
    Digits: Optional[str] = Form(None),
    Direction: str = Form("outbound-api")
):
    patient_phone = To if "outbound" in Direction else From

    if Digits:
        result = process_voice_digit_logic(patient_phone, Digits.strip(), background_tasks)
        if result and result["status"] == "CONFIRMED_HOME":
            twiml = """<?xml version="1.0" encoding="UTF-8"?>
            <Response>
                <Say voice="alice">Siyabonga! Thank you. We have confirmed you are at home. The Dududu Clinic drone is preparing for takeoff. Goodbye.</Say>
            </Response>"""
            return Response(content=twiml, media_type="application/xml")
        if result and result["status"] == "DELIVERED_UNLOCKED":
            twiml = """<?xml version="1.0" encoding="UTF-8"?>
            <Response>
                <Say voice="alice">Siyabonga! Your cooler box is now unlocked. Please collect your medication safely. Goodbye.</Say>
            </Response>"""
            return Response(content=twiml, media_type="application/xml")

    twiml = """<?xml version="1.0" encoding="UTF-8"?>
    <Response>
        <Gather numDigits="1" timeout="15">
            <Say voice="alice">Sawubona, this is an automated call from Dududu Clinic. Your medication is ready. Press 1 on your phone keypad now to confirm you are at home, or to unlock your cooler box.</Say>
        </Gather>
        <Say voice="alice">We did not receive a key press. Goodbye.</Say>
    </Response>"""
    return Response(content=twiml, media_type="application/xml")

@app.post("/voice/dtmf")
def handle_voice_keypress(data: VoiceKeypress, background_tasks: BackgroundTasks):
    if data.digit_pressed.strip() != "1":
        return {"status": "ignored", "message": "Press 1 on your phone keypad to confirm."}
    result = process_voice_digit_logic(data.phone_number, "1", background_tasks)
    if not result:
        raise HTTPException(status_code=404, detail="No active delivery waiting for call confirmation.")
    return {
        "delivery_id": result["delivery_id"],
        "status": result["status"],
        "message": f"{result['full_name']} confirmed via voice call!",
    }

@app.post("/deliveries/{delivery_id}/confirm-home")
def patient_confirm_home(delivery_id: int):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT status FROM deliveries WHERE id = ?", (delivery_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Delivery not found")
    if row[0] != "SCHEDULED":
        conn.close()
        raise HTTPException(status_code=400, detail=f"Sequence error: Cannot confirm home from status '{row[0]}'.")
    ts = now_str()
    cursor.execute(
        "UPDATE deliveries SET status = 'CONFIRMED_HOME', confirmed_home_at = ?, updated_at = ? WHERE id = ?",
        (ts, ts, delivery_id),
    )
    conn.commit()
    conn.close()
    return {"delivery_id": delivery_id, "status": "CONFIRMED_HOME", "confirmed_home_at": ts}

@app.post("/deliveries/{delivery_id}/launch")
def launch_drone(delivery_id: int):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT d.status, d.otp_pin, p.full_name, p.phone_number FROM deliveries d JOIN patients p ON d.patient_id = p.id WHERE d.id = ?",
        (delivery_id,),
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Delivery not found")
    status, otp_pin, full_name, phone = row
    if status != "CONFIRMED_HOME":
        conn.close()
        raise HTTPException(
            status_code=400, detail="Sequence error: Patient must confirm they are home before launching drone."
        )
    ts = now_str()
    cursor.execute(
        "UPDATE deliveries SET status = 'IN_FLIGHT', preflight_checked = 'PASSED', launched_at = ?, updated_at = ? WHERE id = ?",
        (ts, ts, delivery_id),
    )
    conn.commit()
    conn.close()
    sms_text = f"Dududu Clinic Alert: Drone left Dududu Clinic at {ts}! Stay 10m clear. Your private unlock PIN: {otp_pin}."
    send_sms_alert(phone, sms_text)
    return {"delivery_id": delivery_id, "status": "IN_FLIGHT", "launched_at": ts}

@app.post("/deliveries/{delivery_id}/above-yard")
def drone_above_yard(delivery_id: int):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT d.status, p.full_name, p.phone_number FROM deliveries d JOIN patients p ON d.patient_id = p.id WHERE d.id = ?",
        (delivery_id,),
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Delivery not found")
    status, full_name, phone = row
    if status != "IN_FLIGHT":
        conn.close()
        raise HTTPException(
            status_code=400, detail="Sequence error: Drone must be IN_FLIGHT before hovering above yard."
        )
    ts = now_str()
    cursor.execute(
        "UPDATE deliveries SET status = 'ABOVE_YARD_HOVERING', above_yard_at = ?, updated_at = ? WHERE id = ?",
        (ts, ts, delivery_id),
    )
    conn.commit()
    conn.close()
    sms_text = f"Dududu Clinic ALERT: Drone is HOVERING ABOVE YOUR YARD at {ts} and waiting to land. Keep children and pets 10m clear!"
    send_sms_alert(phone, sms_text)
    trigger_outbound_voice_call(
        phone,
        f"Qaphela {full_name}! Umshini wemithi usuphezu kwegceke lakho. Dedisani izingane nezilwane ngamamitha ayishumi.",
    )
    return {"delivery_id": delivery_id, "status": "ABOVE_YARD_HOVERING", "above_yard_at": ts}

@app.post("/deliveries/{delivery_id}/arrived-at-yard")
def drone_arrived_at_yard(delivery_id: int):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT d.status, d.otp_pin, p.full_name, p.phone_number FROM deliveries d JOIN patients p ON d.patient_id = p.id WHERE d.id = ?",
        (delivery_id,),
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Delivery not found")
    status, otp_pin, full_name, phone = row
    if status != "ABOVE_YARD_HOVERING":
        conn.close()
        raise HTTPException(
            status_code=400, detail="Sequence error: Drone must hover above yard first before landing."
        )
    ts = now_str()
    cursor.execute(
        "UPDATE deliveries SET status = 'LANDED_AT_YARD', arrived_yard_at = ?, updated_at = ? WHERE id = ?",
        (ts, ts, delivery_id),
    )
    conn.commit()
    conn.close()
    sms_text = f"Dududu Clinic Alert: Drone LANDED in your yard at {ts}. Wait for rotors to stop, then enter PIN {otp_pin}."
    send_sms_alert(phone, sms_text)
    trigger_outbound_voice_call(
        phone,
        f"Sawubona {full_name}, umshini usuhlezi egcekeni. Linda ophephela bame, bese ucindezela u-1 ukuvula ibhokisi, noma ufake i-PIN ethi {' '.join(otp_pin)}.",
    )
    return {"delivery_id": delivery_id, "status": "LANDED_AT_YARD", "arrived_yard_at": ts}

@app.post("/deliveries/verify-pin")
def verify_pin_and_unlock(data: PinVerify, background_tasks: BackgroundTasks):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT status, otp_pin FROM deliveries WHERE id = ?", (data.delivery_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Delivery not found")
    status, real_pin = row
    if status != "LANDED_AT_YARD":
        conn.close()
        raise HTTPException(
            status_code=400, detail="Sequence error: Wait until the drone lands in your yard before unlocking."
        )
    if real_pin != data.entered_pin:
        conn.close()
        raise HTTPException(status_code=401, detail="Incorrect PIN. Cooler box remains locked.")
    ts = now_str()
    cursor.execute(
        "UPDATE deliveries SET status = 'DELIVERED_UNLOCKED', unlocked_at = ?, updated_at = ? WHERE id = ?",
        (ts, ts, data.delivery_id),
    )
    conn.commit()
    conn.close()

    background_tasks.add_task(auto_return_to_base_task, data.delivery_id)

    return {
        "delivery_id": data.delivery_id,
        "status": "DELIVERED_UNLOCKED",
        "unlocked_at": ts,
        "message": "PIN VERIFIED! Cooler box unlocked. Drone auto-returning to base.",
        "esp32_command": "UNLOCK_SOLENOID",
    }

@app.post("/deliveries/{delivery_id}/returned-to-base")
def drone_returned_base(delivery_id: int):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT status FROM deliveries WHERE id = ?", (delivery_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Delivery not found")
    if row[0] != "DELIVERED_UNLOCKED":
        conn.close()
        raise HTTPException(
            status_code=400, detail="Sequence error: Patient must unlock box before returning to base."
        )
    ts = now_str()
    cursor.execute(
        "UPDATE deliveries SET status = 'RETURNED_TO_BASE', returned_base_at = ?, updated_at = ? WHERE id = ?",
        (ts, ts, delivery_id),
    )
    conn.commit()
    conn.close()
    return {"delivery_id": delivery_id, "status": "RETURNED_TO_BASE", "returned_base_at": ts}

@app.post("/telemetry/cooler-temp")
def update_cooler_temp(data: TelemetryUpdate):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM deliveries WHERE id = ?", (data.delivery_id,))
    if not cursor.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Delivery not found")
    ts = now_str()
    cursor.execute(
        "UPDATE deliveries SET cooler_temp = ?, updated_at = ? WHERE id = ?",
        (data.cooler_temp, ts, data.delivery_id),
    )
    conn.commit()
    conn.close()
    return {"delivery_id": data.delivery_id, "cooler_temp": data.cooler_temp, "updated_at": ts}

@app.get("/deliveries")
def list_deliveries():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("""
        SELECT d.*, p.full_name, p.phone_number, p.email, p.clinic_file_no, p.yard_gps_lat, p.yard_gps_lon
        FROM deliveries d
        JOIN patients p ON d.patient_id = p.id
        ORDER BY d.id DESC
    """)
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

@app.get("/deliveries/patient/{patient_id}")
def get_patient_deliveries(patient_id: int):
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM deliveries WHERE patient_id = ? ORDER BY id DESC", (patient_id,))
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port)
