"""Daily Panchang from api.navamsha.in (FR-59/60, SWR-02), fetched ahead by a background loop (main.py lifespan).
Self-check, no network or DB: python -m cityadmin.panchang.fetch"""
import asyncio
import logging
import threading
from datetime import date, datetime, timedelta
from math import acos, cos, degrees, pi, radians, sin, tan

import httpx
from sqlalchemy import select, text

from cityadmin.panchang import curd
from cityadmin.panchang.model import PanchangDay
from core.config import settings
from core.database import SessionLocal, engine
from superadmin.audit_log.curd import IST

URL = "https://api.navamsha.in/api/v1/panchang/full"
LAT, LON = 23.0225, 72.5714  # Ahmedabad: the one reference location (ASM-05, OQ-04)
DAYS_BEHIND, DAYS_AHEAD = 30, 30  # the window kept filled; the app's prev/next arrows browse it (FR-64)
EVERY = 30 * 60  # seconds between runs; only missing days cost API credits
LOCK_KEY = 7_260_001  # pg advisory lock: one API process runs the loop at a time
RETRY_WAITS = (2, 4, 8)  # SWR-02: timeout 10 s, 3 retries with back-off
stop = threading.Event()
log = logging.getLogger(__name__)

TITHIS = ["Pratipada", "Dwitiya", "Tritiya", "Chaturthi", "Panchami", "Shashthi", "Saptami", "Ashtami", "Navami",
          "Dashami", "Ekadashi", "Dwadashi", "Trayodashi", "Chaturdashi"]
NAKSHATRAS = ["Ashwini", "Bharani", "Krittika", "Rohini", "Mrigashira", "Ardra", "Punarvasu", "Pushya", "Ashlesha",
              "Magha", "Purva Phalguni", "Uttara Phalguni", "Hasta", "Chitra", "Swati", "Vishakha", "Anuradha",
              "Jyeshtha", "Mula", "Purva Ashadha", "Uttara Ashadha", "Shravana", "Dhanishta", "Shatabhisha",
              "Purva Bhadrapada", "Uttara Bhadrapada", "Revati"]
YOGAS = ["Vishkambha", "Priti", "Ayushman", "Saubhagya", "Shobhana", "Atiganda", "Sukarma", "Dhriti", "Shula", "Ganda",
         "Vriddhi", "Dhruva", "Vyaghata", "Harshana", "Vajra", "Siddhi", "Vyatipata", "Variyan", "Parigha", "Shiva",
         "Siddha", "Sadhya", "Shubha", "Shukla", "Brahma", "Indra", "Vaidhriti"]


def tithi_name(n: int) -> str:
    """1-15 Shukla paksha (15 Purnima), 16-30 Krishna (30 Amavasya). Our spellings, which the app translates."""
    if n in (15, 30):
        return "Purnima" if n == 15 else "Amavasya"
    return f"Shukla {TITHIS[n - 1]}" if n < 15 else f"Krishna {TITHIS[n - 16]}"


def sunrise(d: date) -> datetime:
    """Sunrise at LAT/LON in IST (NOAA approximation). ponytail: within a few minutes; a tithi ending in those
    minutes can come out a day off; the admin corrects it by hand (FR-62), or swap in an ephemeris library."""
    g = 2 * pi / 365 * (d.timetuple().tm_yday - 1)
    eqtime = 229.18 * (0.000075 + 0.001868 * cos(g) - 0.032077 * sin(g) - 0.014615 * cos(2 * g) - 0.040849 * sin(2 * g))
    decl = (0.006918 - 0.399912 * cos(g) + 0.070257 * sin(g) - 0.006758 * cos(2 * g) + 0.000907 * sin(2 * g)
            - 0.002697 * cos(3 * g) + 0.00148 * sin(3 * g))
    lat = radians(LAT)
    ha = degrees(acos(cos(radians(90.833)) / (cos(lat) * cos(decl)) - tan(lat) * tan(decl)))
    minutes = 720 - 4 * (LON + ha) - eqtime + 330  # UTC minutes after midnight, then +5:30
    return datetime(d.year, d.month, d.day) + timedelta(minutes=round(minutes))


def _post(body: dict, retries=RETRY_WAITS) -> dict:
    for wait in (*retries, None):
        try:
            r = httpx.post(URL, json=body, headers={"X-API-Key": settings.panchang_api_key}, timeout=10)
            r.raise_for_status()
            return r.json()["output"]
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            if wait is None or stop.wait(wait):
                raise RuntimeError(f"panchang/full: {exc}") from exc


def fetch(d: date, retries=RETRY_WAITS) -> dict:
    """The Tithi, Nakshatra and Yoga prevailing at sunrise on d: one call, 2 credits."""
    t = sunrise(d)
    out = _post({"year": t.year, "month": t.month, "date": t.day, "hours": t.hour, "minutes": t.minute, "seconds": 0,
                 "latitude": LAT, "longitude": LON, "timezone": 5.5, "ayanamsha": "lahiri"}, retries)
    # tithi.number 1-30 and yoga.number 1-27; nakshatra.index is 0-based
    return {"tithi": tithi_name(int(out["tithi"]["number"])), "nakshatra": NAKSHATRAS[int(out["nakshatra"]["index"])],
            "yoga": YOGAS[int(out["yoga"]["number"]) - 1]}


def missing_days(have: set[date], today: date) -> list[date]:
    """Today and the coming days first (members need them by 05:00), then the past."""
    window = [today + timedelta(days=i) for i in range(-DAYS_BEHIND, DAYS_AHEAD + 1)]
    return sorted((d for d in window if d not in have), key=lambda d: (d < today, abs((d - today).days)))


def run_once(today: date) -> None:
    with engine.connect() as lock:
        if not lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            return  # another API process is on it
        try:
            with SessionLocal() as db:
                have = set(db.scalars(select(PanchangDay.panchang_date).where(
                    PanchangDay.location_code == curd.LOCATION,
                    PanchangDay.panchang_date.between(today - timedelta(days=DAYS_BEHIND),
                                                      today + timedelta(days=DAYS_AHEAD)))))
                for d in missing_days(have, today):
                    if stop.is_set():
                        return
                    try:
                        values = fetch(d)
                    except (RuntimeError, IndexError, ValueError) as exc:
                        # stop for this run: no credits burnt on an outage. From 04:00 the dashboard shows ERR_API_PN.
                        log.warning("Panchang fetch for %s failed: %s", d, exc)
                        return
                    curd.store_api(db, d, values)
                    stop.wait(1.1)
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})
            lock.commit()


async def loop() -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(run_once, datetime.now(IST).date())
        except Exception:
            log.exception("Panchang fetch run failed")
        await asyncio.sleep(EVERY)


if __name__ == "__main__":
    assert [tithi_name(n) for n in (1, 11, 15, 16, 26, 29, 30)] == [
        "Shukla Pratipada", "Shukla Ekadashi", "Purnima", "Krishna Pratipada", "Krishna Ekadashi",
        "Krishna Chaturdashi", "Amavasya"]
    assert len(NAKSHATRAS) == len(YOGAS) == 27 and all(len(tithi_name(n)) <= 40 for n in range(1, 31))
    # Ahmedabad sunrise: ~07:10 in early December, ~06:00 in mid June
    assert datetime(2026, 12, 4, 7) <= sunrise(date(2026, 12, 4)) <= datetime(2026, 12, 4, 7, 20), sunrise(date(2026, 12, 4))
    assert datetime(2026, 6, 15, 5, 50) <= sunrise(date(2026, 6, 15)) <= datetime(2026, 6, 15, 6, 10)
    t = date(2026, 12, 4)
    assert missing_days({t}, t)[:2] == [t + timedelta(days=1), t + timedelta(days=2)]
    assert missing_days(set(), t)[0] == t and missing_days(set(), t)[-1] == t - timedelta(days=DAYS_BEHIND)

    # the response as the API sent it for 2026-12-04 07:10 IST (trimmed)
    reply = {"tithi": {"number": 26, "name": "Ekadashi", "paksha": "Krishna"},
             "nakshatra": {"index": 12, "name": "Hasta", "pada": 4}, "yoga": {"number": 3, "name": "Ayushman"}}
    req = httpx.Request("POST", URL)
    httpx.post = lambda url, json, headers, timeout: httpx.Response(
        200, json={"statusCode": 200, "output": reply}, request=req)
    stop.wait = lambda s=None: False  # no real sleeps
    assert fetch(t) == {"tithi": "Krishna Ekadashi", "nakshatra": "Hasta", "yoga": "Ayushman"}
    httpx.post = lambda url, json, headers, timeout: httpx.Response(429, text="slow down", request=req)
    try:
        fetch(t)
        raise AssertionError("a 429 must fail the fetch")
    except RuntimeError:
        pass
    print("ok")
