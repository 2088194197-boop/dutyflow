"""交易时段变更冻结（M3 创作点之一）。

规则（默认，按北京时间 Asia/Shanghai）：
- 交易日 = 周一至周五；交易时段 = 09:15–11:30、13:00–15:00；
- 区间按 [start, end) 判断，含起点、不含终点（09:15:00 起冻结，11:30:00 起解冻）；
- 高风险（destructive）Runbook 在冻结窗口内默认禁止执行；
- 管理员可按「日期」人工覆盖：force_frozen（全天冻结，例如临时风控要求）或
  force_open（不冻结，例如法定节假日/调休），覆盖优先于默认规则；
- 所有覆盖与清除都写入审计链（config.change_window_override / clear）。

本模块只做判定与存取；审批/执行工作流在 runbook_workflow 中调用 evaluate_change_window。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, Optional, Tuple, Union

from sqlalchemy.orm import Session

from ..audit import append_audit
from ..models import FreezeOverride
from ..timeutil import to_naive_utc, utcnow

CST = timezone(timedelta(hours=8))
TRADING_SESSIONS: Tuple[Tuple[time, time], ...] = (
    (time(9, 15), time(11, 30)),
    (time(13, 0), time(15, 0)),
)
SESSION_LABELS = {
    (time(9, 15), time(11, 30)): "上午交易时段 09:15–11:30",
    (time(13, 0), time(15, 0)): "下午交易时段 13:00–15:00",
}
OVERRIDE_MODES = ("force_frozen", "force_open")
OVERRIDE_MODE_LABELS = {
    "force_frozen": "全天冻结",
    "force_open": "不冻结",
}
NOTE_MAX_LEN = 255


class ChangeWindowError(ValueError):
    """覆盖参数非法；调用方转成 400。"""


@dataclass(frozen=True)
class ChangeWindowStatus:
    frozen: bool
    reason_code: str  # trading_session | weekend | off_hours | override_frozen | override_open
    label: str
    detail: str
    trading_day: bool
    in_session: bool
    session_name: Optional[str]
    override_mode: Optional[str]
    override_note: Optional[str]
    override_updated_by: Optional[str]
    effective_date: str  # 覆盖所属日期（CST，YYYY-MM-DD）
    now_utc: datetime
    now_cst: datetime
    next_change_at_utc: Optional[datetime]
    next_change_text: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "frozen": self.frozen,
            "reason_code": self.reason_code,
            "label": self.label,
            "detail": self.detail,
            "trading_day": self.trading_day,
            "in_session": self.in_session,
            "session_name": self.session_name,
            "override_mode": self.override_mode,
            "override_mode_label": OVERRIDE_MODE_LABELS.get(self.override_mode or "", None),
            "override_note": self.override_note,
            "override_updated_by": self.override_updated_by,
            "effective_date": self.effective_date,
            "now_utc": self.now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "now_cst": self.now_cst.strftime("%Y-%m-%d %H:%M:%S"),
            "next_change_at_utc": (
                self.next_change_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                if self.next_change_at_utc
                else None
            ),
            "next_change_text": self.next_change_text,
            "sessions": [
                {"start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"), "label": SESSION_LABELS[(start, end)]}
                for start, end in TRADING_SESSIONS
            ],
        }


@dataclass(frozen=True)
class OverrideView:
    effective_date: str
    mode: str
    mode_label: str
    note: Optional[str]
    updated_by: str
    updated_at_utc: datetime

    def to_dict(self) -> Dict[str, Any]:
        return {
            "effective_date": self.effective_date,
            "mode": self.mode,
            "mode_label": self.mode_label,
            "note": self.note,
            "updated_by": self.updated_by,
            "updated_at_utc": self.updated_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }


def parse_effective_date(value: Optional[str]) -> date_cls:
    """把 YYYY-MM-DD（或空=今天 CST）解析为日期。"""
    if value is None or not str(value).strip():
        return utcnow().replace(tzinfo=timezone.utc).astimezone(CST).date()
    text = str(value).strip()
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ChangeWindowError("effective_date 必须是 YYYY-MM-DD 格式") from exc


def _as_cst(now: Optional[datetime]) -> datetime:
    if now is None:
        now_utc = utcnow()
    elif now.tzinfo is None:
        now_utc = now
    else:
        now_utc = now.astimezone(timezone.utc).replace(tzinfo=None)
    return now_utc.replace(tzinfo=timezone.utc).astimezone(CST)


def _session_hit(moment: datetime) -> Optional[Tuple[time, time]]:
    current = moment.timetz().replace(tzinfo=None)
    for start, end in TRADING_SESSIONS:
        if start <= current < end:
            return start, end
    return None


def _next_trading_day(day: date_cls) -> date_cls:
    candidate = day + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


def _next_weekday(day: date_cls) -> date_cls:
    candidate = day
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


def _boundary(
    cst_now: datetime,
    *,
    frozen: bool,
    override_active: bool,
    in_session: bool,
) -> Tuple[Optional[datetime], str]:
    """给出下一次状态切换的时间与说明（仅针对默认交易时段规则）。"""
    day = cst_now.date()
    current = cst_now.timetz().replace(tzinfo=None)
    if override_active:
        return None, "人工覆盖生效中，按日期生效，无自动切换"
    if in_session:
        hit = _session_hit(cst_now)
        assert hit is not None
        start, end = hit
        end_cst = datetime.combine(day, end, tzinfo=CST)
        return (
            end_cst.astimezone(timezone.utc).replace(tzinfo=None),
            f"今日 {end.strftime('%H:%M')}（CST）解除冻结",
        )
    if not frozen:
        # 非交易时段：找下一次进入冻结的时点
        if cst_now.weekday() < 5 and current < time(9, 15):
            start_cst = datetime.combine(day, time(9, 15), tzinfo=CST)
            return (
                start_cst.astimezone(timezone.utc).replace(tzinfo=None),
                "今日 09:15（CST）进入冻结",
            )
        if cst_now.weekday() < 5 and time(11, 30) <= current < time(13, 0):
            start_cst = datetime.combine(day, time(13, 0), tzinfo=CST)
            return (
                start_cst.astimezone(timezone.utc).replace(tzinfo=None),
                "今日 13:00（CST）进入冻结",
            )
        nxt = _next_trading_day(day)
        prefix = "明日" if (nxt - day).days == 1 else "下周一"
        start_cst = datetime.combine(nxt, time(9, 15), tzinfo=CST)
        return (
            start_cst.astimezone(timezone.utc).replace(tzinfo=None),
            f"{prefix} 09:15（CST）进入冻结",
        )
    # 周末
    nxt = _next_weekday(day)
    prefix = "下周一" if nxt != day else "今日"
    start_cst = datetime.combine(nxt, time(9, 15), tzinfo=CST)
    return (
        start_cst.astimezone(timezone.utc).replace(tzinfo=None),
        f"{prefix} 09:15（CST）进入冻结",
    )


def _override_for(db: Session, day: date_cls) -> Optional[FreezeOverride]:
    try:
        return db.get(FreezeOverride, day)
    except Exception:
        # 迁移前/表不存在时按无覆盖处理，避免控制台整体报错
        return None


def evaluate_change_window(
    db: Optional[Session] = None, now: Optional[datetime] = None
) -> ChangeWindowStatus:
    """判定当前（或给定时刻）是否处于变更冻结窗口；不修改任何状态。"""
    cst_now = _as_cst(now)
    now_utc = cst_now.astimezone(timezone.utc).replace(tzinfo=None)
    day = cst_now.date()
    override = _override_for(db, day) if db is not None else None
    trading_day = cst_now.weekday() < 5
    hit = _session_hit(cst_now) if trading_day else None
    in_session = hit is not None
    session_name = SESSION_LABELS[hit] if hit else None

    override_mode = override.mode if override is not None else None
    override_note = override.note if override is not None else None
    override_updated_by = override.updated_by if override is not None else None

    if override_mode == "force_frozen":
        frozen = True
        reason_code = "override_frozen"
        label = "全天冻结（人工覆盖）"
        detail = "管理员已把该日设为全天冻结；高风险处置需走 break-glass 并填写理由。"
    elif override_mode == "force_open":
        frozen = False
        reason_code = "override_open"
        label = "不冻结（人工覆盖）"
        detail = "管理员已把该日设为不冻结（例如法定节假日/调休）；高风险处置仍需四眼审批。"
    elif not trading_day:
        frozen = True
        reason_code = "weekend"
        label = "非交易日冻结"
        detail = "周末非交易日，高风险处置默认禁止；如确有需要，请走 break-glass 并填写理由。"
    elif in_session:
        frozen = True
        reason_code = "trading_session"
        label = "交易时段冻结中"
        detail = f"当前处于{session_name}；高风险处置默认禁止，避免在行情敏感时段变更生产。"
    else:
        frozen = False
        reason_code = "off_hours"
        label = "非交易时段 · 可执行"
        detail = "当前不在交易时段；高风险处置仍需四眼审批，执行窗口默认 30 分钟。"

    next_at, next_text = _boundary(
        cst_now,
        frozen=frozen,
        override_active=override_mode is not None,
        in_session=in_session,
    )
    return ChangeWindowStatus(
        frozen=frozen,
        reason_code=reason_code,
        label=label,
        detail=detail,
        trading_day=trading_day,
        in_session=in_session,
        session_name=session_name,
        override_mode=override_mode,
        override_note=override_note,
        override_updated_by=override_updated_by,
        effective_date=day.strftime("%Y-%m-%d"),
        now_utc=now_utc,
        now_cst=cst_now,
        next_change_at_utc=next_at,
        next_change_text=next_text,
    )


def list_overrides(db: Session, *, days: int = 14, now: Optional[datetime] = None) -> list:
    """列出从今天起（CST）未来 days 天的覆盖，供控制台展示。"""
    cst_now = _as_cst(now)
    today = cst_now.date()
    start = today
    end = today + timedelta(days=max(days, 1) - 1)
    try:
        rows = (
            db.query(FreezeOverride)
            .filter(FreezeOverride.effective_date >= start, FreezeOverride.effective_date <= end)
            .order_by(FreezeOverride.effective_date.asc())
            .all()
        )
    except Exception:
        rows = []
    return [
        OverrideView(
            effective_date=row.effective_date.strftime("%Y-%m-%d"),
            mode=row.mode,
            mode_label=OVERRIDE_MODE_LABELS.get(row.mode, row.mode),
            note=row.note,
            updated_by=row.updated_by,
            updated_at_utc=to_naive_utc(row.updated_at),
        )
        for row in rows
    ]


def _clean_note(note: Optional[str]) -> Optional[str]:
    text = " ".join((note or "").split()).strip()
    if len(text) > NOTE_MAX_LEN:
        raise ChangeWindowError(f"note 最长 {NOTE_MAX_LEN} 个字符")
    return text or None


def set_override(
    db: Session,
    *,
    effective_date: Union[str, date_cls, None],
    mode: str,
    note: Optional[str] = None,
    actor: str,
    ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> OverrideView:
    """设置/更新某日的人工覆盖并写入审计；调用方负责异常映射。"""
    if mode not in OVERRIDE_MODES:
        raise ChangeWindowError(f"mode 必须是 {' / '.join(OVERRIDE_MODES)}")
    day = effective_date if isinstance(effective_date, date_cls) else parse_effective_date(effective_date)
    clean_note = _clean_note(note)
    stamp = utcnow()
    row = db.get(FreezeOverride, day)
    previous = row.mode if row is not None else None
    if row is None:
        row = FreezeOverride(
            effective_date=day,
            mode=mode,
            note=clean_note,
            updated_by=actor[:64],
            updated_at=stamp,
        )
        db.add(row)
    else:
        row.mode = mode
        row.note = clean_note
        row.updated_by = actor[:64]
        row.updated_at = stamp
    append_audit(
        db,
        action="config.change_window_override",
        actor=actor[:64],
        payload={
            "effective_date": day.strftime("%Y-%m-%d"),
            "mode": mode,
            "mode_label": OVERRIDE_MODE_LABELS[mode],
            "previous_mode": previous,
            "note": clean_note,
            "ip": ip,
        },
    )
    db.commit()
    return OverrideView(
        effective_date=day.strftime("%Y-%m-%d"),
        mode=mode,
        mode_label=OVERRIDE_MODE_LABELS[mode],
        note=clean_note,
        updated_by=actor[:64],
        updated_at_utc=stamp,
    )


def clear_override(
    db: Session,
    *,
    effective_date: Union[str, date_cls, None],
    actor: str,
    ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> bool:
    """清除某日覆盖（若存在）并写入审计；返回是否确实清除了记录。"""
    day = effective_date if isinstance(effective_date, date_cls) else parse_effective_date(effective_date)
    row = db.get(FreezeOverride, day)
    if row is None:
        return False
    previous = row.mode
    db.delete(row)
    append_audit(
        db,
        action="config.change_window_clear",
        actor=actor[:64],
        payload={
            "effective_date": day.strftime("%Y-%m-%d"),
            "previous_mode": previous,
            "ip": ip,
        },
    )
    db.commit()
    return True
