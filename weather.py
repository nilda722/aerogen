"""Weather forecast, storm tracking, charging advice and weather alerts.

Forecast and place search: Open-Meteo (free for non-commercial use, no key).
Typhoons: GDACS, because Open-Meteo has no storm tracks or official warnings.
"""
import json
import math
import ssl
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import certifi

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
SEARCH_URL = "https://geocoding-api.open-meteo.com/v1/search"
STORMS_URL = "https://www.gdacs.org/gdacsapi/api/events/geteventlist/EVENTS4APP"

# Sunlight (W/m2). Full tropical midday sun is roughly 900-1000.
SUN_USEFUL = 200
SUN_GOOD = 450

RAIN_MM = 0.5
RAIN_CHANCE = 50
# Hourly rain and wind limits follow the bands PAGASA uses for its warnings.
HEAVY_RAIN_MM = 7.5
INTENSE_RAIN_MM = 15
STRONG_WIND = 39
DAMAGING_WIND = 62
STRONG_GUST = 60
DAMAGING_GUST = 90

STORM_WATCH_KM = 1500
STORM_NEAR_KM = 500
# GDACS keeps finished storms listed for days; ignore those without a recent update.
STORM_MAX_AGE = timedelta(hours=36)

CONDITIONS = {
    0: ("Clear", "☀️"), 1: ("Mostly clear", "🌤️"), 2: ("Partly cloudy", "⛅"), 3: ("Cloudy", "☁️"),
    45: ("Fog", "🌫️"), 48: ("Fog", "🌫️"),
    51: ("Light drizzle", "🌦️"), 53: ("Drizzle", "🌦️"), 55: ("Heavy drizzle", "🌧️"),
    61: ("Light rain", "🌦️"), 63: ("Rain", "🌧️"), 65: ("Heavy rain", "🌧️"),
    80: ("Light showers", "🌦️"), 81: ("Showers", "🌧️"), 82: ("Heavy showers", "🌧️"),
    95: ("Thunderstorm", "⛈️"), 96: ("Thunderstorm with hail", "⛈️"), 99: ("Thunderstorm with hail", "⛈️"),
}
THUNDER_CODES = (95, 96, 99)


# certifi's bundle, because older system bundles lack the root GDACS uses.
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())


def get_json(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"User-Agent": "energy-dashboard"})
    with urllib.request.urlopen(request, timeout=20, context=SSL_CONTEXT) as response:
        return json.load(response)


def condition(code, night=False):
    text, icon = CONDITIONS.get(code, ("Unknown", "❔"))
    if night and code in (0, 1, 2):
        icon = "🌙"
    return {"text": text, "icon": icon}


def search_places(query):
    rows = get_json(SEARCH_URL, {"name": query, "count": 8, "language": "en"}).get("results") or []
    places = []
    for row in rows:
        parts = []
        for part in (row.get("name"), row.get("admin2"), row.get("admin1"), row.get("country")):
            if part and part not in parts:
                parts.append(part)
        places.append({"name": ", ".join(parts), "latitude": row["latitude"], "longitude": row["longitude"]})
    return places


def fetch_forecast(latitude, longitude):
    raw = get_json(FORECAST_URL, {
        # Two decimals is about 1 km: finer than the forecast, without sending an exact address.
        "latitude": round(latitude, 2), "longitude": round(longitude, 2),
        "timezone": "auto", "forecast_days": 6,
        "current": "temperature_2m,weather_code,wind_speed_10m,wind_gusts_10m,precipitation",
        "hourly": "temperature_2m,precipitation,precipitation_probability,weather_code,"
                  "wind_speed_10m,wind_gusts_10m,shortwave_radiation",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                 "precipitation_probability_max,wind_gusts_10m_max,shortwave_radiation_sum",
    })
    return parse_forecast(raw)


def parse_forecast(raw):
    hourly = raw["hourly"]
    hours = []
    for i in range(len(hourly["time"]) - 1):
        # Rain, gusts and sunlight are reported for the hour *ending* at each time,
        # so the hour starting at i takes them from i + 1.
        hours.append({
            "time": hourly["time"][i],
            "temperature": hourly["temperature_2m"][i],
            "code": hourly["weather_code"][i],
            "wind": hourly["wind_speed_10m"][i] or 0,
            "rain": hourly["precipitation"][i + 1] or 0,
            "rain_chance": hourly["precipitation_probability"][i + 1] or 0,
            "gust": hourly["wind_gusts_10m"][i + 1] or 0,
            "sun": hourly["shortwave_radiation"][i + 1] or 0,
        })
    daily = raw["daily"]
    days = [{
        "date": daily["time"][i],
        "code": daily["weather_code"][i],
        "high": daily["temperature_2m_max"][i],
        "low": daily["temperature_2m_min"][i],
        "rain": daily["precipitation_sum"][i],
        "rain_chance": daily["precipitation_probability_max"][i],
        "gust": daily["wind_gusts_10m_max"][i],
        "sun_kwh": round((daily["shortwave_radiation_sum"][i] or 0) / 3.6, 1),  # MJ/m2 to kWh/m2
    } for i in range(len(daily["time"]))]
    return {
        "timezone": raw.get("timezone"),
        "utc_offset_s": raw.get("utc_offset_seconds", 0),
        "current": raw["current"],
        "hours": hours,
        "days": days,
    }


def fetch_storms():
    storms = []
    for feature in get_json(STORMS_URL).get("features") or []:
        info = feature.get("properties") or {}
        if info.get("eventtype") != "TC":
            continue
        longitude, latitude = feature["geometry"]["coordinates"][:2]
        storms.append({
            "id": info["eventid"],
            "name": str(info.get("eventname") or "unnamed").split("-")[0].title(),
            "latitude": latitude,
            "longitude": longitude,
            "wind": (info.get("severitydata") or {}).get("severity") or 0,
            "updated": info["todate"],
        })
    return storms


def distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(a))


def direction(lat1, lon1, lat2, lon2):
    """Compass direction of point 2 as seen from point 1."""
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    bearing = math.degrees(math.atan2(
        math.sin(dl) * math.cos(p2),
        math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)))
    names = ("north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest")
    return names[round(bearing / 45) % 8]


def storm_kind(storm):
    if not (storm["latitude"] > 0 and 100 <= storm["longitude"] <= 180):
        return "Tropical cyclone"
    if storm["wind"] >= 118:
        return "Typhoon"
    return "Tropical storm" if storm["wind"] >= 62 else "Tropical depression"


def nearby_storms(storms, latitude, longitude, now_utc=None):
    now_utc = now_utc or datetime.now(timezone.utc)
    result = []
    for storm in storms:
        updated = datetime.fromisoformat(storm["updated"]).replace(tzinfo=timezone.utc)
        away = distance_km(latitude, longitude, storm["latitude"], storm["longitude"])
        if now_utc - updated > STORM_MAX_AGE or away > STORM_WATCH_KM:
            continue
        result.append({
            **storm,
            "kind": storm_kind(storm),
            "distance_km": round(away),
            "direction": direction(latitude, longitude, storm["latitude"], storm["longitude"]),
        })
    return sorted(result, key=lambda s: s["distance_km"])


def local_now(forecast):
    """Current time at the forecast location, without a timezone, like the forecast's own times."""
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=forecast["utc_offset_s"])


def start_of(hour):
    return datetime.fromisoformat(hour["time"])


def upcoming(forecast, now, hours):
    first = now.replace(minute=0, second=0, microsecond=0)
    return [h for h in forecast["hours"] if first <= start_of(h) < first + timedelta(hours=hours)]


def clock(moment):
    return moment.strftime("%I %p").lstrip("0") if not moment.minute else moment.strftime("%I:%M %p").lstrip("0")


def when(moment, now):
    days = (moment.date() - now.date()).days
    day = {0: "today", 1: "tomorrow"}.get(days, moment.strftime("%A"))
    return f"{clock(moment)} {day}"


def is_rain(hour):
    return hour["rain"] >= RAIN_MM and hour["rain_chance"] >= RAIN_CHANCE


def build_alerts(forecast, storms, now):
    """Alerts worth a notification. The key stays the same while the event does, so each is sent once."""
    alerts = []

    def add(kind, level, day, title, message):
        alerts.append({"key": f"{kind}:{level}:{day}", "level": level, "title": title, "message": message})

    source = "PAGASA" if forecast["timezone"] == "Asia/Manila" else "your national weather service"
    for storm in storms:
        level = "danger" if storm["distance_km"] <= STORM_NEAR_KM else "warning"
        add("storm", level, storm["id"], f"{storm['kind']} {storm['name']} nearby",
            f"About {storm['distance_km']} km to the {storm['direction']}, with peak winds up to "
            f"{storm['wind']:.0f} km/h. Follow {source} for official warnings, charge the battery early "
            "and get ready to secure the turbine and panels.")

    ahead = upcoming(forecast, now, 48)
    windy = [h for h in ahead if h["wind"] >= STRONG_WIND or h["gust"] >= STRONG_GUST]
    if windy:
        severe = any(h["wind"] >= DAMAGING_WIND or h["gust"] >= DAMAGING_GUST for h in windy)
        first = start_of(windy[0])
        add("wind", "danger" if severe else "warning", first.date(),
            "Damaging wind expected" if severe else "Strong wind expected",
            f"From about {when(first, now)}, with gusts up to {max(h['gust'] for h in windy):.0f} km/h. "
            "Secure or stop the turbine and check the panel mounts.")

    ahead = ahead[:24]
    heavy = [h for h in ahead if h["rain"] >= HEAVY_RAIN_MM and h["rain_chance"] >= RAIN_CHANCE]
    thunder = [h for h in ahead if h["code"] in THUNDER_CODES and h["rain_chance"] >= RAIN_CHANCE]
    rain = [h for h in ahead[:12] if is_rain(h)]
    if heavy:
        peak = max(h["rain"] for h in heavy)
        first = start_of(heavy[0])
        add("heavy_rain", "danger" if peak >= INTENSE_RAIN_MM else "warning", first.date(), "Heavy rain expected",
            f"From about {when(first, now)}, up to {peak:.0f} mm in an hour. Solar charging will be weak, "
            "so charge before it starts.")
    if thunder:
        first = start_of(thunder[0])
        add("thunder", "warning", first.date(), "Thunderstorm expected",
            f"From about {when(first, now)}. Expect sudden gusts and little solar charging.")
    if rain and not heavy and not thunder:
        first = start_of(rain[0])
        text = "It may be raining now or start within the hour." if first <= now else f"From about {when(first, now)}."
        add("rain", "info", first.date(), "Rain expected", text + " Solar charging will drop while it rains.")
    return alerts


def best_window(hours):
    """The run of hours around the day's peak that keeps at least 70% of its sunlight."""
    if not hours:
        return None
    top = max(range(len(hours)), key=lambda i: hours[i]["sun"])
    peak = hours[top]["sun"]
    if peak < SUN_USEFUL:
        return None
    first = last = top
    while first > 0 and hours[first - 1]["sun"] >= 0.7 * peak:
        first -= 1
    while last < len(hours) - 1 and hours[last + 1]["sun"] >= 0.7 * peak:
        last += 1
    return {"start": start_of(hours[first]), "end": start_of(hours[last]) + timedelta(hours=1), "peak": peak}


def charging_advice(forecast, soc, now):
    today = [h for h in upcoming(forecast, now, 24) if start_of(h).date() == now.date()]
    tomorrow_date = now.date() + timedelta(days=1)
    tomorrow = [h for h in forecast["hours"] if start_of(h).date() == tomorrow_date]
    window = best_window(today)
    next_window = best_window(tomorrow)
    sun_now = today[0]["sun"] if today else 0
    useful = [h for h in today if h["sun"] >= SUN_USEFUL]
    # Rain only affects charging while there would still be sun around it.
    daylight = [h for h in today if h["sun"] > 20]
    rain = next((h for h in daylight if is_rain(h)), None)
    rain_at = start_of(rain) if rain else None

    if soc is not None and soc >= 95:
        level, title = "good", "Battery is nearly full"
        text = "A good time to use power, since there is little room left to store more."
    elif rain_at and rain_at > now and sun_now >= SUN_USEFUL:
        level, title = "act", "Charge now, rain is coming"
        text = f"There is usable sun now, but rain is expected from about {clock(rain_at)}. Save heavy use for later."
    elif window and window["start"] <= now:
        strong = sun_now >= SUN_GOOD
        level, title = "good", "Good time to charge" if strong else "Some sun now"
        text = f"The best sun left today lasts until about {clock(window['end'])}."
        if not strong:
            level, text = "wait", text + " Charging will be slower than on a clear day."
    elif window:
        level, title = "wait", f"Best charging {clock(window['start'])} to {clock(window['end'])}"
        text = "Sunlight is strongest then. Run heavy loads in that window if you can."
        if rain_at and rain_at >= window["start"]:
            text += f" Rain is possible from about {clock(rain_at)}."
    elif useful or daylight:
        level, title = "low", "Weak sun for the rest of today"
        text = "Expect little solar charging, so go easy on the battery."
    else:
        level, title, text = "wait", "No more sun today", "Solar charging resumes tomorrow."

    chance = max((h["rain_chance"] for h in daylight), default=0)
    if not rain and chance >= 30:
        text += f" There is up to a {chance:.0f}% chance of rain before sunset."
    if soc is not None and soc <= 25:
        text += " The battery is low, so avoid heavy use until it recovers."

    if next_window:
        tomorrow_text = f"Tomorrow's best sun: {clock(next_window['start'])} to {clock(next_window['end'])}."
        days = {d["date"]: d["sun_kwh"] for d in forecast["days"]}
        sun_today, sun_tomorrow = days.get(now.date().isoformat()), days.get(tomorrow_date.isoformat())
        if sun_today and sun_tomorrow is not None and sun_tomorrow < 0.6 * sun_today:
            tomorrow_text += " It will be much weaker than today, so save power."
    else:
        tomorrow_text = "Tomorrow looks poor for solar charging, so save power."
    return {"level": level, "title": title, "text": text, "tomorrow": tomorrow_text}


def summary(forecast, now):
    """What the dashboard shows."""
    hours = [{**h, **condition(h["code"], night=not h["sun"]), "label": "Now" if i == 0 else clock(start_of(h))}
             for i, h in enumerate(upcoming(forecast, now, 24))]
    days = [{**d, **condition(d["code"]),
             "label": "Today" if d["date"] == now.date().isoformat() else datetime.fromisoformat(d["date"]).strftime("%a")}
            for d in forecast["days"] if d["date"] >= now.date().isoformat()][:5]
    current = forecast["current"]
    return {
        "current": {
            "temperature": current["temperature_2m"], "wind": current["wind_speed_10m"],
            "gust": current["wind_gusts_10m"], **condition(current["weather_code"], night=bool(hours) and not hours[0]["sun"]),
        },
        "hours": hours,
        "days": days,
    }
