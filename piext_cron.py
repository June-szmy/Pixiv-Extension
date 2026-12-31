"""piext_cron.py —— 极简 cron 解析

只做一件事：判断「某一分钟是否该触发」，以及「下一次触发是什么时候」。
支持标准 5 段式：分 时 日 月 周

    0 4 * * *      每天 04:00
    30 3 * * 1     每周一 03:30
    0 */6 * * *    每 6 小时整点
    0 4 1 * *      每月 1 号 04:00

语法支持：`*`、单个数字、`a-b` 范围、`a,b` 列表、`*/n` 步长。
周字段 0 和 7 都表示周日。

不引第三方库——只在清理缓存这类低频场景用，自己算足够。
"""

from __future__ import annotations

from datetime import datetime, timedelta

FIELD_RANGES = {
    "minute": (0, 59),
    "hour": (0, 23),
    "day": (1, 31),
    "month": (1, 12),
    # 0=周日；解析时放行到 7（标准 cron 里 7 也是周日），Cron.__init__ 再把 7 归一成 0
    "weekday": (0, 7),
}


class CronError(ValueError):
    """cron 表达式不合法。"""


def _parse_field(expr: str, name: str) -> set[int]:
    lo, hi = FIELD_RANGES[name]
    out: set[int] = set()

    for part in expr.split(","):
        part = part.strip()
        if not part:
            raise CronError(f"{name} 字段有空项")

        step = 1
        if "/" in part:
            base, _, step_s = part.partition("/")
            try:
                step = int(step_s)
            except ValueError:
                raise CronError(f"{name} 步长不是数字：{part}") from None
            if step <= 0:
                raise CronError(f"{name} 步长必须大于 0：{part}")
            part = base.strip() or "*"

        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, _, b = part.partition("-")
            try:
                start, end = int(a), int(b)
            except ValueError:
                raise CronError(f"{name} 范围不是数字：{part}") from None
        else:
            try:
                start = int(part)
            except ValueError:
                raise CronError(f"{name} 不是数字：{part}") from None
            end = hi if step > 1 else start

        if not (lo <= start <= hi and lo <= end <= hi):
            raise CronError(f"{name} 超出范围 {lo}~{hi}：{part}")
        if start > end:
            raise CronError(f"{name} 范围起点大于终点：{part}")

        out.update(range(start, end + 1, step))

    if not out:
        raise CronError(f"{name} 解析结果为空")
    return out


class Cron:
    """一个解析好的 cron 表达式。"""

    def __init__(self, expr: str) -> None:
        self.expr = (expr or "").strip()
        if not self.expr:
            raise CronError("cron 表达式为空")
        parts = self.expr.split()
        if len(parts) != 5:
            raise CronError(
                f"cron 要 5 段（分 时 日 月 周），现在是 {len(parts)} 段：{self.expr}"
            )
        self.minutes = _parse_field(parts[0], "minute")
        self.hours = _parse_field(parts[1], "hour")
        self.days = _parse_field(parts[2], "day")
        self.months = _parse_field(parts[3], "month")
        wd = _parse_field(parts[4], "weekday")
        if 7 in wd:
            wd.discard(7)
            wd.add(0)
        self.weekdays = wd
        # 日/周是否被限定（决定两者是 AND 还是 OR）
        self.day_restricted = parts[2].strip() != "*"
        self.weekday_restricted = parts[4].strip() != "*"

    def _day_ok(self, dt: datetime) -> bool:
        """月 / 日 / 周这一层是否命中（不含时分）。"""
        if dt.month not in self.months:
            return False
        d_ok = dt.day in self.days
        w_ok = ((dt.weekday() + 1) % 7) in self.weekdays   # Python 周一=0 → cron 周日=0
        # 标准 cron 行为：日和周都限定时取「或」，只限一个时取那个
        if self.day_restricted and self.weekday_restricted:
            return d_ok or w_ok
        if self.day_restricted:
            return d_ok
        if self.weekday_restricted:
            return w_ok
        return True

    def matches(self, dt: datetime) -> bool:
        if dt.minute not in self.minutes:
            return False
        if dt.hour not in self.hours:
            return False
        return self._day_ok(dt)

    def next_after(self, after: datetime, max_days: int = 400) -> datetime | None:
        """下一次触发时间。

        按天推进：先看这一天月/日/周是否命中，命中再在当天的小时×分钟里找
        第一个不早于 after 的时刻。比逐分钟推 400 天快两个数量级，
        页面要连着算好几次「下次执行」也不会卡。
        """
        cur = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = cur + timedelta(days=max_days)
        day = cur.replace(hour=0, minute=0)
        hours = sorted(self.hours)
        minutes = sorted(self.minutes)
        while day <= limit:
            if self._day_ok(day):
                for h in hours:
                    for m in minutes:
                        t = day.replace(hour=h, minute=m)
                        if t >= cur:
                            return t
            day += timedelta(days=1)
        return None

    def next_runs(self, count: int = 5, after: datetime | None = None) -> list[datetime]:
        """接下来 count 次触发时间，给页面做预览用。"""
        out: list[datetime] = []
        cur = after or datetime.now()
        for _ in range(max(0, count)):
            nxt = self.next_after(cur)
            if nxt is None:
                break
            out.append(nxt)
            cur = nxt
        return out

    def describe(self) -> str:
        """给前端/日志看的白话描述。"""
        parts = self.expr.split()
        mins = sorted(self.minutes)
        hours = sorted(self.hours)
        days = sorted(self.days)
        names = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"]

        def step_of(field: str) -> int | None:
            if "/" not in field:
                return None
            try:
                return int(field.split("/", 1)[1])
            except ValueError:
                return None

        m_step = step_of(parts[0])
        h_step = step_of(parts[1])
        every_hour = len(hours) == 24

        def brief(nums: list[int], pad: int) -> str:
            """点数太多就只写头尾，别把 24 个小时全列出来。"""
            if len(nums) <= 6:
                return "、".join(f"{n:0{pad}d}" for n in nums)
            return f"{nums[0]:0{pad}d}…{nums[-1]:0{pad}d}"

        # ---- 时间部分 ----
        if len(mins) == 1 and len(hours) == 1:
            when = f"{hours[0]:02d}:{mins[0]:02d}"
        elif len(mins) == 1 and h_step:
            when = f"每 {h_step} 小时的第 {mins[0]:02d} 分"
        elif len(mins) == 1 and every_hour:
            when = f"每小时的第 {mins[0]:02d} 分"
        elif len(mins) == 1:
            when = f"{brief(hours, 2)} 点的第 {mins[0]:02d} 分"
        elif len(hours) == 1:
            when = f"{hours[0]:02d} 点的第 {brief(mins, 2)} 分"
        elif m_step and every_hour:
            when = f"每 {m_step} 分钟"
        elif every_hour:
            when = f"每小时的第 {brief(mins, 2)} 分"
        else:
            when = f"{brief(hours, 2)} 点的第 {brief(mins, 2)} 分"

        # ---- 日期部分 ----
        if self.day_restricted and self.weekday_restricted:
            wd = "、".join(names[d] for d in sorted(self.weekdays))
            return f"每月 {brief(days, 1)} 号或每{wd}的 {when}"
        if self.weekday_restricted:
            wd = "、".join(names[d] for d in sorted(self.weekdays))
            return f"每{wd}的 {when}"
        if self.day_restricted:
            return f"每月 {brief(days, 1)} 号的 {when}"
        # 每 N 小时 / 每 N 分钟本身就不该再套个「每天」
        if h_step or every_hour:
            return when
        return f"每天 {when}"


# --------------------------------------------------------------------------
# 常见预设：前端下拉直接用这几个，省得用户写表达式
# --------------------------------------------------------------------------
PRESETS: list[dict[str, str]] = [
    {"key": "daily_4", "label": "每天 04:00", "cron": "0 4 * * *"},
    {"key": "daily_0", "label": "每天 00:00", "cron": "0 0 * * *"},
    {"key": "weekly_mon", "label": "每周一 04:00", "cron": "0 4 * * 1"},
    {"key": "every_6h", "label": "每 6 小时", "cron": "0 */6 * * *"},
    {"key": "every_12h", "label": "每 12 小时", "cron": "0 */12 * * *"},
    {"key": "hourly", "label": "每小时整点", "cron": "0 * * * *"},
    {"key": "every_30m", "label": "每 30 分钟", "cron": "*/30 * * * *"},
    {"key": "monthly_1", "label": "每月 1 号 04:00", "cron": "0 4 1 * *"},
]


def validate(expr: str) -> str | None:
    """校验表达式，合法返回 None，否则返回错误说明。"""
    try:
        Cron(expr)
        return None
    except CronError as e:
        return str(e)


def next_run(expr: str, after: datetime | None = None) -> datetime | None:
    try:
        return Cron(expr).next_after(after or datetime.now())
    except CronError:
        return None