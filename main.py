import os
import secrets
import hashlib
import hmac
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import FastAPI, Depends, HTTPException, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
import jwt

import sheets_db
from sheets_db import SheetsDB, Snapshot, User

logger = logging.getLogger("uvicorn.error")

# ================= 基本配置 =================
# SECRET_KEY 用來簽發登入 token，請在 Render 的環境變數設定一組隨機長字串。
# 沒設定時會臨時產生一組，但每次伺服器重啟所有人都會被登出。
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_urlsafe(48)
if not os.environ.get("SECRET_KEY"):
    logger.warning("未設定 SECRET_KEY，已臨時產生；伺服器重啟後所有人需重新登入。")
ALGORITHM = "HS256"
# 伺服器（Render）使用 UTC，「今天」一律用台灣時間計算
TW_TZ = timezone(timedelta(hours=8))
COOKIE_NAME = "lab_token"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

# ================= 密碼安全雜湊 =================
def hash_password(password: str) -> str:
    salt = os.urandom(16).hex()
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000)
    return f"{salt}${key.hex()}"

def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        salt, key = hashed_password.split("$")
        new_key = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt.encode("utf-8"), 100000)
        return hmac.compare_digest(key, new_key.hex())
    except Exception:
        return False

# ================= Google Sheets 資料庫 =================
_store: Optional[SheetsDB] = None

def init_store(store: SheetsDB):
    """建立缺少的分頁；若試算表還沒有任何使用者，建立預設管理員與範例設備。"""
    store.ensure_schema()
    snap = store.snapshot()
    if not snap.users:
        admin_email = os.environ.get("ADMIN_EMAIL", "admin@lab.edu.tw").strip().lower()
        admin_password = os.environ.get("ADMIN_PASSWORD")
        if not admin_password:
            admin_password = secrets.token_urlsafe(9)
            logger.warning("未設定 ADMIN_PASSWORD，已產生預設管理員 %s 的臨時密碼：%s（登入後請立刻修改）",
                           admin_email, admin_password)
        store.create_user(admin_email, "實驗室管理員", hash_password(admin_password), role="ADMIN")
        if not snap.equipments:
            store.create_equipment("光激發螢光光譜儀 (PL)", "儀器室 101")
            store.create_equipment("低溫電性/鎖相放大器量測系統", "量測室 203")

def get_store() -> SheetsDB:
    global _store
    if _store is None:
        store = SheetsDB(sheets_db.open_spreadsheet_from_env())
        init_store(store)
        _store = store
    return _store

# ================= 權限相依 =================
def get_snapshot(store: SheetsDB = Depends(get_store)) -> Snapshot:
    return store.snapshot()

def get_current_user_from_cookie(request: Request, snap: Snapshot = Depends(get_snapshot)) -> Optional[User]:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        email: str = payload.get("sub")
        if email is None:
            return None
    except Exception:
        return None
    user = snap.get_user_by_email(email)
    if user and not user.is_active:
        return None
    return user

def login_required(user: Optional[User] = Depends(get_current_user_from_cookie)) -> User:
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user

# ================= 網頁路由 =================
app = FastAPI(title="實驗室設備預約系統")

@app.exception_handler(HTTPException)
async def custom_http_exception_handler(request: Request, exc: HTTPException):
    if exc.status_code == 303 and exc.headers and "Location" in exc.headers:
        return RedirectResponse(url=exc.headers["Location"], status_code=303)
    return HTMLResponse(content=f"<h3>發生錯誤: {exc.detail}</h3><a href='/'>回首頁</a>", status_code=exc.status_code)

# 支援 GET 與 HEAD 請求（防止 Render 健康檢查 405 導致關閉）
@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def index(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200)
    if not request.cookies.get(COOKIE_NAME):
        return RedirectResponse(url="/login")
    return RedirectResponse(url="/calendar")

# 健康檢查專用端點（不連 Google，避免健康檢查吃掉 API 額度）
@app.api_route("/healthz", methods=["GET", "HEAD"])
def health_check():
    return Response(content="OK", status_code=200)

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: Optional[str] = None, msg: Optional[str] = None):
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": error, "msg": msg}
    )

@app.post("/login")
def login_post(
    email: str = Form(...),
    password: str = Form(...),
    snap: Snapshot = Depends(get_snapshot)
):
    user = snap.get_user_by_email(email)
    if not user or not user.is_active or not verify_password(password, user.hashed_password):
        return RedirectResponse(url="/login?error=帳號或密碼錯誤", status_code=303)

    token = jwt.encode(
        {"sub": user.email, "role": user.role, "exp": datetime.now(timezone.utc) + timedelta(days=1)},
        SECRET_KEY,
        algorithm=ALGORITHM
    )
    res = RedirectResponse(url="/calendar", status_code=303)
    res.set_cookie(key=COOKIE_NAME, value=token, httponly=True, samesite="lax")
    return res

# 成員自主註冊
@app.post("/register")
def register_post(
    name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    professor: str = Form(...),
    store: SheetsDB = Depends(get_store)
):
    if not name.strip() or not professor.strip():
        return RedirectResponse(url="/login?error=請填寫姓名與指導教授", status_code=303)
    ok = store.create_user(email, name, hash_password(password), role="USER", professor=professor)
    if not ok:
        return RedirectResponse(url="/login?error=此 Email 已註冊過，請直接登入", status_code=303)
    return RedirectResponse(url="/login?msg=註冊成功，請登入！", status_code=303)

# 修改個人密碼
@app.post("/change-password")
def change_password(
    old_password: str = Form(...),
    new_password: str = Form(...),
    redirect_to: str = Form("/calendar"),
    store: SheetsDB = Depends(get_store),
    current_user: User = Depends(login_required)
):
    if redirect_to not in ("/calendar", "/admin"):
        redirect_to = "/calendar"
    if not verify_password(old_password, current_user.hashed_password):
        return RedirectResponse(url=f"{redirect_to}?error=舊密碼輸入錯誤", status_code=303)

    store.set_password(current_user.id, hash_password(new_password))
    return RedirectResponse(url=f"{redirect_to}?msg=密碼修改成功！", status_code=303)

# 修改個人資料（指導教授）
@app.post("/update-profile")
def update_profile(
    professor: str = Form(...),
    redirect_to: str = Form("/calendar"),
    store: SheetsDB = Depends(get_store),
    current_user: User = Depends(login_required)
):
    if redirect_to not in ("/calendar", "/admin"):
        redirect_to = "/calendar"
    if not professor.strip():
        return RedirectResponse(url=f"{redirect_to}?error=指導教授不可空白", status_code=303)
    store.set_professor(current_user.id, professor)
    return RedirectResponse(url=f"{redirect_to}?msg=指導教授已更新！", status_code=303)

@app.get("/logout")
def logout():
    res = RedirectResponse(url="/login", status_code=303)
    res.delete_cookie(COOKIE_NAME)
    return res

# ================= 預約時間設定 =================
DAY_START = "08:00"   # 週曆與可預約的最早時間
DAY_END = "22:00"     # 週曆與可預約的最晚時間
STEP_MINUTES = 30     # 時間選單的間隔（分鐘）
SLOT_PX = 24          # 週曆上每一格（STEP_MINUTES）的高度

def _to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)

def _fmt_min(total: int) -> str:
    return f"{total // 60:02d}:{total % 60:02d}"

DAY_START_MIN, DAY_END_MIN = _to_min(DAY_START), _to_min(DAY_END)
TIME_OPTIONS = [_fmt_min(t) for t in range(DAY_START_MIN, DAY_END_MIN + 1, STEP_MINUTES)]

@app.get("/calendar", response_class=HTMLResponse)
def calendar_view(
    request: Request,
    equipment_id: Optional[int] = None,
    week_offset: int = 0,
    msg: Optional[str] = None,
    error: Optional[str] = None,
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    # 管理員可查看全部機台；一般成員查看有操作權限或為負責人的機台
    if current_user.role == "ADMIN":
        equipments = list(snap.equipments)
    else:
        equip_set = set(current_user.allowed_equipments) | set(current_user.superuser_equipments)
        equipments = sorted(equip_set, key=lambda e: e.id)

    selected_equipment = None
    if equipments:
        if equipment_id:
            selected_equipment = next((e for e in equipments if e.id == equipment_id), equipments[0])
        else:
            selected_equipment = equipments[0]

    today = datetime.now(TW_TZ).date()
    start_of_week = today - timedelta(days=today.weekday()) + timedelta(weeks=week_offset)
    week_dates = [start_of_week + timedelta(days=i) for i in range(7)]

    # 每天的預約色塊：依開始／結束時間算出在週曆上的位置與高度
    total_px = (DAY_END_MIN - DAY_START_MIN) // STEP_MINUTES * SLOT_PX
    day_blocks = {d.strftime("%Y-%m-%d"): [] for d in week_dates}
    if selected_equipment:
        for b in selected_equipment.bookings:
            key = b.start_time.strftime("%Y-%m-%d")
            if b.status != "CONFIRMED" or key not in day_blocks:
                continue
            s_min = max(b.start_time.hour * 60 + b.start_time.minute, DAY_START_MIN)
            e_min = b.end_time.hour * 60 + b.end_time.minute
            if b.end_time.date() > b.start_time.date():
                e_min = DAY_END_MIN
            e_min = min(e_min, DAY_END_MIN)
            if e_min <= s_min:
                continue
            day_blocks[key].append({
                "b": b,
                "top": (s_min - DAY_START_MIN) / STEP_MINUTES * SLOT_PX,
                "height": (e_min - s_min) / STEP_MINUTES * SLOT_PX,
                "time": f"{b.start_time:%H:%M}–{b.end_time:%H:%M}",
                "professor": b.professor or (b.user.professor if b.user else ""),
                "can_cancel": current_user.role == "ADMIN" or current_user.id == b.user_id,
            })
        for blocks in day_blocks.values():
            blocks.sort(key=lambda x: x["top"])

    is_superuser_for_any = (current_user.role == "ADMIN") or (len(current_user.superuser_equipments) > 0)

    return templates.TemplateResponse(
        request=request,
        name="calendar.html",
        context={
            "current_user": current_user,
            "equipments": equipments,
            "selected_equipment": selected_equipment,
            "week_dates": week_dates,
            "today": today,
            "day_blocks": day_blocks,
            "time_options": TIME_OPTIONS,
            "hour_labels": [_fmt_min(t) for t in range(DAY_START_MIN, DAY_END_MIN, 60)],
            "slot_px": SLOT_PX,
            "step_minutes": STEP_MINUTES,
            "day_start_min": DAY_START_MIN,
            "day_end_min": DAY_END_MIN,
            "total_px": total_px,
            "week_offset": week_offset,
            "is_superuser_for_any": is_superuser_for_any,
            "msg": msg,
            "error": error
        }
    )

@app.post("/book")
def make_booking(
    equipment_id: int = Form(...),
    date_str: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    user_name: str = Form(...),
    purpose: str = Form(""),
    professor: str = Form(""),
    week_offset: int = Form(0),
    store: SheetsDB = Depends(get_store),
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    back = f"/calendar?equipment_id={equipment_id}&week_offset={week_offset}"
    equip = snap.equipment_by_id.get(equipment_id)
    if not equip:
        raise HTTPException(status_code=404, detail="設備不存在")
    has_perm = (current_user.role == "ADMIN") or (equip in current_user.allowed_equipments) or (equip in current_user.superuser_equipments)
    if not has_perm:
        raise HTTPException(status_code=403, detail="您沒有操作此設備的權限")

    if start_time not in TIME_OPTIONS or end_time not in TIME_OPTIONS:
        return RedirectResponse(url=f"{back}&error=時間必須在 {DAY_START}～{DAY_END} 之間，且以 {STEP_MINUTES} 分鐘為單位", status_code=303)
    try:
        start_dt = datetime.strptime(f"{date_str} {start_time}", "%Y-%m-%d %H:%M")
        end_dt = datetime.strptime(f"{date_str} {end_time}", "%Y-%m-%d %H:%M")
    except ValueError:
        return RedirectResponse(url=f"{back}&error=日期格式不正確", status_code=303)
    if end_dt <= start_dt:
        return RedirectResponse(url=f"{back}&error=結束時間必須晚於開始時間", status_code=303)

    professor = professor.strip() or current_user.professor
    if not professor:
        return RedirectResponse(url=f"{back}&error=請填寫指導教授", status_code=303)
    ok = store.create_booking(equipment_id, current_user.id, user_name, start_dt, end_dt, purpose, professor)
    if not ok:
        return RedirectResponse(url=f"{back}&error={date_str} {start_time}～{end_time} 與其他預約時間重疊", status_code=303)
    return RedirectResponse(url=f"{back}&msg=預約成功！", status_code=303)

# 嚴格取消：僅本人與管理員可取消
@app.post("/cancel-booking")
def cancel_booking(
    booking_id: int = Form(...),
    equipment_id: int = Form(...),
    week_offset: int = Form(0),
    store: SheetsDB = Depends(get_store),
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    b = next((x for x in snap.bookings if x.id == booking_id), None)
    if not b:
        raise HTTPException(status_code=404, detail="預約不存在")
    if current_user.role != "ADMIN" and b.user_id != current_user.id:
        return RedirectResponse(url=f"/calendar?equipment_id={equipment_id}&week_offset={week_offset}&error=權限不足！只有本人或管理員可取消", status_code=303)
    store.cancel_booking(booking_id)
    return RedirectResponse(url=f"/calendar?equipment_id={equipment_id}&week_offset={week_offset}&msg=已成功取消預約", status_code=303)

# ================= 後台路由 =================
@app.get("/admin", response_class=HTMLResponse)
def admin_page(
    request: Request,
    msg: Optional[str] = None,
    error: Optional[str] = None,
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    is_admin = (current_user.role == "ADMIN")
    is_super = len(current_user.superuser_equipments) > 0
    if not (is_admin or is_super):
        raise HTTPException(status_code=403, detail="您沒有管理權限")

    users = snap.users
    if is_admin:
        manageable_equipments = snap.equipments
    else:
        manageable_equipments = current_user.superuser_equipments

    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={
            "current_user": current_user,
            "users": users,
            "equipments": manageable_equipments,
            "is_admin": is_admin,
            "msg": msg,
            "error": error
        }
    )

@app.post("/admin/add-equipment")
def admin_add_equipment(
    name: str = Form(...),
    location: str = Form(""),
    store: SheetsDB = Depends(get_store),
    current_user: User = Depends(login_required)
):
    if current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="僅最高管理員可新增設備")
    store.create_equipment(name, location)
    return RedirectResponse(url="/admin?msg=設備建立成功", status_code=303)

# 刪除設備（連帶清理預約與授權）
@app.post("/admin/delete-equipment")
def admin_delete_equipment(
    equipment_id: int = Form(...),
    store: SheetsDB = Depends(get_store),
    current_user: User = Depends(login_required)
):
    if current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="僅最高管理員可刪除設備")
    store.delete_equipment(equipment_id)
    return RedirectResponse(url="/admin?msg=設備已成功刪除", status_code=303)

@app.post("/admin/add-user")
def admin_add_user(
    name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    role: str = Form("USER"),
    professor: str = Form(""),
    store: SheetsDB = Depends(get_store),
    current_user: User = Depends(login_required)
):
    if current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="僅最高管理員可建立帳號")
    if role not in ("USER", "ADMIN"):
        role = "USER"
    if not store.create_user(email, name, hash_password(password), role=role, professor=professor):
        return RedirectResponse(url="/admin?msg=此 Email 已存在，未新增", status_code=303)
    return RedirectResponse(url="/admin?msg=使用者新增成功", status_code=303)

# 授權開通（ADMIN 或該機台 Superuser 負責人）
@app.post("/admin/grant-permission")
def admin_grant_perm(
    user_id: int = Form(...),
    equipment_id: int = Form(...),
    as_superuser: bool = Form(False),
    store: SheetsDB = Depends(get_store),
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    equip = snap.equipment_by_id.get(equipment_id)
    if not equip:
        raise HTTPException(status_code=404, detail="設備不存在")

    can_manage = (current_user.role == "ADMIN") or (equip in current_user.superuser_equipments)
    if not can_manage:
        raise HTTPException(status_code=403, detail="您沒有管理此機台授權的權限")

    if as_superuser and current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="只有最高管理員可以指派機台負責人")

    if user_id in snap.user_by_id:
        store.grant(user_id, equipment_id, as_superuser)

    return RedirectResponse(url="/admin?msg=授權成功！", status_code=303)

# 解除機台權限
@app.post("/admin/revoke-permission")
def admin_revoke_perm(
    user_id: int = Form(...),
    equipment_id: int = Form(...),
    revoke_type: str = Form("operator"),
    store: SheetsDB = Depends(get_store),
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    equip = snap.equipment_by_id.get(equipment_id)
    if not equip:
        raise HTTPException(status_code=404, detail="設備不存在")

    can_manage = (current_user.role == "ADMIN") or (equip in current_user.superuser_equipments)
    if not can_manage:
        raise HTTPException(status_code=403, detail="您沒有解除此設備權限的資格")

    if user_id in snap.user_by_id:
        if revoke_type == "superuser":
            if current_user.role != "ADMIN":
                raise HTTPException(status_code=403, detail="只有最高管理員可解除負責人身份")
            store.revoke(user_id, equipment_id, superuser_only=True)
        else:
            store.revoke(user_id, equipment_id, superuser_only=False)

    return RedirectResponse(url="/admin?msg=已解除該權限！", status_code=303)

# 系統啟動：連線 Google 試算表、自動建立分頁與預設帳號
@app.on_event("startup")
def init_data():
    get_store()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
