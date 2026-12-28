import json
import os
import platform
import shutil
import threading
import time
import RPi.GPIO as GPIO
from datetime import datetime, timedelta, timezone

from flask import Flask, jsonify, render_template, request


app = Flask(__name__)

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


SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
SUPABASE_AVAILABLE = bool(SUPABASE_URL and SUPABASE_KEY)

try:
    if SUPABASE_AVAILABLE:
        from supabase import create_client
        _sb = create_client(SUPABASE_URL, SUPABASE_KEY)
    else:
        _sb = None
except Exception:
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
}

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
_last_log_time = 0.0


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

    battery_soc = battery_soc_from_voltage(battery_v)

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


def log_reading(data):
    if not _settings.get("logging_enabled"):
        return
    if _sb:
        try:
            payload = {k: data.get(k) for k in LOG_FIELDS}
            _sb.table("aerogen_logs").insert(payload).execute()
            return
        except Exception as exc:
            app.logger.warning("Supabase insert failed: %s", exc)
    _memory_log.append({k: data.get(k) for k in LOG_FIELDS})
    if len(_memory_log) > 5000:
        _memory_log.pop(0)


def fetch_logs(page=1, per_page=50):
    if _sb:
        try:
            result = (
                _sb.table("aerogen_logs")
                .select("*", count="exact")
                .order("created_at", desc=True)
                .range((page - 1) * per_page, page * per_page - 1)
                .execute()
            )
            return {"data": [with_total(row) for row in result.data], "count": result.count}
        except Exception:
            pass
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
            result = (
                _sb.table("aerogen_logs")
                .select("timestamp,turbine_current,solar_current,battery_soc")
                .gte("timestamp", start.isoformat())
                .lt("timestamp", end.isoformat())
                .execute()
            )
            return summarize_rows(result.data or [])
        except Exception:
            pass

    today_rows = []
    for row in _memory_log:
        ts = parse_timestamp(row.get("timestamp"))
        if ts and start <= ts.astimezone(timezone.utc) < end:
            today_rows.append(row)
    return summarize_rows(today_rows)


def get_reading(force=False):
    global _last_log_time
    now = time.time()
    interval = int(_settings.get("sampling_interval", 2))
    if force or _last_read["data"] is None or (now - _last_read["time"]) >= interval:
        data = read_sensors()
        _last_read.update({"time": now, "data": data})
    if _last_read["data"] is not None and (now - _last_log_time) >= interval:
        log_reading(_last_read["data"])
        _last_log_time = now
    return _last_read["data"]


load_saved_settings()


@app.route("/")
def dashboard():
    return render_template("dashboard.html")


@app.route("/logs")
def logs():
    return render_template("logs.html")


@app.route("/settings")
def settings_page():
    return render_template("settings.html")


@app.route("/api/reading")
def api_reading():
    return jsonify(get_reading(force=request.args.get("fresh", "0") == "1"))


@app.route("/api/logs")
def api_logs():
    page = int(request.args.get("page", 1))
    per_page = int(request.args.get("per_page", 50))
    payload = fetch_logs(page, per_page)
    payload["daily_summary"] = fetch_daily_summary()
    return jsonify(payload)


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "POST":
        payload = request.get_json(force=True)
        allowed = set(_settings)
        for key, value in payload.items():
            if key in allowed:
                _settings[key] = value
        save_settings()
        probe_status(force=True)
        return jsonify({"ok": True, "settings": _settings})
    return jsonify(_settings)


@app.route("/api/calibrate-zero", methods=["POST"])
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
    try:
        if RELAY_TEST_MODE:
            run_relay_test()
        else:
            app.run(
                host="0.0.0.0",
                port=5000,
                debug=False
            )
    finally:
        GPIO.output(RELAY_PIN, GPIO.LOW)
        GPIO.cleanup()




