"""AeroGen ADS1115 diagnostic. Run on the Pi from the project folder:
    venv/bin/python ads_check.py

Shows which ADS1115 chips answer on I2C and the raw voltage on every pin,
so you can see where each sensor is actually wired and what it outputs.
Stop the dashboard (app.py) first so both don't use the I2C bus at once.
"""
import json
import os
import time

import board
import busio
import adafruit_ads1x15.ads1115 as ADS
from adafruit_ads1x15.analog_in import AnalogIn

SENSITIVITY_V_PER_A = 0.066  # ACS712 30A = 66 mV/A
_settings_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aerogen_settings.json")
try:
    _saved = json.load(open(_settings_path))
except Exception:
    _saved = {}
# Per-pin zero (V at 0 A) from Settings; other pins use 2.50 V.
ZERO = {(0x48, 0): float(_saved.get("solar_zero_v", 2.5)), (0x49, 1): float(_saved.get("turbine_zero_v", 2.5))}
EXPECTED = {
    0x48: {0: "solar current (ACS712)", 2: "battery voltage divider"},
    0x49: {1: "turbine current (ACS712)"},
}

i2c = busio.I2C(board.SCL, board.SDA)

while not i2c.try_lock():
    pass
try:
    found = i2c.scan()
finally:
    i2c.unlock()

print("I2C devices found:", [hex(a) for a in found] or "none")
for addr in (0x48, 0x49):
    print(f"  {hex(addr)}: {'OK' if addr in found else 'NOT FOUND'}")
print()

chips = {}
for addr in (0x48, 0x49):
    if addr in found:
        ads = ADS.ADS1115(i2c, address=addr)
        ads.gain = 1  # +/-4.096 V, same as the app
        chips[addr] = ads

if not chips:
    raise SystemExit("No ADS1115 found. Check SDA/SCL wiring and that I2C is enabled.")

print("Reading every pin 10 times (volts). 'as A' = what the app would show if it were a current pin.")
print("ACS712 with no current sits near 2.5 V (its saved zero); each 1 A moves it 0.066 V.\n")

for n in range(10):
    for addr, ads in chips.items():
        parts = []
        for pin in range(4):
            v = AnalogIn(ads, pin).voltage
            amps = (v - ZERO.get((addr, pin), 2.5)) / SENSITIVITY_V_PER_A
            label = EXPECTED[addr].get(pin, "unused")
            parts.append(f"A{pin} {v:6.3f} V ({amps:+6.2f} A) [{label}]")
        print(f"{hex(addr)}  " + "  |  ".join(parts))
    print()
    time.sleep(1)

print("How to read this:")
print(" - 0x49 NOT FOUND: ADS #2's ADDR pin must be wired to VDD (3.3 V). Tied to GND it clashes with ADS #1 at 0x48.")
print(" - 0x49 A1 near 0 V: the ACS712 signal (OUT) wire isn't on A1, or the ACS712 has no power/ground.")
print(" - Another pin near 2.5 V instead of A1: the sensor is on that pin, move the wire to A1.")
print(" - A1 near 2.5 V but barely moves with the turbine spinning: the current is below about 0.05 A,")
print("   which the app shows as 0.00 A. A 30 A ACS712 is too coarse for very small currents.")
print(" - Current pin steady but not near 0 A with nothing flowing: use 'Measure zero now' in Settings.")
