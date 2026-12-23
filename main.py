"""Бүүвэй брэнд: дуудлага, захиалгын бүртгэл (FastAPI + Google Sheets)."""

from fastapi import FastAPI, Request, Form, Depends, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from typing import List, Optional

from google.oauth2.service_account import Credentials
import gspread

from datetime import datetime
from zoneinfo import ZoneInfo
from html import escape
import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import threading
import time
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

# ---------------------------------------------------------------------------
# Тохиргоо
# ---------------------------------------------------------------------------

TZ = ZoneInfo("Asia/Ulaanbaatar")

SHEET_ID = os.getenv("SHEET_ID", "1NTZFZzRORut5i5apZRdT-sVmAaSj5e3u-pdIBJJkYTs")
SHEET_NAME = os.getenv("SHEET_NAME", "Sheet1")
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

APP_PASSWORD = os.getenv("APP_PASSWORD", "").strip()
SECRET_KEY = (os.getenv("SECRET_KEY", "").strip()
              or hashlib.sha256(("buuvei:" + APP_PASSWORD).encode()).hexdigest())
SESSION_COOKIE = "bv_session"
SESSION_DAYS = 30
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "1") != "0"

ORDER_EMAIL_TO = os.getenv("ORDER_EMAIL_TO", "badamrinchin@gmail.com")

VALID_STATUSES = ["Хийгдэж байгаа", "Бэлэн болсон", "Авсан"]

# Хүснэгтийн баганууд (1-ээс эхэлсэн дугаар)
COL = {
    "timestamp": 1, "phone": 2, "category": 3, "type": 4, "size": 5, "color": 6,
    "pattern": 7, "patternColor": 8, "quantity": 9, "deliveryDate": 10,
    "orderDuration": 11, "deliveryType": 12, "status": 13, "total": 14,
    "advance": 15, "balance": 16, "paid": 17, "deliveryAddress": 18, "registeredBy": 19,
}

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

# ---------------------------------------------------------------------------
# Google Sheets
# ---------------------------------------------------------------------------

sheet = None
try:
    service_account_json = os.getenv("SERVICE_ACCOUNT_JSON", "").strip()
    service_account_file = os.getenv("SERVICE_ACCOUNT_FILE", "service_account.json")
    if service_account_json:
        creds = Credentials.from_service_account_info(json.loads(service_account_json), scopes=SCOPES)
    else:
        creds = Credentials.from_service_account_file(service_account_file, scopes=SCOPES)
    gc = gspread.authorize(creds)
    sheet = gc.open_by_key(SHEET_ID).worksheet(SHEET_NAME)
except Exception as e:  # noqa: BLE001
    print(f"⚠️ Google Sheets not available: {e}")

_sheet_lock = threading.Lock()
_cache = {"values": None, "at": 0.0}
CACHE_SECONDS = 15


def read_all_values(fresh: bool = False):
    """Хүснэгтийн бүх утгыг уншина. Унших тоог багасгахын тулд богино хугацаанд кэшлэнэ."""
    now = time.time()
    if not fresh and _cache["values"] is not None and now - _cache["at"] < CACHE_SECONDS:
        return _cache["values"]
    values = sheet.get_all_values()
    _cache["values"] = values
    _cache["at"] = now
    return values


def invalidate_cache():
    _cache["values"] = None


def cell(row: List[str], name: str) -> str:
    idx = COL[name] - 1
    return row[idx] if len(row) > idx else ""


def a1(col: int, row: int) -> str:
    letters = ""
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return f"{letters}{row}"


# ---------------------------------------------------------------------------
# Нэвтрэлт ба хамгаалалт
# ---------------------------------------------------------------------------

def _sign(payload: str) -> str:
    return hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_session_token() -> str:
    expires = int(time.time()) + SESSION_DAYS * 86400
    nonce = secrets.token_hex(8)
    payload = f"{expires}.{nonce}"
    return f"{payload}.{_sign(payload)}"


def is_valid_session(token: Optional[str]) -> bool:
    if not token or not APP_PASSWORD:
        return False
    try:
        expires, nonce, sig = token.split(".")
        payload = f"{expires}.{nonce}"
        if not hmac.compare_digest(sig, _sign(payload)):
            return False
        return int(expires) > time.time()
    except Exception:  # noqa: BLE001
        return False


def is_authed(request: Request) -> bool:
    return is_valid_session(request.cookies.get(SESSION_COOKIE))


def require_api_auth(request: Request):
    """API-д: нэвтэрсэн эсэх, мөн хөтчийн өөр сайтаас ирсэн хүсэлт биш эсэхийг шалгана."""
    if not is_authed(request):
        raise HTTPException(status_code=401, detail="Нэвтрэх шаардлагатай")
    if request.method != "GET" and request.headers.get("x-requested-with") != "buuvei":
        raise HTTPException(status_code=403, detail="Хүсэлт зөвшөөрөгдөөгүй")


_login_failures = {}
MAX_FAILURES = 8
FAIL_WINDOW = 600


MAX_GLOBAL_FAILURES = 40


def client_ip(request: Request) -> str:
    # Render-ийн прокси жинхэнэ IP-г хамгийн сүүлд нэмдэг тул сүүлийн утгыг авна
    # (эхний утгыг хэрэглэгч өөрөө хуурамчаар бичиж болно).
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "?"


def too_many_failures(ip: str) -> bool:
    now = time.time()
    for key in list(_login_failures):
        _login_failures[key] = [t for t in _login_failures[key] if now - t < FAIL_WINDOW]
        if not _login_failures[key]:
            _login_failures.pop(key)
    total = sum(len(v) for v in _login_failures.values())
    return len(_login_failures.get(ip, [])) >= MAX_FAILURES or total >= MAX_GLOBAL_FAILURES


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.url.path in ("/", "/login") or request.url.path.startswith("/orders"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


@app.get("/favicon.ico", response_class=Response)
def favicon():
    return RedirectResponse("/static/logo.png", status_code=301)


@app.get("/healthz")
def healthz():
    tpl_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
    try:
        files = sorted(os.listdir(tpl_dir))
    except OSError:
        files = []
    index_path = os.path.join(tpl_dir, "index.html")
    index_new = os.path.exists(index_path) and "apiFetch" in open(index_path, encoding="utf-8").read()
    return {"ok": True, "sheet": bool(sheet), "password_set": bool(APP_PASSWORD),
            "templates": files, "index_new": index_new}


def render_login(request: Request, error: str = "", status_code: int = 200):
    """Нэвтрэх хуудас. login.html байхгүй тохиолдолд ч ажиллахаар энгийн HTML буцаана."""
    ctx = {"error": error, "configured": bool(APP_PASSWORD)}
    try:
        return templates.TemplateResponse(request, "login.html", ctx, status_code=status_code)
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ login.html template error: {e}")
        if not APP_PASSWORD:
            inner = "<p>Нууц үг тохируулагдаагүй байна. Render дээр APP_PASSWORD нэмнэ үү.</p>"
        else:
            inner = (f'<p style="color:#b91c1c">{escape(error)}</p>' if error else "") + (
                '<form method="post" action="/login"><input name="password" type="password" '
                'placeholder="Нууц үг" required autofocus style="width:100%;height:48px;font-size:17px;padding:0 12px;'
                'border:1px solid #ccc;border-radius:12px"><button style="margin-top:12px;width:100%;height:48px;'
                'border:0;border-radius:12px;background:#e92e39;color:#fff;font-size:16px;font-weight:700">'
                'Нэвтрэх</button></form>')
        html = ('<!DOCTYPE html><html lang="mn"><head><meta charset="utf-8"><meta name="viewport" '
                'content="width=device-width,initial-scale=1"><title>Нэвтрэх</title></head><body style="font-family:'
                'Arial,sans-serif;background:#f6f1e9;display:grid;place-items:center;min-height:100vh;margin:0">'
                '<main style="background:#fff;padding:24px;border-radius:18px;width:min(92vw,360px)">'
                f'<h1 style="font-size:20px">Бүүвэй бүртгэл</h1>{inner}</main></body></html>')
        return HTMLResponse(html, status_code=status_code)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if is_authed(request):
        return RedirectResponse("/", status_code=303)
    return render_login(request)


@app.post("/login")
def login(request: Request, password: str = Form("")):
    ip = client_ip(request)
    if not APP_PASSWORD:
        return render_login(request, status_code=503)
    if too_many_failures(ip):
        return render_login(request, "Олон удаа буруу оруулсан тул 10 минут хүлээгээд дахин оролдоно уу.", 429)
    if not hmac.compare_digest(password.strip().encode(), APP_PASSWORD.encode()):
        _login_failures.setdefault(ip, []).append(time.time())
        time.sleep(0.6)
        return render_login(request, "Нууц үг буруу байна.", 401)
    _login_failures.pop(ip, None)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        SESSION_COOKIE, make_session_token(), max_age=SESSION_DAYS * 86400,
        httponly=True, secure=COOKIE_SECURE, samesite="lax", path="/",
    )
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not is_authed(request):
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "index.html", {})


# ---------------------------------------------------------------------------
# И-мэйл мэдэгдэл
# ---------------------------------------------------------------------------

def send_order_email(order_data: dict) -> bool:
    sender_email = os.getenv("SENDER_EMAIL", "")
    sender_password = os.getenv("SENDER_PASSWORD", "")
    if not sender_email or not sender_password:
        return False
    labels = [
        ("phone", "Утас"), ("type", "Төрөл"), ("size", "Хэмжээ"), ("color", "Өнгө"),
        ("pattern", "Хээ"), ("patternColor", "Хээний өнгө"), ("quantity", "Тоо"),
        ("deliveryDate", "Хүлээлгэн өгөх огноо"), ("deliveryType", "Хүргэлтийн төрөл"),
        ("deliveryAddress", "Хаяг"), ("total", "Нийт төлбөр"), ("advance", "Урьдчилгаа"),
        ("registeredBy", "Бүртгэсэн"),
    ]
    rows = "".join(
        f'<tr><td style="padding:8px 10px;border:1px solid #e5e5e5;background:#faf7f2"><b>{escape(lbl)}</b></td>'
        f'<td style="padding:8px 10px;border:1px solid #e5e5e5">{escape(str(order_data.get(key, "") or "-"))}</td></tr>'
        for key, lbl in labels
    )
    html_body = (
        '<html><body style="font-family:Arial,sans-serif;color:#2f261d">'
        '<h2 style="color:#e92e39">Шинэ захиалга ирлээ</h2>'
        f'<table style="border-collapse:collapse;width:100%;max-width:560px">{rows}</table>'
        '<p style="color:#888;font-size:12px">Энэ и-мэйл автоматаар илгээгдсэн.</p>'
        '</body></html>'
    )
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"Шинэ захиалга: {order_data.get('phone', '')}"
        msg["From"] = sender_email
        msg["To"] = ORDER_EMAIL_TO
        msg.attach(MIMEText(html_body, "html", "utf-8"))
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
            server.starttls()
            server.login(sender_email, sender_password)
            server.sendmail(sender_email, ORDER_EMAIL_TO, msg.as_string())
        return True
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ Failed to send email: {e}")
        return False


# ---------------------------------------------------------------------------
# Бүртгэл
# ---------------------------------------------------------------------------

last_submit = {}


@app.post("/register", dependencies=[Depends(require_api_auth)])
async def register(
    request: Request,
    phone: str = Form(...),
    category: str = Form(...),
    deliveryDate: str = Form(""),
    registeredBy: str = Form(""),
    deliveryType: str = Form(""),
    deliveryAddress: str = Form(""),
    totalPayment: str = Form(""),
    advancePayment: str = Form(""),
    balancePayment: str = Form(""),
    paid: str = Form(""),
):
    phone = re.sub(r"\D", "", phone or "")
    if not re.fullmatch(r"\d{8}", phone):
        return JSONResponse({"error": "Утас 8 оронтой байх ёстой"}, status_code=400)
    category = (category or "").strip()
    if not category:
        return JSONResponse({"error": "Ангилал сонгоно уу"}, status_code=400)

    form = await request.form()

    def get_list(key: str) -> List[str]:
        return [str(v).strip() for v in (form.getlist(key) or form.getlist(f"{key}[]"))]

    def pick(options: List[str], others: List[str], i: int) -> str:
        option = options[i] if i < len(options) else ""
        other = others[i] if i < len(others) else ""
        return other if option == "Бусад" else option

    types_in, sizes_in, colors_in = get_list("type"), get_list("size"), get_list("color")
    patterns_in, pcolors_in, qty_in = get_list("pattern"), get_list("patternColor"), get_list("quantity")
    count = max(len(types_in), len(sizes_in), len(colors_in), len(patterns_in), len(pcolors_in), len(qty_in), 1)

    items = []
    for i in range(count):
        items.append({
            "type": pick(types_in, get_list("typeOther"), i),
            "size": pick(sizes_in, get_list("sizeOther"), i),
            "color": pick(colors_in, get_list("colorOther"), i),
            "pattern": pick(patterns_in, get_list("patternOther"), i),
            "patternColor": pick(pcolors_in, get_list("patternColorOther"), i),
            "quantity": (qty_in[i] if i < len(qty_in) else "") or "1",
        })

    is_order = category == "Захиалга"
    paid_value = "TRUE" if (paid or "").strip().lower() in ["true", "1", "yes", "тийм", "on"] else ""
    balance_final = "0" if paid_value else balancePayment

    now = time.time()
    signature = hashlib.sha1(json.dumps([phone, category, deliveryDate, deliveryType, items, totalPayment,
                                         advancePayment], ensure_ascii=False).encode()).hexdigest()
    for key, ts in list(last_submit.items()):
        if now - ts > 60:
            last_submit.pop(key, None)
    if signature in last_submit and now - last_submit[signature] < 10:
        return {"status": "ignored"}
    last_submit[signature] = now

    if not sheet:
        return JSONResponse({"error": "Google Sheets холболт алга байна"}, status_code=503)

    timestamp = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    rows = []
    if is_order:
        for i, it in enumerate(items):
            first = i == 0
            rows.append([
                timestamp, phone, category, it["type"], it["size"], it["color"], it["pattern"],
                it["patternColor"], it["quantity"], deliveryDate, deliveryDate, deliveryType, "",
                totalPayment if first else "", advancePayment if first else "",
                balance_final if first else "", paid_value if first else "",
                deliveryAddress, registeredBy,
            ])
    else:
        rows.append([timestamp, phone, category] + [""] * 15 + [registeredBy])

    try:
        with _sheet_lock:
            sheet.append_rows(rows, value_input_option="RAW")
            invalidate_cache()
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ Failed to write to sheet: {e}")
        return JSONResponse({"error": "Хүснэгт рүү бичиж чадсангүй. Дахин оролдоно уу."}, status_code=502)

    if is_order:
        join = lambda key: " | ".join(it[key] for it in items if it[key])  # noqa: E731
        send_order_email({
            "phone": phone, "type": join("type"), "size": join("size"), "color": join("color"),
            "pattern": join("pattern"), "patternColor": join("patternColor"), "quantity": join("quantity"),
            "deliveryDate": deliveryDate, "deliveryType": deliveryType, "deliveryAddress": deliveryAddress,
            "total": totalPayment, "advance": advancePayment, "registeredBy": registeredBy,
        })

    return {"status": "success"}


# ---------------------------------------------------------------------------
# Захиалгын жагсаалт
# ---------------------------------------------------------------------------

def row_to_order(i: int, row: List[str]) -> dict:
    """Хүснэгтийн мөрийг захиалга болгоно. Хуучин хэлбэрийн мөрүүдийг ч дэмжинэ."""
    has_quantity = len(row) >= 17
    has_address = len(row) >= 18
    has_registered_last = len(row) >= 19
    g = lambda idx: (row[idx] if idx is not None and len(row) > idx else "")  # noqa: E731
    delivery_idx = 9 if has_quantity else 8
    return {
        "row": i,
        "timestamp": g(0), "phone": g(1), "type": g(3), "size": g(4), "color": g(5),
        "pattern": g(6), "patternColor": g(7),
        "quantity": g(8) if has_quantity else "",
        "deliveryDate": g(10) if has_registered_last and g(10) else g(delivery_idx),
        "registeredBy": g(18) if has_registered_last else g(10 if has_quantity else 9),
        "deliveryType": g(11 if has_quantity else 10),
        "status": g(12 if has_quantity else 11),
        "totalPayment": g(13 if has_quantity else 12),
        "advancePayment": g(14 if has_quantity else 13),
        "balancePayment": g(15 if has_quantity else 14),
        "paid": g(16 if has_quantity else 15),
        "deliveryAddress": g(17) if has_address else "",
    }


@app.get("/orders", dependencies=[Depends(require_api_auth)])
def get_orders(fresh: int = 0):
    if not sheet:
        return JSONResponse({"error": "Google Sheets холболт алга байна"}, status_code=503)
    try:
        values = read_all_values(fresh=bool(fresh))
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ Error fetching orders: {e}")
        return JSONResponse({"error": "Хүснэгтээс уншиж чадсангүй"}, status_code=502)
    orders = [
        row_to_order(i, row)
        for i, row in enumerate(values[1:], start=2)
        if len(row) >= 10 and (row[2] or "").strip().lower() == "захиалга"
    ]
    return {"orders": orders}


class GroupRef(BaseModel):
    rows: List[int] = Field(..., min_length=1, max_length=50)
    phone: str
    timestamp: str


class StatusPayload(GroupRef):
    status: str


class PaymentPayload(GroupRef):
    total: str = ""
    advance: str = ""
    balance: str = ""
    paid: bool = False


class ItemEdit(BaseModel):
    row: int
    type: str = ""
    size: str = ""
    color: str = ""
    pattern: str = ""
    patternColor: str = ""
    quantity: str = ""


class EditPayload(GroupRef):
    items: List[ItemEdit]
    deliveryDate: str = ""
    deliveryType: str = ""
    deliveryAddress: str = ""
    registeredBy: str = ""


def verify_group(ref: GroupRef) -> List[int]:
    """Устгах, засахын өмнө мөрүүд нь яг тухайн захиалгынх мөн эсэхийг шалгана.
    Хүснэгт өөрчлөгдсөн бол буруу мөр засахаас сэргийлнэ."""
    values = read_all_values(fresh=True)
    rows = sorted({int(r) for r in ref.rows})
    for r in rows:
        if r < 2 or r > len(values):
            raise HTTPException(409, "Жагсаалт шинэчлэгдсэн байна. Дахин ачаалаад оролдоно уу.")
        row = values[r - 1]
        if (cell(row, "category").strip().lower() != "захиалга"
                or cell(row, "phone") != ref.phone
                or cell(row, "timestamp") != ref.timestamp):
            raise HTTPException(409, "Жагсаалт шинэчлэгдсэн байна. Дахин ачаалаад оролдоно уу.")
    return rows


def sheet_error(e: Exception):
    if isinstance(e, HTTPException):
        raise e
    print(f"⚠️ Sheet error: {e}")
    return JSONResponse({"error": "Хүснэгтэд хадгалж чадсангүй. Дахин оролдоно уу."}, status_code=502)


@app.post("/orders/status", dependencies=[Depends(require_api_auth)])
def update_status(payload: StatusPayload):
    if payload.status not in VALID_STATUSES:
        return JSONResponse({"error": "Буруу төлөв"}, status_code=400)
    if not sheet:
        return JSONResponse({"error": "Google Sheets холболт алга байна"}, status_code=503)
    try:
        with _sheet_lock:
            rows = verify_group(payload)
            sheet.batch_update([{"range": a1(COL["status"], r), "values": [[payload.status]]} for r in rows])
            invalidate_cache()
        return {"status": "success"}
    except Exception as e:  # noqa: BLE001
        return sheet_error(e)


@app.post("/orders/payment", dependencies=[Depends(require_api_auth)])
def update_payment(payload: PaymentPayload):
    if not sheet:
        return JSONResponse({"error": "Google Sheets холболт алга байна"}, status_code=503)
    try:
        with _sheet_lock:
            rows = verify_group(payload)
            first = rows[0]
            balance = "0" if payload.paid else payload.balance
            sheet.update(
                range_name=f"{a1(COL['total'], first)}:{a1(COL['paid'], first)}",
                values=[[payload.total, payload.advance, balance, "TRUE" if payload.paid else ""]],
            )
            invalidate_cache()
        return {"status": "success"}
    except Exception as e:  # noqa: BLE001
        return sheet_error(e)


@app.post("/orders/edit", dependencies=[Depends(require_api_auth)])
def edit_order(payload: EditPayload):
    if not sheet:
        return JSONResponse({"error": "Google Sheets холболт алга байна"}, status_code=503)
    try:
        with _sheet_lock:
            rows = verify_group(payload)
            by_row = {it.row: it for it in payload.items}
            updates = []
            for r in rows:
                it = by_row.get(r)
                if it:
                    updates.append({
                        "range": f"{a1(COL['type'], r)}:{a1(COL['quantity'], r)}",
                        "values": [[it.type, it.size, it.color, it.pattern, it.patternColor, it.quantity]],
                    })
                updates.append({
                    "range": f"{a1(COL['deliveryDate'], r)}:{a1(COL['deliveryType'], r)}",
                    "values": [[payload.deliveryDate, payload.deliveryDate, payload.deliveryType]],
                })
                updates.append({
                    "range": f"{a1(COL['deliveryAddress'], r)}:{a1(COL['registeredBy'], r)}",
                    "values": [[payload.deliveryAddress, payload.registeredBy]],
                })
            sheet.batch_update(updates)
            invalidate_cache()
        return {"status": "success"}
    except Exception as e:  # noqa: BLE001
        return sheet_error(e)


@app.post("/orders/delete", dependencies=[Depends(require_api_auth)])
def delete_order(payload: GroupRef):
    if not sheet:
        return JSONResponse({"error": "Google Sheets холболт алга байна"}, status_code=503)
    try:
        with _sheet_lock:
            rows = verify_group(payload)
            for r in sorted(rows, reverse=True):
                sheet.delete_rows(r)
            invalidate_cache()
        return {"status": "success", "deleted": len(rows)}
    except Exception as e:  # noqa: BLE001
        return sheet_error(e)
