#!/usr/bin/env python3
"""
mirror_fetch.py — republish CelesTrak satellite data for Location Horizon Science Map.

This runs in GitHub Actions, not in the app. It is the single well-behaved client that talks to
CelesTrak: once per 2-hour update cycle, one request per dataset, no retries on a refusal. Every
copy of the app then reads the republished copy from GitHub Pages, so CelesTrak never sees more
than this one job no matter how many copies of the app exist.

[261204] NOW PUBLISHES OMM JSON, NOT TLE — AND WHY THAT HAD TO HAPPEN

CelesTrak ran out of 5-digit catalog numbers on 2026-07-11. Newly cataloged objects get 6-digit
numbers, and CelesTrak's notice is explicit that GP data is NOT available for those objects in the
TLE format :: ask for FORMAT=tle and it simply leaves them out. No error, no short payload, nothing
that would trip the floors below. The mirror would have gone on publishing a clean, valid, quietly
incomplete file forever, and the Satellites dome would have gone on drawing a sky that was missing
whatever bright object had launched most recently.

Evidence it had already started :: on 261204 the published visual group held 155 objects numbered
00694 to 69591, no alpha-5 designators, and the most recent launch date in satcat-visual.csv was
2026-06-17 — three weeks before the cutoff, and nothing since.

So the GP fetch moved to FORMAT=json, which is CelesTrak's own recommended successor (OMM — the
CCSDS Orbit Mean-Elements Message) and carries the catalog number as a plain integer with no
5-character field to overflow. SatelliteKit 2.1.2, the version pinned in the app, decodes OMM JSON
directly :: Elements is Decodable, ElementsJSON.swift maps the OMM keyword names, and every numeric
field accepts a JSON number OR a quoted string. The app's SatelliteCatalog.parse(_:) is the only
thing on that side that changed.

What it publishes into docs/ (the GitHub Pages root):

    visual.json         CelesTrak's curated "100 (or so) Brightest" group as OMM JSON, republished
                        byte-for-byte as CelesTrak served it. Nothing is reformatted, reordered or
                        added :: the mirror's job is to be a cache, not an author.

    satcat-visual.csv   The SATCAT rows for just the objects present in visual.json, with CelesTrak's
                        header and column order preserved. Same format the full catalog uses, so the
                        app's existing CSV parser needs no change — but ~15 KB instead of ~7 MB,
                        which also keeps this repository from growing by megabytes a day.

    status.json         When the data last actually changed, when SATCAT was last pulled, and how
                        much of it there is. Useful for a monitor; not read by the app.

    visual.tle          NO LONGER UPDATED. Left in place deliberately so that builds shipped before
                        this change keep finding a file rather than a 404, but it is frozen and
                        going stale by the hour. The app's own freshness machinery will say so.
                        Delete it once no build in anyone's hands still asks for it.

THREE RULES THIS SCRIPT FOLLOWS, AND WHY

1.  Never publish an unvalidated payload. A truncated response or an HTML error page written over
    a good visual.json would break the Satellites dome for every user at once, and they would keep
    that broken file cached. So everything is validated in memory first, and a failed validation
    leaves the previously published files exactly as they were.

2.  Validate the SHAPE of every record, not just the envelope. This matters more under JSON than
    it did under TLE. SatelliteKit's JSON initializer force-unwraps its string-to-number
    conversions :: a BSTAR that arrived as "" or null would not be a dropped satellite, it would be
    a CRASH inside a shipping App Store application. Checking here, once, in a job that can go red
    and email a human, is the whole point of owning a mirror. See validate_gp().

3.  Only write when the content actually differs. An unchanged file is not rewritten, so no commit
    happens, so GitHub Pages does not redeploy, so the ETag the app holds stays valid and the app's
    conditional GET keeps answering 304 in a few hundred bytes.

[261204] POLITENESS, PER https://celestrak.org/usage-policy.php

Two things the earlier version got wrong, neither of them fatal, both free to fix ::

  * It sent Accept-Encoding: identity, so the ~7 MB SATCAT came down uncompressed. The usage policy
    asks clients to use gzip or brotli. We now ask for gzip and decompress.

  * It pulled that 7 MB file every 2 hours — about 84 MB a day — from a 501(c)(3) non-profit, when
    the policy says SATCAT is updated manually once or twice a day and that each update should be
    downloaded once. SATCAT is now fetched only when the visual group's membership has changed or
    the published rows are over 20 hours old, whichever comes first. GP data genuinely does change
    every cycle, so that fetch stays where it was.

Exit codes: 0 = published or nothing to do; 1 = something went wrong and nothing was changed.
A non-zero exit turns the Actions run red, which is how you find out the mirror has stopped.
"""

import csv
import gzip
import http.client
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------------------------
# Configuration

GP_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP=visual&FORMAT=json"
SATCAT_URL = "https://celestrak.org/pub/satcat.csv"

OUTPUT_DIR = "docs"
GP_OUTPUT = os.path.join(OUTPUT_DIR, "visual.json")
SATCAT_OUTPUT = os.path.join(OUTPUT_DIR, "satcat-visual.csv")
STATUS_OUTPUT = os.path.join(OUTPUT_DIR, "status.json")

#  Superseded on 261204. Not written, not deleted :: see the header.
LEGACY_GP_OUTPUT = os.path.join(OUTPUT_DIR, "visual.tle")

#  CelesTrak asks that clients identify themselves, and a contactable agent string is the
#  difference between being emailed about a problem and being firewalled over one. It does NOT
#  have to be a personal address, and it should not be: this file is public, and a public repo is
#  a scraped repo. A forwarding alias that lands in the same inbox does the job and can be thrown
#  away if it starts attracting spam. Leaving the contact out entirely is also allowed — the URL
#  alone identifies the client — it only means a problem arrives as a block rather than a note.
CONTACT = ""                      #  e.g. "mymap-mirror@example.com", or leave empty
PROJECT_URL = "https://github.com/jimsBeam/my-map-satellite-mirror"

USER_AGENT = (
    f"My_Map-mirror/2.0 (+{PROJECT_URL}; {CONTACT})" if CONTACT
    else f"My_Map-mirror/2.0 (+{PROJECT_URL})"
)

REQUEST_TIMEOUT = 30

#  Sanity floors. The visual group normally carries well over a hundred objects and the full SATCAT
#  well over sixty thousand rows. Anything far below that is a truncated transfer, not a real update.
MIN_GP_OBJECTS = 50
MIN_SATCAT_ROWS = 20_000

#  How stale the published SATCAT rows may get before they are refetched even though the group's
#  membership has not changed. CelesTrak updates SATCAT manually once or twice a day; 20 hours
#  means we pick up a decay date or an ops-status change within a day without ever pulling the
#  same 7 MB twice in one of CelesTrak's own update cycles.
SATCAT_MAX_AGE_HOURS = 20

#  [261204] Every OMM keyword SatelliteKit's ElementsJSON.swift decodes, grouped by the type its
#  initializer demands. A missing key throws inside the app (the element is silently dropped); a
#  key holding something unparseable force-unwraps nil and TAKES THE APP DOWN. Both are checked
#  here instead, where the consequence is a red run and an email.
OMM_STRING_FIELDS = ("OBJECT_NAME", "OBJECT_ID", "CLASSIFICATION_TYPE")
OMM_INT_FIELDS = ("NORAD_CAT_ID", "EPHEMERIS_TYPE", "ELEMENT_SET_NO", "REV_AT_EPOCH")
OMM_FLOAT_FIELDS = ("ECCENTRICITY", "INCLINATION", "RA_OF_ASC_NODE",
                    "ARG_OF_PERICENTER", "MEAN_ANOMALY", "MEAN_MOTION", "BSTAR")

#  [261204] SatelliteKit parses EPOCH with a DateFormatter whose format string is
#  "yyyy-MM-dd'T'HH:mm:ss.SSSSSS" — SIX fractional digits, not five, not none, no trailing "Z".
#  A DateFormatter does not negotiate: anything else returns nil, the decode throws, and the
#  element vanishes from the dome without a word. CelesTrak emits exactly this shape today. If it
#  ever stops, this pattern turns that into a red run instead of an empty sky.
EPOCH_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}$")

#  SATCAT column order, per https://celestrak.org/satcat/satcat-format.php. Used only as the
#  starting assumption now: the real index is resolved from the header on every run.
SATCAT_NORAD_COLUMN = 2

#  [261113] Every column the app's SatelliteReferenceCatalog reads. Checking the header against
#  this list is the point of the whole mirror: validation belongs HERE, once, rather than in
#  every copy of the app after a bad file has already been cached. Until today the only header
#  check asked whether NORAD_CAT_ID existed somewhere -- so a column INSERTED anywhere after it
#  passed every test, published clean, and shifted every field the app read by one place. A
#  missing column is a MirrorError on purpose: that one really does need a human.
SATCAT_REQUIRED_COLUMNS = (
    "OBJECT_NAME", "OBJECT_ID", "NORAD_CAT_ID", "OBJECT_TYPE", "OPS_STATUS_CODE",
    "OWNER", "LAUNCH_DATE", "LAUNCH_SITE", "DECAY_DATE",
    "PERIOD", "INCLINATION", "APOGEE", "PERIGEE",
)


class MirrorError(Exception):
    """Something went wrong AND it needs a human. Nothing on disk has been touched."""


class TransientError(MirrorError):
    """CelesTrak was briefly unreachable or unhappy. Nothing on disk has been touched, and
    there is nothing to fix :: the next scheduled cycle is two hours away and will simply try
    again. Kept as a SUBCLASS of MirrorError so that any code that only knows about
    MirrorError still behaves correctly -- but main() catches this one FIRST and exits 0, so a
    red failed run always means something a person has to act on.

    [261023] Why this exists :: runs #111 and #113 failed on consecutive nights -- one in 6
    seconds (an immediate refusal) and one in 36 seconds (the 30-second timeout) -- while the
    job published normally before and after, and the same script run by hand from a home
    connection fetched both sources with HTTP 200. CelesTrak intermittently refuses or drops a
    shared GitHub runner. The mirror already handles that correctly by doing nothing; the only
    real problem was that it emailed about it."""


# ---------------------------------------------------------------------------------------------
# Fetching


def fetch(url, label):
    """One request. No retries — CelesTrak's usage policy is explicit that repeating a refused
    request is what gets an address firewalled, and a scheduled job has nothing to gain by
    hurrying. If this cycle fails, the next one is two hours away and the app is still serving
    its cache in the meantime.

    [261204] Now asks for gzip, as the usage policy requests. SATCAT compresses to roughly a
    tenth of its size, which is the single biggest courtesy this job can pay CelesTrak."""

    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "gzip",
    })

    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            raw = response.read()
            encoding = response.headers.get("Content-Encoding", "").lower()
            wire_bytes = len(raw)

            if encoding == "gzip":
                raw = gzip.decompress(raw)
                print(f"  {label}: HTTP {response.status}, {wire_bytes:,} bytes on the wire, "
                      f"{len(raw):,} after gunzip")
            else:
                print(f"  {label}: HTTP {response.status}, {wire_bytes:,} bytes (not compressed)")

            return raw.decode("utf-8", errors="strict")

    except urllib.error.HTTPError as error:
        if error.code in (403, 404, 410):
            raise MirrorError(
                f"{label}: HTTP {error.code}. Repeating this request cannot change the answer. "
                f"Check the URL against CelesTrak's current documentation, and check whether this "
                f"job is running more than once per update cycle."
            )
        #  5xx is CelesTrak having a moment, not a mistake of ours. 429 is rate limiting, which
        #  waiting out is precisely the right response. Everything else in 4xx means the request
        #  itself is wrong and repeating it will not help.
        if error.code == 429 or 500 <= error.code <= 599:
            raise TransientError(f"{label}: HTTP {error.code} {error.reason}")
        raise MirrorError(f"{label}: HTTP {error.code} {error.reason}")

    except urllib.error.URLError as error:
        #  Timeouts, resets, DNS -- the network, not the data.
        raise TransientError(f"{label}: could not reach CelesTrak ({error.reason})")

    except (gzip.BadGzipFile, EOFError) as error:
        #  [261204] A gzip stream that will not decompress is a corrupted transfer, which is the
        #  transient family, not a malformed request. Listed separately because BadGzipFile is an
        #  OSError but NOT a URLError, so neither clause above would have caught it.
        raise TransientError(f"{label}: gzip stream would not decompress ({error})")

    except (TimeoutError, ConnectionError, http.client.HTTPException) as error:
        #  [261113] The same class of problem, one phase later, and the gap that let run #180
        #  go red. urllib wraps only CONNECTION-phase failures in URLError. A stall or reset
        #  during response.read() arrives bare -- socket.timeout (which IS TimeoutError from
        #  3.10 on), ConnectionResetError, IncompleteRead -- so it slipped past both handlers
        #  above and escaped as a traceback: exit 1, a red run, and an email about something
        #  no one can fix. SATCAT is ~7 MB, so the read is exactly where a loaded shared
        #  runner drops us; #180 died 37 seconds in, which is REQUEST_TIMEOUT plus checkout.
        #
        #  Ordering note for anyone editing this: HTTPError is a URLError is an OSError, and
        #  TimeoutError and ConnectionError are OSErrors too, so this clause MUST stay below
        #  the two above or it would swallow every HTTP refusal. HTTPException sits outside
        #  that tree entirely and is safe anywhere.
        raise TransientError(
            f"{label}: transfer failed mid-read ({type(error).__name__}: {error})"
        )

    except UnicodeDecodeError:
        raise MirrorError(f"{label}: response was not valid UTF-8")


# ---------------------------------------------------------------------------------------------
# Validation


def looks_like_html(text):
    head = text[:2000].lower()
    return "<html" in head or "<!doctype html" in head


def normalise_id(raw):
    """One spelling of a catalog number, so the GP side and the SATCAT side can be compared.

    Under TLE this had real work to do :: line 1 carries a zero-padded 5-character field while
    SATCAT's NORAD_CAT_ID column is unpadded, so "00694" and "694" had to be reconciled. OMM
    carries a plain integer and the problem goes away, but SATCAT is still CSV and a stray space
    is still a stray space, so the normalising stays."""

    text = str(raw).strip().upper()
    try:
        return str(int(text))
    except ValueError:
        return text


def validate_gp(text):
    """Returns (cleaned_text, object_count, norad_ids, six_digit_count).

    Raises if the payload is not a well-formed OMM JSON array that SatelliteKit can decode
    without either dropping an element or force-unwrapping nil. Rule 2 in the header explains
    why this is worth the lines."""

    if looks_like_html(text):
        raise MirrorError("GP data: got an HTML page, not JSON")

    try:
        records = json.loads(text)
    except ValueError as error:
        raise MirrorError(f"GP data: not valid JSON ({error})")

    if not isinstance(records, list):
        raise MirrorError(
            f"GP data: expected a JSON array of OMM records, got {type(records).__name__}"
        )

    if not records:
        raise MirrorError("GP data: empty array")

    norad_ids = set()
    six_digit_count = 0

    for index, record in enumerate(records):
        where = f"record {index}"

        if not isinstance(record, dict):
            raise MirrorError(f"GP data: {where} is not a JSON object")

        name = record.get("OBJECT_NAME")
        if isinstance(name, str) and name.strip():
            where = f"record {index} ({name.strip()})"

        missing = [key for key in
                   OMM_STRING_FIELDS + OMM_INT_FIELDS + OMM_FLOAT_FIELDS + ("EPOCH",)
                   if key not in record]
        if missing:
            raise MirrorError(
                f"GP data: {where} is missing {', '.join(missing)}. The app decodes these by "
                f"name and cannot build an element set without them. Check CelesTrak's GP data "
                f"formats page, then update the OMM field lists here and the CodingKeys in "
                f"SatelliteKit's ElementsJSON.swift if the keywords really have changed."
            )

        for key in OMM_STRING_FIELDS:
            if not isinstance(record[key], str):
                raise MirrorError(
                    f"GP data: {where} has {key} = {record[key]!r}, which is not a string. "
                    f"SatelliteKit decodes it as a String and would throw."
                )

        #  Numbers may arrive as JSON numbers or as quoted strings -- SatelliteKit accepts
        #  either, and so do we. What neither of us accepts is null, "", or anything that will
        #  not parse, because on that path SatelliteKit force-unwraps a nil and the app stops.
        for key in OMM_INT_FIELDS:
            try:
                value = int(str(record[key]).strip())
            except (TypeError, ValueError):
                raise MirrorError(
                    f"GP data: {where} has {key} = {record[key]!r}, which is not a whole number. "
                    f"SatelliteKit would force-unwrap nil here and CRASH the app."
                )
            if key == "NORAD_CAT_ID":
                norad_ids.add(str(value))
                if value >= 100_000:
                    six_digit_count += 1

        for key in OMM_FLOAT_FIELDS:
            try:
                float(str(record[key]).strip())
            except (TypeError, ValueError):
                raise MirrorError(
                    f"GP data: {where} has {key} = {record[key]!r}, which is not a number. "
                    f"SatelliteKit would force-unwrap nil here and CRASH the app."
                )

        epoch = record["EPOCH"]
        if not isinstance(epoch, str) or not EPOCH_PATTERN.match(epoch):
            raise MirrorError(
                f"GP data: {where} has EPOCH = {epoch!r}. The app parses it with a "
                f"DateFormatter fixed to yyyy-MM-dd'T'HH:mm:ss.SSSSSS — exactly six fractional "
                f"digits and no trailing Z — and anything else makes the element vanish from "
                f"the dome silently. Refusing to publish."
            )

    count = len(records)

    if count < MIN_GP_OBJECTS:
        raise MirrorError(
            f"GP data: only {count} objects, below the floor of {MIN_GP_OBJECTS}. Refusing to "
            f"publish over a good file."
        )

    if len(norad_ids) != count:
        print(f"::warning title=Duplicate catalog numbers::{count} records carry only "
              f"{len(norad_ids)} distinct NORAD_CAT_IDs.")

    #  Republished exactly as served, with a trailing newline and nothing else changed.
    return text.rstrip("\n") + "\n", count, norad_ids, six_digit_count


def filter_satcat(text, norad_ids):
    """Returns (csv_text, row_count). Keeps CelesTrak's header and column order, and only the rows
    for objects that appear in the current visual group."""

    if looks_like_html(text):
        raise MirrorError("SATCAT: got an HTML page, not CSV")

    reader = csv.reader(io.StringIO(text))

    try:
        header = next(reader)
    except StopIteration:
        raise MirrorError("SATCAT: empty")

    missing = [name for name in SATCAT_REQUIRED_COLUMNS if name not in header]
    if missing:
        raise MirrorError(
            f"SATCAT: header no longer carries {', '.join(missing)} — the column layout has "
            f"changed. Refusing to publish: the app reads these by name and would quietly lose "
            f"them. Check https://celestrak.org/satcat/satcat-format.php, then update "
            f"SATCAT_REQUIRED_COLUMNS here and the ColumnMap in SatelliteReferenceCatalog.swift. "
            f"Header was {header}."
        )

    #  Reordering is survivable -- the app resolves columns by name -- but it is worth saying out
    #  loud in the run summary, because it means CelesTrak changed something.
    norad_column = header.index("NORAD_CAT_ID")
    if norad_column != SATCAT_NORAD_COLUMN:
        print(f"::warning title=SATCAT layout moved::NORAD_CAT_ID is now column {norad_column}, "
              f"was {SATCAT_NORAD_COLUMN}. Harmless, but the format has changed.")

    kept, total, found = [], 0, set()

    for row in reader:
        total += 1
        if len(row) <= norad_column:
            continue
        normalised = normalise_id(row[norad_column])
        if normalised in norad_ids:
            kept.append(row)
            found.add(normalised)

    if total < MIN_SATCAT_ROWS:
        raise MirrorError(
            f"SATCAT: only {total:,} rows, below the floor of {MIN_SATCAT_ROWS:,}. Refusing to "
            f"publish over a good file."
        )

    if not kept:
        raise MirrorError("SATCAT: no rows matched the visual group — check the NORAD column index")

    #  [261204] Not fatal: a freshly cataloged object can appear in GP data before SATCAT catches
    #  up, and the app already handles a missing reference row by saying so in the detail sheet.
    #  Worth a line in the run summary all the same, because a growing gap is not normal.
    unmatched = sorted(norad_ids - found, key=lambda value: (len(value), value))
    if unmatched:
        print(f"::warning title=Objects with no SATCAT row::{len(unmatched)} of {len(norad_ids)} "
              f"objects in the visual group have no catalog row: {', '.join(unmatched[:12])}"
              f"{' ...' if len(unmatched) > 12 else ''}")

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(kept)

    print(f"  SATCAT: {total:,} rows scanned, {len(kept)} kept for the visual group")
    return buffer.getvalue(), len(kept)


# ---------------------------------------------------------------------------------------------
# What is already published


def published_norad_ids(path):
    """The set of catalog numbers the currently published satcat-visual.csv covers, or None if
    there is nothing readable there. Used to decide whether SATCAT needs fetching at all."""

    if not os.path.exists(path):
        return None

    try:
        with io.open(path, encoding="utf-8") as handle:
            reader = csv.reader(handle)
            header = next(reader, None)
            if not header or "NORAD_CAT_ID" not in header:
                return None
            column = header.index("NORAD_CAT_ID")
            return {normalise_id(row[column]) for row in reader if len(row) > column}
    except (OSError, ValueError, csv.Error):
        return None


def published_status(path):
    """The previous status.json as a dict, or an empty dict. Never raises :: a missing or
    unreadable status file only means the next decision falls back to 'fetch it'."""

    try:
        with io.open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
            return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def satcat_fetch_reason(norad_ids, status):
    """Why SATCAT should be pulled this cycle, or None to leave the published rows alone.

    [261204] The whole point of this function is the None case. The visual group's membership
    changes a few times a year at most, and CelesTrak updates SATCAT once or twice a day, so
    pulling 7 MB every two hours was spending roughly 84 MB a day of a non-profit's bandwidth to
    rediscover the same 155 rows."""

    existing = published_norad_ids(SATCAT_OUTPUT)

    if existing is None:
        return "nothing readable is published yet"

    if existing != norad_ids:
        arrived = len(norad_ids - existing)
        departed = len(existing - norad_ids)
        return (f"the visual group's membership changed "
                f"({arrived} new, {departed} gone)")

    stamp = status.get("satcat_fetched_at")
    if not isinstance(stamp, str):
        return "the last SATCAT fetch is not recorded"

    try:
        fetched_at = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return f"the recorded SATCAT fetch time ({stamp!r}) is unreadable"

    age = datetime.now(timezone.utc) - fetched_at
    if age >= timedelta(hours=SATCAT_MAX_AGE_HOURS):
        hours = age.total_seconds() / 3600
        return f"the published rows are {hours:.1f} hours old"

    return None


# ---------------------------------------------------------------------------------------------
# Writing


def write_if_changed(path, text):
    """True if the file was written, False if the content was already identical.

    The False case is the important one: it means no commit, so no Pages redeploy, so the ETag the
    app is holding stays valid and its next request costs a 304 instead of a download."""

    if os.path.exists(path):
        with io.open(path, encoding="utf-8") as existing:
            if existing.read() == text:
                print(f"  {path}: unchanged")
                return False

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with io.open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    print(f"  {path}: written ({len(text.encode('utf-8')):,} bytes)")
    return True


# ---------------------------------------------------------------------------------------------


def main():
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    previous = published_status(STATUS_OUTPUT)

    print("Fetching from CelesTrak")

    try:
        gp_raw = fetch(GP_URL, "GP data")
        gp_text, object_count, norad_ids, six_digit_count = validate_gp(gp_raw)

        reason = satcat_fetch_reason(norad_ids, previous)

        if reason is None:
            satcat_text, satcat_rows, satcat_fetched_at = None, None, previous.get("satcat_fetched_at")
            print("  SATCAT: not fetched — the published rows still cover this exact group and "
                  f"are under {SATCAT_MAX_AGE_HOURS} hours old")
        else:
            print(f"  SATCAT: fetching because {reason}")
            satcat_raw = fetch(SATCAT_URL, "SATCAT")
            satcat_text, satcat_rows = filter_satcat(satcat_raw, norad_ids)
            satcat_fetched_at = now

    #  ORDER MATTERS :: TransientError subclasses MirrorError, so it has to be caught first.
    except TransientError as error:
        #  A GitHub Actions warning annotation :: visible in the run summary, yellow not red,
        #  and it does not send a failure email.
        print(f"::warning title=Mirror skipped this cycle::{error}")
        print(f"\nSKIPPED: {error}", file=sys.stderr)
        print("This is the expected response to a brief refusal, not a fault. Nothing was "
              "changed, the previously published files are still being served, and the next "
              "scheduled cycle is two hours away. No action needed unless EVERY cycle is "
              "skipping, which would mean it is no longer transient.", file=sys.stderr)
        return 0

    except MirrorError as error:
        print(f"::error title=Mirror needs attention::{error}")
        print(f"\nFAILED: {error}", file=sys.stderr)
        print("Nothing was changed. The previously published files are still being served, and "
              "the app will keep serving its own cache.", file=sys.stderr)
        return 1

    print("\nPublishing")
    changed = write_if_changed(GP_OUTPUT, gp_text)
    if satcat_text is not None:
        changed |= write_if_changed(SATCAT_OUTPUT, satcat_text)
    else:
        satcat_rows = previous.get("satcat_rows_published")

    #  [261204] One line a cycle about a file nobody writes any more, so that "the dome is empty
    #  in the client's build" takes seconds to diagnose rather than an evening.
    if os.path.exists(LEGACY_GP_OUTPUT):
        print(f"::warning title=Frozen legacy file::{LEGACY_GP_OUTPUT} is still published and is "
              f"no longer updated. Builds older than 261204 read it and are drawing stale "
              f"elements. Delete it once every build in circulation reads visual.json.")

    if six_digit_count:
        print(f"::notice title=Six-digit catalog numbers::{six_digit_count} object(s) in the "
              f"visual group now carry catalog numbers of 100000 or above. These are exactly the "
              f"objects the old FORMAT=tle feed left out.")

    #  Written when any of it actually differs, for the same ETag-stability reason as the data
    #  files. The Actions run history is the record of when the mirror last *checked*; this is
    #  the record of when it last *changed*, and of when SATCAT was last pulled.
    status = {
        "data_changed_at": now if changed else previous.get("data_changed_at", now),
        "satcat_fetched_at": satcat_fetched_at,
        "visual_object_count": object_count,
        "six_digit_object_count": six_digit_count,
        "satcat_rows_published": satcat_rows,
        "gp_format": "omm-json",
        "source": "CelesTrak (https://celestrak.org) — data derived from US Space Force / "
                  "Space-Track.org, republished with citation",
    }
    write_if_changed(STATUS_OUTPUT, json.dumps(status, indent=2) + "\n")

    if not changed:
        print("\nElements unchanged this cycle. App ETags stay valid.")
    else:
        print(f"\nPublished {object_count} objects"
              f"{f' and {satcat_rows} catalog rows' if satcat_text is not None else ''}.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
