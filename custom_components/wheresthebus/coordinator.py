"""Data coordinators for the WheresTheBus integration."""
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .aboard import travelled_with_the_bus
from .api import WheresTheBusApi, WheresTheBusAuthError, WheresTheBusError
from .backfill import async_position_history, tracker_entity_id
from .const import (
    ABOARD_MOVED_KM,
    ABOARD_MOVED_MILES,
    ABOARD_TOGETHER_KM,
    ABOARD_TOGETHER_MILES,
    ANCHOR_LADDER_KM,
    ANCHOR_LADDER_MILES,
    APPROACH_LEAD_MINUTES,
    ARRIVAL_HISTORY_LIMIT,
    ARRIVAL_HYSTERESIS_FLOOR_SECONDS,
    ARRIVAL_HYSTERESIS_SECONDS,
    ARRIVAL_SCHEMA,
    ARRIVAL_STORAGE_KEY,
    ARRIVAL_STORAGE_VERSION,
    ARRIVAL_THRESHOLD_KM,
    ARRIVAL_THRESHOLD_MILES,
    BACKFILL_DAYS,
    BASIS_APPROACH,
    BASIS_HISTORICAL,
    BASIS_ROUTE,
    CONF_RIDER_TRACKER,
    COORD_PRECISION,
    CROSSING_MARGIN,
    DAYS_AHEAD,
    DOMAIN,
    GPS_FIX_HYSTERESIS,
    LOCATE_INTERVAL_MINUTES,
    MIN_ROUTE_SAMPLES,
    OUTLIER_FLOOR_MINUTES,
    OUTLIER_MAD_MULTIPLIER,
    RECEDE_HYSTERESIS,
    ROUTE_BAND_FLOOR_SECONDS,
    ROUTE_MATCH_RADIUS_KM,
    ROUTE_MATCH_RADIUS_MILES,
    RUN_AM,
    RUN_PM,
    RUN_WINDOW_MINUTES,
    SCAN_DROPOFF,
    SCAN_HISTORY_LIMIT,
    SCAN_PICKUP,
    SCHOOL_WEEK,
    SOURCE_LEARNED,
    SOURCE_SCHEDULED,
    STATUS_CURRENT,
    STATUS_INACTIVE,
    STATUS_STALE,
    STORAGE_KEY,
    STORAGE_VERSION,
    TRACK_SAMPLE_LIMIT,
)
from .journey import Journey, approach_is_open, journey_stage
from .route import haversine_miles, heading_of, nearest_remaining

_LOGGER = logging.getLogger(__name__)

_NON_ALNUM = re.compile(r"[^a-z0-9]+")

# The API reports distance in the account's own units; a haversine gives miles.
_MILES_TO_KM = 1.609344

# Local hour that separates the morning run from the afternoon run.
_NOON = 12
_MAX_MINUTE = 59

# Where the scan store keeps school names, beside the per-rider scan lists.
_SCHOOLS_KEY = "schools"

# "7:56 A.M." / "5:48 PM" — the punctuation varies between districts.
_STOP_TIME_PATTERN = re.compile(
    r"(?P<hour>\d{1,2})\s*:\s*(?P<minute>\d{2})\s*(?P<meridiem>[ap])", re.IGNORECASE
)


def parse_stop_time(value: str | None) -> time | None:
    """Parse a scheduled stop time such as ``7:56 A.M.`` into a local time."""
    if not value or not (match := _STOP_TIME_PATTERN.search(value)):
        return None

    hour = int(match.group("hour")) % 12
    if match.group("meridiem").lower() == "p":
        hour += 12
    minute = int(match.group("minute"))
    if minute > _MAX_MINUTE:
        return None
    return time(hour=hour, minute=minute)


@dataclass(slots=True)
class ArrivalPrediction:
    """A predicted arrival of the bus at a rider's stop."""

    run: str
    arrival: datetime
    source: str
    basis: str
    samples: int
    spread: int | None
    outliers: int
    scheduled: time
    # Set only while the estimate hangs on a live rung crossing: which rung,
    # and how many past journeys its typical leg was taken from. A clock
    # median leaves both None, which is what tells the two apart from outside.
    anchored_at: float | None = None
    anchor_samples: int | None = None
    # How many past journeys were far enough out to speak to today's distance.
    route_samples: int | None = None
    # The earliest and latest this arrival has been, judged the same way as
    # the estimate itself. Not a statistical interval — the observed range,
    # which is the honest thing to show off a handful of journeys. It narrows
    # on its own as the bus closes in, because what is left to vary is the
    # part of the journey still to run.
    earliest: datetime | None = None
    latest: datetime | None = None
    # Where the run's window was centred — the learned arrival once there is
    # one, otherwise the timetable. Exposed because a window centred on a
    # timetable that is twenty minutes out is the failure it hides behind.
    centre: time | None = None


# A rider's run on a given day: what every per-run cache here is keyed by.
type _RunKey = tuple[int, str, date]


def _run_of(moment: datetime) -> str:
    """Return which of the day's two runs a local instant belongs to."""
    return RUN_AM if dt_util.as_local(moment).hour < _NOON else RUN_PM


def _is_today_pm(scan: ScanEvent | None) -> bool:
    """Return whether a scan is this afternoon's, rather than this morning's."""
    if scan is None:
        return False
    when = dt_util.as_local(scan.timestamp)
    return (
        when.date() == dt_util.as_local(dt_util.utcnow()).date()
        and _run_of(when) == RUN_PM
    )


@dataclass(slots=True)
class RunArrival:
    """One observed arrival of the bus at a rider's stop."""

    run: str
    arrival: datetime
    closest: float
    # A replacement vehicle keeps its own time. Recorded so the arrival stays
    # visible, but held out of what the estimate learns from.
    substitute: bool = False
    # Seconds from crossing each anchor rung to reaching the stop, keyed by
    # rung index. Empty for arrivals recorded before this was tracked, or
    # where the bus was already inside every rung when the window opened.
    legs: dict[int, int] = field(default_factory=dict)
    # Where the bus was: (seconds before arrival, latitude, longitude),
    # oldest first. Positions rather than distances, because a school run is
    # a route rather than an approach — the bus drives away from the stop
    # constantly, serving other children and turning round, and only its
    # position distinguishes that from a setback.
    track: list[tuple[int, float, float]] = field(default_factory=list)
    # How often the bus crossed a rung and then fell back outside it. A run
    # with several of these was weaving through nearby stops, and its legs are
    # correspondingly less representative.
    recedes: int = 0
    # Samples during the approach where the GPS fix was not current, so the
    # distances behind them were extrapolated rather than observed.
    stale: int = 0
    # When the rider boarded for this run, where a scan recorded it. Kept so
    # the question "does leaving school late mean arriving home late" can be
    # answered from the record rather than reconstructed from two sensors and
    # three recorder queries every time somebody wonders.
    boarded: datetime | None = None
    # Whether the recorder has been asked for this arrival's positions. Set by
    # the backfill on every record it considered, including the ones it found
    # nothing for, so "has the history been read" is answered per arrival
    # rather than by one claim covering the whole store. See
    # async_backfill_arrivals for why that distinction is load-bearing.
    replayed: bool = False


def _run_centre(
    scheduled: time | None, reference: datetime, learned: time | None = None
) -> datetime | None:
    """Return the local instant a run is expected to arrive.

    ``learned`` is the median of arrivals actually observed, and it wins over
    the timetable whenever there is one: the published time can be twenty
    minutes out, and everything downstream is positioned relative to this.
    """
    centre = learned or scheduled
    if centre is None:
        return None
    return dt_util.as_local(reference).replace(
        hour=centre.hour, minute=centre.minute, second=0, microsecond=0
    )


def run_window(
    scheduled: time | None, reference: datetime, learned: time | None = None
) -> tuple[datetime, datetime] | None:
    """Return the local window in which a run's arrival is believed genuine."""
    centre = _run_centre(scheduled, reference, learned)
    if centre is None:
        return None
    span = timedelta(minutes=RUN_WINDOW_MINUTES)
    return centre - span, centre + span


def approach_window(
    scheduled: time | None, reference: datetime, learned: time | None = None
) -> tuple[datetime, datetime] | None:
    """Return the window in which the run's approach is worth watching.

    Opens earlier than the arrival window so the outer rungs are seen at all,
    and closes with it: a bus still out at three miles half an hour after it
    should have arrived is on some other errand.
    """
    centre = _run_centre(scheduled, reference, learned)
    if centre is None:
        return None
    return (
        centre - timedelta(minutes=APPROACH_LEAD_MINUTES),
        centre + timedelta(minutes=RUN_WINDOW_MINUTES),
    )


# "3 min. ago", "12 mins ago" — the number is the age of the GPS fix.
_AGE_PATTERN = re.compile(r"(\d+)\s*min")


def parse_bus_status(sts_msg: str | None) -> tuple[str | None, int | None]:
    """Split the API's status string into a bounded state and a GPS age.

    ``stsMsg`` is written for humans and changes every minute while a bus is
    running ("current" -> "1 min. ago" -> ... -> "inactive"), which makes it
    useless as an entity state.  It is split into a status with three possible
    values and the age of the GPS fix in minutes.

    Returns ``(None, None)`` for anything unrecognised so a vocabulary the API
    adds later shows as unknown rather than breaking the enum sensor; the raw
    string is kept as an attribute either way.
    """
    if not sts_msg or not (text := sts_msg.strip()):
        return None, None

    lowered = text.lower()
    if lowered.startswith(STATUS_CURRENT):
        return STATUS_CURRENT, 0
    if lowered.startswith(STATUS_INACTIVE):
        return STATUS_INACTIVE, None
    if match := _AGE_PATTERN.search(lowered):
        return STATUS_STALE, int(match.group(1))
    return None, None


def _normalise(value: str | None) -> str:
    """Reduce a place name to comparable lowercase alphanumerics."""
    if not value:
        return ""
    return _NON_ALNUM.sub("", value.lower())


@dataclass(slots=True)
class ScanEvent:
    """A single student ID scan."""

    timestamp: datetime
    location: str
    method: str
    bus: str
    kind: str | None = None


@dataclass(slots=True)
class Student:
    """Everything known about one rider, refreshed on the slow coordinator."""

    child_id: int
    name: str
    student_id: str | None = None
    bus_number: str | None = None
    route_number: str | None = None
    # The API names a replacement vehicle here when one is covering the route.
    substitute_bus: str | None = None
    school_name: str | None = None
    am_stop_time: str | None = None
    pm_stop_time: str | None = None
    am_scheduled: time | None = None
    pm_scheduled: time | None = None
    stop_address: str | None = None
    stop_latitude: float | None = None
    stop_longitude: float | None = None
    scans: list[ScanEvent] = field(default_factory=list)

    @property
    def last_scan(self) -> ScanEvent | None:
        """Return the most recent scan of any kind."""
        return self.scans[-1] if self.scans else None

    def last_scan_of(self, kind: str) -> ScanEvent | None:
        """Return the most recent scan classified as ``kind``."""
        for scan in reversed(self.scans):
            if scan.kind == kind:
                return scan
        return None


def classify_scans(scans: list[ScanEvent], school_name: str | None) -> list[ScanEvent]:
    """Label each scan as a pickup or a drop-off.

    The API reports scans as bare "ID received" events with a location, so the
    direction has to be inferred.  A scan whose location matches the school is
    a drop-off in the morning and a pickup in the afternoon; a scan anywhere
    else (i.e. at the neighbourhood stop) is the reverse.  When the school name
    or the location is unknown there is nothing to compare, so the scan's
    position within its own day is used instead, since a normal day alternates
    pickup, drop-off, pickup, drop-off.
    """
    school = _normalise(school_name)
    day_counts: dict[Any, int] = {}

    for scan in sorted(scans, key=lambda item: item.timestamp):
        local = dt_util.as_local(scan.timestamp)
        index = day_counts.get(local.date(), 0)
        day_counts[local.date()] = index + 1

        location = _normalise(scan.location)
        at_school = bool(school) and (school in location or location in school)

        if at_school:
            scan.kind = SCAN_DROPOFF if local.hour < _NOON else SCAN_PICKUP
        elif school and location:
            scan.kind = SCAN_PICKUP if local.hour < _NOON else SCAN_DROPOFF
        else:
            scan.kind = SCAN_PICKUP if index % 2 == 0 else SCAN_DROPOFF

    return sorted(scans, key=lambda item: item.timestamp)


@dataclass(slots=True)
class ApproachRecorder:
    """Accumulates one run's approach as the distance readings come in.

    Shared by the live path and the recorder replay so that a journey learned
    from history and one watched as it happened produce the same record. They
    drifted apart once before, and the replay quietly learned less.
    """

    crossings: dict[int, datetime] = field(default_factory=dict)
    track: list[tuple[datetime, float, float]] = field(default_factory=list)
    recedes: int = 0
    stale: int = 0
    # Set once the bus has actually reached the stop. Everything after that is
    # the bus leaving again, and must not be read as the approach coming apart.
    arrived: bool = False
    # The distance from the previous reading. A rung is crossed by moving from
    # outside it to inside it, which cannot be judged from one reading alone.
    previous: float | None = None

    def sample(
        self,
        ladder: tuple[float, ...],
        when: datetime,
        distance: float,
        arrival_threshold: float,
        position: tuple[float, float] | None = None,
        *,
        fresh: bool = True,
    ) -> None:
        """Fold one reading into the approach.

        ``distance`` drives the rungs and decides arrival; ``position`` is what
        the route match reads back later.
        """
        if self.arrived:
            # The journey is over; the bus pulling away is not new information.
            return

        # A stale reading is the LAST known position repeated, not a new one.
        # Writing it anyway put sixty-odd identical points into a track,
        # spanning the half hour the feed was frozen, and any later journey
        # passing that spot then matched a block of ages thirty minutes wide
        # and was refused as ambiguous. The contamination and the guard
        # against it were both ours; this removes the first.
        if position is not None and fresh:
            self.track.append((when, position[0], position[1]))
        if not fresh:
            self.stale += 1
            # Nor can a frozen feed time a crossing. When it thaws the bus has
            # already moved, and stamping the rung at the thaw records a leg
            # far shorter than the bus actually took.
            self.previous = None
            return
        if distance <= arrival_threshold:
            self.arrived = True

        for rung, threshold in enumerate(ladder):
            # An inward margin, because the depot sits at EXACTLY the outer
            # rung. Without it, GPS jitter around 3.0 miles eventually
            # satisfies "was outside, now inside" while the bus has not moved
            # at all, and RECEDE_HYSTERESIS can never undo it: jitter of a few
            # metres never reaches 3.45. That records a leg measured from a
            # wobble, and on a morning when the route basis declines it is
            # what the whole estimate hangs off.
            crossed_inward = (
                self.previous is not None
                and self.previous > threshold * CROSSING_MARGIN
                and distance <= threshold
            )
            if crossed_inward:
                self.crossings.setdefault(rung, when)
            elif (
                not self.arrived
                and distance > threshold * RECEDE_HYSTERESIS
                and rung in self.crossings
            ):
                # It crossed, then went back out without ever reaching the
                # stop: that was not the final approach, so the crossing must
                # not anchor anything.
                del self.crossings[rung]
                self.recedes += 1

        # Deliberately last, and deliberately unconditional: a rung the bus was
        # already inside when watching began gets no crossing at all. On 14 Sep
        # the bus sat parked at exactly 3.0 miles from 06:58, and the first
        # reading after the window opened at 07:16 was read as "just crossed
        # the 3 mile rung". The typical nine-and-a-half minute leg was hung off
        # that, predicting 07:25 for a bus that came at 08:01, and the five
        # minute warning went out at 07:20. We never saw it cross, so we cannot
        # time it: that rung simply has no data today, and the estimate falls
        # through to the next rung the bus is genuinely watched crossing.
        self.previous = distance

    def finish(self, arrival: datetime) -> dict[str, Any]:
        """Return the fields describing this approach, given when it ended."""
        return {
            "legs": {
                rung: int((arrival - crossed).total_seconds())
                for rung, crossed in self.crossings.items()
                if crossed <= arrival
            },
            # Trim to the arrival FIRST, then take the cap. Capping first
            # counts readings from after the bus had already been and gone
            # against the budget, and throws away the approach itself — the
            # part the whole estimate hangs on.
            "track": [
                (
                    int((arrival - when).total_seconds()),
                    round(lat, COORD_PRECISION),
                    round(lon, COORD_PRECISION),
                )
                for when, lat, lon in self.track
                if when <= arrival
            ][-TRACK_SAMPLE_LIMIT:],
            "recedes": self.recedes,
            "stale": self.stale,
        }


def _on_day(day: datetime, clock: time) -> datetime:
    """Return a wall-clock time placed on the same local day as ``day``."""
    return dt_util.as_utc(
        day.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
    )


def _boarding_for(student: Student, run: str, day: date) -> datetime | None:
    """Return when the rider boarded for this run, where a scan recorded it."""
    for scan in reversed(student.scans):
        if scan.kind != SCAN_PICKUP:
            continue
        local = dt_util.as_local(scan.timestamp)
        if local.date() != day:
            continue
        if (RUN_AM if local.hour < _NOON else RUN_PM) == run:
            return scan.timestamp
    return None


def _fix_from(state: State, *, in_km: bool) -> tuple[float, float, float] | None:
    """Read a recorded bus position as (distance, latitude, longitude).

    Distance is derived from the position rather than read from a separate
    sensor, so one series carries both and the two cannot disagree. Returns
    None for a row with no fix — an unavailable stretch, or the tracker before
    the bus reported for the day.
    """
    attributes = state.attributes or {}
    try:
        lat = float(attributes["latitude"])
        lon = float(attributes["longitude"])
        distance = haversine_miles(
            lat,
            lon,
            float(attributes["stop_latitude"]),
            float(attributes["stop_longitude"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    return (distance * _MILES_TO_KM if in_km else distance), lat, lon


def reconstruct_arrivals(
    states: list[State],
    student: Student,
    arrival_threshold: float,
    ladder: tuple[float, ...],
    learned: dict[str, time] | None = None,
    *,
    in_km: bool = False,
) -> list[RunArrival]:
    """Find each run's arrival in a stretch of recorded bus positions.

    Replays the tracker rather than the distance sensor, because a route match
    needs to know where the bus was, not merely how far away. Distance is
    derived from the position, so one series carries both and the two cannot
    disagree.

    Applies exactly the filters the live path applies: the closest approach
    inside a run's window is that run's arrival, provided it actually reached
    the stop, and the positions either side of it become the route track.
    """
    learned = learned or {}
    best: dict[tuple[date, str], tuple[float, datetime]] = {}
    approaches: dict[tuple[date, str], ApproachRecorder] = {}

    for state in states:
        fix = _fix_from(state, in_km=in_km)
        if fix is None:
            continue
        distance, lat, lon = fix

        when = state.last_updated
        local = dt_util.as_local(when)
        for run, scheduled in (
            (RUN_AM, student.am_scheduled),
            (RUN_PM, student.pm_scheduled),
        ):
            centre = learned.get(run)
            watching = approach_window(scheduled, when, centre)
            if watching is None or not watching[0] <= local <= watching[1]:
                continue
            key = (local.date(), run)
            approaches.setdefault(key, ApproachRecorder()).sample(
                ladder, when, distance, arrival_threshold, (lat, lon)
            )

            arriving = run_window(scheduled, when, centre)
            if arriving is None or not arriving[0] <= local <= arriving[1]:
                continue
            current = best.get(key)
            if current is None or (
                current[0] > arrival_threshold and distance < current[0]
            ):
                # First inside, matching the live path exactly - the whole
                # reason this function and ApproachRecorder are shared.
                best[key] = (distance, when)

    arrivals: list[RunArrival] = []
    for (day, run), (closest, when) in best.items():
        if closest > arrival_threshold:
            continue
        approach = approaches.get((day, run), ApproachRecorder())
        arrivals.append(
            RunArrival(run=run, arrival=when, closest=closest, **approach.finish(when))
        )
    return sorted(arrivals, key=lambda item: item.arrival)


@dataclass(slots=True)
class SchoolArrival:
    """A predicted arrival at school on the morning run."""

    arrival: datetime
    samples: int
    ride_minutes: int | None


def predict_school_arrival(
    student: Student, local_now: datetime
) -> SchoolArrival | None:
    """Predict when the morning ride reaches school.

    Learned from the drop-off scans the school itself records, which are
    already in the scan history — the same median with the same outlier
    rejection used for stop arrivals, so a morning stuck in traffic does not
    drag the estimate.

    Also reports the typical ride length, measured pickup to drop-off on the
    same day, which is what lets a progress bar fill across the journey rather
    than only counting elapsed time.
    """
    arrivals: list[int] = []
    rides: list[int] = []
    pickups: dict[date, datetime] = {}

    for scan in student.scans:
        local = dt_util.as_local(scan.timestamp)
        if local.hour >= _NOON:
            continue
        if scan.kind == SCAN_PICKUP:
            pickups.setdefault(local.date(), local)
        elif scan.kind == SCAN_DROPOFF:
            arrivals.append(local.hour * 60 + local.minute)
            if (boarded := pickups.get(local.date())) is not None:
                rides.append(int((local - boarded).total_seconds() // 60))

    if not arrivals:
        return None

    kept, _ = _reject_outliers(sorted(arrivals))
    middle = _median(kept)
    moment = local_now.replace(
        hour=middle // 60, minute=middle % 60, second=0, microsecond=0
    )
    if moment <= local_now:
        moment += timedelta(days=1)

    ride = _median(sorted(rides)) if rides else None
    return SchoolArrival(
        arrival=dt_util.as_utc(moment), samples=len(kept), ride_minutes=ride
    )


class WheresTheBusStudentCoordinator(DataUpdateCoordinator[dict[int, Student]]):
    """Refresh the roster, stop details and ID scan history."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: WheresTheBusApi,
        interval: int,
    ) -> None:
        """Initialise the roster coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} students",
            update_interval=timedelta(seconds=interval),
        )
        self.api = api
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY}.{config_entry.entry_id}"
        )
        self._history: dict[int, list[ScanEvent]] = {}
        # The last school name reported for each rider, for when it is missing.
        self._schools: dict[int, str] = {}

    async def async_load_history(self) -> None:
        """Restore accumulated scans saved by a previous run."""
        stored = dict(await self._store.async_load() or {})
        for raw_child_id, school_name in (stored.pop(_SCHOOLS_KEY, None) or {}).items():
            self._schools[int(raw_child_id)] = school_name
        for raw_child_id, scans in stored.items():
            try:
                child_id = int(raw_child_id)
            except (TypeError, ValueError):
                continue
            events = []
            for scan in scans:
                if (timestamp := dt_util.parse_datetime(scan.get("t", ""))) is None:
                    continue
                events.append(
                    ScanEvent(
                        timestamp=timestamp,
                        location=scan.get("l") or "",
                        method=scan.get("m") or "",
                        bus=scan.get("b") or "",
                    )
                )
            if events:
                self._history[child_id] = events
        _LOGGER.debug("Restored scans for %d rider(s)", len(self._history))

    async def _async_save_history(self) -> None:
        """Persist accumulated scans and the school each rider attends.

        The schools sit beside the riders under a key that is not a child id,
        which versions that predate it skip over, so the store stays readable
        in both directions.
        """
        await self._store.async_save(
            {
                _SCHOOLS_KEY: {
                    str(child_id): name for child_id, name in self._schools.items()
                },
            }
            | {
                str(child_id): [
                    {
                        "t": scan.timestamp.isoformat(),
                        "l": scan.location,
                        "m": scan.method,
                        "b": scan.bus,
                    }
                    for scan in scans
                ]
                for child_id, scans in self._history.items()
            }
        )

    def _merge_scans(self, child_id: int, fresh: list[ScanEvent]) -> list[ScanEvent]:
        """Fold today's scans into the rider's accumulated history.

        ``getStudentScan`` only ever returns the current day, so replacing the
        list outright would blank every scan sensor at midnight and again on
        each restart.  Scans are merged by timestamp and trimmed to a rolling
        window instead, which keeps "last pickup" meaningful overnight and
        keeps the afternoon pickup visible through the following morning.
        """
        known = {scan.timestamp: scan for scan in self._history.get(child_id, [])}
        for scan in fresh:
            known[scan.timestamp] = scan

        merged = sorted(known.values(), key=lambda item: item.timestamp)
        merged = merged[-SCAN_HISTORY_LIMIT:]
        self._history[child_id] = merged
        return merged

    async def _async_update_data(self) -> dict[int, Student]:
        """Fetch user info, roster and scans, and merge them per student."""
        try:
            user_info = await self.api.async_get_user_info()
            riders = await self.api.async_get_all_riders()
            scan_payload = await self.api.async_get_student_scans()
        except WheresTheBusAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except WheresTheBusError as err:
            raise UpdateFailed(str(err)) from err

        # ``childBuses`` is the only place the numeric child id appears, and
        # that id is what ``getRiderInfoEx`` needs, so it drives the roster.
        child_buses = user_info.get("childBuses") or []
        students = _pair_riders(child_buses, riders)
        _attach_scans(students, scan_payload)
        _follow_scanned_bus(students, child_buses, dt_util.now())

        before = {child_id: len(scans) for child_id, scans in self._history.items()}
        schools_before = dict(self._schools)
        for child_id, student in students.items():
            if student.school_name:
                self._schools[child_id] = student.school_name
            else:
                student.school_name = self._schools.get(child_id)
            merged = self._merge_scans(child_id, student.scans)
            student.scans = classify_scans(merged, student.school_name)
        if schools_before != self._schools or before != {
            child_id: len(scans) for child_id, scans in self._history.items()
        }:
            await self._async_save_history()

        return students


def _load_legs(item: dict[str, Any]) -> dict[int, int]:
    """Read stored final-leg durations, accepting the older single-anchor form."""
    raw = item.get("legs")
    if isinstance(raw, dict):
        legs: dict[int, int] = {}
        for key, value in raw.items():
            try:
                legs[int(key)] = int(value)
            except (TypeError, ValueError):
                continue
        return legs
    # Pre-ladder records held one duration, measured at what is now rung 2.
    single = item.get("approach")
    return {2: int(single)} if isinstance(single, int) else {}


# Each track sample is stored as a bare (age, distance) pair.
_TRACK_POINT_LENGTH = 3


def _load_track(item: dict[str, Any]) -> list[tuple[int, float, float]]:
    """Read a stored route track, discarding the older distance-only form."""
    raw = item.get("track")
    if not isinstance(raw, list):
        return []
    track: list[tuple[int, float, float]] = []
    for point in raw:
        if not isinstance(point, (list, tuple)) or len(point) != _TRACK_POINT_LENGTH:
            continue
        try:
            track.append((int(point[0]), float(point[1]), float(point[2])))
        except (TypeError, ValueError):
            continue
    return track


def _median(values: list[int]) -> int:
    """Return the middle of a sorted, non-empty list, averaging an even pair.

    Taking the upper of two is not a median, it is the later sample — and
    with MIN_ROUTE_SAMPLES at two that was the common case, biasing every
    route estimate late by however far the two journeys disagreed.
    """
    middle = len(values) // 2
    if len(values) % 2:
        return values[middle]
    return (values[middle - 1] + values[middle]) // 2


def _reject_outliers(
    times: list[int], floor: int = OUTLIER_FLOOR_MINUTES
) -> tuple[list[int], int]:
    """Drop arrivals far enough from the median to be a bad day, not a pattern.

    ``times`` must be sorted. Returns the arrivals to learn from and how many
    were discarded. With too few samples to judge, everything is kept: two
    arrivals cannot tell you which of them is the anomaly.

    ``floor`` is in whatever unit ``times`` is: minutes for clock arrivals,
    seconds for the remainders a progress estimate works in.
    """
    minimum_to_judge = 3
    if len(times) < minimum_to_judge:
        return times, 0

    middle = _median(times)
    deviation = _median(sorted(abs(value - middle) for value in times))
    threshold = max(OUTLIER_MAD_MULTIPLIER * deviation, floor)

    kept = [value for value in times if abs(value - middle) <= threshold]
    # Never discard everything, however strange the data looks.
    if not kept:
        return times, 0
    return kept, len(times) - len(kept)


def _merge_arrivals(
    existing: list[RunArrival], fresh: list[RunArrival]
) -> list[RunArrival]:
    """Combine two sets of arrivals, keeping whichever record knows more.

    A bus reaches a given stop once per run per day, so that pair identifies
    an arrival — not its timestamp, which differs by microseconds between the
    live path (the clock when the poll landed) and a replay (the recorder's
    own stamp for the same reading).

    Treating those as separate arrivals had two consequences. Duplicates
    accumulated, each counting towards the sample total. Worse, a replay
    carrying a fuller record was discarded as already known, so the four-rung
    ladder kept losing to the single rung an older version had written, and
    the morning estimate never re-anchored.

    "Knows more" has to count the route track as well as the rungs. Ranking on
    rungs alone let an old record with four rungs and no positions beat a
    replayed one with the same four rungs and the whole route — so the
    positions the route match needs were discarded the moment they arrived,
    and would have been on every restart thereafter.

    Whether the recorder has been read for an arrival is a property of the
    arrival, not of whichever record won, so it survives the merge from either
    side. Letting the loser take it away would leave the backfill guard seeing
    unread history that had in fact been read, and replaying it on every start
    for ever.
    """

    def knows(item: RunArrival) -> tuple[int, int]:
        return len(item.legs), len(item.track)

    by_run_day: dict[tuple[str, date], RunArrival] = {}
    for item in [*existing, *fresh]:
        key = (item.run, dt_util.as_local(item.arrival).date())
        current = by_run_day.get(key)
        if current is None:
            by_run_day[key] = item
            continue
        winner = item if knows(item) > knows(current) else current
        winner.replayed = item.replayed or current.replayed
        by_run_day[key] = winner
    return sorted(by_run_day.values(), key=lambda item: item.arrival)


def _trim_per_run(history: list[RunArrival]) -> list[RunArrival]:
    """Keep the most recent ARRIVAL_HISTORY_LIMIT arrivals of each run."""
    kept: list[RunArrival] = []
    for run in (RUN_AM, RUN_PM):
        matching = [item for item in history if item.run == run]
        kept.extend(matching[-ARRIVAL_HISTORY_LIMIT:])
    kept.sort(key=lambda item: item.arrival)
    return kept


def _pair_riders(
    child_buses: list[dict[str, Any]], riders: list[dict[str, Any]]
) -> dict[int, Student]:
    """Join ``childBuses`` entries to their ``allRiders`` records.

    The two endpoints share no identifier, so riders are claimed by bus number
    plus scheduled stop time first, then by bus number alone, and only then by
    list position.  Each rider can be claimed once, which keeps two children on
    the same bus from collapsing onto one record.

    A child can be listed more than once, when a different bus is covering the
    run.  Riders are therefore claimed per child rather than per entry, so the
    extra bus joins the same record instead of replacing it with an empty one.
    The last bus listed is used until a scan says which was boarded.
    """
    entries = [bus for bus in child_buses if bus.get("childId") is not None]
    # A covering bus has been seen listed without a route.  Entries that have
    # one go first, so a bus borrowed from a sibling's run cannot claim the
    # sibling's record.
    by_route = sorted(entries, key=lambda bus: not bus.get("routeNo"))
    unclaimed = list(range(len(riders)))
    claimed: dict[int, int] = {}

    def bus_numbers(rider: dict[str, Any]) -> set[str]:
        return {
            str(value)
            for key in ("amBusNo", "pmBusNo", "latePmBusNo")
            if (value := rider.get(key))
        }

    def stop_times(rider: dict[str, Any]) -> set[str]:
        return {
            _normalise(value)
            for key in ("amStopTime", "pmStopTime", "latePmStopTime")
            if (value := rider.get(key))
        }

    for strict in (True, False):
        for bus in by_route:
            if bus["childId"] in claimed:
                continue
            bus_no = str(bus.get("busNo") or "")
            bus_time = _normalise(bus.get("busTime"))
            matches = [
                index
                for index in unclaimed
                if bus_no in bus_numbers(riders[index])
                and (
                    not strict
                    or any(
                        time.startswith(bus_time)
                        for time in stop_times(riders[index])
                        if bus_time
                    )
                )
            ]
            if len(matches) == 1:
                claimed[bus["childId"]] = matches[0]
                unclaimed.remove(matches[0])

    for bus in entries:
        if bus["childId"] not in claimed and unclaimed:
            claimed[bus["childId"]] = unclaimed.pop(0)

    students: dict[int, Student] = {}
    for bus in entries:
        child_id = bus["childId"]
        index = claimed.get(child_id)
        rider = riders[index] if index is not None else {}
        students[child_id] = _build_student(child_id, bus, rider)
    return students


def _build_student(
    child_id: int, bus: dict[str, Any], rider: dict[str, Any]
) -> Student:
    """Combine a ``childBuses`` entry with its ``allRiders`` record."""
    bus_number = bus.get("busNo") or rider.get("amBusNo") or rider.get("pmBusNo")

    # The AM and PM stop are the same place for most riders; prefer whichever
    # one actually carries coordinates.
    stop_latitude = rider.get("amStopLat") or rider.get("pmStopLat")
    stop_longitude = rider.get("amStopLon") or rider.get("pmStopLon")

    return Student(
        child_id=child_id,
        name=rider.get("riderName") or f"Rider {child_id}",
        student_id=rider.get("studentId"),
        bus_number=bus_number,
        route_number=bus.get("routeNo"),
        substitute_bus=(bus.get("sub") or "").strip() or None,
        school_name=rider.get("schoolName"),
        am_stop_time=rider.get("amStopTime"),
        pm_stop_time=rider.get("pmStopTime"),
        am_scheduled=parse_stop_time(rider.get("amStopTime")),
        pm_scheduled=parse_stop_time(rider.get("pmStopTime")),
        stop_address=rider.get("amStopAddress") or rider.get("pmStopAddress"),
        stop_latitude=stop_latitude or None,
        stop_longitude=stop_longitude or None,
    )


def _attach_scans(students: dict[int, Student], payload: dict[str, Any]) -> None:
    """Attach ``getStudentScan`` results to the roster, matching by rider name.

    The scan endpoint keys students by name rather than by child id, so names
    are compared with punctuation and case removed.  Middle names in the roster
    ("Robin Alex Rivera" vs "Robin Rivera") mean a first-and-last match is used.
    """
    details = payload.get("studentDetails") or []
    if not details:
        return

    by_key = {_normalise(student.name): student for student in students.values()}

    for detail in details:
        scan_name = _normalise(detail.get("studentName"))
        student = by_key.get(scan_name)
        if student is None:
            student = _match_by_name_parts(scan_name, students)
        if student is None and len(students) == 1 and len(details) == 1:
            # Single-child account: the names must refer to the same rider.
            student = next(iter(students.values()))
        if student is None:
            _LOGGER.debug("No roster match for scanned student %s", scan_name)
            continue

        events = [
            ScanEvent(
                timestamp=dt_util.utc_from_timestamp(scan_time),
                location=scan.get("scanLocation") or "",
                method=scan.get("scanMethod") or "",
                bus=scan.get("bus") or "",
            )
            for scan in detail.get("studentScans") or []
            if (scan_time := scan.get("scanTime"))
        ]
        # Left unclassified: the coordinator merges these into the rider's
        # accumulated history first, then classifies the whole window at once.
        student.scans = events


def _follow_scanned_bus(
    students: dict[int, Student], child_buses: list[dict[str, Any]], local_now: datetime
) -> None:
    """Track the bus a rider scanned onto when more than one is listed.

    Only a scan from the current run counts: the morning and the afternoon can
    be driven by different buses.
    """
    run = _run_of(local_now)
    for child_id, student in students.items():
        listed = {
            str(bus["busNo"]): bus
            for bus in child_buses
            if bus.get("childId") == child_id and bus.get("busNo")
        }
        for scan in sorted(
            student.scans, key=lambda item: item.timestamp, reverse=True
        ):
            same_day = dt_util.as_local(scan.timestamp).date() == local_now.date()
            if not same_day or _run_of(scan.timestamp) != run:
                continue
            if (bus := listed.get(str(scan.bus))) is not None:
                student.bus_number = bus["busNo"]
                student.route_number = bus.get("routeNo")
                student.substitute_bus = (bus.get("sub") or "").strip() or None
                break


def _match_by_name_parts(
    scan_name: str, students: dict[int, Student]
) -> Student | None:
    """Fall back to a first-and-last-name match for a scanned student."""
    if not scan_name:
        return None
    for student in students.values():
        parts = student.name.split()
        if not parts:
            continue
        short = _normalise(f"{parts[0]}{parts[-1]}")
        if short and short == scan_name:
            return student
    return None


class WheresTheBusBusCoordinator(DataUpdateCoordinator[dict[int, dict[str, Any]]]):
    """Poll live bus positions for every rider on the account."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: WheresTheBusApi,
        students: WheresTheBusStudentCoordinator,
        interval: int,
    ) -> None:
        """Initialise the live-position coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} buses",
            update_interval=timedelta(seconds=interval),
        )
        self.api = api
        self.students = students
        self.distance_in_km = False
        self._last_server_time: dict[int, int] = {}
        # Where the rider's phone was when a run's window opened, and when it
        # was last asked. Keyed by run and day so one afternoon's answer never
        # leaks into the next.
        self._phone_origin: dict[_RunKey, tuple[datetime, float, float]] = {}
        self._phone_asked: dict[_RunKey, datetime] = {}
        # The arrival most recently told to the world, so a noisy estimate is
        # not republished every thirty seconds saying almost the same thing.
        self._published: dict[_RunKey, datetime] = {}
        self._store: Store[dict[str, list[dict[str, Any]]]] = Store(
            hass,
            ARRIVAL_STORAGE_VERSION,
            f"{ARRIVAL_STORAGE_KEY}.{config_entry.entry_id}",
        )
        self._arrivals: dict[int, list[RunArrival]] = {}
        # Which recording scheme the stored arrivals were captured under.
        self._schema = 0
        # (child_id, run, local date) -> closest approach seen so far.
        self._pending: dict[tuple[int, str, date], tuple[float, datetime]] = {}
        # (child_id, run, local date) -> the approach as it is unfolding.
        self._approach: dict[tuple[int, str, date], ApproachRecorder] = {}
        # The standing estimate of when each bus last got a GPS fix.
        self._gps_fix: dict[int, datetime] = {}
        # Earliest and latest a run has been observed arriving, kept as a
        # side effect of taking its median so the clock estimate can show the
        # same band the other two do.
        self._bounds: dict[tuple[int, str], tuple[time, time]] = {}

    async def _async_update_data(self) -> dict[int, dict[str, Any]]:
        """Fetch one position update per rider."""
        roster = self.students.data or {}
        results: dict[int, dict[str, Any]] = {}

        for child_id, student in roster.items():
            if not student.bus_number:
                continue
            try:
                info = await self.api.async_get_rider_info(
                    student.bus_number,
                    child_id,
                    self._last_server_time.get(child_id, 0),
                )
            except WheresTheBusAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except WheresTheBusError as err:
                raise UpdateFailed(str(err)) from err

            self._last_server_time[child_id] = info.get("serverTime") or 0
            results[child_id] = info

            # ``isDistKm`` is an account-level flag repeated on every response.
            self.distance_in_km = bool(info.get("isDistKm"))
            status, age = parse_bus_status(info.get("stsMsg"))
            self._note_gps_fix(child_id, status, age)
            self._observe(child_id, student, info, status)

        if self._promote_pending():
            await self._async_save_arrivals()

        return results

    # ------------------------------------------------------------------
    # Arrival observation
    # ------------------------------------------------------------------

    @property
    def _ladder(self) -> tuple[float, ...]:
        """Return the anchor rungs, loosest first, in the account's units."""
        return ANCHOR_LADDER_KM if self.distance_in_km else ANCHOR_LADDER_MILES

    @property
    def _arrival_threshold(self) -> float:
        """Return how close counts as an arrival, in the account's units."""
        return ARRIVAL_THRESHOLD_KM if self.distance_in_km else ARRIVAL_THRESHOLD_MILES

    def _bus_position(self, child_id: int) -> tuple[float, float] | None:
        """Return where this rider's bus is now, if it is reporting."""
        info = (self.data or {}).get(child_id) or {}
        try:
            return float(info["busLat"]), float(info["busLon"])
        except (KeyError, TypeError, ValueError):
            return None

    def _phone_position(self) -> tuple[float, float] | None:
        """Return where the rider's phone is, from the configured tracker."""
        entity_id = self.config_entry.options.get(CONF_RIDER_TRACKER)
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            return (
                float(state.attributes["latitude"]),
                float(state.attributes["longitude"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def _ask_the_phone_where_it_is(self, local_now: datetime, key: _RunKey) -> None:
        """Ask the tracker's integration for a fresh fix, at most now and then.

        A phone sitting still in a school is polled every fifteen minutes,
        which is useless for a question asked as the bus pulls away — a fix
        that old is miles stale by the time it matters. Asking directly
        returns an eight metre position in twenty to thirty seconds.

        Only iCloud3 is asked, because it is the only tracker here that
        exposes a locate-now command. Any other tracker is simply read at
        whatever rate it updates itself, which may or may not be enough.
        """
        asked = self._phone_asked.get(key)
        if asked is not None and local_now - asked < timedelta(
            minutes=LOCATE_INTERVAL_MINUTES
        ):
            return

        entity_id = self.config_entry.options.get(CONF_RIDER_TRACKER)
        entry = er.async_get(self.hass).async_get(entity_id) if entity_id else None
        if entry is None or entry.platform != "icloud3" or entry.device_id is None:
            return

        self._phone_asked[key] = local_now
        self.hass.async_create_task(
            self.hass.services.async_call(
                "icloud3",
                "action",
                {
                    "command": "Locate Device(s) using iCloud",
                    "device_name": entry.device_id,
                },
                blocking=False,
            )
        )

    def _boarded_by_phone(
        self, child_id: int, run: str, local_now: datetime
    ) -> datetime | None:
        """Return when the rider left school, if their phone says they did.

        Only consulted when the badge scan is missing. Three of the first nine
        school days observed had no afternoon scan, and each of those cost the
        whole afternoon's notification — the run looked identical to a day the
        rider was not on the bus at all.

        Two fixes settle it. The first is taken when the window opens, while
        the bus is still loading; the second once it has gone. Travelled AND
        with the bus means aboard. Either alone is not enough: a car going the
        other way has travelled, and a phone on the kerb beside a loading bus
        is near it.

        The time returned is when the window opened, not when the answer
        arrived. That is roughly when the bus was at the school, which is what
        the progress bar should fill from — a fix that lands ten minutes late
        should not make the ride look ten minutes shorter.
        """
        key = (child_id, run, local_now.date())
        phone = self._phone_position()
        if phone is None:
            return None

        origin = self._phone_origin.get(key)
        if origin is None:
            # First look of this window: this is where they started.
            self._phone_origin[key] = (local_now, phone[0], phone[1])
            self._ask_the_phone_where_it_is(local_now, key)
            return None

        self._ask_the_phone_where_it_is(local_now, key)
        moved = ABOARD_MOVED_KM if self.distance_in_km else ABOARD_MOVED_MILES
        together = ABOARD_TOGETHER_KM if self.distance_in_km else ABOARD_TOGETHER_MILES
        aboard = travelled_with_the_bus(
            (origin[1], origin[2]),
            phone,
            self._bus_position(child_id),
            moved=moved,
            together=together,
        )
        return origin[0] if aboard else None

    def journey(self, child_id: int, student: Student) -> Journey:
        """Return which stage of the run this rider is currently in.

        Everything the answer needs already lives here — the scans, the live
        distance, the learned windows, the predictions — so it is settled in
        one place rather than re-derived by whatever happens to be asking.
        """
        local_now = dt_util.as_local(dt_util.utcnow())
        prediction = self.predict_next_arrival(child_id)
        school = predict_school_arrival(student, local_now)

        open_now = False
        for run, scheduled in (
            (RUN_AM, student.am_scheduled),
            (RUN_PM, student.pm_scheduled),
        ):
            window = approach_window(
                scheduled, local_now, self._window_centre(child_id, run)
            )
            if approach_is_open(local_now, window):
                open_now = True
                break

        info = (self.data or {}).get(child_id) or {}
        try:
            distance = float(info["dist"])
        except (KeyError, TypeError, ValueError):
            distance = None

        pickup = student.last_scan_of(SCAN_PICKUP)
        dropoff = student.last_scan_of(SCAN_DROPOFF)

        # The scan is the signal and always wins. Only when this afternoon has
        # none is the phone asked, and only then are any locate requests made
        # — so on a day the badge was scanned, none of this runs at all.
        boarded = pickup.timestamp if pickup else None
        if open_now and _run_of(local_now) == RUN_PM and not _is_today_pm(pickup):
            boarded = self._boarded_by_phone(child_id, RUN_PM, local_now) or boarded

        return journey_stage(
            now=local_now,
            distance=distance,
            arrival_threshold=self._arrival_threshold,
            outer_rung=self._ladder[0],
            next_arrival=prediction.arrival if prediction else None,
            next_run=prediction.run if prediction else None,
            prediction_source=prediction.source if prediction else None,
            school_arrival=school.arrival if school else None,
            last_pickup=boarded,
            last_dropoff=dropoff.timestamp if dropoff else None,
            approach_open=open_now,
            ride_home_ended=self._ride_home_ended(child_id, local_now),
        )

    def gps_fix_time(self, child_id: int) -> datetime | None:
        """Return when this bus was last heard from, or None if it is dark."""
        return self._gps_fix.get(child_id)

    def _note_gps_fix(self, child_id: int, status: str | None, age: int | None) -> None:
        """Update the standing fix instant, holding it steady against jitter.

        The API reports the age in whole minutes, so subtracting it from the
        clock lands anywhere inside a one-minute band and wanders across minute
        boundaries while the very same fix is being reported. Only a difference
        bigger than that band is a genuinely new fix.
        """
        if status == STATUS_INACTIVE or age is None:
            # Nothing is being heard, so the last known fix has stopped being a
            # useful claim about the present.
            self._gps_fix.pop(child_id, None)
            return

        observed = dt_util.utcnow() - timedelta(minutes=age)
        standing = self._gps_fix.get(child_id)
        if standing is None or abs(observed - standing) > GPS_FIX_HYSTERESIS:
            self._gps_fix[child_id] = observed

    def _replay_windows(
        self, child_id: int, student: Student, days: int
    ) -> list[tuple[datetime, datetime]]:
        """Return the stretches worth asking the recorder about.

        Two runs a school day, about seventy-five minutes apiece. Asking for
        the whole span instead would return mostly a bus parked overnight, at
        a cost that held up Home Assistant starting.
        """
        local_now = dt_util.as_local(dt_util.utcnow())
        windows: list[tuple[datetime, datetime]] = []
        for back in range(days):
            day = local_now - timedelta(days=back)
            for run, scheduled in (
                (RUN_AM, student.am_scheduled),
                (RUN_PM, student.pm_scheduled),
            ):
                window = approach_window(
                    scheduled, day, self._window_centre(child_id, run)
                )
                if window is not None:
                    windows.append(
                        (dt_util.as_utc(window[0]), dt_util.as_utc(window[1]))
                    )
        return windows

    def _watching(self, child_id: int, run: str, local: datetime) -> bool:
        """Return whether this run's route is worth recording at this instant.

        The approach window, plus the whole ride once a scan says the rider is
        aboard. The ride home starts twenty to thirty minutes before the
        approach window opens, and that stretch is exactly what a progress
        estimate needs: it is where a skipped stop shows up as being further
        along than usual.
        """
        student = (self.students.data or {}).get(child_id)
        if student is None:
            return False

        scheduled = student.am_scheduled if run == RUN_AM else student.pm_scheduled
        window = approach_window(scheduled, local, self._window_centre(child_id, run))
        if window is None:
            return False
        if window[0] <= local <= window[1]:
            return True

        pickup = student.last_scan_of(SCAN_PICKUP)
        if pickup is None:
            return False
        boarded = dt_util.as_local(pickup.timestamp)
        aboard_for_this_run = (RUN_AM if boarded.hour < _NOON else RUN_PM) == run
        return (
            boarded.date() == local.date()
            and aboard_for_this_run
            and boarded <= local <= window[1]
        )

    def _window_centre(self, child_id: int, run: str) -> time | None:
        """Return the learned arrival for a run, or None while it has none."""
        return self._learned_time(child_id, run)[0]

    def _observe(
        self,
        child_id: int,
        student: Student,
        info: dict[str, Any],
        status: str | None = None,
    ) -> None:
        """Fold the current reading into whichever run is active."""
        try:
            distance = float(info["dist"])
        except (KeyError, TypeError, ValueError):
            return

        # Anything but a current fix means the distance behind it was
        # extrapolated, which is what the stale count is recording.
        try:
            position = (float(info["busLat"]), float(info["busLon"]))
        except (KeyError, TypeError, ValueError):
            position = None

        self._fold_reading(
            child_id,
            student,
            dt_util.utcnow(),
            distance,
            position,
            fresh=status == STATUS_CURRENT,
        )

    def _fold_reading(
        self,
        child_id: int,
        student: Student,
        when: datetime,
        distance: float,
        position: tuple[float, float] | None = None,
        *,
        fresh: bool = True,
    ) -> None:
        """Fold one distance reading, live or replayed, into its run.

        The approach is watched from well before the arrival window opens, so
        the outer rungs are recorded rather than missed; only readings inside
        the tighter arrival window can count as the arrival itself.

        ``when`` is a parameter rather than the clock because a restart has to
        replay the part of a run it missed, and a replayed reading has to land
        exactly where the live one would have.
        """
        local = dt_util.as_local(when)
        for run, scheduled in (
            (RUN_AM, student.am_scheduled),
            (RUN_PM, student.pm_scheduled),
        ):
            if not self._watching(child_id, run, local):
                continue
            centre = self._window_centre(child_id, run)
            key = (child_id, run, local.date())
            self._approach.setdefault(key, ApproachRecorder()).sample(
                self._ladder,
                when,
                distance,
                self._arrival_threshold,
                position,
                fresh=fresh,
            )

            arriving = run_window(scheduled, when, centre)
            if arriving is None or not arriving[0] <= local <= arriving[1]:
                continue
            best = self._pending.get(key)
            if best is None or (
                best[0] > self._arrival_threshold and distance < best[0]
            ):
                # FIRST INSIDE, not closest. A bus dwelling at the stop gives
                # two or three readings under the threshold and "closest"
                # lands on whichever happened to have the best fix, so the
                # recorded arrival - and every leg measured back from it -
                # carried a poll of noise for no reason. ApproachRecorder has
                # always ended the journey on first-inside; these now agree.
                # Until something is inside, the closest so far still stands,
                # so a run where the bus never arrives is still judged on how
                # near it got.
                self._pending[key] = (distance, when)

    async def async_restore_in_flight(self) -> None:
        """Rebuild a run this instance restarted in the middle of.

        The closest approach so far and the rung crossings live only in memory,
        so a restart during a run left the integration blind to everything that
        had already happened. The bus then wandered past on its way elsewhere
        and was read as a fresh approach: on 11 Sep a restart at 17:44, minutes
        after the bus had been and gone, re-anchored the estimate to a pass
        four miles out and would have recorded it as a second arrival.

        The distance sensor recorded all of it, so it is replayed through the
        same folding the live path uses.
        """
        students = self.students.data or {}
        for child_id, student in students.items():
            entity_id = tracker_entity_id(self.hass, child_id)
            if entity_id is None:
                continue
            try:
                rows = await async_position_history(
                    self.hass, entity_id, self._replay_windows(child_id, student, 1)
                )
            except Exception:
                _LOGGER.exception("Could not replay today's %s history", entity_id)
                continue

            today = dt_util.as_local(dt_util.utcnow()).date()
            for state in rows:
                fix = _fix_from(state, in_km=self.distance_in_km)
                if fix is None:
                    continue
                distance, lat, lon = fix
                # Strictly today. The recorder query spans 24 hours, so without
                # this a morning restart would replay yesterday afternoon into
                # yesterday's run and promote a second arrival for a day that
                # already has one.
                if dt_util.as_local(state.last_updated).date() != today:
                    continue
                self._fold_reading(
                    child_id, student, state.last_updated, distance, (lat, lon)
                )

        if self._approach:
            _LOGGER.debug("Restored %d run(s) already in progress", len(self._approach))

    def _promote_pending(self) -> bool:
        """Turn closed windows into arrivals. Returns True if anything changed."""
        now = dt_util.utcnow()
        local_now = dt_util.as_local(now)
        changed = False

        # The approach is watched over a wider window than the arrival, so a
        # run can have a recorded approach and no pending arrival at all —
        # a day nobody was collected. Both have to be swept.
        for key in list(self._pending | self._approach.keys()):
            child_id, run, day = key
            student = (self.students.data or {}).get(child_id)
            if student is None:
                self._pending.pop(key, None)
                self._approach.pop(key, None)
                continue

            scheduled = student.am_scheduled if run == RUN_AM else student.pm_scheduled
            window = run_window(scheduled, now, self._window_centre(child_id, run))
            still_open = (
                window is not None
                and day == local_now.date()
                and local_now <= window[1]
            )
            if still_open:
                continue

            approach = self._approach.pop(key, ApproachRecorder())
            pending = self._pending.pop(key, None)
            # A run where the bus never really came — nobody to collect, or a
            # cancelled route — must not be learned as an arrival time.
            if pending is None or pending[0] > self._arrival_threshold:
                _LOGGER.debug(
                    "Ignoring %s run on %s: closest approach was %s",
                    run,
                    day,
                    "never inside the window"
                    if pending is None
                    else f"{pending[0]:.1f}",
                )
                continue

            closest, when = pending
            history = self._arrivals.setdefault(child_id, [])
            history.append(
                RunArrival(
                    run=run,
                    arrival=when,
                    closest=closest,
                    substitute=student.substitute_bus is not None,
                    boarded=_boarding_for(student, run, day),
                    **approach.finish(when),
                )
            )
            history.sort(key=lambda item: item.arrival)
            self._arrivals[child_id] = _trim_per_run(history)
            # Without this the arrival lived only in memory: the caller saves
            # on a True, and this was left at False, so every journey learned
            # while running was lost on the next restart and only came back if
            # the recorder still held it.
            changed = True

        return changed

    def arrival_diagnostics(self) -> dict[str, Any]:
        """Describe what has been learned, for the diagnostics download.

        Which rungs of the ladder actually carry data is the single most
        useful thing to know when an estimate refuses to re-anchor, and it
        was invisible from the outside until this existed.
        """
        return {
            "schema": self._schema,
            "ladder": list(self._ladder),
            "riders": {
                str(child_id): {
                    "arrivals": [
                        {
                            "run": item.run,
                            "at": dt_util.as_local(item.arrival).isoformat(),
                            "closest": item.closest,
                            "legs_seconds": dict(sorted(item.legs.items())),
                            "substitute": item.substitute,
                            "recedes": item.recedes,
                            "stale_samples": item.stale,
                            "boarded": (
                                dt_util.as_local(item.boarded).isoformat()
                                if item.boarded
                                else None
                            ),
                            # (seconds before arrival, distance), oldest
                            # first — the raw material for fitting a better
                            # estimator than the median-of-legs one.
                            "track": [list(point) for point in item.track],
                            # An empty track with this set means the recorder
                            # was asked and had nothing left; unset means it
                            # has not been asked yet.
                            "replayed": item.replayed,
                        }
                        for item in arrivals
                    ],
                    "rungs_with_data": {
                        run: sorted(
                            {
                                rung
                                for item in arrivals
                                if item.run == run
                                for rung in item.legs
                            }
                        )
                        for run in (RUN_AM, RUN_PM)
                    },
                    # How steady each rung actually is. A rung whose legs
                    # vary by eight minutes is not worth anchoring to, and
                    # that was invisible while only the median was reported.
                    "leg_spread_seconds": {
                        run: {
                            rung: max(legs) - min(legs)
                            for rung in range(len(self._ladder))
                            if (
                                legs := [
                                    item.legs[rung]
                                    for item in arrivals
                                    if item.run == run and rung in item.legs
                                ]
                            )
                        }
                        for run in (RUN_AM, RUN_PM)
                    },
                    "window_centre": {
                        run: (
                            centre.isoformat()
                            if (centre := self._window_centre(child_id, run))
                            else None
                        )
                        for run in (RUN_AM, RUN_PM)
                    },
                }
                for child_id, arrivals in self._arrivals.items()
            },
            "in_flight": {
                f"{child_id}/{run}/{day}": {
                    "crossed": sorted(approach.crossings),
                    "samples": len(approach.track),
                    "recedes": approach.recedes,
                    "stale": approach.stale,
                }
                for (child_id, run, day), approach in self._approach.items()
            },
        }

    async def async_backfill_arrivals(self) -> None:
        """Recover past arrivals from the recorder, once.

        Skipped once the stored history actually holds what this version
        needs — which is not the same question as whether the schema number
        matches, and the difference has now bitten twice.

        1.7.0 widened one anchor into a four-rung ladder, and history holding
        only the old single rung would have been left alone and behaved
        exactly as its predecessor did. So the check also looks for legs.

        3.0.0 went further wrong. Its backfill ran, marked the schema current
        and saved — but a merge that ranked records by rung count alone then
        discarded every route track it had just recovered. The store was left
        saying "current schema, has legs" while holding no positions at all,
        so the guard skipped the backfill on every later start and the fix in
        3.0.2 could never take effect. Asking for the data itself, rather than
        for a version number claiming the data exists, is the only form of
        this check that cannot strand itself.
        """
        stored = [item for arrivals in self._arrivals.values() for item in arrivals]
        outstanding = [item for item in stored if not item.track and not item.replayed]
        if stored and not outstanding:
            return

        students = self.students.data or {}
        if not students:
            return

        recovered: dict[int, list[RunArrival]] = {}
        attempted: set[int] = set()
        for child_id, student in students.items():
            entity_id = tracker_entity_id(self.hass, child_id)
            if entity_id is None:
                continue
            try:
                rows = await async_position_history(
                    self.hass,
                    entity_id,
                    self._replay_windows(child_id, student, BACKFILL_DAYS),
                )
            except Exception:
                _LOGGER.exception(
                    "Could not read %s history from the recorder", entity_id
                )
                continue
            # Replay through the same windows the live path uses. Centring
            # on the timetable here would rediscover exactly the gap this
            # release exists to close.
            arrivals = reconstruct_arrivals(
                rows,
                student,
                self._arrival_threshold,
                self._ladder,
                {
                    run: centre
                    for run in (RUN_AM, RUN_PM)
                    if (centre := self._window_centre(child_id, run)) is not None
                },
            )
            attempted.add(child_id)
            if arrivals:
                recovered[child_id] = arrivals
                _LOGGER.info(
                    "Recovered %d past arrival(s) for %s from the recorder",
                    len(arrivals),
                    entity_id,
                )

        for child_id, arrivals in recovered.items():
            merged = _merge_arrivals(self._arrivals.get(child_id, []), arrivals)
            self._arrivals[child_id] = _trim_per_run(merged)

        # Mark every arrival the replay covered, including the ones it
        # recovered nothing for: an arrival older than the recorder keeps can
        # never gain a track, and without this it would be retried on every
        # start for ever. Only riders whose tracker was actually read are
        # marked, so one appearing later still gets its turn.
        for child_id in attempted:
            for item in self._arrivals.get(child_id, []):
                item.replayed = True

        self._schema = ARRIVAL_SCHEMA
        await self._async_save_arrivals()

    async def async_load_arrivals(self) -> None:
        """Restore observed arrivals saved by a previous run."""
        stored = await self._store.async_load() or {}
        # Older stores were a bare rider mapping, with no schema recorded.
        if "riders" in stored:
            self._schema = int(stored.get("schema") or 0)
            # Which units the ladder was measured in. Restored before the
            # first poll can report it, because replaying a run this instance
            # restarted into needs the right rungs and cannot wait.
            self.distance_in_km = bool(stored.get("km"))
            stored = stored.get("riders") or {}
        for raw_child_id, arrivals in stored.items():
            try:
                child_id = int(raw_child_id)
            except (TypeError, ValueError):
                continue
            restored = [
                RunArrival(
                    run=item["run"],
                    arrival=parsed,
                    closest=float(item.get("closest", 0.0)),
                    legs=_load_legs(item),
                    substitute=bool(item.get("sub")),
                    track=_load_track(item),
                    recedes=int(item.get("recedes", 0) or 0),
                    stale=int(item.get("stale", 0) or 0),
                    boarded=dt_util.parse_datetime(item.get("boarded") or ""),
                    replayed=bool(item.get("replayed")),
                )
                for item in arrivals
                if item.get("run") in (RUN_AM, RUN_PM)
                and (parsed := dt_util.parse_datetime(item.get("at", ""))) is not None
            ]
            if restored:
                # Collapses duplicates written by earlier versions, which each
                # counted towards the sample total and skewed the spread.
                self._arrivals[child_id] = _merge_arrivals(restored, [])

    async def _async_save_arrivals(self) -> None:
        """Persist observed arrivals."""
        await self._store.async_save(
            {
                "schema": self._schema,
                "km": self.distance_in_km,
                "riders": {
                    str(child_id): [
                        {
                            "run": item.run,
                            "at": item.arrival.isoformat(),
                            "closest": item.closest,
                            "legs": {str(k): v for k, v in item.legs.items()},
                            "sub": item.substitute,
                            # Pairs rather than objects: the track is by far
                            # the biggest thing in this store, and keys
                            # repeated 80 times an arrival add up fast.
                            "track": [[age, lat, lon] for age, lat, lon in item.track],
                            "recedes": item.recedes,
                            "stale": item.stale,
                            "boarded": (
                                item.boarded.isoformat() if item.boarded else None
                            ),
                            "replayed": item.replayed,
                        }
                        for item in arrivals
                    ]
                    for child_id, arrivals in self._arrivals.items()
                },
            }
        )

    # ------------------------------------------------------------------
    # Prediction
    # ------------------------------------------------------------------

    def _already_arrived(self, child_id: int, run: str, day: date) -> bool:
        """Whether the bus has already reached this stop for that run that day.

        An arrival is not written to history the moment it happens: it is
        promoted when its window closes, half an hour or so after the bus has
        been and gone. So the pending record has to be read too, or every
        prediction between the bus arriving and the window shutting still
        counts today's run as yet to come.

        That gap is what left the morning estimate re-widening from one minute
        to fourteen at 07:58 on 15 Sep, a minute after the bus pulled up —
        `moment > local_now` was still true of an 08:01 learned time, so the
        run that had just finished was offered as the next one.
        """
        pending = self._pending.get((child_id, run, day))
        if pending is not None and pending[0] <= self._arrival_threshold:
            return True
        return any(
            item.run == run and dt_util.as_local(item.arrival).date() == day
            for item in self._arrivals.get(child_id, [])
        )

    def _ride_home_ended(self, child_id: int, local_now: datetime) -> datetime | None:
        """Return when this afternoon's bus reached the stop, if it has.

        Read from the pending arrival as well as the promoted ones, because an
        arrival is not written to history until its window shuts - half an
        hour after the rider is already indoors, which is far too late to be
        the thing that ends the journey.
        """
        day = local_now.date()
        pending = self._pending.get((child_id, RUN_PM, day))
        if pending is not None and pending[0] <= self._arrival_threshold:
            return dt_util.as_local(pending[1])
        for item in self._arrivals.get(child_id, []):
            when = dt_util.as_local(item.arrival)
            if item.run == RUN_PM and when.date() == day:
                return when
        return None

    def _still_due(self, child_id: int, run: str, local_now: datetime) -> bool:
        """Whether today's run is past its expected time but has not been yet.

        A run does not stop being the next arrival because its predicted time
        went by. The bus is late, not cancelled, and until its window shuts it
        is still the next time the bus comes.
        """
        student = (self.students.data or {}).get(child_id)
        if student is None:
            return False
        scheduled = student.am_scheduled if run == RUN_AM else student.pm_scheduled
        window = run_window(scheduled, local_now, self._window_centre(child_id, run))
        return window is not None and local_now <= window[1]

    def predict_next_arrival(self, child_id: int) -> ArrivalPrediction | None:
        """Predict when the bus next reaches this rider's stop."""
        student = (self.students.data or {}).get(child_id)
        if student is None:
            return None

        local_now = dt_util.as_local(dt_util.utcnow())
        candidates: list[ArrivalPrediction] = []

        for run, scheduled in (
            (RUN_AM, student.am_scheduled),
            (RUN_PM, student.pm_scheduled),
        ):
            if scheduled is None:
                continue
            learned, samples, spread, outliers = self._learned_time(child_id, run)

            # A run that has already happened is not the next arrival, on ANY
            # basis. This was fixed once, in the historical branch alone, and
            # so came straight back through the other door the moment route
            # matching became the basis: on 17 Sep the bus reached the stop at
            # 08:04 and the estimate went on predicting the morning arrival
            # for five more minutes, drifting later each poll - 08:05:15,
            # 08:07:44, 08:09:46. Asked once, here, it cannot be forgotten by
            # whichever branch is added next.
            arrived = self._already_arrived(child_id, run, local_now.date())

            # Where the bus has got to along the route beats both the rung
            # ladder and the clock, because it is the only one of the three
            # that reconsiders on every position report.
            on_route = self._route_arrival(child_id, run, local_now)
            if (
                on_route is not None
                and not arrived
                and self._watching(child_id, run, local_now)
            ):
                when, seen, soonest, latest = on_route
                candidates.append(
                    ArrivalPrediction(
                        run=run,
                        arrival=dt_util.as_utc(when),
                        source=SOURCE_LEARNED,
                        basis=BASIS_ROUTE,
                        samples=samples,
                        spread=spread,
                        outliers=outliers,
                        scheduled=scheduled,
                        route_samples=seen,
                        earliest=dt_util.as_utc(soonest),
                        latest=dt_util.as_utc(latest),
                        centre=learned or scheduled,
                    )
                )
                continue

            # Failing that: once inside a rung, when the bus set off no longer
            # matters. Anchor to the crossing and stop guessing.
            anchored = self._anchored_arrival(child_id, run, local_now)
            if anchored is not None and not arrived:
                when, rung_distance, rung_samples, soonest, latest = anchored
                candidates.append(
                    ArrivalPrediction(
                        run=run,
                        arrival=dt_util.as_utc(when),
                        source=SOURCE_LEARNED,
                        basis=BASIS_APPROACH,
                        samples=samples,
                        spread=spread,
                        outliers=outliers,
                        scheduled=scheduled,
                        anchored_at=rung_distance,
                        anchor_samples=rung_samples,
                        earliest=dt_util.as_utc(soonest),
                        latest=dt_util.as_utc(latest),
                        centre=learned or scheduled,
                    )
                )
                continue

            predicted_time = learned or scheduled
            service = self._service_days(child_id)
            for day_offset in range(DAYS_AHEAD):
                moment = (local_now + timedelta(days=day_offset)).replace(
                    hour=predicted_time.hour,
                    minute=predicted_time.minute,
                    second=0,
                    microsecond=0,
                )
                # A time that has gone by still counts while today's window
                # is open and the bus has not come. Rolling on to tomorrow at
                # that point is what made the afternoon of 15 Sep flap: the
                # anchored estimate kept landing a few minutes ahead, the
                # clock caught up with it, the prediction jumped to tomorrow
                # morning, the journey collapsed to idle — and the next rung
                # crossing started it all again. Three journeys in seventy
                # minutes, three Live Activities started and cleared, and the
                # iOS push-to-start budget gone by the following morning.
                overdue = day_offset == 0 and self._still_due(child_id, run, local_now)
                if (
                    (moment > local_now or overdue)
                    and moment.weekday() in service
                    and not self._already_arrived(child_id, run, moment.date())
                ):
                    span = self._bounds.get((child_id, run))
                    candidates.append(
                        ArrivalPrediction(
                            run=run,
                            arrival=dt_util.as_utc(moment),
                            earliest=_on_day(moment, span[0]) if span else None,
                            latest=_on_day(moment, span[1]) if span else None,
                            source=SOURCE_LEARNED if learned else SOURCE_SCHEDULED,
                            basis=BASIS_HISTORICAL if learned else SOURCE_SCHEDULED,
                            samples=samples,
                            spread=spread,
                            outliers=outliers,
                            scheduled=scheduled,
                            centre=learned or scheduled,
                        )
                    )
                    break

        if not candidates:
            return None
        soonest = min(candidates, key=lambda item: item.arrival)
        return self._steady(child_id, soonest, local_now)

    def _steady(
        self, child_id: int, prediction: ArrivalPrediction, local_now: datetime
    ) -> ArrivalPrediction:
        """Hold the published arrival still unless the estimate really moved.

        The route match is accurate and noisy at once: it swung across twelve
        minutes on the ride home of 16 Sep, changing every thirty to sixty
        seconds, while the bus arrived within a minute of where the median sat
        the whole time. Republishing each wobble made the dashboard band
        jitter and drove twenty-five notification pushes in twenty minutes.

        THE HOLD IS THE BAND, not a fixed two minutes. A flat tolerance is
        wrong at both ends: far out it is narrower than the real uncertainty
        and republishes noise, and ninety seconds from the stop it is WIDER
        than the whole band, so the figure shown can sit outside the range
        shown beside it. The new estimate is published when it leaves the band
        currently on display, with a floor so a confident band cannot make
        this fire every poll.

        The band is no longer shifted to match the held arrival. That kept the
        two from contradicting each other on screen by moving the honest
        number to cover for the stale one - the band is what the evidence
        actually says, and it should say it.

        Keyed per rider. It was keyed on a literal 0 for a day, which would
        have had two riders sharing one hold; there is only one here, so it
        never showed.
        """
        key = (child_id, prediction.run, dt_util.as_local(prediction.arrival).date())
        held = self._published.get(key)
        if held is not None and self._close_enough(prediction, held):
            return replace(prediction, arrival=held)

        # Keep only today's, so this cannot grow without bound.
        self._published = {k: v for k, v in self._published.items() if k[2] == key[2]}
        self._published[key] = prediction.arrival
        return prediction

    @staticmethod
    def _close_enough(prediction: ArrivalPrediction, held: datetime) -> bool:
        """Whether a held arrival still sits inside what is being claimed."""
        drift = abs((prediction.arrival - held).total_seconds())
        if drift <= ARRIVAL_HYSTERESIS_FLOOR_SECONDS:
            return True
        if prediction.earliest is None or prediction.latest is None:
            return drift <= ARRIVAL_HYSTERESIS_SECONDS
        return prediction.earliest <= held <= prediction.latest

    def _route_arrival(
        self, child_id: int, run: str, local_now: datetime
    ) -> tuple[datetime, int, datetime, datetime] | None:
        """Estimate arrival from where the bus is on its route.

        Past journeys recorded where the bus physically was, and how long it
        still had from each of those places. Matching today's position against
        them answers directly: a U-turn matches a U-turn, a pause outside
        another school matches the same pause, and a bus genuinely running
        ahead matches a point that came late in previous journeys.

        This is the only estimate that survives the bus driving away from the
        stop, which it does constantly. Straight-line distance reads that as a
        setback, so an estimate built on it slides forward with the clock and
        never converges: observed on 14 Sep moving twelve minutes later over
        twelve minutes while the bus worked stops four miles out.

        Returns None when no past journey came near this spot — a detour, a
        substitute on another route — which is worth saying rather than
        guessing confidently.
        """
        info = (self.data or {}).get(child_id) or {}
        try:
            lat = float(info["busLat"])
            lon = float(info["busLon"])
        except (KeyError, TypeError, ValueError):
            return None

        # WHEN this position was true, which is not necessarily now. A stale
        # reading is the last known fix repeated, so measuring the remaining
        # time forward from the clock adds a second of predicted lateness for
        # every second the feed stays frozen - the estimate sliding with the
        # clock, which is the exact failure this whole approach exists to
        # avoid, arriving through a door nobody was watching. The recorder
        # already refuses stale fixes; the live match did not.
        #
        # Anchoring to the fix instead assumes the bus carried on at the pace
        # past journeys kept from there, which is the honest guess about a
        # stretch nobody watched. It is also the safer one: pushing the
        # arrival later is what puts a child on the kerb after the bus has
        # gone.
        status, age = parse_bus_status(info.get("stsMsg"))
        if status == STATUS_INACTIVE:
            # Nothing is reporting, so the last position is not a claim about
            # where the bus is, at any age.
            return None
        observed = local_now - timedelta(minutes=age) if age else local_now

        journey = self._approach.get((child_id, run, local_now.date()))
        elapsed = None
        heading = None
        if journey and journey.track:
            elapsed = int((observed - journey.track[0][0]).total_seconds())
            # Which way the bus is going right now, so a past sample taken on
            # the other side of a U-turn cannot claim to be where it is.
            heading = heading_of(
                [(point_lat, point_lon) for _, point_lat, point_lon in journey.track]
                + [(lat, lon)]
            )

        radius = (
            ROUTE_MATCH_RADIUS_KM if self.distance_in_km else ROUTE_MATCH_RADIUS_MILES
        )
        remainders = sorted(
            left
            for item in self._arrivals.get(child_id, [])
            if item.run == run
            and not item.substitute
            and item.track
            and (
                left := nearest_remaining(
                    item.track, lat, lon, elapsed, radius, heading=heading
                )
            )
            is not None
        )
        if len(remainders) < MIN_ROUTE_SAMPLES:
            return None

        usual, _ = _reject_outliers(remainders, floor=OUTLIER_FLOOR_MINUTES * 60)
        middle = _median(usual)
        # Agreement among a handful of past journeys is not certainty.
        floor = ROUTE_BAND_FLOOR_SECONDS
        estimate = observed + timedelta(seconds=middle)
        if estimate <= local_now:
            # By this reckoning the bus is already due, which after a long
            # freeze it may well be. Saying nothing lets a basis that is
            # anchored to a known instant answer instead.
            return None
        return (
            estimate,
            len(remainders),
            observed + timedelta(seconds=min(usual[0], middle - floor)),
            observed + timedelta(seconds=max(usual[-1], middle + floor)),
        )

    def _anchored_arrival(
        self, child_id: int, run: str, local_now: datetime
    ) -> tuple[datetime, float, int, datetime, datetime] | None:
        """Estimate arrival from the live approach, or None if not applicable.

        Applies only while this run's bus has crossed a rung today, is still
        closing, and has not yet arrived.  Returns the crossing time plus the
        typical leg from that rung, alongside the rung's distance and how many
        past journeys back it — so an early bus is reported early instead of
        being averaged back towards the usual clock time.
        """
        approach = self._approach.get((child_id, run, local_now.date()))
        if approach is None or not approach.crossings:
            return None

        # Tightest rung first: the closer the bus was when it crossed, the less
        # of the journey is left to vary.
        for rung in sorted(approach.crossings, reverse=True):
            legs = sorted(
                item.legs[rung]
                for item in self._arrivals.get(child_id, [])
                if item.run == run and rung in item.legs and not item.substitute
            )
            if legs:
                break
        else:
            return None

        crossed = dt_util.as_local(approach.crossings[rung])
        legs, _ = _reject_outliers(legs, floor=OUTLIER_FLOOR_MINUTES * 60)
        estimate = crossed + timedelta(seconds=_median(legs))
        # A bus already overdue against this estimate has arrived, or is about
        # to; leave it be rather than reporting a time in the past.
        if estimate <= local_now:
            return None
        return (
            estimate,
            self._ladder[rung],
            len(legs),
            crossed + timedelta(seconds=legs[0]),
            crossed + timedelta(seconds=legs[-1]),
        )

    def _service_days(self, child_id: int) -> frozenset[int]:
        """Return the weekdays this rider's bus is believed to run.

        Weekdays by default, plus any day an arrival has actually been seen on.
        A Friday evening prediction used to read "tomorrow 08:01", because the
        search only looked one day ahead and nothing knew about weekends.

        Learned rather than hardcoded, so a route that genuinely runs at the
        weekend keeps working once it has been observed doing so. The default
        cannot be inferred the other way round: a rider who happens not to
        have ridden on a Wednesday yet must not lose Wednesdays.
        """
        seen = {
            dt_util.as_local(item.arrival).weekday()
            for item in self._arrivals.get(child_id, [])
        }
        return frozenset(seen | set(range(SCHOOL_WEEK)))

    def _learned_time(
        self, child_id: int, run: str
    ) -> tuple[time | None, int, int | None, int]:
        """Return the typical arrival for a run, its spread, and outliers cut.

        Badly late days are discarded before the median is taken.  The median
        already resists them, but they would still widen the reported spread
        and, if several accumulated, drag the prediction — so they are excluded
        from the calculation while remaining in history.
        """
        times = sorted(
            dt_util.as_local(item.arrival).hour * 60
            + dt_util.as_local(item.arrival).minute
            for item in self._arrivals.get(child_id, [])
            if item.run == run and not item.substitute
        )
        if not times:
            return None, 0, None, 0

        kept, excluded = _reject_outliers(times)
        middle = _median(kept)
        spread = kept[-1] - kept[0]
        self._bounds[(child_id, run)] = (
            time(hour=kept[0] // 60, minute=kept[0] % 60),
            time(hour=kept[-1] // 60, minute=kept[-1] % 60),
        )
        return time(hour=middle // 60, minute=middle % 60), len(kept), spread, excluded
