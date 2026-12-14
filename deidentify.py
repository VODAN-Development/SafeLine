"""De-identification of reports before they leave SafeLine (R3.4).

reports.csv.enc keeps the full reports (encrypted, R3.3). The triple stores
(Fuseki / AllegroGraph) must stay searchable, so they only ever receive the
de-identified version produced here.

Fail-closed design:
- Only fields listed in DEID_RULES are copied. A new field added to the
  schema without a rule never reaches the triple store.
- Without a valid DEID_KEY nothing is uploaded.
- Values that cannot be generalised (bad date, non-numeric age, ...) are
  left out instead of being passed through unchanged.

The field configuration (config/direct-hds.json) describes what is captured.
release_profile() derives from it what is published: dropped fields removed,
generalised fields re-typed and mapped to their de-identified RDF terms.
"""

import copy
import hashlib
import hmac
import math
from datetime import datetime

from hds_mapping import project_settings

# ---------------------------------------------------------------------------
# Rules per field. Actions:
#   keep          -> passed through unchanged
#   drop          -> removed
#   pseudonymise  -> replaced by a keyed pseudonym (HMAC-SHA256)
#   month           -> YYYY-MM-DD becomes YYYY-MM
#   grid_coord      -> snapped to the centre of a GRID_SIZE degree cell
#   age_band        -> exact age becomes an age band (see AGE_BANDS)
#   reporting_delay -> time between incident_date and this date, as a band
#                      (see DELAY_BANDS); output field is "reporting_delay"
# ---------------------------------------------------------------------------
DEID_RULES = {
    "incident_id": "pseudonymise",
    "org_id": "keep",
    "input_by": "drop",              # reporter's name (direct identifier)
    "entered_by": "drop",            # staff account names (provenance, R4.1); a
    "entered_at": "drop",            # pseudonymised version can be released later
    "authored_by": "drop",
    "date_received": "reporting_delay",  # only the delay matters, not the date itself
    "date_recorded": "drop",         # internal admin date, no analytic value
    "country": "keep",
    "state": "keep",
    "town": "drop",                  # small place names identify survivors
    "village": "drop",
    "camp": "drop",
    "latitude": "grid_coord",
    "longitude": "grid_coord",
    "incident_date": "month",
    "incident_time_range": "keep",   # already coarse (Morning/Afternoon/...)
    "violence_type": "keep",         # controlled list
    "short_desc": "drop",            # free text can contain anything
    "num_victims": "keep",
    "victim_age": "age_band",
    "victim_gender": "keep",         # controlled list
    "num_perpetrators": "keep",
    "perp_affiliation": "drop",      # free text, may contain names; keep once it is a controlled list (R1.1)
    "pub_type": "keep",
    "pub_date": "drop",              # with pub_type + state it can lead to the news article
    "pub_link": "drop",              # a news link can point to the exact case
}

# 0.5 degree cells (~55 km at the equator), the PRIO-GRID resolution used in
# conflict research. Coordinates become the cell centre (x.25 / x.75), which
# matches PRIO-GRID cell centres, so the data can be joined with ACLED/UCDP.
GRID_SIZE = 0.5

# (lowest days, highest days, label) between incident and report received.
DELAY_BANDS = [
    (0, 30, "<1 month"),
    (31, 182, "1-6 months"),
    (183, None, ">6 months"),
]

# Actions whose result is stored under a different field name.
OUTPUT_FIELD = {"reporting_delay": "reporting_delay"}

# (lowest age, highest age, label). The 17/18 boundary separates children
# from adults, which matters for both analysis and protection.
AGE_BANDS = [
    (0, 11, "0-11"),
    (12, 17, "12-17"),
    (18, 24, "18-24"),
    (25, 34, "25-34"),
    (35, 49, "35-49"),
    (50, 59, "50-59"),
    (60, 130, "60+"),
]

PSEUDONYM_PREFIX = "SL-"
KEY_ENV_VAR = "DEID_KEY"
MIN_KEY_LENGTH = 32

# Values that the app writes when a field was left empty.
_EMPTY = {"", "None", "none", "null", "nan"}


class DeidentificationError(ValueError):
    """Raised when de-identification cannot be done safely."""


def load_key():
    """Read the pseudonymisation key from the environment.

    Fails closed: without a key nothing is uploaded, rather than uploading
    the real incident IDs.
    """
    settings = project_settings()
    key = (settings.get(KEY_ENV_VAR) or "").strip()
    if len(key) < MIN_KEY_LENGTH:
        raise DeidentificationError(
            f"{KEY_ENV_VAR} is missing or shorter than {MIN_KEY_LENGTH} characters. "
            "Set it in .env before uploading (see .env.example)."
        )
    if key == (settings.get("SECRET_KEY") or "").strip():
        raise DeidentificationError(f"{KEY_ENV_VAR} must be different from SECRET_KEY.")
    return key.encode("utf-8")


def pseudonymise(value, key):
    """Same input + same key -> same pseudonym, so updated reports keep their ID."""
    digest = hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()
    return PSEUDONYM_PREFIX + digest[:16].upper()


def to_month(value):
    """'2026-03-14' -> '2026-03'. Returns None when the value is not a date."""
    for fmt in ("%Y-%m-%d", "%Y-%m"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m")
        except ValueError:
            continue
    return None


def _parse_day(value):
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def grid_coord(value):
    """13.62874 -> '13.75' (centre of the 0.5 degree cell 13.5-14.0)."""
    try:
        number = float(value)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    centre = math.floor(number / GRID_SIZE) * GRID_SIZE + GRID_SIZE / 2
    return f"{centre:.2f}"


def reporting_delay(received, incident):
    """Band for the days between incident and report received.

    Returns None when a date is missing/invalid or the report was "received"
    before the incident (data error), so no misleading band is stored.
    """
    received_day, incident_day = _parse_day(received), _parse_day(incident)
    if received_day is None or incident_day is None:
        return None
    days = (received_day - incident_day).days
    for low, high, label in DELAY_BANDS:
        if days >= low and (high is None or days <= high):
            return label
    return None


def age_band(value):
    try:
        age = int(float(value))
    except (ValueError, OverflowError):
        return None
    for low, high, label in AGE_BANDS:
        if low <= age <= high:
            return label
    return None


_ACTIONS = {
    "keep": lambda value, key, row: value,
    "pseudonymise": lambda value, key, row: pseudonymise(value, key),
    "month": lambda value, key, row: to_month(value),
    "grid_coord": lambda value, key, row: grid_coord(value),
    "age_band": lambda value, key, row: age_band(value),
    "reporting_delay": lambda value, key, row: reporting_delay(value, row.get("incident_date") or ""),
}


def deidentify_row(row, key):
    """Return a de-identified copy of one report (a dict of strings).

    Fields without a rule, empty fields and values that cannot be generalised
    are left out of the result.
    """
    out = {}
    for field, action in DEID_RULES.items():
        if action == "drop":
            continue
        if action not in _ACTIONS:
            raise DeidentificationError(f"Unknown rule '{action}' for field '{field}'.")
        raw = row.get(field)
        if raw is None or str(raw).strip() in _EMPTY:
            continue
        result = _ACTIONS[action](str(raw).strip(), key, row)
        if result is not None:
            out[OUTPUT_FIELD.get(action, field)] = result
    return out


# How a generalised field is described in the release. Keys are DEID_RULES actions;
# each value overrides the captured field definition for the published value.
RELEASE_FIELDS = {
    "month": {"type": "year-month"},
    "age_band": {"title": "Victim age group", "type": "string", "term": "safeline:ageGroup",
                 "enum": [label for _, _, label in AGE_BANDS]},
    "reporting_delay": {"title": "Reporting delay", "type": "string", "entity": "Incident",
                        "term": "safeline:reportingDelay", "enum": [label for _, _, label in DELAY_BANDS]},
}
# Captured limits and markers that no longer apply once a value is generalised.
_CAPTURE_ONLY = ("minimum", "maximum", "minLength", "legacyMissing", "default", "generate")


def release_profile(profile):
    """Return the field configuration for de-identified rows (what deidentify_row produces).

    Only fields with a non-drop rule are kept, so the release can never contain a
    field that has no de-identification decision.
    """
    release = copy.deepcopy(profile)
    fields = {}
    for name, field in profile["fields"].items():
        action = DEID_RULES.get(name, "drop")
        if action == "drop":
            continue
        out_name = OUTPUT_FIELD.get(action, name)
        definition = copy.deepcopy(field)
        if action in RELEASE_FIELDS:
            for option in _CAPTURE_ONLY:
                definition.pop(option, None)
            definition.update(RELEASE_FIELDS[action])
        fields[out_name] = definition
    release["fields"] = fields
    return release
