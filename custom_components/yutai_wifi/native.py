"""Strict JDLS1 native-setting codecs; no network access or default write values."""

import re

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
FIELDS = {
    "indicator": {"value"},
    "child_lock": {"value"},
    "power_on": {"value"},
    "power_limit": {"value"},
    "double_click": {"value"},
    "dnd": {"enabled", "start", "end"},
    "jog": {"enabled", "default_state", "seconds"},
    "cycle": {"enabled", "start", "end", "on_minutes", "off_minutes", "end_state", "weekdays"},
    "timers": {"enabled", "on_action", "off_action", "on_time", "off_time", "weekdays"},
}


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Invalid integer setting")
    return value


def boolean(value):
    if type(value) is not bool:
        raise ValueError("Invalid boolean setting")
    return value


def clock(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}(?::00)?", value):
        raise ValueError("Time requires minute precision")
    hour, minute = (int(part) for part in value[:5].split(":"))
    return integer(hour, 0, 23), integer(minute, 0, 59)


def clock_text(hour, minute):
    return f"{integer(hour, 0, 23):02d}:{integer(minute, 0, 59):02d}"


def days_mask(days):
    if not isinstance(days, list) or any(not isinstance(day, str) or day not in WEEKDAYS for day in days):
        raise ValueError("Invalid weekdays")
    if len(set(days)) != len(days):
        raise ValueError("Duplicate weekdays")
    return sum(1 << (WEEKDAYS.index(day) + 1) for day in days)


def days_list(mask):
    if integer(mask, 0, 255) & 1:
        raise ValueError("Unknown weekday bit")
    return [day for bit, day in enumerate(WEEKDAYS, 1) if mask & (1 << bit)]


def payload(raw, size, control):
    if not isinstance(raw, str) or len(raw) != size * 2 or not re.fullmatch(r"[0-9a-fA-F]+", raw):
        raise ValueError("Invalid native frame")
    data = bytes.fromhex(raw)
    if data[:2] != bytes((0xAA, control)) or sum(data[1:-1]) & 255 != data[-1]:
        raise ValueError("Invalid frame header or checksum")
    return bytearray(data[2:-1])


def frame(control, data):
    body = bytes((control, *data))
    return (b"\xaa" + body + bytes((sum(body) & 255,))).hex()


def decode(key, raw):
    if key in {"indicator", "child_lock"}:
        return {"value": boolean(raw)}
    if key in {"power_on", "power_limit", "double_click"}:
        maximum = {"power_on": 2, "power_limit": 5000, "double_click": 1439}[key]
        value = integer(raw, 0, maximum)
        if key == "power_limit" and value % 100:
            raise ValueError("Invalid power limit step")
        return {"value": value}
    if key == "dnd":
        enabled, sh, sm, eh, em = payload(raw, 8, 6)
        integer(enabled, 0, 1)
        return {"enabled": bool(enabled), "start": clock_text(sh, sm), "end": clock_text(eh, em)}
    if key == "jog":
        integer(raw, 0, 0xFFFFFFFF)
        enabled, default, seconds = raw >> 24, (raw >> 16) & 255, raw & 65535
        integer(enabled, 0, 1)
        integer(default, 0, 1)
        integer(seconds, 0, 3599)
        return {
            "enabled": bool(enabled),
            "default_state": ("normally_on", "normally_off")[default],
            "seconds": seconds,
        }
    if key == "cycle":
        flags, sh, sm, eh, em, oh, om, fh, fm, days = payload(raw, 13, 12)
        if flags & 0xF0 or (flags >> 1) not in (1, 2, 3):
            raise ValueError("Unknown cycle flags")
        clock_text(oh, om)
        clock_text(fh, fm)
        return {
            "enabled": bool(flags & 1),
            "start": clock_text(sh, sm),
            "end": clock_text(eh, em),
            "on_minutes": oh * 60 + om,
            "off_minutes": fh * 60 + fm,
            "end_state": {1: "on", 2: "off", 3: "keep"}[flags >> 1],
            "weekdays": days_list(days),
        }
    if key == "timers":
        data = payload(raw, 21, 19)
        slots = []
        for index in range(3):
            flags, oh, om, fh, fm, days = data[index * 6 : index * 6 + 6]
            if flags & 0xF8:
                raise ValueError("Unknown timer flags")
            slots.append(
                {
                    "enabled": bool(flags & 1),
                    "on_action": bool(flags & 2),
                    "off_action": bool(flags & 4),
                    "on_time": clock_text(oh, om),
                    "off_time": clock_text(fh, fm),
                    "weekdays": days_list(days),
                }
            )
        return slots
    raise ValueError("Unsupported native setting")


def validate_patch(key, patch, slot=None):
    if key not in FIELDS or not isinstance(patch, dict) or not patch or not set(patch) <= FIELDS[key]:
        raise ValueError("Unsupported setting fields")
    if key == "timers":
        integer(slot, 1, 3)
    elif slot is not None:
        raise ValueError("Unexpected timer slot")
    for field, value in patch.items():
        if field in {"enabled", "on_action", "off_action"}:
            boolean(value)
        elif field in {"start", "end", "on_time", "off_time"}:
            clock(value)
        elif field == "weekdays":
            days_mask(value)
        elif field in {"on_minutes", "off_minutes", "seconds"}:
            integer(value, 1, 3599 if field == "seconds" else 1439)
        elif field == "end_state" and value not in ("on", "off", "keep"):
            raise ValueError("Invalid cycle end state")
        elif field == "default_state" and value not in ("normally_on", "normally_off"):
            raise ValueError("Invalid jog default state")
        elif field == "value":
            decode(key, value)


def update(key, raw, patch, slot=None):
    """Patch a fresh, valid value. Other timer slots remain byte-for-byte intact."""
    validate_patch(key, patch, slot)
    decoded = decode(key, raw)
    value = dict(decoded[slot - 1] if key == "timers" else decoded)
    value.update(patch)
    if "value" in value:
        return value["value"]
    enabled = value["enabled"]
    if key == "jog":
        if enabled and not 1 <= value["seconds"] <= 3599:
            raise ValueError("Set a valid jog duration before enabling")
        return (int(enabled) << 24) | (int(value["default_state"] == "normally_off") << 16) | value["seconds"]
    if key in {"dnd", "cycle"}:
        start, end = clock(value["start"]), clock(value["end"])
        if enabled and start == end:
            raise ValueError("Enabled window must have different endpoints")
        if key == "dnd":
            return frame(6, (int(enabled), *start, *end))
        on, off = value["on_minutes"], value["off_minutes"]
        if enabled and not (on and off):
            raise ValueError("Enabled cycle needs both durations")
        flags = int(enabled) | ({"on": 1, "off": 2, "keep": 3}[value["end_state"]] << 1)
        return frame(
            12, (flags, *start, *end, *divmod(on, 60), *divmod(off, 60), days_mask(value["weekdays"]))
        )
    start, end = clock(value["on_time"]), clock(value["off_time"])
    if enabled and (start == end or not (value["on_action"] or value["off_action"])):
        raise ValueError("Enabled timer needs distinct times and a selected action")
    flags = int(enabled) | (int(value["on_action"]) << 1) | (int(value["off_action"]) << 2)
    data = payload(raw, 21, 19)
    data[(slot - 1) * 6 : slot * 6] = bytes((flags, *start, *end, days_mask(value["weekdays"])))
    return frame(19, data)


def check_conflicts(key, proposed, current, slot=None):
    """Refuse incompatible modes, including unknown dependency states."""
    changed = decode(key, proposed)
    if key == "jog" and changed["enabled"]:
        if (
            decode("cycle", current.get("cycle"))["enabled"]
            or any(item["enabled"] for item in decode("timers", current.get("timers")))
            or decode("double_click", current.get("double_click"))["value"] != 0
        ):
            raise ValueError("Disable timers, cycle and double-click before enabling jog")
    needs_no_jog = (
        key == "power_on"
        or (key == "cycle" and changed["enabled"])
        or (key == "timers" and changed[integer(slot, 1, 3) - 1]["enabled"])
        or (key == "double_click" and proposed != 0)
    )
    if needs_no_jog and decode("jog", current.get("jog"))["enabled"]:
        raise ValueError("Disable jog before changing this setting")
