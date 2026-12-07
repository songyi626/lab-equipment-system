import os
import secrets
import hashlib
import hmac
import logging
from datetime import datetime, date, timedelta, timezone
from typing import Optional, List
from fastapi import FastAPI, Depends, HTTPException, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
import jwt

import sheets_db
import rules as R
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

def tw_today():
    return datetime.now(TW_TZ).date()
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
DAY_START = "00:00"   # 週曆與可預約的最早時間
DAY_END = "24:00"     # 週曆與可預約的最晚時間（24:00 = 隔天 00:00）
STEP_MINUTES = 30     # 時間選單的間隔（分鐘）
ROW_MINUTES = 120     # 週曆上一列代表幾分鐘（120 = 一格兩小時，共 12 格）
ROW_PX = 64           # 週曆上一列的高度（px）
SLOT_PX = ROW_PX * STEP_MINUTES / ROW_MINUTES   # 每 STEP_MINUTES 的高度
MONTH_CELL_MAX = 4    # 月曆每格最多顯示幾筆，其餘顯示「還有 N 筆」

def _to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)

def _fmt_min(total: int) -> str:
    return f"{total // 60:02d}:{total % 60:02d}"

DAY_START_MIN, DAY_END_MIN = _to_min(DAY_START), _to_min(DAY_END)
TIME_OPTIONS = [_fmt_min(t) for t in range(DAY_START_MIN, DAY_END_MIN + 1, STEP_MINUTES)]
WEEKDAYS = ['週一', '週二', '週三', '週四', '週五', '週六', '週日']

# 每台設備的顏色：(底色, 邊框, 文字)，依設備在清單中的順序固定分配
PALETTE = [
    ("#dbeafe", "#3b82f6", "#1e3a8a"),  # 藍
    ("#dcfce7", "#22c55e", "#14532d"),  # 綠
    ("#fef3c7", "#f59e0b", "#78350f"),  # 黃
    ("#fce7f3", "#ec4899", "#831843"),  # 粉紅
    ("#ede9fe", "#8b5cf6", "#4c1d95"),  # 紫
    ("#ccfbf1", "#14b8a6", "#134e4a"),  # 青
    ("#ffedd5", "#f97316", "#7c2d12"),  # 橘
    ("#fee2e2", "#ef4444", "#7f1d1d"),  # 紅
    ("#e0e7ff", "#6366f1", "#312e81"),  # 靛
    ("#f1f5f9", "#64748b", "#0f172a"),  # 灰
]

def equipment_colors(snap: Snapshot) -> dict:
    ordered = sorted(snap.equipments, key=lambda e: e.id)
    return {e.id: PALETTE[i % len(PALETTE)] for i, e in enumerate(ordered)}

def visible_equipments(user: User, snap: Snapshot) -> list:
    """使用者看得到、也能預約的設備：管理員全部；其他人為有操作權或負責的設備。"""
    if user.role == "ADMIN":
        return sorted(snap.equipments, key=lambda e: e.id)
    return sorted(set(user.allowed_equipments) | set(user.superuser_equipments), key=lambda e: e.id)

def can_manage_booking(user: User, booking) -> bool:
    """本人、最高管理員、該設備負責人可以修改／取消預約。"""
    if user.role == "ADMIN" or user.id == booking.user_id:
        return True
    return booking.equipment is not None and booking.equipment in user.superuser_equipments

def _safe_back(back: str) -> str:
    return back if back == "/calendar" or (back.startswith("/calendar?") and "//" not in back) else "/calendar"

def _with_param(url: str, key: str, value: str) -> str:
    return f"{url}{'&' if '?' in url else '?'}{key}={value}"

def _parse_range(date_str: str, start_time: str, end_time: str):
    """回傳 (開始, 結束, 錯誤訊息)。"""
    if start_time not in TIME_OPTIONS or end_time not in TIME_OPTIONS:
        return None, None, f"時間必須在 {DAY_START}～{DAY_END} 之間，且以 {STEP_MINUTES} 分鐘為單位"
    try:
        day = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return None, None, "日期格式不正確"
    start_dt = day + timedelta(minutes=_to_min(start_time))
    end_dt = day + timedelta(minutes=_to_min(end_time))   # 24:00 會變成隔天 00:00
    if end_dt <= start_dt:
        return None, None, "結束時間必須晚於開始時間"
    return start_dt, end_dt, None

def _end_label(start, end) -> str:
    if end.date() > start.date() and end.hour == 0 and end.minute == 0:
        return "24:00"
    return end.strftime("%H:%M")

def _booking_item(b, user: User, colors: dict) -> dict:
    eq = b.equipment
    return {
        "id": b.id,
        "eq_id": eq.id if eq else 0,
        "eq_name": eq.name if eq else "",
        "color": colors.get(eq.id if eq else 0, PALETTE[-1]),
        "date": b.start_time.strftime("%Y-%m-%d"),
        "start": b.start_time.strftime("%H:%M"),
        "end": _end_label(b.start_time, b.end_time),
        "name": b.booker_name or (b.user.name if b.user else ""),
        "professor": b.professor or (b.user.professor if b.user else ""),
        "purpose": b.purpose or "",
        "can_manage": can_manage_booking(user, b),
        "own_counted": b.user_id == user.id and not b.quota_free,
    }

def _layout_lanes(items: list):
    """同一天時間重疊的預約左右並排：計算每筆的 left / width（百分比）。"""
    items.sort(key=lambda x: (x["s_min"], x["e_min"]))
    cluster, cluster_end = [], -1

    def flush(group):
        lanes = []
        for it in group:
            for i, lane_end in enumerate(lanes):
                if lane_end <= it["s_min"]:
                    lanes[i] = it["e_min"]; it["lane"] = i
                    break
            else:
                lanes.append(it["e_min"]); it["lane"] = len(lanes) - 1
        for it in group:
            it["width"] = 100 / len(lanes)
            it["left"] = it["lane"] * it["width"]

    for it in items:
        if cluster and it["s_min"] >= cluster_end:
            flush(cluster); cluster = []
        cluster.append(it)
        cluster_end = max(cluster_end, it["e_min"]) if len(cluster) > 1 else it["e_min"]
    if cluster:
        flush(cluster)

def is_rule_exempt(user: User, equipment) -> bool:
    """最高管理員與該設備負責人不受預約規則限制。"""
    return user.role == "ADMIN" or equipment in user.superuser_equipments

def _rule_validator(equip, user: User, start_dt, end_dt, exclude_id=None, force_exempt=False):
    rule = R.rule_of(equip)
    if not rule.active:
        return None
    exempt = force_exempt or is_rule_exempt(user, equip)
    today = tw_today()

    def validate(rows):
        err, free = R.check_booking(rule, exempt, user.id, equip.id, start_dt, end_dt, today,
                                    list(R.rows_to_tuples(rows)), exclude_id=exclude_id)
        return err, {"quota_free": "TRUE" if free else "FALSE"}
    return validate

def rule_summary(equip, user: User, snap: Snapshot, today, extra_mondays=()) -> Optional[dict]:
    """給畫面用：規則、公告、使用者在各週的尖峰已用／剩餘分鐘數。"""
    rule = R.rule_of(equip)
    if not rule.active and not (equip.rules or "").strip():
        return None
    exempt = is_rule_exempt(user, equip)
    this_monday = R.week_monday(today)
    mondays = [this_monday, this_monday + timedelta(days=7), *extra_mondays]
    tuples = list(R.bookings_to_tuples(snap.bookings))
    weeks = {}
    if rule.has_quota:
        for m in dict.fromkeys(mondays):
            used = R.used_minutes(rule, tuples, user.id, equip.id, m)
            left = max(0, rule.weekly_minutes - used)
            weeks[m.strftime("%Y-%m-%d")] = {"used": used, "left": left, "used_h": R.fmt_hours(used),
                                             "left_h": R.fmt_hours(left),
                                             "pct": min(100, round(used * 100 / rule.weekly_minutes)) if rule.weekly_minutes else 100}
    last = R.last_bookable_date(rule, today)
    return {
        "eq": equip, "text": (equip.rules or "").strip(), "exempt": exempt,
        "has_quota": rule.has_quota,
        "peak": f"{equip.peak_start}–{equip.peak_end}" if rule.has_peak else "",
        "weekly_hours": R.fmt_hours(rule.weekly_minutes) if rule.has_quota else "",
        "this_week": weeks.get(this_monday.strftime("%Y-%m-%d")),
        "next_week": weeks.get((this_monday + timedelta(days=7)).strftime("%Y-%m-%d")),
        "last_date": last,
        "js": {
            "ps": rule.peak_start, "pe": rule.peak_end,
            "weekly": rule.weekly_minutes if rule.has_quota else None,
            "last": last.strftime("%Y-%m-%d") if last else None,
            "sameDay": rule.same_day_free, "exempt": exempt, "weeks": weeks,
        },
    }

@app.get("/calendar", response_class=HTMLResponse)
def calendar_view(
    request: Request,
    view: str = "week",
    equipment_id: int = 0,
    week_offset: int = 0,
    month_offset: int = 0,
    msg: Optional[str] = None,
    error: Optional[str] = None,
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    view = "month" if view == "month" else "week"
    equipments = visible_equipments(current_user, snap)
    colors = equipment_colors(snap)
    selected_equipment = next((e for e in equipments if e.id == equipment_id), None)
    shown = [selected_equipment] if selected_equipment else equipments
    eq_param = selected_equipment.id if selected_equipment else 0

    def url(v=view, eq=eq_param, wo=week_offset, mo=month_offset):
        return f"/calendar?view={v}&equipment_id={eq}&week_offset={wo}&month_offset={mo}"

    today = tw_today()
    this_monday = today - timedelta(days=today.weekday())

    all_bookings = [b for e in shown for b in e.bookings if b.status == "CONFIRMED"]
    ctx = {}

    if view == "week":
        start_of_week = this_monday + timedelta(weeks=week_offset)
        week_dates = [start_of_week + timedelta(days=i) for i in range(7)]
        total_px = (DAY_END_MIN - DAY_START_MIN) / ROW_MINUTES * ROW_PX
        day_blocks = {d.strftime("%Y-%m-%d"): [] for d in week_dates}
        for b in all_bookings:
            key = b.start_time.strftime("%Y-%m-%d")
            if key not in day_blocks:
                continue
            s_min = max(b.start_time.hour * 60 + b.start_time.minute, DAY_START_MIN)
            e_min = b.end_time.hour * 60 + b.end_time.minute
            if b.end_time.date() > b.start_time.date():
                e_min = DAY_END_MIN
            e_min = min(e_min, DAY_END_MIN)
            if e_min <= s_min:
                continue
            it = _booking_item(b, current_user, colors)
            it.update(s_min=s_min, e_min=e_min,
                      top=(s_min - DAY_START_MIN) / STEP_MINUTES * SLOT_PX,
                      height=(e_min - s_min) / STEP_MINUTES * SLOT_PX)
            day_blocks[key].append(it)
        for blocks in day_blocks.values():
            _layout_lanes(blocks)
        peak_band = None
        if selected_equipment:
            rule = R.rule_of(selected_equipment)
            if rule.has_peak:
                ps, pe = max(rule.peak_start, DAY_START_MIN), min(rule.peak_end, DAY_END_MIN)
                if pe > ps:
                    peak_band = {"top": (ps - DAY_START_MIN) / STEP_MINUTES * SLOT_PX,
                                 "height": (pe - ps) / STEP_MINUTES * SLOT_PX}
        ctx.update(
            peak_band=peak_band,
            week_dates=week_dates, day_blocks=day_blocks, total_px=total_px,
            row_labels=[(_fmt_min(t), _fmt_min(min(t + ROW_MINUTES, DAY_END_MIN)))
                        for t in range(DAY_START_MIN, DAY_END_MIN, ROW_MINUTES)],
            row_px=ROW_PX,
            title=f"{week_dates[0]:%Y/%m/%d} ~ {week_dates[-1]:%m/%d}",
            prev_url=url(wo=week_offset - 1), next_url=url(wo=week_offset + 1),
            today_url=url(wo=0) if week_offset != 0 else None,
            default_date=(today if week_offset == 0 else week_dates[0]).strftime("%Y-%m-%d"),
        )
    else:
        y, m = today.year, today.month + month_offset
        y += (m - 1) // 12; m = (m - 1) % 12 + 1
        first = date(y, m, 1)
        nxt = date(y + (m == 12), m % 12 + 1, 1)
        grid_start = first - timedelta(days=first.weekday())
        grid_end = (nxt - timedelta(days=1))
        grid_end += timedelta(days=6 - grid_end.weekday())
        by_day = {}
        for b in sorted(all_bookings, key=lambda x: (x.start_time, x.equipment_id)):
            d = b.start_time.date()
            if grid_start <= d <= grid_end:
                by_day.setdefault(d.strftime("%Y-%m-%d"), []).append(_booking_item(b, current_user, colors))
        weeks, d = [], grid_start
        while d <= grid_end:
            row = []
            for _ in range(7):
                items = by_day.get(d.strftime("%Y-%m-%d"), [])
                row.append({
                    "date": d, "date_str": d.strftime("%Y-%m-%d"), "in_month": d.month == m,
                    "bookings": items[:MONTH_CELL_MAX], "more": max(0, len(items) - MONTH_CELL_MAX),
                    "week_url": url(v="week", wo=(d - timedelta(days=d.weekday()) - this_monday).days // 7),
                })
                d += timedelta(days=1)
            weeks.append(row)
        ctx.update(
            weeks=weeks, title=f"{y} 年 {m} 月",
            prev_url=url(mo=month_offset - 1), next_url=url(mo=month_offset + 1),
            today_url=url(mo=0) if month_offset != 0 else None,
            default_date=(today if month_offset == 0 else first).strftime("%Y-%m-%d"),
        )

    is_superuser_for_any = (current_user.role == "ADMIN") or (len(current_user.superuser_equipments) > 0)

    extra = [ctx["week_dates"][0]] if view == "week" else []
    summaries = {e.id: rule_summary(e, current_user, snap, today, extra) for e in equipments}
    rule_cards = [summaries[e.id] for e in shown if summaries.get(e.id)]
    rules_js = {e.id: summaries[e.id]["js"] for e in equipments if summaries.get(e.id)}

    return templates.TemplateResponse(
        request=request,
        name="calendar.html",
        context={
            "current_user": current_user,
            "view": view,
            "equipments": equipments,
            "selected_equipment": selected_equipment,
            "legend": [(e, colors[e.id]) for e in shown],
            "today": today,
            "weekdays": WEEKDAYS,
            "back": url(),
            "week_url": url(v="week"), "month_url": url(v="month"),
            "equipment_url_base": f"/calendar?view={view}&week_offset={week_offset}&month_offset={month_offset}&equipment_id=",
            "time_options": TIME_OPTIONS,
            "slot_px": SLOT_PX,
            "step_minutes": STEP_MINUTES,
            "day_start_min": DAY_START_MIN,
            "day_end_min": DAY_END_MIN,
            "is_superuser_for_any": is_superuser_for_any,
            "rule_cards": rule_cards,
            "rules_js": rules_js,
            "today_str": today.strftime("%Y-%m-%d"),
            "msg": msg,
            "error": error,
            **ctx,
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
    back: str = Form("/calendar"),
    store: SheetsDB = Depends(get_store),
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    back = _safe_back(back)
    equip = snap.equipment_by_id.get(equipment_id)
    if not equip:
        raise HTTPException(status_code=404, detail="設備不存在")
    if equip not in visible_equipments(current_user, snap):
        raise HTTPException(status_code=403, detail="您沒有操作此設備的權限")

    start_dt, end_dt, err = _parse_range(date_str, start_time, end_time)
    if err:
        return RedirectResponse(url=_with_param(back, "error", err), status_code=303)

    professor = professor.strip() or current_user.professor
    if not professor:
        return RedirectResponse(url=_with_param(back, "error", "請填寫指導教授"), status_code=303)
    validate = _rule_validator(equip, current_user, start_dt, end_dt)
    result = store.create_booking(equipment_id, current_user.id, user_name, start_dt, end_dt, purpose, professor,
                                  validate=validate)
    if result == "conflict":
        return RedirectResponse(url=_with_param(back, "error", f"{equip.name} 在 {date_str} {start_time}～{end_time} 與其他預約時間重疊"), status_code=303)
    if result != "ok":
        return RedirectResponse(url=_with_param(back, "error", f"{equip.name}：{result}"), status_code=303)
    return RedirectResponse(url=_with_param(back, "msg", f"已預約 {equip.name}：{date_str} {start_time}～{end_time}"), status_code=303)

# 修改預約：本人、最高管理員、該設備負責人
@app.post("/update-booking")
def update_booking(
    booking_id: int = Form(...),
    date_str: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    user_name: str = Form(...),
    purpose: str = Form(""),
    professor: str = Form(""),
    back: str = Form("/calendar"),
    store: SheetsDB = Depends(get_store),
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    back = _safe_back(back)
    b = next((x for x in snap.bookings if x.id == booking_id), None)
    if not b or b.status != "CONFIRMED":
        return RedirectResponse(url=_with_param(back, "error", "預約不存在或已取消"), status_code=303)
    if not can_manage_booking(current_user, b):
        return RedirectResponse(url=_with_param(back, "error", "權限不足！只有本人、設備負責人或管理員可修改"), status_code=303)

    start_dt, end_dt, err = _parse_range(date_str, start_time, end_time)
    if err:
        return RedirectResponse(url=_with_param(back, "error", err), status_code=303)
    professor = professor.strip() or b.professor
    if not professor:
        return RedirectResponse(url=_with_param(back, "error", "請填寫指導教授"), status_code=303)

    validate = None
    if b.equipment:
        # 規則依「預約者本人」計算；管理員或負責人代為修改時不受限
        owner = b.user or current_user
        exempt_editor = current_user.role == "ADMIN" or b.equipment in current_user.superuser_equipments
        validate = _rule_validator(b.equipment, owner, start_dt, end_dt, exclude_id=booking_id,
                                   force_exempt=exempt_editor)
    result = store.update_booking(booking_id, start_dt, end_dt, user_name or b.booker_name, purpose, professor,
                                  validate=validate)
    if result not in ("ok", "conflict", "missing"):
        return RedirectResponse(url=_with_param(back, "error", f"{b.equipment.name if b.equipment else ''}：{result}"), status_code=303)
    if result == "conflict":
        return RedirectResponse(url=_with_param(back, "error", f"{date_str} {start_time}～{end_time} 與其他預約時間重疊，未修改"), status_code=303)
    if result == "missing":
        return RedirectResponse(url=_with_param(back, "error", "預約不存在或已取消"), status_code=303)
    return RedirectResponse(url=_with_param(back, "msg", "預約已更新！"), status_code=303)

# 取消預約：本人、最高管理員、該設備負責人
@app.post("/cancel-booking")
def cancel_booking(
    booking_id: int = Form(...),
    back: str = Form("/calendar"),
    store: SheetsDB = Depends(get_store),
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    back = _safe_back(back)
    b = next((x for x in snap.bookings if x.id == booking_id), None)
    if not b:
        raise HTTPException(status_code=404, detail="預約不存在")
    if not can_manage_booking(current_user, b):
        return RedirectResponse(url=_with_param(back, "error", "權限不足！只有本人、設備負責人或管理員可取消"), status_code=303)
    store.cancel_booking(booking_id)
    return RedirectResponse(url=_with_param(back, "msg", "已成功取消預約"), status_code=303)

# ================= 後台路由 =================
@app.get("/admin", response_class=HTMLResponse)
def admin_page(
    request: Request,
    user_id: int = 0,
    rules_eq: int = 0,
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
            "selected_user_id": user_id if user_id in snap.user_by_id else (users[0].id if users else 0),
            "granted_map": {u.id: [e.id for e in u.allowed_equipments] for u in users},
            "rules_eq": rules_eq,
            "super_map": {u.id: [e.id for e in u.superuser_equipments] for u in users},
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

# 設定設備預約規則（最高管理員，或該設備負責人）
@app.post("/admin/equipment-rules")
def admin_equipment_rules(
    equipment_id: int = Form(...),
    rules: str = Form(""),
    peak_start: str = Form(""),
    peak_end: str = Form(""),
    peak_weekly_hours: str = Form(""),
    max_weeks_ahead: str = Form(""),
    same_day_free: bool = Form(False),
    store: SheetsDB = Depends(get_store),
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    back = f"/admin?rules_eq={equipment_id}"
    equip = snap.equipment_by_id.get(equipment_id)
    if not equip:
        raise HTTPException(status_code=404, detail="設備不存在")
    if not is_rule_exempt(current_user, equip):
        raise HTTPException(status_code=403, detail="只有最高管理員或該設備負責人可以設定規則")

    peak_start, peak_end = peak_start.strip(), peak_end.strip()
    if bool(peak_start) != bool(peak_end):
        return RedirectResponse(url=f"{back}&error=尖峰開始與結束時間要一起填，或一起留空", status_code=303)
    if peak_start and (R._hhmm(peak_start) is None or R._hhmm(peak_end) is None
                       or R._hhmm(peak_end) <= R._hhmm(peak_start)):
        return RedirectResponse(url=f"{back}&error=尖峰時間格式應為 HH:MM，且結束要晚於開始", status_code=303)
    for label, v, kind in (("每週尖峰上限", peak_weekly_hours, float), ("可提前週數", max_weeks_ahead, int)):
        if v.strip():
            try:
                if kind(v) < 0:
                    raise ValueError
            except ValueError:
                return RedirectResponse(url=f"{back}&error={label}必須是不小於 0 的數字", status_code=303)
    if peak_weekly_hours.strip() and not peak_start:
        return RedirectResponse(url=f"{back}&error=設定每週尖峰上限前，請先填尖峰時段", status_code=303)

    store.update_equipment_rules(equipment_id, {
        "rules": rules.strip(), "peak_start": peak_start, "peak_end": peak_end,
        "peak_weekly_hours": peak_weekly_hours.strip(), "max_weeks_ahead": max_weeks_ahead.strip(),
        "same_day_free": "TRUE" if same_day_free else "FALSE",
    })
    return RedirectResponse(url=f"{back}&msg=已更新「{equip.name}」的預約規則", status_code=303)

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
    equipment_ids: List[int] = Form([]),
    as_superuser: bool = Form(False),
    store: SheetsDB = Depends(get_store),
    snap: Snapshot = Depends(get_snapshot),
    current_user: User = Depends(login_required)
):
    back = f"/admin?user_id={user_id}"
    if not equipment_ids:
        return RedirectResponse(url=f"{back}&error=請至少勾選一台設備", status_code=303)
    equips = [snap.equipment_by_id.get(i) for i in equipment_ids]
    if any(e is None for e in equips):
        raise HTTPException(status_code=404, detail="設備不存在")

    not_allowed = [e.name for e in equips
                   if not (current_user.role == "ADMIN" or e in current_user.superuser_equipments)]
    if not_allowed:
        raise HTTPException(status_code=403, detail=f"您沒有管理這些機台授權的權限：{'、'.join(not_allowed)}")

    if as_superuser and current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="只有最高管理員可以指派機台負責人")

    target = snap.user_by_id.get(user_id)
    if not target:
        return RedirectResponse(url="/admin?error=找不到這位成員", status_code=303)
    store.grant(user_id, [e.id for e in equips], as_superuser)
    names = "、".join(e.name for e in equips)
    role = "負責人與操作權限" if as_superuser else "操作權限"
    return RedirectResponse(url=f"{back}&msg=已為 {target.name} 開通 {names} 的{role}", status_code=303)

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

    return RedirectResponse(url=f"/admin?user_id={user_id}&msg=已解除該權限！", status_code=303)

# 系統啟動：連線 Google 試算表、自動建立分頁與預設帳號
@app.on_event("startup")
def init_data():
    get_store()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
