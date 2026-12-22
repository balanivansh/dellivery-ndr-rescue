import json
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
_SLOT_CUTOFFS = {"morning": time(11), "afternoon": time(15), "evening": time(18)}


def current_ist(now_ist=None):
    now = now_ist or datetime.now(IST)
    return now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)


def today_ist(now_ist=None):
    return current_ist(now_ist).date()


def valid_dates(today, now_ist=None):
    now = current_ist(now_ist)
    start = int(today == now.date() and now.time() > _SLOT_CUTOFFS["evening"])
    days = [today + timedelta(days=i) for i in range(start, 4)]
    return [day.isoformat() for day in days if day.weekday() != 6]


def valid_slots(date_str, now_ist=None):
    now = current_ist(now_ist)
    return [slot for slot, cutoff in _SLOT_CUTOFFS.items()
            if date_str != now.date().isoformat() or now.time() <= cutoff]


def validate_reattempt_date(date_str=None, day_offset=None, now_ist=None):
    now = current_ist(now_ist)
    today = now.date()
    choices = valid_dates(today, now)
    if isinstance(date_str, str):
        date_str = date_str.strip().casefold()
        if date_str in {"today", "tomorrow"}:
            day_offset, date_str = int(date_str == "tomorrow"), None
        elif match := re.fullmatch(r"(\d{1,2})[-/](\d{1,2})", date_str):
            day, month = map(int, match.groups())
            date_str = next((iso for iso in choices
                             if (int(iso[8:]), int(iso[5:7])) == (day, month)), date_str)
    if date_str is None and type(day_offset) is int and 0 <= day_offset <= 3:
        date_str = (today + timedelta(days=day_offset)).isoformat()
    if date_str in choices:
        return {"valid": True, "date": date_str}
    try:
        sunday = date.fromisoformat(date_str).weekday() == 6
    except (ValueError, TypeError):
        sunday = False
    return {"valid": False, "error": "sunday" if sunday else "invalid_date",
            "suggestions": choices[:3]}


def normalize_slot(slot):
    for name, options in {
        "morning": ("subah", "सुबह", "kaalai", "காலை"),
        "afternoon": ("dopahar", "dopehar", "दोपहर", "mathiyam", "மதியம்"),
        "evening": ("shaam", "sham", "शाम", "maalai", "மாலை"),
    }.items():
        if str(slot).strip().casefold() in (name, *options):
            return name
    return None


async def validate_address(line1, landmark, pincode, tms_client, **auth):
    if not re.search(r"\d", line1) or not landmark.strip():
        return {"valid": False, "error": "incomplete_address"}
    if not re.fullmatch(r"[1-9]\d{5}", str(pincode)):
        return {"valid": False, "error": "unserviceable_pincode"}
    if tms_client is None:
        return {"valid": False, "error": "unavailable"}
    result = await tms_client.check_pincode(str(pincode), **auth)
    if result.get("serviceable") is not True:
        return {"valid": False, "error": "unserviceable_pincode"}
    return {"valid": True}


def brand_policy(conn, brand):
    row = conn.execute(
        """SELECT * FROM brand_configs WHERE brand_name IN (?, 'default')
           ORDER BY brand_name=? DESC LIMIT 1""", (brand, brand)
    ).fetchone()
    if row is None:
        raise ValueError("Brand policy missing")
    return {"tone": row["tone"], "allowed_actions": json.loads(row["allowed_actions_json"]),
            "allowed_languages": json.loads(row["allowed_languages_json"])}
