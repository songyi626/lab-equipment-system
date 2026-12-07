"""
以 Google Sheets 作為資料庫的儲存層。

試算表內每個分頁 (worksheet) 對應一張資料表，第一列是欄位名稱：
    users / equipments / bookings / user_equipment_permissions / user_equipment_superusers

設計重點：
- 每次讀取用一次 batch API 抓回全部分頁，並快取幾秒，避免超過 Google Sheets API 每分鐘的讀取額度。
- 所有寫入都在同一把鎖內完成，寫入前會重新讀取最新資料（例如預約前再檢查一次衝突）。
- 寫入一律使用 RAW 模式，使用者輸入的內容（例如以 "=" 開頭的文字）不會被當成公式執行。
"""
import json
import os
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Dict, List, Optional

DT_FMT = "%Y-%m-%d %H:%M"

SCHEMA: Dict[str, List[str]] = {
    "users": ["id", "email", "name", "hashed_password", "role", "is_active", "professor"],
    "equipments": ["id", "name", "location", "rules", "peak_start", "peak_end",
                   "peak_weekly_hours", "max_weeks_ahead", "same_day_free"],
    "bookings": ["id", "equipment_id", "user_id", "booker_name",
                 "start_time", "end_time", "purpose", "status", "professor", "quota_free"],
    "user_equipment_permissions": ["user_id", "equipment_id"],
    "user_equipment_superusers": ["user_id", "equipment_id"],
}


# ================= 資料物件 (給路由與 Jinja 模板使用) =================
class _IdEq:
    """以 id 判斷是否為同一筆資料，讓 `equip in user.allowed_equipments`、set() 都能正常運作。"""
    def __eq__(self, other):
        return type(self) is type(other) and self.id == other.id

    def __hash__(self):
        return hash((type(self).__name__, self.id))


@dataclass(eq=False)
class User(_IdEq):
    id: int
    email: str
    name: str
    hashed_password: str
    role: str = "USER"
    is_active: bool = True
    professor: str = ""
    allowed_equipments: list = field(default_factory=list)
    superuser_equipments: list = field(default_factory=list)
    bookings: list = field(default_factory=list)


@dataclass(eq=False)
class Equipment(_IdEq):
    id: int
    name: str
    location: str = ""
    rules: str = ""               # 預約規則公告文字
    peak_start: str = ""          # 尖峰開始，例如 "08:00"；空白代表沒有尖峰限制
    peak_end: str = ""            # 尖峰結束，例如 "17:00"
    peak_weekly_hours: str = ""   # 每人每週尖峰上限（小時）；空白代表不限
    max_weeks_ahead: str = ""     # 1 = 只能預約本週與下週；空白代表不限
    same_day_free: bool = False   # 當天預約當天空檔不受上限、不扣時數
    authorized_users: list = field(default_factory=list)
    superusers: list = field(default_factory=list)
    bookings: list = field(default_factory=list)


@dataclass(eq=False)
class Booking(_IdEq):
    id: int
    equipment_id: int
    user_id: int
    booker_name: str
    start_time: datetime
    end_time: datetime
    purpose: str = ""
    status: str = "CONFIRMED"
    professor: str = ""
    quota_free: bool = False      # 不計入每週尖峰時數（例如當天預約當天）
    equipment: Optional[Equipment] = None
    user: Optional[User] = None


class Snapshot:
    """某一時刻整份試算表的內容，已轉成彼此關聯的物件。"""
    def __init__(self, tables: Dict[str, List[dict]]):
        self.users: List[User] = []
        self.equipments: List[Equipment] = []
        self.bookings: List[Booking] = []

        for r in tables["users"]:
            self.users.append(User(
                id=_int(r["id"]), email=r["email"], name=r["name"],
                hashed_password=r["hashed_password"], role=r["role"] or "USER",
                is_active=str(r["is_active"]).upper() != "FALSE",
                professor=r.get("professor", ""),
            ))
        for r in tables["equipments"]:
            self.equipments.append(Equipment(
                id=_int(r["id"]), name=r["name"], location=r["location"],
                rules=r.get("rules", ""), peak_start=r.get("peak_start", "").strip(),
                peak_end=r.get("peak_end", "").strip(),
                peak_weekly_hours=r.get("peak_weekly_hours", "").strip(),
                max_weeks_ahead=r.get("max_weeks_ahead", "").strip(),
                same_day_free=str(r.get("same_day_free", "")).upper() == "TRUE",
            ))

        self.user_by_id = {u.id: u for u in self.users}
        self.user_by_email = {u.email.lower(): u for u in self.users}
        self.equipment_by_id = {e.id: e for e in self.equipments}

        for table, u_attr, e_attr in (
            ("user_equipment_permissions", "allowed_equipments", "authorized_users"),
            ("user_equipment_superusers", "superuser_equipments", "superusers"),
        ):
            for r in tables[table]:
                u = self.user_by_id.get(_int(r["user_id"]))
                e = self.equipment_by_id.get(_int(r["equipment_id"]))
                if u and e and e not in getattr(u, u_attr):
                    getattr(u, u_attr).append(e)
                    getattr(e, e_attr).append(u)

        for r in tables["bookings"]:
            try:
                b = Booking(
                    id=_int(r["id"]), equipment_id=_int(r["equipment_id"]), user_id=_int(r["user_id"]),
                    booker_name=r["booker_name"],
                    start_time=datetime.strptime(r["start_time"], DT_FMT),
                    end_time=datetime.strptime(r["end_time"], DT_FMT),
                    purpose=r["purpose"], status=r["status"] or "CONFIRMED",
                    professor=r.get("professor", ""),
                    quota_free=str(r.get("quota_free", "")).upper() == "TRUE",
                )
            except (ValueError, KeyError):
                continue  # 有人手動在試算表打錯格式時，略過該列而不是讓整個網站壞掉
            b.equipment = self.equipment_by_id.get(b.equipment_id)
            b.user = self.user_by_id.get(b.user_id)
            if b.equipment:
                b.equipment.bookings.append(b)
            if b.user:
                b.user.bookings.append(b)
            self.bookings.append(b)

    def get_user_by_email(self, email: str) -> Optional[User]:
        return self.user_by_email.get((email or "").strip().lower())


def _int(v) -> int:
    return int(float(v)) if str(v).strip() != "" else 0


# ================= Google Sheets 存取 =================
def open_spreadsheet_from_env():
    """
    需要的環境變數：
      SPREADSHEET_ID                 試算表網址 /d/ 與 /edit 中間那串 ID
      GOOGLE_SERVICE_ACCOUNT_JSON    服務帳戶金鑰 JSON 的「完整內容」（部署到 Render 時用）
        或 GOOGLE_SERVICE_ACCOUNT_FILE 金鑰 JSON 的檔案路徑（本機開發時用）
    """
    import gspread

    sheet_id = os.environ.get("SPREADSHEET_ID")
    if not sheet_id:
        raise RuntimeError("尚未設定環境變數 SPREADSHEET_ID")

    raw_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    key_file = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE")
    if raw_json:
        gc = gspread.service_account_from_dict(json.loads(raw_json))
    elif key_file:
        gc = gspread.service_account(filename=key_file)
    else:
        raise RuntimeError("尚未設定 GOOGLE_SERVICE_ACCOUNT_JSON 或 GOOGLE_SERVICE_ACCOUNT_FILE")
    return gc.open_by_key(sheet_id)


class SheetsDB:
    def __init__(self, spreadsheet, cache_ttl: float = 5.0):
        self.sh = spreadsheet
        self.cache_ttl = cache_ttl
        self.lock = threading.RLock()
        self._ws: Dict[str, object] = {}
        self._cache: Optional[Dict[str, List[dict]]] = None
        self._cache_snapshot: Optional[Snapshot] = None
        self._cache_time = 0.0

    # ---------- 初始化 ----------
    def ensure_schema(self):
        """缺少的分頁會自動建立並寫入欄位標題。"""
        existing = {ws.title: ws for ws in self.sh.worksheets()}
        for name, header in SCHEMA.items():
            ws = existing.get(name)
            if ws is None:
                ws = self.sh.add_worksheet(title=name, rows=100, cols=len(header))
            self._ws[name] = ws
        tables_raw = self._batch_get()
        for name, header in SCHEMA.items():
            ws = self._ws[name]
            current = [str(v).strip() for v in tables_raw[name][0]] if tables_raw[name] else []
            if current == header:
                continue
            if any(current) and current != header[:len(current)]:
                raise RuntimeError(f"分頁「{name}」第一列的欄位名稱被改動過，應為：{header}")
            # 空白分頁寫入標題；舊版分頁則在最後補上新欄位（例如 professor）
            if getattr(ws, "col_count", len(header)) < len(header):
                ws.resize(cols=len(header))
            ws.update(range_name="A1", values=[header], value_input_option="RAW")
        self.invalidate()

    # ---------- 讀取 ----------
    def _batch_get(self) -> Dict[str, List[List[str]]]:
        names = list(SCHEMA)
        resp = self.sh.values_batch_get(ranges=[f"'{n}'" for n in names])
        out = {}
        for name, vr in zip(names, resp.get("valueRanges", [])):
            out[name] = vr.get("values", [])
        return out

    def _read_tables(self) -> Dict[str, List[dict]]:
        raw = self._batch_get()
        tables = {}
        for name, header in SCHEMA.items():
            rows = []
            for i, values in enumerate(raw.get(name, [])[1:], start=2):  # 第 1 列為標題
                values = list(values) + [""] * (len(header) - len(values))
                if not any(str(v).strip() for v in values):
                    continue
                row = dict(zip(header, values))
                row["_row"] = i  # 在試算表中的實際列號
                rows.append(row)
            tables[name] = rows
        return tables

    def invalidate(self):
        self._cache = None
        self._cache_snapshot = None

    def snapshot(self) -> Snapshot:
        with self.lock:
            if self._cache_snapshot is None or _time.monotonic() - self._cache_time > self.cache_ttl:
                self._cache = self._read_tables()
                self._cache_snapshot = Snapshot(self._cache)
                self._cache_time = _time.monotonic()
            return self._cache_snapshot

    def _fresh(self) -> Dict[str, List[dict]]:
        """寫入前一定重新讀取，避免依據過期的快取做判斷。"""
        self.invalidate()
        tables = self._read_tables()
        return tables

    # ---------- 低階寫入 ----------
    def _append(self, table: str, row: dict):
        values = [_cell(row.get(col, "")) for col in SCHEMA[table]]
        self._ws[table].append_row(values, value_input_option="RAW",
                                   insert_data_option="INSERT_ROWS", table_range="A1")

    def _update_row(self, table: str, existing: dict, changes: dict):
        header = SCHEMA[table]
        merged = {**existing, **changes}
        values = [_cell(merged.get(col, "")) for col in header]
        r = existing["_row"]
        self._ws[table].update(range_name=f"A{r}:{_col_letter(len(header))}{r}",
                               values=[values], value_input_option="RAW")

    def _rewrite(self, table: str, rows: List[dict], old_last_row: int):
        """整張分頁重寫（用在刪除資料時）。old_last_row 是重寫前最後一筆資料所在的列號。"""
        header = SCHEMA[table]
        values = [header] + [[_cell(r.get(col, "")) for col in header] for r in rows]
        target = max(len(values), old_last_row)
        # 多出來的舊列寫成空白，避免已刪除的資料殘留
        values += [[""] * len(header)] * (target - len(values))
        ws = self._ws[table]
        if target > ws.row_count:
            ws.resize(rows=target)
        ws.update(range_name="A1", values=values, value_input_option="RAW")

    @staticmethod
    def _next_id(rows: List[dict]) -> int:
        return max((_int(r["id"]) for r in rows), default=0) + 1

    # ---------- 高階操作 ----------
    def create_user(self, email: str, name: str, hashed_password: str, role: str = "USER",
                    professor: str = "") -> bool:
        email = email.strip().lower()
        with self.lock:
            t = self._fresh()
            if any(r["email"].strip().lower() == email for r in t["users"]):
                return False
            self._append("users", {
                "id": self._next_id(t["users"]), "email": email, "name": name.strip(),
                "hashed_password": hashed_password, "role": role, "is_active": "TRUE",
                "professor": professor.strip(),
            })
            self.invalidate()
            return True

    def set_password(self, user_id: int, hashed_password: str):
        with self.lock:
            t = self._fresh()
            row = next((r for r in t["users"] if _int(r["id"]) == user_id), None)
            if row:
                self._update_row("users", row, {"hashed_password": hashed_password})
            self.invalidate()

    def set_professor(self, user_id: int, professor: str):
        with self.lock:
            t = self._fresh()
            row = next((r for r in t["users"] if _int(r["id"]) == user_id), None)
            if row:
                self._update_row("users", row, {"professor": professor.strip()})
            self.invalidate()

    def create_equipment(self, name: str, location: str):
        with self.lock:
            t = self._fresh()
            self._append("equipments", {"id": self._next_id(t["equipments"]),
                                        "name": name.strip(), "location": location.strip()})
            self.invalidate()

    def delete_equipment(self, equipment_id: int):
        """刪除設備，連帶清除該設備的預約與授權。"""
        with self.lock:
            t = self._fresh()
            for table in ("bookings", "user_equipment_permissions", "user_equipment_superusers"):
                keep = [r for r in t[table] if _int(r["equipment_id"]) != equipment_id]
                if len(keep) != len(t[table]):
                    self._rewrite(table, keep, _last_row(t[table]))
            keep = [r for r in t["equipments"] if _int(r["id"]) != equipment_id]
            if len(keep) != len(t["equipments"]):
                self._rewrite("equipments", keep, _last_row(t["equipments"]))
            self.invalidate()

    @staticmethod
    def _has_conflict(rows: List[dict], equipment_id: int, start_dt: datetime, end_dt: datetime,
                      exclude_id: Optional[int] = None) -> bool:
        for r in rows:
            if _int(r["equipment_id"]) != equipment_id or (r["status"] or "CONFIRMED") != "CONFIRMED":
                continue
            if exclude_id is not None and _int(r["id"]) == exclude_id:
                continue
            try:
                s = datetime.strptime(r["start_time"], DT_FMT)
                e = datetime.strptime(r["end_time"], DT_FMT)
            except ValueError:
                continue
            if s < end_dt and e > start_dt:
                return True
        return False

    def create_booking(self, equipment_id: int, user_id: int, booker_name: str,
                       start_dt: datetime, end_dt: datetime, purpose: str, professor: str = "",
                       validate: Optional[Callable] = None) -> str:
        """新增預約。回傳 "ok"、"conflict"，或 validate 回傳的錯誤訊息。
        validate(bookings_rows) 會在鎖內、以最新資料執行，回傳 (錯誤訊息或 None, 要額外寫入的欄位)。"""
        with self.lock:
            t = self._fresh()
            if self._has_conflict(t["bookings"], equipment_id, start_dt, end_dt):
                return "conflict"
            extra = {}
            if validate:
                err, extra = validate(t["bookings"])
                if err:
                    return err
            self._append("bookings", {
                "id": self._next_id(t["bookings"]), "equipment_id": equipment_id, "user_id": user_id,
                "booker_name": booker_name.strip(), "start_time": start_dt.strftime(DT_FMT),
                "end_time": end_dt.strftime(DT_FMT), "purpose": purpose.strip(), "status": "CONFIRMED",
                "professor": professor.strip(), **(extra or {}),
            })
            self.invalidate()
            return "ok"

    def update_booking(self, booking_id: int, start_dt: datetime, end_dt: datetime,
                       booker_name: str, purpose: str, professor: str,
                       validate: Optional[Callable] = None) -> str:
        """修改預約。回傳 "ok"、"conflict"、"missing"（不存在或已取消），或 validate 回傳的錯誤訊息。"""
        with self.lock:
            t = self._fresh()
            row = next((r for r in t["bookings"] if _int(r["id"]) == booking_id), None)
            if not row or (row["status"] or "CONFIRMED") != "CONFIRMED":
                return "missing"
            if self._has_conflict(t["bookings"], _int(row["equipment_id"]), start_dt, end_dt, exclude_id=booking_id):
                return "conflict"
            extra = {}
            if validate:
                err, extra = validate(t["bookings"])
                if err:
                    return err
            self._update_row("bookings", row, {
                "start_time": start_dt.strftime(DT_FMT), "end_time": end_dt.strftime(DT_FMT),
                "booker_name": booker_name.strip(), "purpose": purpose.strip(), "professor": professor.strip(),
                **(extra or {}),
            })
            self.invalidate()
            return "ok"

    def update_equipment_rules(self, equipment_id: int, fields: dict) -> bool:
        with self.lock:
            t = self._fresh()
            row = next((r for r in t["equipments"] if _int(r["id"]) == equipment_id), None)
            if not row:
                return False
            allowed = {"rules", "peak_start", "peak_end", "peak_weekly_hours", "max_weeks_ahead", "same_day_free"}
            self._update_row("equipments", row, {k: v for k, v in fields.items() if k in allowed})
            self.invalidate()
            return True

    def cancel_booking(self, booking_id: int):
        with self.lock:
            t = self._fresh()
            row = next((r for r in t["bookings"] if _int(r["id"]) == booking_id), None)
            if row:
                self._update_row("bookings", row, {"status": "CANCELLED"})
            self.invalidate()

    def grant(self, user_id: int, equipment_ids, as_superuser: bool) -> int:
        """一次開通多台設備，回傳實際新增的權限筆數（已存在的會略過）。"""
        if isinstance(equipment_ids, int):
            equipment_ids = [equipment_ids]
        added = 0
        with self.lock:
            t = self._fresh()
            tables = ["user_equipment_permissions"] + (["user_equipment_superusers"] if as_superuser else [])
            for table in tables:
                have = {_int(r["equipment_id"]) for r in t[table] if _int(r["user_id"]) == user_id}
                for eid in dict.fromkeys(equipment_ids):
                    if eid not in have:
                        self._append(table, {"user_id": user_id, "equipment_id": eid})
                        have.add(eid); added += 1
            self.invalidate()
        return added

    def revoke(self, user_id: int, equipment_id: int, superuser_only: bool):
        """superuser_only=True 只解除負責人身分；False 則操作權與負責人身分一起解除。"""
        with self.lock:
            t = self._fresh()
            tables = ["user_equipment_superusers"] + ([] if superuser_only else ["user_equipment_permissions"])
            for table in tables:
                keep = [r for r in t[table]
                        if not (_int(r["user_id"]) == user_id and _int(r["equipment_id"]) == equipment_id)]
                if len(keep) != len(t[table]):
                    self._rewrite(table, keep, _last_row(t[table]))
            self.invalidate()


def _last_row(rows: List[dict]) -> int:
    return max((r["_row"] for r in rows), default=1)


def _cell(v) -> str:
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    return "" if v is None else str(v)


def _col_letter(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s
