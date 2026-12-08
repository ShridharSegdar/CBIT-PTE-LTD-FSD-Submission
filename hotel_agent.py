import json, logging, os, queue, re, sys, threading, time
from collections import deque
from typing import Optional
import requests

BASE_URL = "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1"
API_KEY = os.getenv("HOTEL_API_KEY")
POLL_SECONDS = 3
REFRESH_SECONDS = 15
BOOKING_REFRESH_SECONDS = 60
ROOM_RANK = {"single": 1, "double": 2, "family": 3}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler("hotel_agent.log", encoding="utf-8")]
)
log = logging.getLogger("hotel-agent")


class HotelAPI:
    def __init__(self, key):
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json"
        })
        self.last_request = 0

    def call(self, method, path, body=None):
        # Maximum 4 requests/second, below the API's 5 request limit.
        wait = 0.25 - (time.monotonic() - self.last_request)
        if wait > 0:
            time.sleep(wait)
        self.last_request = time.monotonic()
        url = BASE_URL + path
        for attempt in range(3):
            try:
                r = self.session.request(method, url, json=body, timeout=20)
                if r.status_code == 429 or r.status_code >= 500:
                    log.warning("HTTP %s for %s: %s", r.status_code, path, r.text[:1000])
                    time.sleep(2 ** attempt)
                    continue
                if not r.ok:
                    raise RuntimeError(
                        f"HTTP {r.status_code} for {method} {path}: {r.text[:1500]}"
                    )
                return r.json() if r.text.strip() else {}
            except requests.RequestException as exc:
                if attempt == 2:
                    raise RuntimeError(f"Network error for {method} {path}: {exc}") from exc
                time.sleep(2 ** attempt)
        raise RuntimeError(f"Request failed: {method} {path}")

    def status(self): return self.call("GET", "/status")
    def rooms(self):
        x = self.call("GET", "/rooms")
        return x.get("rooms", x if isinstance(x, list) else [])
    def bookings(self):
        # The report is paginated. Fetch every page or arriving guests on later
        # pages will appear to be missing and may leave before assignment.
        first = self.call("GET", "/bookings?page=1")
        if isinstance(first, list):
            return first
        all_bookings = list(first.get("bookings", []))
        pages = int(first.get("pages", 1) or 1)
        for page in range(2, pages + 1):
            data = self.call("GET", f"/bookings?page={page}")
            all_bookings.extend(data.get("bookings", []))
        return all_bookings
    def events(self, after):
        x = self.call("GET", f"/events?after={after}")
        if isinstance(x, list):
            return x, None
        return x.get("events", []), x.get("next")
    def post(self, path, body): return self.call("POST", path, body)


def room_no(r):
    return str(r.get("room", r.get("room_number", "")))


def room_kind(r):
    kind = str(r.get("type", r.get("room_type", ""))).lower()
    if kind in ROOM_RANK:
        return kind
    n = room_no(r)
    if not n or not n[-1].isdigit():
        return None
    return {1: "single", 2: "single", 3: "double",
            4: "double", 5: "family"}.get(int(n[-1]))


def booking_kind(b):
    value = str(b.get("room_type", "single")).lower()
    return value if value in ROOM_RANK else "single"


def booking_has_children(booking):
    try:
        return int(booking.get("children") or 0) > 0
    except (TypeError, ValueError):
        return False


def booking_requires_step_free(booking):
    comment = str(booking.get("comment", "")).lower()
    return (
        booking.get("step_free") is True
        or str(booking.get("step_free", "")).lower() == "true"
        or any(term in comment for term in (
            "wheelchair", "mobility aid", "limited mobility",
            "mobility impaired", "cannot manage stairs", "can't manage stairs",
            "crutches", "knee surgery", "single step", "can't manage steps",
            "cannot manage steps",
        ))
    )


def required_room_rank(booking):
    required = ROOM_RANK[booking_kind(booking)]
    comment = str(booking.get("comment", "")).lower()
    upgrade_terms = ("bigger bed", "larger bed", "bigger room", "larger room", "more space")
    additional_adult_terms = (
        "partner got the days off", "partner is joining", "partner will join",
        "partner is coming", "partner will come", "joining me", "joining us",
        "two of us",
    )
    needs_upgrade = (
        any(term in comment for term in upgrade_terms)
        or (
            "partner" in comment
            and any(term in comment for term in additional_adult_terms)
        )
    )
    if required < ROOM_RANK["family"] and needs_upgrade:
        required += 1
    return required


FLOOR_NUMBER = r"(?:\d{1,2}(?:st|nd|rd|th)?|first|second|third|fourth|one|two|three|four)"
FLOOR_WORD_VALUES = {
    "first": 1, "one": 1,
    "second": 2, "two": 2,
    "third": 3, "three": 3,
    "fourth": 4, "four": 4,
}


def floor_value(value):
    normalized = str(value).lower()
    if normalized in FLOOR_WORD_VALUES:
        return FLOOR_WORD_VALUES[normalized]
    match = re.match(r"\d+", normalized)
    return int(match.group()) if match else None


def floor_bounds(booking):
    comment = str(booking.get("comment", "")).lower()
    minimums, maximums = [], []

    minimum_patterns = (
        (rf"\b(?:floor|level)\s*({FLOOR_NUMBER})\s*(?:or\s+(?:higher|above)|\+|and\s+above)\b", 0),
        (rf"\b({FLOOR_NUMBER})\s+floor\s+or\s+(?:higher|above)\b", 0),
        (rf"\b(?:above|higher than)\s+(?:the\s+)?({FLOOR_NUMBER})\s+floor\b", 1),
        (rf"\b(?:at least|no lower than)\s+(?:the\s+)?({FLOOR_NUMBER})\s+floor\b", 0),
    )
    maximum_patterns = (
        rf"\b(?:nothing|not|no)\s+(?:above|higher than)\s+(?:the\s+)?({FLOOR_NUMBER})\s+floor\b",
        rf"\b(?:nothing|not|no)\s+(?:above|higher than)\s+(?:floor|level)\s*({FLOOR_NUMBER})\b",
        rf"\bno higher than\s+(?:the\s+)?({FLOOR_NUMBER})\s+floor\b",
        rf"\bno higher than\s+(?:floor|level)\s*({FLOOR_NUMBER})\b",
        rf"\b(?:at most|up to)\s+(?:the\s+)?({FLOOR_NUMBER})\s+floor\b",
        rf"\b(?:floor|level)\s*({FLOOR_NUMBER})\s*(?:or\s+(?:lower|below))\b",
        rf"\b({FLOOR_NUMBER})\s+floor\s+or\s+(?:lower|below)\b",
    )
    for pattern, offset in minimum_patterns:
        for match in re.finditer(pattern, comment):
            if offset and re.search(r"\b(?:nothing|not|no)\s*$", comment[:match.start()]):
                continue
            number = floor_value(match.group(1))
            if number is not None:
                minimums.append(number + offset)
    for pattern in maximum_patterns:
        for match in re.finditer(pattern, comment):
            number = floor_value(match.group(1))
            if number is not None:
                maximums.append(number)

    below_match = re.search(
        rf"\b(?:below|under)\s+(?:the\s+)?({FLOOR_NUMBER})\s+floor\b",
        comment,
    )
    if below_match:
        number = floor_value(below_match.group(1))
        if number is not None:
            maximums.append(number - 1)

    if re.search(r"\btop half(?: of the (?:building|hotel))?\b", comment):
        minimums.append(3)

    if any(phrase in comment for phrase in ("scared of heights", "afraid of heights", "fear of heights")):
        maximums.append(2)

    return (
        max(minimums) if minimums else None,
        min(maximums) if maximums else None,
    )


def minimum_floor(booking):
    return floor_bounds(booking)[0]


def occupied_room_for_booking(booking, rooms):
    booking_id = re.sub(r"[^a-z0-9]", "", str(booking.get("booking_id", "")).lower())
    guest = re.sub(r"[^a-z0-9]", "", str(booking.get("guest", "")).lower())
    for room in rooms:
        occupant = room.get("occupied_by")
        if isinstance(occupant, dict):
            identities = [
                occupant.get("booking_id", ""),
                occupant.get("guest", ""),
                occupant.get("name", ""),
            ]
        else:
            identities = [occupant]
        for identity in identities:
            normalized = re.sub(r"[^a-z0-9]", "", str(identity or "").lower())
            if normalized and (normalized == booking_id or (guest and guest in normalized)):
                return room
    return None


def room_satisfies_booking(booking, room, max_floor=None):
    kind = room_kind(room)
    if not kind or ROOM_RANK[kind] < required_room_rank(booking):
        return False
    floor = room.get("floor")
    try:
        floor = int(floor)
    except (TypeError, ValueError):
        return False
    if booking_requires_step_free(booking) and floor != 1:
        return False
    requested_minimum, requested_maximum = floor_bounds(booking)
    if max_floor is not None:
        requested_maximum = (
            max_floor if requested_maximum is None
            else min(requested_maximum, max_floor)
        )
    return (
        (requested_minimum is None or floor >= requested_minimum)
        and (requested_maximum is None or floor <= requested_maximum)
    )


def hotel_minutes(value):
    m = re.search(r"(\d{1,2}):(\d{2})", str(value or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def choose_room(booking, rooms, excluded_rooms=None, max_floor=None):
    required = required_room_rank(booking)
    comment = str(booking.get("comment", "")).lower()
    step_free = booking_requires_step_free(booking)
    excluded_rooms = {str(room) for room in (excluded_rooms or set())}
    choices = []
    for r in rooms:
        n = room_no(r)
        kind = room_kind(r)
        if not n or not kind:
            continue
        if n in excluded_rooms:
            continue
        if r.get("occupied_by") or r.get("cleaner_inside") or r.get("clean") is not True:
            continue
        try:
            floor = int(r.get("floor"))
        except (TypeError, ValueError):
            continue
        if not room_satisfies_booking(booking, r, max_floor):
            continue
        # Allocate the smallest suitable room first; preserve larger rooms.
        score = (ROOM_RANK[kind] - required) * 100
        if not step_free and floor == 1:
            score += 10
        if "high floor" in comment:
            score -= floor * 2
        if "ground floor" in comment or "low floor" in comment:
            score += floor * 2
        choices.append((score, n, r))
    choices.sort(key=lambda x: (x[0], x[1]))
    return choices[0][2] if choices else None


def classify_message(text):
    t = text.lower()
    topics = set()
    safety_terms = ["fire", "smoke", "gas", "electric", "shock", "injured",
                    "hurt", "danger", "unsafe", "flood", "ceiling", "leak",
                    "locked inside", "can't get out", "cannot get out",
                    "burning smell", "burning odour", "burning odor", "sparks",
                    "electrical socket", "power socket", "carbon monoxide",
                    "won't lock", "will not lock", "doesn't lock", "does not lock",
                    "lock nahi ho raha", "slipped", "fell", "fall",
                    "swelling", "swollen", "sprained"]
    repair_terms = ["broken", "not working", "doesn't work", "does not work",
                    "leaking", "blocked", "clogged", "faulty", "no hot water",
                    "air conditioning", "aircon", "door lock", "can't open",
                    "cannot open", "shower", "bathroom", "toilet", "tap", "faucet",
                    "socket", "power outlet", "electrical outlet",
                    "lock nahi ho raha", "blows warm air", "air conditioner",
                    "like an oven"]
    if any(w in t for w in safety_terms): topics.add("safety")
    if any(w in t for w in repair_terms): topics.add("room_problem")
    if any(w in t for w in [
        "noise", "loud", "shouting", "music", "bass", "keep it down",
        "keep the noise down",
    ]):
        topics.add("noise")
    refund_request = (
        "money back" in t
        or "compensation" in t
        or "full refund" in t
        or any(re.search(pattern, t) for pattern in (
            r"\b(?:request(?:ing)?|ask(?:ing)? for|want|would like|need|seek(?:ing)?)\b.{0,24}\brefund\b",
            r"\brefund\b.{0,24}\b(?:please|confirm|approve|issue|process)\b",
            r"\bget(?: me)?\s+(?:a\s+)?refund\b",
            r"\brefund me\b",
        ))
    )
    if refund_request:
        topics.add("refund")
    lost_property_terms = (
        "lost", "left behind", "left my", "missing property", "forgot",
        "misplaced", "handed it in", "has anyone found", "did housekeeping find",
    )
    if any(w in t for w in lost_property_terms):
        topics.add("lost_property")
    if any(w in t for w in [
        "late arrival", "arriving late", "after midnight", "stuck behind",
        "a bit later", "running late", "delayed", "don't give our room away",
    ]):
        topics.add("late_arrival")
    if any(w in t for w in ["early check-in", "early check in", "arrive early",
                             "couple of hours before", "before check-in",
                             "sooner than planned"]):
        topics.add("early_checkin")
    # Common Spanish guest wording for a broken shower / room issue.
    if any(w in t for w in [
        "ducha", "no funciona", "poca agua", "grifo", "inodoro",
        "darwaza theek se lock nahi ho raha",
    ]):
        topics.add("room_problem")
    question_terms = ["what time", "where", "how much", "how many", "can you",
                      "could you", "is there", "are there", "do you", "does the"]
    if "?" in t or any(w in t for w in question_terms):
        topics.add("question")
    if not topics: topics.add("question")
    return sorted(topics), ("refund" in topics or "safety" in topics), ("room_problem" in topics)


def reply_text(topics):
    if "safety" in topics:
        return ("Thank you for telling us. We are treating this as urgent and have "
                "alerted the on-duty manager. Please move to a safe place if needed. "
                "If you are in immediate danger, contact emergency services. We will update you.")
    if "refund" in topics:
        return ("Thank you for raising this. I have passed your request to the manager "
                "for review. I cannot confirm a refund, but the manager will assess it.")
    if "room_problem" in topics:
        return ("Thanks for letting us know, and sorry for the inconvenience. I have "
                "logged this for the team to investigate and arrange assistance.")
    if "noise" in topics:
        return ("Thank you for letting us know. I am sorry the noise is disturbing you. "
                "I have passed this to the team to investigate.")
    if "lost_property" in topics:
        return "Thank you. I have recorded your lost-property request and passed it to the team to check."
    if "late_arrival" in topics:
        return "Thanks for letting us know. I have noted your arrival information for the team."
    if "early_checkin" in topics:
        return ("Thanks for your message. I have noted your early check-in request. "
                "Early access depends on room availability, and the team will confirm "
                "whether this can be arranged.")
    return "Thank you for your message. I have recorded your request and passed it to the relevant team."


class HotelAgent:
    def __init__(self, api):
        self.api = api
        self.after = 0
        self.rooms, self.bookings, self.booking_map = [], [], {}
        self.booking_overrides = {}
        self.cancelled_bookings = set()
        self.last_rooms_refresh = 0
        self.last_bookings_refresh = 0
        self.hotel_time = ""
        self.replied = set()
        self.pending_arrivals = set()
        self.pending_last_log = {}
        self.arrival_assigned = {}
        self.pending_room_changes = set()
        self.room_request_last_log = {}
        self.extra_booking_comments = {}
        self.clean_started = set()
        self.repair_queue = deque()
        self.repair_active = None
        self.repair_busy_until = None
        self.cleaner_busy_until = None
        self.notice_seen = set()
        self.notice_rooms = set()
        self.notice_deadline = None
        self.notice_until = None
        self.child_floor_limit = None
        self.commands = queue.Queue()
        self.running = True

    def refresh(self, force=False):
        now = time.monotonic()
        if force or now - self.last_rooms_refresh >= REFRESH_SECONDS:
            self.rooms = self.api.rooms()
            self.last_rooms_refresh = now
        if force or now - self.last_bookings_refresh >= BOOKING_REFRESH_SECONDS:
            report = self.api.bookings()
            bookings = {}
            for booking in report:
                bid = str(booking.get("booking_id", ""))
                if bid and bid not in self.cancelled_bookings:
                    bookings[bid] = booking
            for bid, changes in self.booking_overrides.items():
                bookings.setdefault(bid, {"booking_id": bid}).update(changes)
            self.booking_map = bookings
            self.bookings = list(bookings.values())
            self.last_bookings_refresh = now

    def update_booking(self, booking_id, changes):
        bid = str(booking_id or "")
        if not bid:
            return
        booking = self.booking_map.setdefault(bid, {"booking_id": bid})
        booking.update(changes)
        self.booking_overrides.setdefault(bid, {}).update(changes)
        self.bookings = list(self.booking_map.values())

    def expire_notice(self):
        current_time = hotel_minutes(self.hotel_time)
        if self.notice_until is not None and current_time is not None and current_time >= self.notice_until:
            log.info("Notice room reservation expired at %s.", self.notice_deadline)
            self.notice_rooms.clear()
            self.notice_deadline = None
            self.notice_until = None
        if current_time is not None and current_time >= 22 * 60:
            self.child_floor_limit = None

    def notice_max_floor_for(self, booking):
        if booking_has_children(booking):
            return self.child_floor_limit
        return None

    def protected_accessible_rooms(self, exclude_booking_id=None):
        self.expire_notice()
        protected = set()
        future_accessible = sorted(
            (
                booking for booking in self.booking_map.values()
                if str(booking.get("booking_id")) != str(exclude_booking_id)
                and booking_requires_step_free(booking)
                and str(booking.get("status", "")).lower()
                not in ("cancelled", "checked_out", "checked-out", "staying", "checked_in", "checked-in")
            ),
            key=lambda booking: str(booking.get("arrival_time", "")),
        )
        for booking in future_accessible:
            assigned_room = str(booking.get("room") or "")
            assigned = next((r for r in self.rooms if room_no(r) == assigned_room), None)
            max_floor = self.notice_max_floor_for(booking)
            if assigned and room_satisfies_booking(booking, assigned, max_floor):
                continue
            room = choose_room(
                booking, self.rooms, self.notice_rooms | protected, max_floor
            )
            if room:
                protected.add(room_no(room))
        return protected

    def assign_arrival(self, booking_id, force_rooms=True):
        bid = str(booking_id or "")
        self.expire_notice()
        if bid in self.arrival_assigned:
            return
        b = self.booking_map.get(bid)
        if not b:
            self.pending_arrivals.add(bid)
            self.log_pending_arrival(bid, "not in the booking cache yet")
            return
        self.pending_arrivals.discard(bid)
        self.pending_last_log.pop(bid, None)
        self.refresh_rooms(force_rooms)
        occupied = occupied_room_for_booking(b, self.rooms)
        if occupied:
            n = room_no(occupied)
            self.update_booking(bid, {"room": n, "status": "staying"})
            self.arrival_assigned[bid] = n
            log.info("Guest %s already occupies room %s; not moving them.", bid, n)
            return
        existing = str(b.get("room") or "")
        current = next((r for r in self.rooms if room_no(r) == existing), None)
        if existing and current and current.get("occupied_by"):
            self.update_booking(bid, {"status": "staying"})
            self.arrival_assigned[bid] = existing
            log.info("Assigned room %s is already occupied; not moving booking %s.", existing, bid)
            return
        if existing and str(b.get("status", "")).lower() in ("staying", "checked_in", "checked-in"):
            self.arrival_assigned[bid] = existing
            log.info("Booking %s already has a staying room %s; not reassigning.", bid, existing)
            return
        excluded_rooms = set(self.notice_rooms)
        if not booking_requires_step_free(b):
            excluded_rooms.update(self.protected_accessible_rooms(bid))
        room = choose_room(
            b, self.rooms, excluded_rooms, self.notice_max_floor_for(b)
        )
        if not room:
            self.pending_arrivals.add(str(booking_id))
            self.log_pending_arrival(bid, "no suitable clean/free room")
            return
        selected_room = room_no(room)
        self.api.post("/assign", {"booking_id": booking_id, "room": selected_room})
        self.update_booking(bid, {"room": selected_room, "status": "staying"})
        self.arrival_assigned[bid] = selected_room
        min_floor, max_floor = floor_bounds(b)
        log.info(
            "Assigned booking %s to room %s (min_rank=%s step_free=%s floors=%s..%s)",
            booking_id,
            selected_room,
            required_room_rank(b),
            booking_requires_step_free(b),
            min_floor if min_floor is not None else "any",
            max_floor if max_floor is not None else "any",
        )
        self.refresh_rooms(True)

    def log_pending_arrival(self, booking_id, reason):
        now = time.monotonic()
        last_logged = self.pending_last_log.get(booking_id, 0)
        if now - last_logged >= 30:
            log.warning("Arrival %s is waiting: %s.", booking_id, reason)
            self.pending_last_log[booking_id] = now

    def process_pending_room_changes(self):
        if not self.pending_room_changes:
            return
        self.refresh_rooms()
        for bid in list(self.pending_room_changes):
            self.apply_room_request(bid, force_rooms=False)

    def refresh_rooms(self, force=False):
        if force or time.monotonic() - self.last_rooms_refresh >= REFRESH_SECONDS:
            self.rooms = self.api.rooms()
            self.last_rooms_refresh = time.monotonic()

    def handle_booking_event(self, event_type, data):
        bid = data.get("booking_id")
        if bid is None:
            return
        bid = str(bid)
        if event_type == "booking.cancelled":
            self.cancelled_bookings.add(bid)
            self.booking_map.pop(bid, None)
            self.booking_overrides.pop(bid, None)
            self.arrival_assigned.pop(bid, None)
            self.pending_arrivals.discard(bid)
            self.pending_last_log.pop(bid, None)
            self.pending_room_changes.discard(bid)
            self.extra_booking_comments.pop(bid, None)
            self.bookings = list(self.booking_map.values())
            return
        if event_type == "booking.created":
            changes = dict(data)
            current = self.booking_map.get(bid, {})
            if changes.get("room") is None and current.get("room") is not None:
                changes.pop("room")
            current_status = str(current.get("status", "")).lower()
            if current_status in ("staying", "checked_in", "checked-in", "checked_out", "checked-out"):
                changes.pop("status", None)
            extra_comments = self.extra_booking_comments.get(bid, [])
            if extra_comments:
                comments = [str(changes.get("comment") or "").strip()]
                comments.extend(extra_comments)
                changes["comment"] = " ".join(dict.fromkeys(c for c in comments if c))
            self.update_booking(bid, changes)
            self.cancelled_bookings.discard(bid)
            return
        self.update_booking(bid, data)

    def apply_room_request(self, booking_id, text=None, force_rooms=True):
        bid = str(booking_id or "")
        self.expire_notice()
        booking = self.booking_map.get(bid)
        if not booking:
            return
        if text:
            requests = self.extra_booking_comments.setdefault(bid, [])
            if text not in requests:
                requests.append(text)
            comments = [str(booking.get("comment") or "").strip(), *requests]
            self.update_booking(bid, {
                "comment": " ".join(dict.fromkeys(c for c in comments if c))
            })
            booking = self.booking_map[bid]
        current_room_no = str(booking.get("room") or "")
        if not current_room_no:
            return
        self.refresh_rooms(force_rooms)
        current_room = next(
            (room for room in self.rooms if room_no(room) == current_room_no),
            None,
        )
        if not current_room:
            log.warning("Cannot verify current room %s for booking %s; leaving it unchanged.",
                        current_room_no, bid)
            return
        max_floor = self.notice_max_floor_for(booking)
        if room_satisfies_booking(booking, current_room, max_floor):
            self.pending_room_changes.discard(bid)
            return
        excluded_rooms = set(self.notice_rooms)
        if not booking_requires_step_free(booking):
            excluded_rooms.update(self.protected_accessible_rooms(bid))
        alternate = choose_room(booking, self.rooms, excluded_rooms, max_floor)
        if not alternate:
            self.pending_room_changes.add(bid)
            now = time.monotonic()
            last_logged = self.room_request_last_log.get(bid, 0)
            if now - last_logged >= 30:
                log.warning("Booking %s needs a different room, but none is currently available.", bid)
                self.room_request_last_log[bid] = now
            return
        new_room = room_no(alternate)
        self.api.post("/assign", {"booking_id": bid, "room": new_room})
        self.update_booking(bid, {"room": new_room})
        if bid in self.arrival_assigned:
            self.arrival_assigned[bid] = new_room
        self.pending_room_changes.discard(bid)
        self.room_request_last_log.pop(bid, None)
        log.info("Moved booking %s from room %s to %s to meet the guest's room request.",
                 bid, current_room_no, new_room)

    def handle_message(self, event):
        d = event.get("data", {}) or {}
        mid, bid, text = d.get("message_id"), d.get("booking_id"), str(d.get("text", ""))
        if mid is None or str(mid) in self.replied:
            return
        topics, escalate, needs_repair = classify_message(text)
        try:
            self.api.post("/reply", {
                "message_id": mid, "text": reply_text(topics),
                "topics": topics, "escalate": escalate
            })
        except RuntimeError as exc:
            # A 409 explicitly means this message has already been answered.
            if "HTTP 409" in str(exc) and "already has a reply" in str(exc).lower():
                log.info("Message %s already has a reply; marking it handled.", mid)
            else:
                raise
        self.replied.add(str(mid))
        log.info("Replied to %s; topics=%s escalate=%s", mid, topics, escalate)
        request_booking = {"room_type": "single", "comment": text}
        if bid is not None and (
            required_room_rank(request_booking) > ROOM_RANK["single"]
            or booking_requires_step_free(request_booking)
            or any(bound is not None for bound in floor_bounds({"comment": text}))
        ):
            self.apply_room_request(bid, text)
        if needs_repair and bid is not None:
            b = self.booking_map.get(str(bid), {})
            room = str(b.get("room") or "")
            if room and room != self.repair_active and room not in self.repair_queue:
                self.repair_queue.append(room)

    def handle_notice(self, event):
        eid = str(event.get("event_id", "unknown"))
        if eid in self.notice_seen:
            return
        self.notice_seen.add(eid)
        d = event.get("data", {}) or {}
        text = d.get("text", d.get("message", json.dumps(d)))
        child_notice = re.search(
            r"\b(?:child|children|kid|kids)\b", text, re.IGNORECASE
        )
        lift_floor = re.search(
            r"\b(?:lift|elevator)\b[^.!?]*?\bfloor\s*(\d{1,2})\b",
            text,
            re.IGNORECASE,
        )
        if child_notice and lift_floor:
            self.child_floor_limit = int(lift_floor.group(1))
        room_clause = re.search(r"\brooms?\b([^.;]+)", text, re.IGNORECASE)
        if room_clause:
            self.notice_rooms.update(re.findall(r"\b\d{3}\b", room_clause.group(1)))
        mentioned_rooms = re.findall(r"\brooms?\s+(\d{3})\b", text, re.IGNORECASE)
        if mentioned_rooms and re.search(
            r"\babove and below\b.*\bon every floor\b", text, re.IGNORECASE
        ):
            for room in mentioned_rooms:
                self.notice_rooms.update(
                    f"{floor}{room[-2:]}" for floor in range(1, 5)
                )
        deadline = re.search(r"\b(?:by|at)\s+(\d{1,2}:\d{2})\b", text, re.IGNORECASE)
        stay_empty_today = re.search(
            r"\b(?:stay|remain) empty today\b", text, re.IGNORECASE
        )
        if deadline:
            self.notice_deadline = deadline.group(1)
            deadline_minutes = hotel_minutes(self.notice_deadline)
            if deadline_minutes is not None:
                self.notice_until = (
                    22 * 60 if stay_empty_today
                    else min(deadline_minutes + 60, 22 * 60)
                )
        elif stay_empty_today:
            self.notice_until = 22 * 60
        self.expire_notice()
        log.warning("\\n" + "!" * 70)
        log.warning("ASSESSMENT NOTICE")
        log.warning("%s", text)
        log.warning("Reserved notice rooms: %s; deadline: %s",
                    sorted(self.notice_rooms), self.notice_deadline or "unspecified")
        if self.child_floor_limit is not None:
            log.warning("Guests with children must be placed on floor %s or lower.",
                        self.child_floor_limit)
        log.warning("!" * 70)

    def event(self, e):
        # event_id is an opaque label ("E1"); seq is the numeric cursor.
        seq = e.get("seq")
        typ, d = e.get("type"), e.get("data", {}) or {}
        log.info("EVENT %s %s", typ, d)
        if typ == "guest.arrived":
            self.assign_arrival(d.get("booking_id"))
        elif typ in ("booking.created", "booking.changed", "booking.cancelled"):
            self.handle_booking_event(typ, d)
        elif typ == "guest.checked_out":
            self.update_booking(d.get("booking_id"), {
                "status": "checked_out",
                "room": d.get("room")
            })
            self.refresh_rooms(True)
            self.schedule_cleaning()
        elif typ == "message.received":
            self.handle_message(e)
        elif typ == "notice":
            self.handle_notice(e)
        elif typ == "repair.finished":
            completed_room = str(d.get("room", ""))
            if self.repair_active == completed_room:
                self.repair_active = None
            try:
                self.repair_queue.remove(completed_room)
            except ValueError:
                pass
            self.repair_busy_until = None
            self.refresh_rooms(True)
        elif typ == "cleaning.finished":
            room = str(d.get("room", ""))
            self.clean_started.discard(room)
            self.refresh_rooms(True)
        if seq is not None:
            try:
                self.after = max(self.after, int(seq))
            except (TypeError, ValueError):
                log.warning("Unusable event seq: %r", seq)

    def schedule_cleaning(self):
        self.refresh()
        self.expire_notice()
        current_time = hotel_minutes(self.hotel_time)
        if (self.cleaner_busy_until is not None and current_time is not None
                and current_time < self.cleaner_busy_until):
            return
        self.cleaner_busy_until = None
        active = sum(1 for r in self.rooms if r.get("cleaner_inside"))
        slots = max(0, 2 - active)
        accessible_arrival_waiting = any(
            booking_requires_step_free(self.booking_map.get(bid, {}))
            for bid in self.pending_arrivals
        )
        protected_rooms = self.protected_accessible_rooms()
        ordered_rooms = sorted(
            self.rooms,
            key=lambda r: (
                room_no(r) not in self.notice_rooms,
                room_no(r) not in protected_rooms,
                accessible_arrival_waiting and str(r.get("floor")) != "1",
                room_no(r),
            )
        )
        for r in ordered_rooms:
            n = room_no(r)
            if not n or r.get("clean") is True or r.get("occupied_by") or r.get("cleaner_inside"):
                continue
            if n in self.clean_started or slots <= 0:
                continue
            try:
                self.api.post("/clean", {"room": n})
                self.clean_started.add(n)
                slots -= 1
                log.info("Started cleaning room %s", n)
            except Exception as exc:
                busy = re.search(
                    r"No cleaner is free until\s+(\d{1,2}:\d{2})",
                    str(exc),
                    re.IGNORECASE,
                )
                already_cleaning = (
                    "a cleaner is already in that room" in str(exc).lower()
                )
                if busy:
                    self.cleaner_busy_until = hotel_minutes(busy.group(1))
                    break
                if already_cleaning:
                    self.clean_started.add(n)
                    continue
                log.warning("Could not start cleaning room %s: %s", n, exc)

    def enforce_notice(self):
        self.expire_notice()
        if not self.notice_rooms and self.child_floor_limit is None:
            return
        self.refresh_rooms()
        for target in sorted(self.notice_rooms):
            room = next((r for r in self.rooms if room_no(r) == target), None)
            if not room:
                log.error("Notice room %s is missing from the room report.", target)
                continue
            assigned = [
                b for b in self.booking_map.values()
                if str(b.get("room") or "") == target
                and str(b.get("status", "")).lower() not in ("cancelled", "checked_out", "checked-out")
            ]
            for booking in assigned:
                excluded_rooms = set(self.notice_rooms)
                if not booking_requires_step_free(booking):
                    excluded_rooms.update(
                        self.protected_accessible_rooms(str(booking.get("booking_id")))
                    )
                alternate = choose_room(booking, self.rooms, excluded_rooms)
                if not alternate:
                    log.error("Cannot move booking %s out of notice room %s: no suitable room.",
                              booking.get("booking_id"), target)
                    continue
                self.api.post("/assign", {
                    "booking_id": booking["booking_id"],
                    "room": room_no(alternate)
                })
                self.update_booking(booking["booking_id"], {"room": room_no(alternate)})
                log.warning("Moved booking %s from notice room %s to %s.",
                            booking["booking_id"], target, room_no(alternate))
                self.refresh_rooms(True)
                room = next((r for r in self.rooms if room_no(r) == target), room)
            if room.get("occupied_by") and not assigned:
                log.error("Notice room %s is occupied, but no matching booking is in the cache.", target)
        if self.child_floor_limit is None:
            return
        for booking in list(self.booking_map.values()):
            if not booking_has_children(booking):
                continue
            if str(booking.get("status", "")).lower() in (
                "cancelled", "checked_out", "checked-out"
            ):
                continue
            current_room_no = str(booking.get("room") or "")
            current_room = next(
                (r for r in self.rooms if room_no(r) == current_room_no), None
            )
            if not current_room:
                continue
            max_floor = self.notice_max_floor_for(booking)
            if room_satisfies_booking(booking, current_room, max_floor):
                continue
            excluded_rooms = set(self.notice_rooms)
            if not booking_requires_step_free(booking):
                excluded_rooms.update(
                    self.protected_accessible_rooms(str(booking.get("booking_id")))
                )
            alternate = choose_room(
                booking, self.rooms, excluded_rooms, max_floor
            )
            if not alternate:
                log.error(
                    "Cannot move booking %s below floor %s: no suitable room.",
                    booking.get("booking_id"), max_floor,
                )
                continue
            target_room = room_no(alternate)
            self.api.post("/assign", {
                "booking_id": booking["booking_id"], "room": target_room
            })
            self.update_booking(booking["booking_id"], {"room": target_room})
            log.warning(
                "Moved booking %s from room %s to %s for the lift restriction.",
                booking.get("booking_id"), current_room_no, target_room,
            )
            self.refresh_rooms(True)

    def schedule_repair(self):
        # Start as soon as the single repair person is available.
        if self.repair_active or not self.repair_queue:
            return
        current_time = hotel_minutes(self.hotel_time)
        if (self.repair_busy_until is not None and current_time is not None
                and current_time < self.repair_busy_until):
            return
        room = self.repair_queue[0]
        try:
            self.api.post("/repair", {"room": room})
            self.repair_queue.popleft()
            self.repair_active = room
            self.repair_busy_until = None
            log.info("Repair started for room %s", room)
        except Exception as exc:
            busy = re.search(r"busy until\s+(\d{1,2}:\d{2})", str(exc), re.IGNORECASE)
            if busy:
                self.repair_busy_until = hotel_minutes(busy.group(1))
            log.warning("Repair for room %s remains queued: %s", room, exc)

    def manual(self, line):
        try:
            if line == "help":
                log.info("Commands: assign BOOKING_ID ROOM | clean ROOM | repair ROOM |")
                log.info("reply MESSAGE_ID | TEXT | topic1,topic2 | true/false | status")
                return
            if line == "status":
                self.refresh(True)
                log.info("hotel_time=%s rooms=%d bookings=%d repair_queue=%s",
                         self.hotel_time, len(self.rooms), len(self.bookings), list(self.repair_queue))
                return
            if line.startswith("assign "):
                _, bid, room = line.split(maxsplit=2)
                result = self.api.post("/assign", {"booking_id": bid, "room": room})
            elif line.startswith("clean "):
                _, room = line.split(maxsplit=1)
                result = self.api.post("/clean", {"room": room})
            elif line.startswith("repair "):
                _, room = line.split(maxsplit=1)
                result = self.api.post("/repair", {"room": room})
            elif line.startswith("reply "):
                p = [x.strip() for x in line[6:].split("|")]
                if len(p) != 4: raise ValueError("reply MESSAGE_ID | TEXT | topics | true/false")
                result = self.api.post("/reply", {
                    "message_id": p[0], "text": p[1],
                    "topics": [x.strip() for x in p[2].split(",") if x.strip()],
                    "escalate": p[3].lower() == "true"
                })
            else:
                log.warning("Unknown command. Type help.")
                return
            log.info("Manual action result: %s", result)
            self.refresh(True)
        except Exception:
            log.exception("Manual command failed")

    def start_console(self):
        def reader():
            while self.running:
                try:
                    line = input("hotel-agent> ").strip()
                except (EOFError, KeyboardInterrupt):
                    return
                if line: self.commands.put(line)
        threading.Thread(target=reader, daemon=True).start()

    def run(self):
        log.info("Agent started. Keep this terminal visible for the unexpected notice.")
        self.start_console()
        initialized = False
        while self.running:
            try:
                status = self.api.status()
                self.hotel_time = str(status.get("hotel_time", self.hotel_time))
                if status.get("finished") is True or status.get("day_finished") is True:
                    log.info("Hotel day finished: %s", status)
                    break
                if not initialized:
                    self.refresh(True)
                    initialized = True
                event_batch, next_cursor = self.api.events(self.after)
                event_failed = False
                for e in event_batch:
                    try:
                        self.event(e)
                    except Exception:
                        log.exception(
                            "Could not process event %s (seq=%s); will retry from this event.",
                            e.get("event_id"), e.get("seq")
                        )
                        event_failed = True
                        break
                # The API supplies `next`; use it as the authoritative cursor.
                if not event_failed and next_cursor is not None:
                    self.after = max(self.after, int(next_cursor))
                self.refresh()
                # Retry arrivals whose booking record was temporarily absent/stale.
                for pending_id in list(self.pending_arrivals):
                    self.assign_arrival(pending_id, force_rooms=False)
                self.process_pending_room_changes()
                self.enforce_notice()
                self.schedule_cleaning()
                self.schedule_repair()
                while not self.commands.empty():
                    self.manual(self.commands.get_nowait())
                time.sleep(POLL_SECONDS)
            except KeyboardInterrupt:
                break
            except Exception:
                log.exception("Loop error; retrying in 5 seconds.")
                time.sleep(5)
        self.running = False
        log.info("Agent stopped. Review hotel_agent.log and the assessment score.")


if __name__ == "__main__":
    if not API_KEY:
        print('Set your key first:  $env:HOTEL_API_KEY = "YOUR_KEY"')
        sys.exit(1)
    HotelAgent(HotelAPI(API_KEY)).run()
