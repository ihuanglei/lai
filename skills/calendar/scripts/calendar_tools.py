"""Stdlib-only calendar skill: Chinese lunar calendar (1900-2100), solar terms, China holidays & countdown."""

from __future__ import annotations

import datetime
import json
import time
import urllib.request
from pathlib import Path
from typing import Any

from core.workspace import get_workspace_dir

USER_AGENT = "LAI-Calendar-Skill/1.0 (+https://github.com/ihuanglei/lai)"
HOLIDAY_CACHE_TTL_SEC = 7 * 86400
HOLIDAY_URLS = (
    "https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json",
    "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json",
)

WEEKDAYS_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
HEAVENLY_STEMS = "甲乙丙丁戊己庚辛壬癸"
EARTHLY_BRANCHES = "子丑寅卯辰巳午未申酉戌亥"
ZODIAC_ANIMALS = "鼠牛虎兔龙蛇马羊猴鸡狗猪"
LUNAR_MONTH_NAMES = ("", "正", "二", "三", "四", "五", "六", "七", "八", "九", "十", "冬", "腊")
LUNAR_DAY_PREFIX = ("初", "十", "廿", "三")
LUNAR_DAY_DIGITS = ("", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十")

# Compressed Chinese lunar calendar table for years 1900..2100 (standard 20-bit encoding):
# bits 0..3: leap month (0 if none, 1..12 otherwise)
# bits 4..15: 12 normal months (1 = 30 days, 0 = 29 days), bit 15 = month 1 .. bit 4 = month 12
# bit 16: leap month days (1 = 30 days, 0 = 29 days)
_LUNAR_INFO: tuple[int, ...] = (
    0x04BD8, 0x04AE0, 0x0A570, 0x054D5, 0x0D260, 0x0D950, 0x16554, 0x056A0, 0x09AD0, 0x055D2,
    0x04AE0, 0x0A5B6, 0x0A4D0, 0x0D250, 0x1D255, 0x0B540, 0x0D6A0, 0x0ADA2, 0x095B0, 0x14977,
    0x04970, 0x0A4B0, 0x0B4B5, 0x06A50, 0x06D40, 0x1AB54, 0x02B60, 0x09570, 0x052F2, 0x04970,
    0x06566, 0x0D4A0, 0x0EA50, 0x06E95, 0x05AD0, 0x02B60, 0x186E3, 0x092E0, 0x1C8D7, 0x0C950,
    0x0D4A0, 0x1D8A6, 0x0B550, 0x056A0, 0x1A5B4, 0x025D0, 0x092D0, 0x0D2B2, 0x0A950, 0x0B557,
    0x06CA0, 0x0B550, 0x15355, 0x04DA0, 0x0A5B0, 0x14573, 0x052B0, 0x0A9A8, 0x0E950, 0x06AA0,
    0x0AEA6, 0x0AB50, 0x04B60, 0x0AAE4, 0x0A570, 0x05260, 0x0F263, 0x0D950, 0x05B57, 0x056A0,
    0x096D0, 0x04DD5, 0x04AD0, 0x0A4D0, 0x0D4D4, 0x0D250, 0x0D558, 0x0B540, 0x0B6A0, 0x195A6,
    0x095B0, 0x049B0, 0x0A974, 0x0A4B0, 0x0B27A, 0x06A50, 0x06D40, 0x0AF46, 0x0AB60, 0x09570,
    0x04AF5, 0x04970, 0x064B0, 0x074A3, 0x0EA50, 0x06B58, 0x05AC0, 0x0AB60, 0x096D5, 0x092E0,
    0x0C960, 0x0D954, 0x0D4A0, 0x0DA50, 0x07552, 0x056A0, 0x0ABB7, 0x025D0, 0x092D0, 0x0CAB5,
    0x0A950, 0x0B4A0, 0x0BAA4, 0x0AD50, 0x055D9, 0x04BA0, 0x0A5B0, 0x15176, 0x052B0, 0x0A930,
    0x07954, 0x06AA0, 0x0AD50, 0x05B52, 0x04B60, 0x0A6E6, 0x0A4E0, 0x0D260, 0x0EA65, 0x0D530,
    0x05AA0, 0x076A3, 0x096D0, 0x04AFB, 0x04AD0, 0x0A4D0, 0x1D0B6, 0x0D250, 0x0D520, 0x0DD45,
    0x0B5A0, 0x056D0, 0x055B2, 0x049B0, 0x0A577, 0x0A4B0, 0x0AA50, 0x1B255, 0x06D20, 0x0ADA0,
    0x14B63, 0x09370, 0x049F8, 0x04970, 0x064B0, 0x168A6, 0x0EA50, 0x06B20, 0x1A6C4, 0x0AAE0,
    0x092E0, 0x0D2E3, 0x0C960, 0x0D557, 0x0D4A0, 0x0DA50, 0x05D55, 0x056A0, 0x0A6D0, 0x055D4,
    0x052D0, 0x0A9B8, 0x0A950, 0x0B4A0, 0x0B6A6, 0x0AD50, 0x055A0, 0x0ABA4, 0x0A5B0, 0x052B0,
    0x0B273, 0x06930, 0x07337, 0x06AA0, 0x0AD50, 0x14B55, 0x04B60, 0x0A570, 0x054E4, 0x0D160,
    0x0E968, 0x0D520, 0x0DAA0, 0x16AA6, 0x056D0, 0x04AE0, 0x0A9D4, 0x0A2D0, 0x0D150, 0x0F252,
    0x0D520,
)
_LUNAR_BASE_DATE = datetime.date(1900, 1, 31)

# 24 Solar Terms (minutes offset from 1900-01-06 02:05 UTC, standard Shou-Xing approximation)
_SOLAR_TERM_NAMES = (
    "小寒", "大寒", "立春", "雨水", "惊蛰", "春分",
    "清明", "谷雨", "立夏", "小满", "芒种", "夏至",
    "小暑", "大暑", "立秋", "处暑", "白露", "秋分",
    "寒露", "霜降", "立冬", "小雪", "大雪", "冬至",
)
_SOLAR_TERM_INFO = (
    0, 21208, 42467, 63836, 85337, 107014,
    128867, 150921, 173149, 195551, 218072, 240693,
    263343, 285989, 308563, 331033, 353350, 375494,
    397447, 419210, 440795, 462224, 483532, 504758,
)
_SOLAR_TERM_BASE_UTC = datetime.datetime(1900, 1, 6, 2, 5, tzinfo=datetime.timezone.utc)

_SOLAR_FESTIVALS: dict[tuple[int, int], str] = {
    (1, 1): "元旦",
    (2, 14): "情人节",
    (3, 8): "妇女节",
    (3, 12): "植树节",
    (4, 1): "愚人节",
    (5, 1): "劳动节",
    (5, 4): "青年节",
    (6, 1): "儿童节",
    (7, 1): "建党节",
    (8, 1): "建军节",
    (9, 10): "教师节",
    (10, 1): "国庆节",
    (12, 25): "圣诞节",
}

_LUNAR_FESTIVALS: dict[tuple[int, int], str] = {
    (1, 1): "春节",
    (1, 15): "元宵节",
    (2, 2): "龙抬头",
    (5, 5): "端午节",
    (7, 7): "七夕节",
    (7, 15): "中元节",
    (8, 15): "中秋节",
    (9, 9): "重阳节",
    (12, 8): "腊八节",
    (12, 23): "北方小年",
}


def _leap_month(lunar_year: int) -> int:
    return _LUNAR_INFO[lunar_year - 1900] & 0xF


def _leap_days(lunar_year: int) -> int:
    if _leap_month(lunar_year):
        return 30 if (_LUNAR_INFO[lunar_year - 1900] & 0x10000) else 29
    return 0


def _month_days(lunar_year: int, lunar_month: int) -> int:
    return 30 if (_LUNAR_INFO[lunar_year - 1900] & (0x10000 >> lunar_month)) else 29


def _year_days(lunar_year: int) -> int:
    total = 348
    info = _LUNAR_INFO[lunar_year - 1900]
    bit = 0x8000
    while bit > 0x8:
        if info & bit:
            total += 1
        bit >>= 1
    return total + _leap_days(lunar_year)


def solar_to_lunar(dt: datetime.date) -> dict[str, Any]:
    """Convert a Gregorian date (1900-01-31 .. 2100-12-31) to Chinese lunar calendar info."""
    if dt < _LUNAR_BASE_DATE or dt > datetime.date(2100, 12, 31):
        return {"supported": False}

    offset = (dt - _LUNAR_BASE_DATE).days
    lunar_year = 1900
    while lunar_year < 2101 and offset > 0:
        ydays = _year_days(lunar_year)
        if offset < ydays:
            break
        offset -= ydays
        lunar_year += 1

    leap = _leap_month(lunar_year)
    is_leap = False
    lunar_month = 1
    while lunar_month < 13 and offset >= 0:
        if leap > 0 and lunar_month == leap + 1 and not is_leap:
            lunar_month -= 1
            is_leap = True
            mdays = _leap_days(lunar_year)
        else:
            mdays = _month_days(lunar_year, lunar_month)
        if offset < mdays:
            break
        offset -= mdays
        if is_leap and lunar_month == leap:
            is_leap = False
        lunar_month += 1

    lunar_day = offset + 1
    stem = HEAVENLY_STEMS[(lunar_year - 4) % 10]
    branch = EARTHLY_BRANCHES[(lunar_year - 4) % 12]
    zodiac = ZODIAC_ANIMALS[(lunar_year - 4) % 12]

    month_label = f"{'闰' if is_leap else ''}{LUNAR_MONTH_NAMES[lunar_month]}月"
    if lunar_day == 10:
        day_label = "初十"
    elif lunar_day == 20:
        day_label = "二十"
    elif lunar_day == 30:
        day_label = "三十"
    else:
        day_label = f"{LUNAR_DAY_PREFIX[lunar_day // 10]}{LUNAR_DAY_DIGITS[lunar_day % 10]}"

    # Detect Chinese New Year's Eve (the last day of the 12th lunar month)
    is_chuxi = (
        not is_leap
        and lunar_month == 12
        and lunar_day == _month_days(lunar_year, 12)
    )

    return {
        "supported": True,
        "year": lunar_year,
        "month": lunar_month,
        "day": lunar_day,
        "is_leap": is_leap,
        "ganzhi": f"{stem}{branch}年",
        "zodiac": zodiac,
        "text": f"{stem}{branch}年（{zodiac}）{month_label}{day_label}",
        "short_text": f"{month_label}{day_label}",
        "is_chuxi": is_chuxi,
    }


def lunar_to_solar(lunar_year: int, lunar_month: int, lunar_day: int, is_leap: bool = False) -> datetime.date:
    """Convert a Chinese lunar date (1900..2100) to a Gregorian `datetime.date`."""
    if not (1900 <= lunar_year <= 2100):
        raise ValueError(f"Unsupported lunar year: {lunar_year}")
    days = 0
    for y in range(1900, lunar_year):
        days += _year_days(y)
    leap = _leap_month(lunar_year)
    for m in range(1, lunar_month):
        days += _month_days(lunar_year, m)
        if leap == m:
            days += _leap_days(lunar_year)
    if is_leap and leap == lunar_month:
        days += _month_days(lunar_year, lunar_month)
    days += lunar_day - 1
    return _LUNAR_BASE_DATE + datetime.timedelta(days=days)


def solar_term_date(year: int, term_index: int) -> datetime.date:
    """Return the local (UTC+8) Gregorian date of solar term `term_index` (0=小寒 .. 23=冬至)."""
    minutes = 525948.76 * (year - 1900) + _SOLAR_TERM_INFO[term_index]
    dt_utc = _SOLAR_TERM_BASE_UTC + datetime.timedelta(minutes=minutes)
    dt_cn = dt_utc + datetime.timedelta(hours=8)
    return dt_cn.date()


def solar_term_for_date(dt: datetime.date) -> str:
    """Return the Chinese solar term name if `dt` falls on one, else empty string."""
    for idx in range(24):
        if solar_term_date(dt.year, idx) == dt:
            return _SOLAR_TERM_NAMES[idx]
    return ""


def _cache_file(year: int) -> Path:
    cache_dir = get_workspace_dir() / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"holidays_{year}.json"


def _fetch_holiday_json(year: int) -> dict[str, Any] | None:
    """Fetch China official holiday JSON for `year` (with 7-day local cache)."""
    cache_path = _cache_file(year)
    if cache_path.is_file():
        age = time.time() - cache_path.stat().st_mtime
        if age < HOLIDAY_CACHE_TTL_SEC:
            try:
                return json.loads(cache_path.read_text(encoding="utf-8"))
            except Exception:
                pass

    for tpl in HOLIDAY_URLS:
        url = tpl.format(year=year)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read(256_000).decode("utf-8", errors="replace"))
            if isinstance(data, dict) and isinstance(data.get("days"), list):
                try:
                    cache_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
                return data
        except Exception:
            continue

    # Return stale cache if offline
    if cache_path.is_file():
        try:
            return json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return None


def _holiday_lookup(year: int) -> dict[str, dict[str, Any]]:
    data = _fetch_holiday_json(year)
    if not data:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in data.get("days") or []:
        if isinstance(item, dict) and item.get("date"):
            out[str(item["date"])] = {
                "name": str(item.get("name", "")),
                "is_off_day": bool(item.get("isOffDay", False)),
            }
    return out


def _parse_date(raw: str) -> datetime.date:
    clean = (raw or "").strip()
    if not clean:
        return datetime.date.today()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.datetime.strptime(clean, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"日期格式不正确: `{raw}`，请使用 YYYY-MM-DD（例如 2026-12-24）。")


def _reference_festivals(year: int) -> list[dict[str, str]]:
    """Compute canonical solar dates of major Chinese festivals for a given year."""
    items = [
        ("元旦", datetime.date(year, 1, 1)),
        ("春节", lunar_to_solar(year, 1, 1)),
        ("清明节", solar_term_date(year, 6)),
        ("劳动节", datetime.date(year, 5, 1)),
        ("端午节", lunar_to_solar(year, 5, 5)),
        ("中秋节", lunar_to_solar(year, 8, 15)),
        ("国庆节", datetime.date(year, 10, 1)),
    ]
    return [
        {"name": name, "date": dt.isoformat(), "weekday": WEEKDAYS_ZH[dt.weekday()]}
        for name, dt in sorted(items, key=lambda pair: pair[1])
    ]


def calendar_date_info(date: str = "") -> dict[str, Any]:
    """Return Gregorian, Chinese lunar, solar term, festival, and holiday status for a date."""
    dt = _parse_date(date)
    lunar = solar_to_lunar(dt)
    term = solar_term_for_date(dt)

    festivals: list[str] = []
    if (dt.month, dt.day) in _SOLAR_FESTIVALS:
        festivals.append(_SOLAR_FESTIVALS[(dt.month, dt.day)])
    if lunar.get("supported"):
        if lunar.get("is_chuxi"):
            festivals.append("除夕")
        elif not lunar.get("is_leap"):
            lf = _LUNAR_FESTIVALS.get((lunar["month"], lunar["day"]))
            if lf:
                festivals.append(lf)
    if term == "清明" and "清明节" not in festivals:
        festivals.append("清明节")

    holidays = _holiday_lookup(dt.year)
    h_entry = holidays.get(dt.isoformat())
    if h_entry:
        day_type = "法定放假" if h_entry["is_off_day"] else "调休补班"
        holiday_name = h_entry["name"]
    else:
        day_type = "周末" if dt.weekday() >= 5 else "工作日"
        holiday_name = ""

    return {
        "date": dt.isoformat(),
        "weekday": WEEKDAYS_ZH[dt.weekday()],
        "day_of_year": dt.timetuple().tm_yday,
        "iso_week": dt.isocalendar().week,
        "lunar": lunar.get("text", ""),
        "zodiac": lunar.get("zodiac", ""),
        "solar_term": term,
        "festivals": festivals,
        "day_type": day_type,
        "holiday_name": holiday_name,
    }


def calendar_holidays(year: int = 0) -> dict[str, Any]:
    """Return China's official holiday & workday-adjustment schedule for `year`."""
    target_year = int(year) if year else datetime.date.today().year
    data = _fetch_holiday_json(target_year)

    if not data or not data.get("days"):
        return {
            "year": target_year,
            "published": False,
            "note": f"{target_year} 年国务院法定节假日调休安排暂未发布或无法拉取，以下为本地计算的传统节日正日公历日期：",
            "reference_festivals": _reference_festivals(target_year),
        }

    # Group consecutive off-days and makeup workdays by holiday name
    grouped: dict[str, dict[str, list[str]]] = {}
    for item in data["days"]:
        name = str(item.get("name", "节假日"))
        d_str = str(item.get("date", ""))
        if not d_str:
            continue
        bucket = grouped.setdefault(name, {"off_days": [], "workdays": []})
        if item.get("isOffDay"):
            bucket["off_days"].append(d_str)
        else:
            bucket["workdays"].append(d_str)

    summary = [
        {
            "name": name,
            "off_days_count": len(info["off_days"]),
            "off_days": info["off_days"],
            "makeup_workdays": info["workdays"],
        }
        for name, info in grouped.items()
    ]
    return {
        "year": target_year,
        "published": True,
        "source": "NateScarlet/holiday-cn (State Council schedule)",
        "holidays": summary,
    }


def _resolve_target_date(target: str, today: datetime.date) -> tuple[datetime.date, str]:
    clean = (target or "").strip()
    if not clean:
        raise ValueError("请提供目标日期（如 2027-01-01）或节日名（如 春节、国庆、中秋）。")

    named_lookup: dict[str, Any] = {
        "元旦": lambda y: datetime.date(y, 1, 1),
        "春节": lambda y: lunar_to_solar(y, 1, 1),
        "除夕": lambda y: lunar_to_solar(y, 1, 1) - datetime.timedelta(days=1),
        "元宵": lambda y: lunar_to_solar(y, 1, 15),
        "元宵节": lambda y: lunar_to_solar(y, 1, 15),
        "清明": lambda y: solar_term_date(y, 6),
        "清明节": lambda y: solar_term_date(y, 6),
        "劳动节": lambda y: datetime.date(y, 5, 1),
        "五一": lambda y: datetime.date(y, 5, 1),
        "端午": lambda y: lunar_to_solar(y, 5, 5),
        "端午节": lambda y: lunar_to_solar(y, 5, 5),
        "中秋": lambda y: lunar_to_solar(y, 8, 15),
        "中秋节": lambda y: lunar_to_solar(y, 8, 15),
        "国庆": lambda y: datetime.date(y, 10, 1),
        "国庆节": lambda y: datetime.date(y, 10, 1),
        "圣诞": lambda y: datetime.date(y, 12, 25),
        "圣诞节": lambda y: datetime.date(y, 12, 25),
    }

    if clean in named_lookup:
        fn = named_lookup[clean]
        candidate = fn(today.year)
        if candidate < today:
            candidate = fn(today.year + 1)
        return candidate, clean

    return _parse_date(clean), clean


def calendar_countdown(target_date: str, label: str = "") -> dict[str, Any]:
    """Calculate remaining calendar days and workdays from today to `target_date` (or a festival name)."""
    today = datetime.date.today()
    target, resolved_label = _resolve_target_date(target_date, today)
    display_label = label.strip() or resolved_label
    delta_days = (target - today).days

    # Count workdays between today (exclusive) and target (inclusive) using cached holidays if available
    workdays = 0
    if delta_days != 0:
        step = 1 if delta_days > 0 else -1
        abs_days = abs(delta_days)
        if abs_days > 366 * 10:
            # Mathematical weekday estimate for very distant dates (>10 years) to avoid huge loops
            full_weeks, rem_days = divmod(abs_days, 7)
            workdays = full_weeks * 5
            cur = today
            for _ in range(rem_days):
                cur += datetime.timedelta(days=step)
                if cur.weekday() < 5:
                    workdays += 1
            workdays *= step
        else:
            start_y, end_y = min(today.year, target.year), max(today.year, target.year)
            holiday_map: dict[str, dict[str, Any]] = {}
            for y in range(start_y, end_y + 1):
                holiday_map.update(_holiday_lookup(y))
            cur = today
            while cur != target:
                cur += datetime.timedelta(days=step)
                h_entry = holiday_map.get(cur.isoformat())
                if h_entry is not None:
                    is_work = not h_entry["is_off_day"]
                else:
                    is_work = cur.weekday() < 5
                if is_work:
                    workdays += step

    lunar = solar_to_lunar(target)
    return {
        "today": today.isoformat(),
        "target_date": target.isoformat(),
        "target_weekday": WEEKDAYS_ZH[target.weekday()],
        "target_lunar": lunar.get("short_text", ""),
        "label": display_label,
        "days_remaining": delta_days,
        "workdays_remaining": workdays,
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "calendar_date_info",
        "label": "查询日期信息",
        "label_arg": "date",
        "description": "查询今天或指定公历日期（YYYY-MM-DD）的星期、中国农历、干支生肖、二十四节气、传统节日与法定放假/补班状态。",
        "parameters": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "公历日期（YYYY-MM-DD），留空表示今天",
                },
            },
            "required": [],
        },
        "handler": calendar_date_info,
    },
    {
        "name": "calendar_holidays",
        "label": "查询法定节假日",
        "label_arg": "year",
        "description": "查询指定年份的中国国务院法定节假日放假与调休补班安排；若尚未发布则返回当年传统节日正日公历日期。",
        "parameters": {
            "type": "object",
            "properties": {
                "year": {
                    "type": "integer",
                    "description": "年份（例如 2026、2027），留空表示今年",
                },
            },
            "required": [],
        },
        "handler": calendar_holidays,
    },
    {
        "name": "calendar_countdown",
        "label": "日期倒计时",
        "label_arg": "target_date",
        "description": "计算距离目标日期（YYYY-MM-DD）或常见节日名（如 春节、清明、端午、中秋、国庆、元旦）还剩多少自然日与工作日。",
        "parameters": {
            "type": "object",
            "properties": {
                "target_date": {
                    "type": "string",
                    "description": "目标日期（YYYY-MM-DD）或节日名（例如：春节、国庆、2027-01-01）",
                },
                "label": {
                    "type": "string",
                    "description": "可选的事件名称备注",
                },
            },
            "required": ["target_date"],
        },
        "handler": calendar_countdown,
    },
]
