"""Garmin Connect sync: activities, per-activity heart rate zones, daily summaries.

Garmin has no public API for personal accounts, so this uses the unofficial
`garminconnect` library. Its field names can change without notice, so every
read is defensive (`.get()` with a fallback), never a bare index.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any

from .model import GARMIN_ZONE_COUNT, GarminActivity, GarminDay, GarminFitness
from .settings import secret

logger = logging.getLogger(__name__)

# Short on purpose: a synced day doesn't change, and each day costs four calls.
# The merge keeps older days, up to GARMIN_RETENTION_DAYS.
GARMIN_SYNC_DAYS = 7

GARMIN_RETENTION_DAYS = 90

ZONE_FLOORS = (0.50, 0.60, 0.70, 0.80, 0.90)

# A ceiling, not a target: asked for fewer, Garmin thins the samples out.
HR_SAMPLES = 100_000

# A gap between samples longer than this is a pause, not time in a zone.
HR_SAMPLE_MAX_GAP_SECONDS = 30


def sync_garmin(
    today: date | None = None, days: int | None = None
) -> tuple[list[GarminActivity], list[GarminDay], list[GarminFitness], str]:
    """Fetch the trailing `days` (default `GARMIN_SYNC_DAYS`) of activities and daily summaries.

    Also returns the profile's birth date, or "". Auth failures propagate, so
    the scheduled job fails rather than reporting an empty sync. A wider `days`
    is for a one-off backfill of a field added after records were stored.
    """
    today = today or datetime.now(UTC).date()
    start = today - timedelta(days=days if days is not None else GARMIN_SYNC_DAYS)
    span_days = (today - start).days

    client = _client()

    days_out: list[GarminDay] = []
    for offset in range(span_days + 1):
        days_out.append(_day(client, (start + timedelta(days=offset)).isoformat()))

    # Days first: each activity's zones need that day's resting heart rate.
    resting_by_date = {d.date: d.resting_hr for d in days_out if d.resting_hr}
    max_hr = _max_hr(client)

    raw_activities = client.get_activities_by_date(start.isoformat(), today.isoformat())
    activities = [
        _activity(a, client, max_hr, resting_by_date) for a in raw_activities if isinstance(a, dict)
    ]

    fitness_today = _fitness(client, today.isoformat())
    fitness = [fitness_today] if fitness_today else []

    return activities, days_out, fitness, _birth_date(client)


def _birth_date(client: Any) -> str:
    """The birth date on the Garmin Connect profile, as YYYY-MM-DD, or "" on a failure."""
    try:
        profile = client.get_user_profile() or {}
        raw = str((profile.get("userData") or {}).get("birthDate") or "")[:10]
        return date.fromisoformat(raw).isoformat() if raw else ""
    except Exception:
        logger.warning("could not fetch the birth date from the Garmin profile", exc_info=True)
        return ""


def _client() -> Any:
    """A logged-in Garmin client, reusing and saving back a cached session.

    Logging in with a password every run invites MFA challenges and rate limits.
    """
    from garminconnect import Garmin

    from . import store

    client = Garmin(secret("GARMIN-EMAIL"), secret("GARMIN-PASSWORD"))
    client.login(tokenstore=store.load_garmin_session())
    store.save_garmin_session(client.client.dumps())
    return client


def _activity(
    payload: dict[str, Any], client: Any, max_hr: int, resting_by_date: dict[str, int]
) -> GarminActivity:
    activity_id = str(payload.get("activityId", ""))
    activity_type = payload.get("activityType") or {}
    activity_date = str(payload.get("startTimeLocal", ""))[:10]
    hrr = hrr_boundaries(max_hr, _resting(activity_date, resting_by_date))
    return GarminActivity(
        id=activity_id,
        date=activity_date,
        activity_type=str(activity_type.get("typeKey", "")),
        duration_seconds=int(payload.get("duration") or 0),
        avg_hr=int(payload.get("averageHR") or 0),
        max_hr=int(payload.get("maxHR") or 0),
        distance_meters=int(payload.get("distance") or 0),
        **_zones(activity_id, client, hrr, max_boundaries(max_hr)),
    )


def _max_hr(client: Any) -> int:
    """Max heart rate from Garmin Connect's zone settings, or 0 (no zones this sync)."""
    try:
        zone_settings = client.get_heart_rate_zones()
    except Exception:
        logger.warning("could not fetch heart rate zone settings", exc_info=True)
        return 0
    for entry in zone_settings if isinstance(zone_settings, list) else ():
        if isinstance(entry, dict) and entry.get("sport") == "DEFAULT":
            return int(entry.get("maxHeartRateUsed") or 0)
    return 0


def _resting(activity_date: str, resting_by_date: dict[str, int]) -> int:
    """That day's resting heart rate, else the window's average, else 0.

    Today's is often missing: Garmin settles it later in the day.
    """
    if resting_by_date.get(activity_date):
        return resting_by_date[activity_date]
    if not resting_by_date:
        return 0
    return round(sum(resting_by_date.values()) / len(resting_by_date))


def hrr_boundaries(max_hr: int, resting_hr: int) -> tuple[int, ...]:
    """The bpm each zone starts at by heart rate reserve (Karvonen), or `()`."""
    if not max_hr or not resting_hr or max_hr <= resting_hr:
        return ()
    return tuple(int(resting_hr + f * (max_hr - resting_hr) + 0.5) for f in ZONE_FLOORS)


def max_boundaries(max_hr: int) -> tuple[int, ...]:
    """The bpm each zone starts at as a share of max heart rate, or `()`."""
    if not max_hr:
        return ()
    return tuple(int(f * max_hr + 0.5) for f in ZONE_FLOORS)


def _zones(
    activity_id: str, client: Any, hrr: tuple[int, ...], of_max: tuple[int, ...]
) -> dict[str, tuple[int, ...]]:
    """Time in each zone, counted from the activity's heart rate samples,
    against both the HRR and the % of max boundaries.

    Not Garmin's `secsInZone`: the watch buckets those against whatever zones
    it had at the time, which has disagreed with Garmin Connect's.
    """
    empty: dict[str, tuple[int, ...]] = {
        "zone_seconds": (),
        "zone_low_bpm": (),
        "max_zone_seconds": (),
        "max_zone_low_bpm": (),
    }
    if not activity_id or not (hrr or of_max):
        return empty
    try:
        details = client.get_activity_details(activity_id, maxchart=HR_SAMPLES, maxpoly=0)
    except Exception:
        logger.warning("could not fetch heart rate for activity %s", activity_id, exc_info=True)
        return empty

    samples = _heart_rate(details)
    hrr_seconds = _count(samples, hrr)
    max_seconds = _count(samples, of_max)
    return {
        "zone_seconds": hrr_seconds,
        "zone_low_bpm": hrr if hrr_seconds else (),
        "max_zone_seconds": max_seconds,
        "max_zone_low_bpm": of_max if max_seconds else (),
    }


def _heart_rate(details: Any) -> list[tuple[float, Any]]:
    """(timestamp in ms, bpm or None) per sample of an activity details response."""
    details = details if isinstance(details, dict) else {}
    index = {
        m.get("key"): m.get("metricsIndex")
        for m in details.get("metricDescriptors") or ()
        if isinstance(m, dict)
    }
    at, hr = index.get("directTimestamp"), index.get("directHeartRate")
    if not isinstance(at, int) or not isinstance(hr, int):
        return []
    return [
        (metrics[at], metrics[hr])
        for row in details.get("activityDetailMetrics") or ()
        if isinstance(row, dict)
        and isinstance(metrics := row.get("metrics"), list)
        and len(metrics) > max(at, hr)
        and metrics[at] is not None
    ]


def _count(samples: list[tuple[float, Any]], boundaries: tuple[int, ...]) -> tuple[int, ...]:
    """Seconds in each zone, each sample weighted by the gap to the next, or `()`."""
    if len(boundaries) != GARMIN_ZONE_COUNT:
        return ()
    seconds = [0.0] * GARMIN_ZONE_COUNT
    for (when, bpm), (after, _bpm) in pairwise(samples):
        gap = (after - when) / 1000
        if not bpm or not 0 < gap <= HR_SAMPLE_MAX_GAP_SECONDS:
            continue
        zone = sum(1 for low in boundaries if bpm >= low) - 1
        if zone >= 0:
            seconds[zone] += gap
    return tuple(round(s) for s in seconds) if any(seconds) else ()


def _day(client: Any, cdate: str) -> GarminDay:
    """One day's Garmin readings, tolerating any one fetch failing on its own."""
    steps = 0
    steps_goal = 0
    resting_hr = 0
    max_hr = 0
    body_battery_high = 0
    body_battery_low = 0
    intensity_minutes = 0
    try:
        summary = client.get_user_summary(cdate)
        steps = int(summary.get("totalSteps") or 0)
        steps_goal = int(summary.get("dailyStepGoal") or 0)
        resting_hr = int(summary.get("restingHeartRate") or 0)
        max_hr = int(summary.get("maxHeartRate") or 0)
        # Vigorous minutes count double, as Garmin's own weekly goal counts them.
        body_battery_high = int(summary.get("bodyBatteryHighestValue") or 0)
        body_battery_low = int(summary.get("bodyBatteryLowestValue") or 0)
        intensity_minutes = int(summary.get("moderateIntensityMinutes") or 0) + 2 * int(
            summary.get("vigorousIntensityMinutes") or 0
        )
    except Exception:
        logger.warning("could not fetch daily summary for %s", cdate, exc_info=True)

    sleep_seconds = 0
    sleep_score = 0
    try:
        sleep = client.get_sleep_data(cdate)
        daily_sleep = (sleep or {}).get("dailySleepDTO") or {}
        sleep_seconds = int(daily_sleep.get("sleepTimeSeconds") or 0)
        overall_score = (daily_sleep.get("sleepScores") or {}).get("overall") or {}
        sleep_score = int(overall_score.get("value") or 0)
    except Exception:
        logger.warning("could not fetch sleep data for %s", cdate, exc_info=True)

    hrv_ms = 0
    hrv_status = ""
    try:
        hrv = client.get_hrv_data(cdate)
        hrv_summary = (hrv or {}).get("hrvSummary") or {}
        hrv_ms = int(hrv_summary.get("lastNightAvg") or 0)
        hrv_status = str(hrv_summary.get("status") or "")
    except Exception:
        logger.warning("could not fetch HRV data for %s", cdate, exc_info=True)

    stress_avg = 0
    try:
        stress = client.get_stress_data(cdate)
        # Garmin uses -1/-2 for "not enough data", so negatives are clamped to 0.
        stress_avg = max(0, int((stress or {}).get("avgStressLevel") or 0))
    except Exception:
        logger.warning("could not fetch stress data for %s", cdate, exc_info=True)

    training_readiness = 0
    training_readiness_level = ""
    try:
        # One snapshot per update; the latest is the day's reading.
        snapshots = [r for r in client.get_training_readiness(cdate) or [] if isinstance(r, dict)]
        if snapshots:
            latest = max(snapshots, key=lambda r: str(r.get("timestamp") or ""))
            training_readiness = int(latest.get("score") or 0)
            training_readiness_level = str(latest.get("level") or "")
    except Exception:
        logger.warning("could not fetch training readiness for %s", cdate, exc_info=True)

    weight_grams = 0
    try:
        weigh_ins = (client.get_daily_weigh_ins(cdate) or {}).get("dateWeightList") or []
        weights = [int(w.get("weight") or 0) for w in weigh_ins if isinstance(w, dict)]
        weight_grams = next((w for w in reversed(weights) if w), 0)
    except Exception:
        logger.warning("could not fetch weigh-ins for %s", cdate, exc_info=True)

    return GarminDay(
        date=cdate,
        steps=steps,
        resting_hr=resting_hr,
        sleep_seconds=sleep_seconds,
        hrv_ms=hrv_ms,
        hrv_status=hrv_status,
        sleep_score=sleep_score,
        stress_avg=stress_avg,
        steps_goal=steps_goal,
        body_battery_high=body_battery_high,
        body_battery_low=body_battery_low,
        intensity_minutes=intensity_minutes,
        training_readiness=training_readiness,
        training_readiness_level=training_readiness_level,
        weight_grams=weight_grams,
        max_hr=max_hr,
    )


def _fitness(client: Any, cdate: str) -> GarminFitness | None:
    """VO2max and lactate threshold as Garmin reports them now, stamped with `cdate`.

    Neither endpoint answers for a past date, so this runs once per sync and
    the trend builds from daily syncs. None when neither reading came back.
    """
    vo2max = 0.0
    acute_load = 0
    chronic_load = 0
    try:
        training_status = client.get_training_status(cdate) or {}
        latest = training_status.get("mostRecentVO2Max") or {}
        generic = latest.get("generic") or {}
        vo2max = float(generic.get("vo2MaxPreciseValue") or generic.get("vo2MaxValue") or 0)
        acute_load, chronic_load = _training_load(training_status)
    except Exception:
        logger.warning("could not fetch training status for %s", cdate, exc_info=True)

    lactate_threshold_bpm = 0
    lactate_threshold_pace_seconds_per_km = 0
    try:
        lactate_threshold = client.get_lactate_threshold()
        speed_and_heart_rate = (lactate_threshold or {}).get("speed_and_heart_rate") or {}
        lactate_threshold_bpm = int(speed_and_heart_rate.get("heartRate") or 0)
        # This endpoint's `speed` is a tenth of true m/s, a known Garmin quirk.
        speed_ms = (speed_and_heart_rate.get("speed") or 0) * 10
        if speed_ms:
            lactate_threshold_pace_seconds_per_km = round(1000 / speed_ms)
    except Exception:
        logger.warning("could not fetch lactate threshold for %s", cdate, exc_info=True)

    if not vo2max and not lactate_threshold_bpm and not acute_load:
        return None
    return GarminFitness(
        date=cdate,
        vo2max=vo2max,
        lactate_threshold_bpm=lactate_threshold_bpm,
        lactate_threshold_pace_seconds_per_km=lactate_threshold_pace_seconds_per_km,
        acute_load=acute_load,
        chronic_load=chronic_load,
    )


def _training_load(training_status: dict[str, Any]) -> tuple[int, int]:
    """Acute (7-day) and chronic (28-day) load, from the primary device if it has one."""
    by_device = (training_status.get("mostRecentTrainingStatus") or {}).get(
        "latestTrainingStatusData"
    ) or {}
    devices = [
        d for d in by_device.values() if isinstance(d, dict) and d.get("acuteTrainingLoadDTO")
    ]
    if not devices:
        return 0, 0
    device = next((d for d in devices if d.get("primaryTrainingDevice")), devices[0])
    load = device["acuteTrainingLoadDTO"]
    return (
        round(load.get("dailyTrainingLoadAcute") or 0),
        round(load.get("dailyTrainingLoadChronic") or 0),
    )
