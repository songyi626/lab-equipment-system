"""
設備預約規則（每台設備各自設定，存在試算表 equipments 分頁）：

- 尖峰時段 peak_start ~ peak_end（例如 08:00 ~ 17:00）
- 每人每週尖峰上限 peak_weekly_hours（小時）；每週一 00:00（台灣時間）重新計算，
  以「預約時段所在的那一週」計算
- same_day_free：當天預約當天還空著的時段，不受上限、也不扣本週時數
- max_weeks_ahead：1 = 只能預約本週與下週（最遠到下週日）
- 最高管理員與該設備負責人不受以上限制
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Optional, Tuple

DT_FMT = "%Y-%m-%d %H:%M"


@dataclass
class Rule:
    peak_start: Optional[int] = None      # 分鐘（自 00:00 起）
    peak_end: Optional[int] = None
    weekly_minutes: Optional[int] = None  # None = 不限
    max_weeks_ahead: Optional[int] = None
    same_day_free: bool = False

    @property
    def has_peak(self) -> bool:
        return self.peak_start is not None and self.peak_end is not None and self.peak_end > self.peak_start

    @property
    def has_quota(self) -> bool:
        return self.has_peak and self.weekly_minutes is not None

    @property
    def active(self) -> bool:
        return self.has_quota or self.max_weeks_ahead is not None


def _hhmm(v: str) -> Optional[int]:
    try:
        h, m = str(v).strip().split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return None


def rule_of(equipment) -> Rule:
    r = Rule(peak_start=_hhmm(equipment.peak_start), peak_end=_hhmm(equipment.peak_end),
             same_day_free=bool(equipment.same_day_free))
    try:
        if str(equipment.peak_weekly_hours).strip() != "":
            r.weekly_minutes = round(float(equipment.peak_weekly_hours) * 60)
    except ValueError:
        pass
    try:
        if str(equipment.max_weeks_ahead).strip() != "":
            r.max_weeks_ahead = int(float(equipment.max_weeks_ahead))
    except ValueError:
        pass
    return r


def week_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def last_bookable_date(rule: Rule, today: date) -> Optional[date]:
    if rule.max_weeks_ahead is None:
        return None
    return week_monday(today) + timedelta(days=7 * (rule.max_weeks_ahead + 1) - 1)


def peak_minutes(rule: Rule, start: datetime, end: datetime) -> int:
    """預約時段與尖峰時段重疊的分鐘數（可跨日）。"""
    if not rule.has_peak:
        return 0
    total, d = 0, start.date()
    while d <= end.date():
        ps = datetime.combine(d, datetime.min.time()) + timedelta(minutes=rule.peak_start)
        pe = datetime.combine(d, datetime.min.time()) + timedelta(minutes=rule.peak_end)
        overlap = (min(end, pe) - max(start, ps)).total_seconds() / 60
        total += max(0, int(overlap))
        d += timedelta(days=1)
    return total


# 每筆預約的精簡資料：(id, user_id, equipment_id, start, end, status, quota_free)
BookingTuple = Tuple[int, int, int, datetime, datetime, str, bool]


def rows_to_tuples(rows: Iterable[dict]):
    """把試算表 bookings 分頁的資料列轉成 BookingTuple。"""
    for r in rows:
        try:
            yield (int(float(r["id"])), int(float(r["user_id"])), int(float(r["equipment_id"])),
                   datetime.strptime(r["start_time"], DT_FMT), datetime.strptime(r["end_time"], DT_FMT),
                   r.get("status") or "CONFIRMED", str(r.get("quota_free", "")).upper() == "TRUE")
        except (ValueError, KeyError):
            continue


def bookings_to_tuples(bookings):
    """把 Snapshot 的 Booking 物件轉成 BookingTuple。"""
    for b in bookings:
        yield (b.id, b.user_id, b.equipment_id, b.start_time, b.end_time, b.status, b.quota_free)


def used_minutes(rule: Rule, tuples, user_id: int, equipment_id: int, monday: date,
                 exclude_id: Optional[int] = None) -> int:
    """某人在某設備、某一週（週一開始）已使用的尖峰分鐘數。"""
    total = 0
    for bid, uid, eid, s, e, status, free in tuples:
        if uid != user_id or eid != equipment_id or status != "CONFIRMED" or free or bid == exclude_id:
            continue
        if week_monday(s.date()) == monday:
            total += peak_minutes(rule, s, e)
    return total


def check_booking(rule: Rule, exempt: bool, user_id: int, equipment_id: int,
                  start: datetime, end: datetime, today: date, tuples,
                  exclude_id: Optional[int] = None) -> Tuple[Optional[str], bool]:
    """檢查是否符合規則。回傳 (錯誤訊息或 None, quota_free)。
    exempt（管理員、負責人，或由他們代為修改）只略過檢查；時數照常計入預約者本人。"""
    same_day = rule.same_day_free and start.date() == today
    if exempt:
        return None, same_day
    last = last_bookable_date(rule, today)
    if last is not None and start.date() > last:
        return f"此設備只能預約到 {last:%m/%d}（{['一','二','三','四','五','六','日'][last.weekday()]}）為止，無法預約更後面的時段", False

    if not rule.has_quota:
        return None, False
    need = peak_minutes(rule, start, end)
    if need == 0:
        return None, False
    if same_day:
        return None, True  # 當天預約當天空檔：不受上限、不扣時數

    monday = week_monday(start.date())
    used = used_minutes(rule, tuples, user_id, equipment_id, monday, exclude_id)
    if used + need > rule.weekly_minutes:
        left = max(0, rule.weekly_minutes - used)
        msg = (f"超過每週尖峰時段上限：{monday:%m/%d} 那週已用 {fmt_hours(used)} 小時、"
               f"剩 {fmt_hours(left)} 小時，這筆需要 {fmt_hours(need)} 小時")
        if rule.same_day_free:
            msg += "（當天預約當天的空檔則不受上限）"
        return msg, False
    return None, False


def fmt_hours(minutes: int) -> str:
    h = minutes / 60
    return f"{h:.1f}".rstrip("0").rstrip(".") if h != int(h) else str(int(h))
