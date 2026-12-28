import json
import os
import platform
import secrets
import shutil
import signal
import sys
import threading
import time
from collections import deque
import RPi.GPIO as GPIO
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, jsonify, render_template, request, session

import auth
import weather


app = Flask(__name__)
# New on every start, so a restart locks the settings again.
app.secret_key = secrets.token_hex(32)
app.config.update(SESSION_COOKIE_NAME="aerogen_session", SESSION_COOKIE_SAMESITE="Strict")

try:
    import board
    import busio
    import adafruit_ads1x15.ads1115 as ADS
    from adafruit_ads1x15.analog_in import AnalogIn

    HARDWARE_IMPORTS_OK = True
    HARDWARE_IMPORT_ERROR = ""
except Exception as exc:
    board = busio = ADS = AnalogIn = None
    HARDWARE_IMPORTS_OK = False
    HARDWARE_IMPORT_ERROR = str(exc)


def load_env_file():
    """Read KEY=VALUE lines from .env next to app.py. Real environment variables win."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))


load_env_file()

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
SUPABASE_AVAILABLE = bool(SUPABASE_URL and SUPABASE_KEY)

try:
    if SUPABASE_AVAILABLE:
        from supabase import create_client
        _sb = create_client(SUPABASE_URL, SUPABASE_KEY)
    else:
        _sb = None
except Exception as exc:
    app.logger.warning("Supabase is configured but could not start: %s", exc)
    _sb = None
    SUPABASE_AVAILABLE = False


_memory_log = []
_settings = {
    "sampling_interval": 2,
    "battery_capacity_ah": 100,
    "logging_enabled": True,
    "acs_sensitivity_mv": 66.0,
    # ACS712 output (V) at 0 A, per sensor. Measure with "Measure zero now" in Settings.
    "solar_zero_v": 2.50,
    "turbine_zero_v": 2.50,
    "battery_voltage_ratio": 6.0,
    # Weather location, chosen in Settings. Weather stays off until it is set.
    "location_name": "",
    "latitude": None,
    "longitude": None,
}
LOCATION_KEYS = ("location_name", "latitude", "longitude")

# Columns written to the log store. Solar and wind are measured in amps only;
# voltage is measured on the battery alone.
LOG_FIELDS = ("timestamp", "mode", "turbine_current", "solar_current", "battery_voltage", "battery_soc")

RELAY_PIN = 17

# Battery voltage thresholds
RELAY_ON_VOLTAGE = 14.5
RELAY_OFF_VOLTAGE = 14.2

# Relay test: runs simulated battery voltages through the relay instead of
# starting the web server. Off by default; run with AEROGEN_RELAY_TEST=1 to use it.
RELAY_TEST_MODE = os.environ.get("AEROGEN_RELAY_TEST", "0") == "1"


RELAY_TEST_VOLTAGES = [
    13.8,
    14.1,
    14.4,
    14.5,
    14.6,
    14.4,
    14.3,
    14.2,
    14.0
]

RELAY_TEST_INTERVAL = 2.0

# Set up GPIO
GPIO.setmode(GPIO.BCM)
GPIO.setup(RELAY_PIN, GPIO.OUT, initial=GPIO.LOW)

# Relay starts OFF
relay_state = False

SETTINGS_FILE = os.environ.get("AEROGEN_SETTINGS_FILE", os.path.join(os.getcwd(), "aerogen_settings.json"))

# Each ADS1115 converts one channel at a time, so overlapping requests could read
# each other's channel. Hold this while using the ADCs.
_adc_lock = threading.Lock()

_last_probe = {"time": 0.0, "status": None}
_last_read = {"time": 0.0, "data": None}
# One reading at a time, whether from the background reader or a request.
_reading_lock = threading.Lock()
_reader_running = False


def _env_mode():
    return os.environ.get("AEROGEN_MODE", "hardware").strip().lower()


def load_saved_settings():
    # Keys no longer in _settings (e.g. the old solar/turbine voltage ratios) are ignored.
    if not os.path.exists(SETTINGS_FILE):
        return
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        for key, value in saved.items():
            if key in _settings:
                _settings[key] = value
        # Older files have one shared "acs_vref"; use it for both sensors.
        if "acs_vref" in saved:
            for key in ("solar_zero_v", "turbine_zero_v"):
                if key not in saved:
                    _settings[key] = saved["acs_vref"]
    except Exception as exc:
        app.logger.warning("Could not load settings file: %s", exc)


def save_settings():
    with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
        json.dump(_settings, fh, indent=2)


def active_mode():
    return "hardware"


def _sensor(name, kind, status, detail, required=True):
    return {"name": name, "kind": kind, "status": status, "detail": detail, "required": required}


def probe_status(force=False):
    now = time.time()
    if not force and _last_probe["status"] and now - _last_probe["time"] < 5:
        return _last_probe["status"]

    sensors = []
    adc_ok = False

    if not HARDWARE_IMPORTS_OK:
        sensors.append(_sensor("Raspberry Pi hardware libraries", "hardware_imports", "missing", HARDWARE_IMPORT_ERROR))
    else:
        with _adc_lock:
            i2c = busio.I2C(board.SCL, board.SDA)
            ads1_ok = False
            ads2_ok = False

            try:
                ads1 = ADS.ADS1115(i2c, address=0x48)
                ads1.gain = 1
                AnalogIn(ads1, 0).voltage
                ads1_ok = True
                sensors.append(_sensor("ADS1115 #1", "adc_0x48", "ok", "I2C address 0x48 detected"))
            except Exception as exc:
                sensors.append(_sensor("ADS1115 #1", "adc_0x48", "missing", str(exc)))

            try:
                ads2 = ADS.ADS1115(i2c, address=0x49)
                ads2.gain = 1
                AnalogIn(ads2, 1).voltage
                ads2_ok = True
                sensors.append(_sensor("ADS1115 #2", "adc_0x49", "ok", "I2C address 0x49 detected"))
            except Exception as exc:
                sensors.append(_sensor("ADS1115 #2", "adc_0x49", "missing", str(exc)))

        ads1_detail = "ADS1115 #1 channel available" if ads1_ok else "Waiting for ADS1115 #1 at 0x48"
        ads2_detail = "ADS1115 #2 channel available" if ads2_ok else "Waiting for ADS1115 #2 at 0x49"
        ads1_state = "ok" if ads1_ok else "missing"
        ads2_state = "ok" if ads2_ok else "missing"
        sensors.extend([
            _sensor("Solar ACS712 30A", "solar_current", ads1_state, "ADS1115 #1 A0 - " + ads1_detail),
            _sensor("Battery voltage monitor", "battery_voltage", ads1_state, "ADS1115 #1 A2 - " + ads1_detail),
            _sensor("Turbine ACS712 30A", "turbine_current", ads2_state, "ADS1115 #2 A1 - " + ads2_detail),
        ])

    status = {
        "app": "AeroGen",
        "mode": active_mode(),
        "requested_mode": _env_mode(),
        "hardware_imports_ok": HARDWARE_IMPORTS_OK,
        "sensors": sensors,
        "system": system_stats(),
        "supabase": supabase_status(),
    }
    _last_probe.update({"time": now, "status": status})
    return status


def read_sensors():
    try:
        return read_hardware()
    except Exception as exc:
        app.logger.error("Hardware read failed: %s", exc)
        return empty_reading("hardware_error")

def update_relay(battery_voltage):
    global relay_state

    if battery_voltage is None:
        return

    # Turn relay ON when battery reaches 14.5 V
    if not relay_state and battery_voltage >= RELAY_ON_VOLTAGE:
        GPIO.output(RELAY_PIN, GPIO.HIGH)
        relay_state = True
        app.logger.info(
            "Relay ON: battery voltage reached %.3f V",
            battery_voltage
        )

    # Turn relay OFF only after battery falls to 14.2 V
    elif relay_state and battery_voltage <= RELAY_OFF_VOLTAGE:
        GPIO.output(RELAY_PIN, GPIO.LOW)
        relay_state = False
        app.logger.info(
            "Relay OFF: battery voltage dropped to %.3f V",
            battery_voltage
        )

# Samples averaged per channel, to smooth out ACS712 and ADC noise.
READ_SAMPLES = 20
ZERO_SAMPLES = 40


def sample_sensors(samples):
    """Average pin voltages as (solar current, turbine current, battery divider)."""
    with _adc_lock:
        i2c = busio.I2C(board.SCL, board.SDA)
        ads1 = ADS.ADS1115(i2c, address=0x48)
        ads2 = ADS.ADS1115(i2c, address=0x49)
        ads1.gain = 1
        ads2.gain = 1
        channels = (AnalogIn(ads1, 0), AnalogIn(ads2, 1), AnalogIn(ads1, 2))
        totals = [0.0] * len(channels)
        for _ in range(samples):
            for index, channel in enumerate(channels):
                totals[index] += channel.voltage
    return tuple(total / samples for total in totals)


def measure_zero_voltages():
    """Average each current sensor's output. Only valid while no current flows."""
    solar_pin, turbine_pin, _ = sample_sensors(ZERO_SAMPLES)
    return round(solar_pin, 4), round(turbine_pin, 4)


def read_hardware():
    if not HARDWARE_IMPORTS_OK:
        return empty_reading("hardware_missing")

    solar_pin, turbine_pin, battery_pin = sample_sensors(READ_SAMPLES)
    sensitivity = float(_settings["acs_sensitivity_mv"]) / 1000.0

    battery_v = battery_pin * float(_settings["battery_voltage_ratio"])
    solar_i = (solar_pin - float(_settings["solar_zero_v"])) / sensitivity
    turbine_i = (turbine_pin - float(_settings["turbine_zero_v"])) / sensitivity

    # Control dump-load relay from BATTERY voltage
    update_relay(battery_v)

    return package_reading(turbine_i, solar_i, battery_v, "hardware")

#remove after testing
def run_relay_test():
    """
    Test the relay using fake battery voltages.

    This does NOT use the ADS1115 battery voltage.
    It directly feeds simulated voltages into update_relay().
    """

    app.logger.info("========================================")
    app.logger.info("RELAY TEST MODE ENABLED")
    app.logger.info("Using simulated battery voltages")
    app.logger.info("========================================")

    for test_voltage in RELAY_TEST_VOLTAGES:
        app.logger.info(
            "Relay test voltage: %.2f V",
            test_voltage
        )

        update_relay(test_voltage)

        time.sleep(RELAY_TEST_INTERVAL)

    app.logger.info("========================================")
    app.logger.info("RELAY TEST COMPLETE")
    app.logger.info("========================================")


def clean_current(value):
    # None = no reading; readings within +/-0.05 A of zero are sensor noise, shown as 0.
    if value is None:
        return None
    if abs(float(value)) < 0.05:
        return 0.0
    return float(value)


def clean_voltage(value):
    if value is None or float(value) <= 0.05:
        return None
    return float(value)


def round_or_none(value, digits):
    return None if value is None else round(value, digits)


def empty_reading(mode):
    return package_reading(None, None, None, mode)


BATTERY_SOC_TABLE = [
    (14.60, 100.0),
    (12.95, 80.0),
    (12.84, 60.0),
    (12.77, 40.0),
    (12.55, 20.0),
    (10.00, 0.0),
]


def battery_soc_from_voltage(voltage):
    if voltage is None:
        return None
    points = BATTERY_SOC_TABLE
    if voltage >= points[0][0]:
        return 100.0
    if voltage <= points[-1][0]:
        return 0.0
    for index in range(len(points) - 1):
        high_v, high_soc = points[index]
        low_v, low_soc = points[index + 1]
        if high_v >= voltage >= low_v:
            span = high_v - low_v
            if span <= 0:
                return low_soc
            position = (voltage - low_v) / span
            return low_soc + position * (high_soc - low_soc)
    return None


# The table is nearly flat between 40% and 80% (0.18 V), so small voltage flicker
# would swing the percentage. Use the average voltage of the last few minutes.
SOC_WINDOW_S = 300
_soc_voltages = deque()


def smoothed_battery_voltage(voltage):
    now = time.monotonic()
    if voltage is not None:
        _soc_voltages.append((now, voltage))
    while _soc_voltages and now - _soc_voltages[0][0] > SOC_WINDOW_S:
        _soc_voltages.popleft()
    if voltage is None:
        return None
    return sum(v for _, v in _soc_voltages) / len(_soc_voltages)


def total_current(turbine_i, solar_i):
    values = [i for i in (turbine_i, solar_i) if i is not None]
    return sum(values) if values else None


def charging_power(battery_v, current):
    """Estimated watts into the battery. Solar and wind share the battery, so its
    voltage stands in for theirs; reads low if an MPPT controller sits after the sensors."""
    if battery_v is None or current is None:
        return None
    return battery_v * current


def package_reading(turbine_i, solar_i, battery_v, mode):
    battery_v = clean_voltage(battery_v)
    turbine_i = clean_current(turbine_i)
    solar_i = clean_current(solar_i)

    total_i = total_current(turbine_i, solar_i)

    battery_soc = battery_soc_from_voltage(smoothed_battery_voltage(battery_v))

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "turbine_current": round_or_none(turbine_i, 3),
        "solar_current": round_or_none(solar_i, 3),
        "total_current": round_or_none(total_i, 3),
        "turbine_power": round_or_none(charging_power(battery_v, turbine_i), 2),
        "solar_power": round_or_none(charging_power(battery_v, solar_i), 2),
        "total_power": round_or_none(charging_power(battery_v, total_i), 2),
        "battery_voltage": round_or_none(battery_v, 3),
        "battery_soc": round_or_none(battery_soc, 1),
        "system": system_stats(),
    }


def system_stats():
    total, used, free = shutil.disk_usage(os.getcwd())
    memory = _memory_stats()
    load = None
    if hasattr(os, "getloadavg"):
        try:
            load = round(os.getloadavg()[0], 2)
        except OSError:
            load = None
    return {
        "host": platform.node(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "uptime_s": round(time.monotonic()),
        "disk_used_pct": round((used / total) * 100, 1) if total else None,
        "memory_used_pct": memory,
        "load_1m": load,
    }


def _memory_stats():
    if os.name == "nt":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            return round(float(stat.dwMemoryLoad), 1)
        except Exception:
            return None
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            values = {}
            for line in fh:
                key, raw = line.split(":", 1)
                values[key] = float(raw.strip().split()[0])
        total = values.get("MemTotal")
        available = values.get("MemAvailable")
        if total and available:
            return round(((total - available) / total) * 100, 1)
    except Exception:
        return None
    return None


def supabase_status():
    ok = False
    error = None
    if _sb:
        try:
            _sb.table("aerogen_logs").select("id").limit(1).execute()
            ok = True
        except Exception as exc:
            error = str(exc)
    return {
        "enabled": SUPABASE_AVAILABLE,
        "ok": ok,
        "error": error if error else (None if ok or not SUPABASE_AVAILABLE else "unreachable"),
    }


# Supabase gets one averaged row per minute; a row per reading would fill the
# free plan's 500 MB in weeks. Rows wait here while the internet is down.
UPLOAD_EVERY_S = 60
_minute_rows = []
_minute_started = 0.0
_upload_queue = deque(maxlen=10000)


def average_rows(rows):
    row = {"timestamp": rows[-1]["timestamp"], "mode": rows[-1]["mode"]}
    for key in ("turbine_current", "solar_current", "battery_voltage", "battery_soc"):
        values = [r[key] for r in rows if r.get(key) is not None]
        row[key] = round(sum(values) / len(values), 3) if values else None
    return row


def queue_for_upload(data):
    global _minute_started
    now = time.monotonic()
    if not _minute_rows:
        _minute_started = now
    _minute_rows.append({k: data.get(k) for k in LOG_FIELDS})
    if now - _minute_started >= UPLOAD_EVERY_S:
        _upload_queue.append(average_rows(_minute_rows))
        _minute_rows.clear()


def log_reading(data):
    if not _settings.get("logging_enabled"):
        return
    if _sb:
        queue_for_upload(data)
    _memory_log.append({k: data.get(k) for k in LOG_FIELDS})
    if len(_memory_log) > 5000:
        _memory_log.pop(0)


def fetch_logs(page=1, per_page=50):
    if _sb:
        try:
            result = (
                _sb.table("aerogen_logs")
                .select("*", count="exact")
                .order("timestamp", desc=True)
                .range((page - 1) * per_page, page * per_page - 1)
                .execute()
            )
            return {"data": [with_total(row) for row in result.data], "count": result.count}
        except Exception as exc:
            app.logger.warning("Supabase log read failed: %s", exc)
    return fetch_recent(page, per_page)


def fetch_recent(page=1, per_page=50):
    """Readings held in memory since the app started."""
    data = list(reversed(_memory_log))
    start = (page - 1) * per_page
    return {"data": [with_total(row) for row in data[start : start + per_page]], "count": len(data)}


def with_total(row):
    row = dict(row)
    row["total_current"] = round_or_none(total_current(row.get("turbine_current"), row.get("solar_current")), 3)
    return row


def today_utc_bounds():
    local_now = datetime.now().astimezone()
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    local_end = local_start + timedelta(days=1)
    return local_start.astimezone(timezone.utc), local_end.astimezone(timezone.utc)


def parse_timestamp(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def avg_metric(rows, key):
    values = []
    for row in rows:
        value = row.get(key)
        if value is None:
            continue
        try:
            values.append(float(value))
        except (TypeError, ValueError):
            continue
    return round(sum(values) / len(values), 2) if values else None


def summarize_rows(rows):
    return {
        "date": datetime.now().astimezone().date().isoformat(),
        "count": len(rows),
        "avg_turbine_current": avg_metric(rows, "turbine_current"),
        "avg_solar_current": avg_metric(rows, "solar_current"),
        "avg_battery_soc": avg_metric(rows, "battery_soc"),
    }


def fetch_daily_summary():
    start, end = today_utc_bounds()
    if _sb:
        try:
            rows = []
            while True:  # Supabase returns at most 1000 rows per request
                page = (
                    _sb.table("aerogen_logs")
                    .select("timestamp,turbine_current,solar_current,battery_soc")
                    .gte("timestamp", start.isoformat())
                    .lt("timestamp", end.isoformat())
                    .order("timestamp")
                    .range(len(rows), len(rows) + 999)
                    .execute()
                ).data or []
                rows.extend(page)
                if len(page) < 1000:
                    return summarize_rows(rows)
        except Exception as exc:
            app.logger.warning("Supabase summary failed: %s", exc)

    today_rows = []
    for row in _memory_log:
        ts = parse_timestamp(row.get("timestamp"))
        if ts and start <= ts.astimezone(timezone.utc) < end:
            today_rows.append(row)
    return summarize_rows(today_rows)


# Energy per local day: {"2026-12-28": {"solar_wh": 45.1, "turbine_wh": 3.2}}.
# Kept on the Pi so it works offline, and copied to Supabase.
ENERGY_FILE = os.environ.get(
    "AEROGEN_ENERGY_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "aerogen_energy.json")
)
_energy_lock = threading.Lock()
_energy_days = {}
_energy_last_time = None


def load_energy():
    if not os.path.exists(ENERGY_FILE):
        return
    try:
        with open(ENERGY_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        for day, row in saved.items():
            _energy_days[day] = {"solar_wh": float(row["solar_wh"]), "turbine_wh": float(row["turbine_wh"])}
    except Exception as exc:
        app.logger.warning("Could not load energy totals: %s", exc)
        os.replace(ENERGY_FILE, ENERGY_FILE + ".bad")  # keep it, rather than overwrite it


def save_energy():
    with _energy_lock:
        # Write then swap, so a power cut cannot leave a half-written file.
        with open(ENERGY_FILE + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(_energy_days, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(ENERGY_FILE + ".tmp", ENERGY_FILE)


def today_key():
    return datetime.now().astimezone().date().isoformat()


def record_energy(data):
    """Add watts x time since the last reading to today's totals."""
    global _energy_last_time
    now = time.monotonic()
    elapsed = None if _energy_last_time is None else now - _energy_last_time
    _energy_last_time = now
    # After a long gap the power in between is unknown, so do not guess it.
    longest_gap = max(30, 3 * int(_settings.get("sampling_interval", 2)))
    if elapsed is None or elapsed > longest_gap:
        return
    with _energy_lock:
        day = _energy_days.setdefault(today_key(), {"solar_wh": 0.0, "turbine_wh": 0.0})
        for source in ("solar", "turbine"):
            watts = data.get(source + "_power")
            if watts is not None and watts > 0:
                day[source + "_wh"] += watts * elapsed / 3600.0


def energy_summary():
    with _energy_lock:
        today = _energy_days.get(today_key(), {})
        result = {"since": min(_energy_days) if _energy_days else None}
        for source in ("solar", "turbine"):
            key = source + "_wh"
            result[source + "_today_wh"] = round(today.get(key, 0.0), 2)
            result[source + "_total_wh"] = round(sum(day[key] for day in _energy_days.values()), 2)
    result["today_wh"] = round(result["solar_today_wh"] + result["turbine_today_wh"], 2)
    result["total_wh"] = round(result["solar_total_wh"] + result["turbine_total_wh"], 2)
    return result


def restore_energy():
    """Merge totals already in Supabase, e.g. after the SD card was replaced."""
    rows = _sb.table("aerogen_energy").select("day,solar_wh,turbine_wh").order("day", desc=True).execute().data or []
    with _energy_lock:
        for row in rows:
            day = _energy_days.setdefault(row["day"], {"solar_wh": 0.0, "turbine_wh": 0.0})
            for key in ("solar_wh", "turbine_wh"):
                day[key] = max(day[key], float(row[key]))  # totals only ever grow


def upload_pending():
    while _upload_queue:
        batch = list(_upload_queue)[:500]
        # Upsert, so retrying after a lost reply cannot create duplicates.
        _sb.table("aerogen_logs").upsert(batch, on_conflict="timestamp").execute()
        for _ in batch:
            _upload_queue.popleft()
    with _energy_lock:
        # Yesterday too, for energy added just before midnight.
        rows = [
            {"day": day, "solar_wh": round(_energy_days[day]["solar_wh"], 3), "turbine_wh": round(_energy_days[day]["turbine_wh"], 3)}
            for day in sorted(_energy_days)[-2:]
        ]
    if rows:
        _sb.table("aerogen_energy").upsert(rows, on_conflict="day").execute()


def storage_loop():
    """Save and upload once a minute, apart from the reader so a slow network cannot delay the relay."""
    restored = False
    while True:
        if _sb:
            try:
                if not restored:
                    restore_energy()
                    restored = True
                upload_pending()
            except Exception as exc:
                app.logger.warning("Supabase upload failed, will retry: %s", exc)
        try:
            save_energy()
        except OSError as exc:
            app.logger.warning("Could not save energy totals: %s", exc)
        time.sleep(UPLOAD_EVERY_S)


# Notifications shown on the site. add_notification() is the one place they are
# created, so other channels such as email can be added there.
NOTIFICATIONS_FILE = os.environ.get(
    "AEROGEN_NOTIFICATIONS_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "aerogen_notifications.json"),
)
MAX_NOTIFICATIONS = 100
_notifications_lock = threading.Lock()
_notifications = []  # newest first


def load_notifications():
    if not os.path.exists(NOTIFICATIONS_FILE):
        return
    try:
        with open(NOTIFICATIONS_FILE, "r", encoding="utf-8") as fh:
            _notifications.extend(json.load(fh))
    except Exception as exc:
        app.logger.warning("Could not load notifications: %s", exc)


def save_notifications():
    """Call while holding _notifications_lock."""
    try:
        with open(NOTIFICATIONS_FILE + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(_notifications, fh, indent=2)
        os.replace(NOTIFICATIONS_FILE + ".tmp", NOTIFICATIONS_FILE)
    except OSError as exc:
        app.logger.warning("Could not save notifications: %s", exc)


def add_notification(key, level, title, message):
    """Add a notification, or refresh its text if this event was already reported."""
    with _notifications_lock:
        existing = next((n for n in _notifications if n["key"] == key), None)
        if existing:
            if (existing["title"], existing["message"]) == (title, message):
                return
            existing.update({"title": title, "message": message})
        else:
            _notifications.insert(0, {
                "key": key, "level": level, "title": title, "message": message,
                "created_at": datetime.now(timezone.utc).isoformat(), "read": False,
            })
            del _notifications[MAX_NOTIFICATIONS:]
        save_notifications()


WEATHER_EVERY_S = 30 * 60
WEATHER_RETRY_S = 5 * 60
_weather_lock = threading.Lock()
_weather_wake = threading.Event()  # set when the location changes
_weather = {"place": None, "forecast": None, "fetched_at": None, "storms": None, "error": None}


def current_place():
    if _settings["latitude"] is None or _settings["longitude"] is None:
        return None
    return tuple(_settings[key] for key in LOCATION_KEYS)


def update_weather():
    """Fetch the forecast and storms, then raise alerts. Returns True if both worked."""
    place = current_place()
    if place is None:
        return True
    _, latitude, longitude = place
    storms, forecast, error = None, None, None
    try:
        forecast = weather.fetch_forecast(latitude, longitude)
    except Exception as exc:
        app.logger.warning("Weather forecast failed, will retry: %s", exc)
        error = "Could not reach the weather service. Trying again in a few minutes."
    try:
        storms = weather.nearby_storms(weather.fetch_storms(), latitude, longitude)
    except Exception as exc:
        app.logger.warning("Storm tracking failed, will retry: %s", exc)

    with _weather_lock:
        if place != current_place():
            return True  # location changed meanwhile; the next pass covers the new one
        if _weather["place"] != place:
            _weather.update({"place": place, "forecast": None, "fetched_at": None})
        if forecast:
            _weather.update({"forecast": forecast, "fetched_at": time.time()})
        _weather.update({"storms": storms, "error": error})
        latest = _weather["forecast"]
    if latest:
        for alert in weather.build_alerts(latest, storms or [], weather.local_now(latest)):
            key = f"{latitude:.2f},{longitude:.2f}:{alert['key']}"
            add_notification(key, alert["level"], alert["title"], alert["message"])
    return forecast is not None and storms is not None


def weather_loop():
    while True:
        _weather_wake.clear()
        try:
            ok = update_weather()
        except Exception as exc:
            app.logger.error("Weather update failed: %s", exc)
            ok = False
        _weather_wake.wait(WEATHER_EVERY_S if ok else WEATHER_RETRY_S)


def weather_payload():
    place = current_place()
    if place is None:
        return {"configured": False}
    with _weather_lock:
        state = dict(_weather) if _weather["place"] == place else {}
    payload = {
        "configured": True,
        "location": place[0],
        "error": state.get("error"),
        "storms": state.get("storms"),  # None means tracking is unavailable, [] means none nearby
        "ready": bool(state.get("forecast")),
    }
    if payload["ready"]:
        forecast = state["forecast"]
        now = weather.local_now(forecast)
        data = _last_read["data"] or {}
        payload.update(weather.summary(forecast, now))
        payload["advice"] = weather.charging_advice(forecast, data.get("battery_soc"), now)
        payload["age_s"] = round(time.time() - state["fetched_at"])
    return payload


def take_reading():
    with _reading_lock:
        data = read_sensors()
        _last_read.update({"time": time.time(), "data": data})
        record_energy(data)
        log_reading(data)
        return data


def reader_loop():
    """Read the sensors and drive the relay even when no browser is open."""
    while True:
        started = time.monotonic()
        try:
            take_reading()
        except Exception as exc:
            app.logger.error("Background reading failed: %s", exc)
        interval = max(1, int(_settings.get("sampling_interval", 2)))
        time.sleep(max(0.1, interval - (time.monotonic() - started)))


def start_background():
    global _reader_running
    _reader_running = True
    threading.Thread(target=reader_loop, name="reader", daemon=True).start()
    threading.Thread(target=storage_loop, name="storage", daemon=True).start()
    threading.Thread(target=weather_loop, name="weather", daemon=True).start()


def get_reading():
    data = _last_read["data"]
    interval = int(_settings.get("sampling_interval", 2))
    if data is not None and (_reader_running or time.time() - _last_read["time"] < interval):
        return data
    return take_reading()


load_saved_settings()
load_energy()
load_notifications()


# Changing settings needs the password from auth.py. Viewing does not.
UNLOCK_S = 15 * 60  # since the last change
MAX_WRONG_PASSWORDS = 5
WRONG_PASSWORD_WAIT_S = 60
_unlock_lock = threading.Lock()
_wrong_passwords = {"count": 0, "wait_until": 0.0}


def settings_unlocked():
    # Tied to the current hash, so changing the password locks everyone out.
    saved = auth.stored_hash()
    return bool(saved) and session.get("hash") == saved[-16:] and time.time() < session.get("unlocked_until", 0)


def unlock_session():
    session["hash"] = auth.stored_hash()[-16:]
    session["unlocked_until"] = time.time() + UNLOCK_S


def requires_unlock(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not settings_unlocked():
            return jsonify({"ok": False, "locked": True, "error": "Settings are locked. Enter the password first."}), 401
        unlock_session()
        return view(*args, **kwargs)
    return wrapper


@app.route("/api/lock")
def api_lock_state():
    return jsonify({"unlocked": settings_unlocked(), "password_set": bool(auth.stored_hash())})


@app.route("/api/lock", methods=["POST"])
def api_lock():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/unlock", methods=["POST"])
def api_unlock():
    password = str((request.get_json(force=True) or {}).get("password") or "")
    # One check at a time, so parallel guesses cannot get around the limit.
    with _unlock_lock:
        wait = _wrong_passwords["wait_until"] - time.monotonic()
        if wait > 0:
            return jsonify({"ok": False, "error": f"Too many wrong passwords. Try again in {round(wait) + 1} seconds."}), 429
        if not auth.check_password(password):
            _wrong_passwords["count"] += 1
            if _wrong_passwords["count"] >= MAX_WRONG_PASSWORDS:
                _wrong_passwords.update({"count": 0, "wait_until": time.monotonic() + WRONG_PASSWORD_WAIT_S})
            return jsonify({"ok": False, "error": "Wrong password."}), 403
        _wrong_passwords["count"] = 0
    unlock_session()
    return jsonify({"ok": True})


@app.route("/")
def dashboard():
    return render_template("dashboard.html")


@app.route("/logs")
def logs():
    return render_template("logs.html")


@app.route("/settings")
def settings_page():
    return render_template("settings.html")


@app.route("/notifications")
def notifications_page():
    return render_template("notifications.html")


@app.route("/api/weather")
def api_weather():
    return jsonify(weather_payload())


@app.route("/api/places")
def api_places():
    query = request.args.get("q", "").strip()
    if len(query) < 2:
        return jsonify({"places": []})
    try:
        return jsonify({"places": weather.search_places(query)})
    except Exception as exc:
        app.logger.warning("Place search failed: %s", exc)
        return jsonify({"places": [], "error": "Could not reach the place search. Check the internet connection."}), 502


@app.route("/api/location", methods=["POST"])
@requires_unlock
def api_location():
    payload = request.get_json(force=True)
    try:
        latitude, longitude = float(payload["latitude"]), float(payload["longitude"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "error": "Latitude and longitude must be numbers."}), 400
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return jsonify({"ok": False, "error": "Latitude must be -90 to 90 and longitude -180 to 180."}), 400
    name = str(payload.get("name") or "").strip()[:120] or f"{latitude:.2f}, {longitude:.2f}"
    with _weather_lock:
        _settings.update({"location_name": name, "latitude": latitude, "longitude": longitude})
    save_settings()
    _weather_wake.set()
    return jsonify({"ok": True, "location_name": name, "latitude": latitude, "longitude": longitude})


@app.route("/api/notifications")
def api_notifications():
    with _notifications_lock:
        rows = [dict(n) for n in _notifications]
    return jsonify({"data": rows, "unread": sum(not n["read"] for n in rows)})


@app.route("/api/notifications/read", methods=["POST"])
def api_notifications_read():
    with _notifications_lock:
        for row in _notifications:
            row["read"] = True
        save_notifications()
    return jsonify({"ok": True})


@app.route("/api/reading")
def api_reading():
    return jsonify({**get_reading(), "energy": energy_summary()})


@app.route("/api/recent")
def api_recent():
    return jsonify(fetch_recent(per_page=int(request.args.get("per_page", 8))))


@app.route("/api/logs")
def api_logs():
    page = int(request.args.get("page", 1))
    per_page = int(request.args.get("per_page", 50))
    payload = fetch_logs(page, per_page)
    payload["daily_summary"] = fetch_daily_summary()
    return jsonify(payload)


@app.route("/api/settings")
def api_settings():
    return jsonify(_settings)


@app.route("/api/settings", methods=["POST"])
@requires_unlock
def api_save_settings():
    payload = request.get_json(force=True)
    allowed = set(_settings) - set(LOCATION_KEYS)  # those go through /api/location
    old_ratio = _settings["battery_voltage_ratio"]
    for key, value in payload.items():
        if key in allowed:
            _settings[key] = value
    if _settings["battery_voltage_ratio"] != old_ratio:
        with _reading_lock:
            _soc_voltages.clear()  # those voltages used the old ratio
    save_settings()
    probe_status(force=True)
    return jsonify({"ok": True, "settings": _settings})


@app.route("/api/calibrate-zero", methods=["POST"])
@requires_unlock
def api_calibrate_zero():
    if not HARDWARE_IMPORTS_OK:
        return jsonify({"ok": False, "error": "Sensor hardware not available: " + HARDWARE_IMPORT_ERROR}), 503
    try:
        solar_zero, turbine_zero = measure_zero_voltages()
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503
    _settings["solar_zero_v"] = solar_zero
    _settings["turbine_zero_v"] = turbine_zero
    save_settings()
    _last_read.update({"time": 0.0, "data": None})
    return jsonify({"ok": True, "solar_zero_v": solar_zero, "turbine_zero_v": turbine_zero})


@app.route("/api/status")
@app.route("/health")
def health():
    return jsonify(probe_status(force=request.args.get("fresh", "0") == "1"))


if __name__ == "__main__":
    # Let "kill"/"pkill" run the cleanup below; by default Python skips it.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        if RELAY_TEST_MODE:
            run_relay_test()
        else:
            start_background()
            app.run(
                host="0.0.0.0",
                port=5000,
                debug=False
            )
    finally:
        _reading_lock.acquire(timeout=5)  # stop the reader from switching the relay back on
        GPIO.output(RELAY_PIN, GPIO.LOW)
        GPIO.cleanup()
        if not RELAY_TEST_MODE:
            save_energy()
