"""
constraint_parser.py
A question turned into filters, by rule.

"All-Rounder under 15 Cr with a strike rate above 140" is a parsing problem,
not a reasoning problem. Doing it here costs nothing, cannot hallucinate a
filter the user did not ask for, and leaves the model for what needs one.

How a question is read, in order:

  1. **Who a player is measured against** ("against fast bowlers") is cut out
     first. It says which split a figure belongs to and nothing about the role
     being asked for.
  2. **Comparisons are put in one form.** "no more than", "at most", "or less"
     and "<=" all become `<=`; negated ones ("not below") are settled here, so
     nothing later has to know about "not".
  3. **Every number is read once**, with its unit, direction and what it
     measures: the word straight after it ("50 wickets") or the last measure
     named before it ("economy under 8").
  4. Role, nationality and cap status come from the words left.

**Nothing is dropped in silence.** A number or condition the pool has no column
for ("left-arm", "under 25 years old") is returned in `unused`, and the user is
told the shortlist was not filtered by it.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from scout.schemas.queries import Constraints, crore_to_lakh, money_lakh

logger = logging.getLogger(__name__)


@dataclass
class Parsed:
    """What was understood, and what was asked for that the pool cannot check."""

    constraints: Constraints
    understood: list[str] = field(default_factory=list)
    unused: list[str] = field(default_factory=list)

    @property
    def notices(self) -> list[str]:
        """`unused`, as the lines a user reads."""
        return [f"SCOUT could not filter by {what}." for what in self.unused]


# ---------------------------------------------------------------------------
# Players named in the question
# ---------------------------------------------------------------------------

#: "statistics of", "stats for", "profile of", "career record of", "tell me
#: about": a question about particular players rather than a search.
_PROFILE = re.compile(
    r"\b(statistics|stats|profile|career record|record|numbers|figures)\s+(of|for|on)\b"
    r"|\btell me (all )?about\b"
)


def _pool_names() -> list[tuple[int, str]]:
    from db import get_player_db

    rows = get_player_db().execute_query("SELECT id, player_name FROM players")
    return [(int(r["id"]), str(r["player_name"])) for r in rows]


def named_players(question: str, *, surname_needs_capital: bool = False) -> list[tuple[int, str]]:
    """
    Pool players the question names, in the order they appear.

    Full names first; a surname alone counts only when one pool player has it.
    With `surname_needs_capital`, a bare surname must also be written with a
    capital letter -- "Head" the batter, not "head to head".
    """
    try:
        pool = _pool_names()
    except Exception:  # noqa: BLE001 - no pool, no names
        return []
    text = question.lower()

    found: list[tuple[int, str, int]] = []
    for pid, name in sorted(pool, key=lambda p: -len(p[1])):
        hit = re.search(rf"\b{re.escape(name.lower())}\b", text)
        if hit and pid not in {f[0] for f in found}:
            found.append((pid, name, hit.start()))
    if not found:
        surnames: dict[str, list[tuple[int, str]]] = {}
        for pid, name in pool:
            parts = name.split()
            if len(parts) > 1 and len(parts[-1]) >= 4:
                surnames.setdefault(parts[-1].lower(), []).append((pid, name))
        for surname, owners in surnames.items():
            if len(owners) != 1:
                continue
            flags = 0 if surname_needs_capital else re.IGNORECASE
            pattern = rf"\b{re.escape(surname.capitalize() if surname_needs_capital else surname)}\b"
            hit = re.search(pattern, question if surname_needs_capital else text, flags)
            if hit:
                found.append((*owners[0], hit.start()))
    found.sort(key=lambda f: f[2])
    return [(pid, name) for pid, name, _ in found[:5]]


def _profile_of(players: list[tuple[int, str]]) -> Parsed:
    return Parsed(
        Constraints(player_ids=[pid for pid, _ in players], limit=len(players)),
        [f"profile of {name}" for _, name in players],
    )


#: Constraint fields that make a question a search however many names it has:
#: "batters like Kohli under 5 Cr" is a search with a reference player in it.
SEARCH_FIELDS = frozenset(Constraints.model_fields) - {
    "role", "cap_status", "overseas", "limit", "exclude_player_ids", "player_ids",
}


#: Words that make a named player the yardstick for finding another.
_SOMEONE_ELSE = re.compile(
    r"\blike\b|\bsimilar\b|\breplac\w*|\balternatives?\b|\binstead of\b|\b(?:better|cheaper|other|faster) than\b|"
    r"\bplayers\b|\bsomeone\b|\banyone\b"
)


def is_search(constraints: Constraints) -> bool:
    """True when the filters describe players to find, not a player to look at."""
    return any(getattr(constraints, name) is not None for name in SEARCH_FIELDS)


# ---------------------------------------------------------------------------
# 1. The opposition
# ---------------------------------------------------------------------------

_OPPOSITION = re.compile(
    r"\b(?:against|vs\.?|versus|facing|v)\s+(?:the\s+)?"
    r"(?P<who>(?:(?:left|right)[- ]arm\s+)?"
    r"(?:fast|pace|pacers?|seam(?:ers?)?|quicks?|spin(?:ners?)?|leg[- ]?spin(?:ners?)?|"
    r"off[- ]?spin(?:ners?)?|wrist[- ]?spin(?:ners?)?|finger[- ]?spin(?:ners?)?)"
    r"(?:\s+(?:bowl(?:ers?|ing)|attacks?))?"
    r"|(?:left|right)[- ]hand(?:ed|ers)?(?:\s+(?:batters?|batsmen|batting))?)"
)
_VERSUS_LABEL = {"fast": "pace", "spin": "spin", "lhb": "left-handers", "rhb": "right-handers"}


def _opposition(text: str) -> tuple[str, str | None]:
    """The question without its opposition, and which split it named."""
    hit = _OPPOSITION.search(text)
    if not hit:
        return text, None
    who = hit.group("who")
    if "hand" in who:
        versus = "lhb" if who.startswith("left") else "rhb"
    else:
        versus = "spin" if "spin" in who else "fast"
    return _OPPOSITION.sub(" ", text), versus


# ---------------------------------------------------------------------------
# 2. Comparisons, in one form
# ---------------------------------------------------------------------------

_N = r"\d+(?:,\d{3})*(?:\.\d+)?"
#: What may stand between a comparison and its number.
_LEAD = r"\s*(?:of\s+|a\s+|an\s+|about\s+|around\s+)?(?:rs\.?\s*|\u20b9\s*|inr\s*)?"

_AT_MOST = (r"no more than|not more than|not above|not over|not exceeding|at most|at or below|"
            r"up ?to|within|maximum(?: of)?|max|capped at|<=|\u2264")
_AT_LEAST = (r"no less than|not less than|no fewer than|not below|not under|at least|at or above|"
             r"minimum(?: of)?|min|starting at|>=|\u2265")
_BELOW = r"under|below|less than|lower than|fewer than|cheaper than|sub|<"
_ABOVE = r"above|over|more than|greater than|higher than|better than|exceeding|beyond|>"


def _normalise(text: str) -> str:
    text = text.replace("\u2013", "-").replace("\u2014", " - ").replace("\u2019", "'")
    number_next = rf"[\s-]*(?={_LEAD}\d)"
    text = re.sub(rf"(?<!\w)(?:{_AT_MOST}){number_next}", " <= ", text)
    text = re.sub(rf"(?<!\w)(?:{_AT_LEAST}){number_next}", " >= ", text)
    text = re.sub(rf"(?<![\w<>])(?:{_BELOW})(?!=){number_next}", " <= ", text)
    text = re.sub(rf"(?<![\w<>])(?:{_ABOVE})(?!=){number_next}", " >= ", text)
    return re.sub(r"\s+", " ", text)


# ---------------------------------------------------------------------------
# 3. Numbers
# ---------------------------------------------------------------------------

#: What a number can measure, tried in this order at one position.
_MEASURES: tuple[tuple[str, str], ...] = (
    ("price", r"(?:base |reserve |starting )?pric(?:e|ed|ing)|budget|purse|cost(?:s|ing)?|worth"),
    ("boundary", r"boundar(?:y|ies)\s*(?:percentage|%|pct|percent|rate)"),
    ("bowl_sr", r"bowling strike[- ]rate"),
    ("sr", r"(?:batting )?strike[- ]rate|sr|striking(?: at)?|strikes?(?: at)"),
    ("bowl_avg", r"bowling av(?:erage|g)|bowl avg"),
    ("bat_avg", r"batting av(?:erage|g)|bat avg"),
    ("avg", r"average[sd]?|averaging|avg"),
    ("economy", r"econom(?:y|ical)(?: rate)?|econ"),
    ("rating", r"rat(?:ing|ed)"),
    ("wickets", r"wickets?|wkts?|scalps"),
    ("matches", r"matches|games|appearances"),
    ("runs", r"runs"),
)
_MEASURE = re.compile("|".join(rf"(?P<{name}>\b(?:{words})\b)" for name, words in _MEASURES)
                      .replace(r"%|pct", r"%|pct"))

#: Things people count that the pool has no column for.
_UNKNOWN_UNIT = re.compile(
    r"^\s*[+-]?\s*(?P<unit>years?(?:[- ]old)?|yrs?|sixes|fours|fifties|hundreds|centuries|ducks|"
    r"catches|stumpings|overs?|balls?|dots?|maidens|seasons?|titles?|trophies|kmph|kph|km/h)\b"
)
_AGE_WORDS = {"year", "years", "yr", "yrs"}

_QUANTITY = re.compile(
    rf"(?P<sign><=|>=)?{_LEAD}(?<![\w.])(?P<low>{_N})(?!\d|st\b|nd\b|rd\b|th\b)"
    rf"(?:\s*(?P<low_unit>cr(?:ores?)?|l|lakhs?|lacs?)\b)?"
    rf"(?:\s*(?:-|to|and)\s*(?:rs\.?\s*|\u20b9\s*)?(?P<high>{_N}))?"
    rf"\s*(?P<unit>cr(?:ores?)?\b|l\b|lakhs?\b|lacs?\b|%)?"
    rf"(?P<post>\s*(?:\+|plus\b|(?:or|and) (?:more|higher|above|over|better|upwards?|less|lower|below|under|fewer|cheaper)\b))?"
)

_COUNT_WORDS = {w: i for i, w in enumerate(
    "one two three four five six seven eight nine ten eleven twelve fifteen twenty".split(), 1)}
_COUNT_WORDS.update(fifteen=15, twenty=20)
_COUNT = rf"(?P<n>\d{{1,3}}|{'|'.join(_COUNT_WORDS)})"
_ROLE_NOUN = (r"(?:players?|names?|options?|picks?|batters?|batsm[ae]n|bowlers?|keepers?|wicket[- ]?keepers?|"
              r"all[- ]?rounders?|spinners?|pacers?|seamers?|openers?|finishers?)")
#: "top 3", "4 best", "give me two keepers", "8 uncapped batters".
_HOW_MANY = (
    re.compile(rf"\b(?:top|best|cheapest|first)\s+{_COUNT}\b(?!\s*(?:[-.%+]|cr|lakh|or\b))"),
    re.compile(rf"\b{_COUNT}\s+(?:top|best|cheapest)\b"),
    re.compile(rf"(?<![<>=.\d] )(?<!and )(?<!to )(?<![-.\d]){_COUNT}\s+(?:(?:good|overseas|foreign|indian|domestic|"
               rf"uncapped|capped|cheap|young|solid|more|other|different|fast|spin)\s+){{0,3}}{_ROLE_NOUN}\b"),
)
MOST_SHOWN = Constraints.model_fields["limit"].metadata[1].le


@dataclass
class _Reading:
    """Filters being gathered for one question."""

    role: str | None = None
    versus: str | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    understood: list[str] = field(default_factory=list)
    unused: list[str] = field(default_factory=list)

    def put(self, name: str, value: float, label: str) -> None:
        if name in self.fields:
            return
        self.fields[name] = value
        shown = money_lakh(value) if "price" in name else f"{value:g}"
        self.understood.append(f"{label}{'<=' if name.startswith('max') else '>='}{shown}")

    def skip(self, what: str) -> None:
        if what not in self.unused:
            self.unused.append(what)


def _apply(read: _Reading, measure: str, sign: str, value: float) -> None:
    """One bound on one measure. `sign` is "<=" or ">="."""
    top = sign == "<="
    edge = "max" if top else "min"
    limit = f"{'under' if top else 'over'} {value:g}"
    versus = read.versus
    if measure == "avg":
        measure = "bowl_avg" if read.role == "Bowler" else "bat_avg"
    if measure == "sr" and read.role == "Bowler":
        measure = "bowl_sr"

    if measure == "sr" and versus in ("fast", "spin"):
        label = f"strike rate vs {_VERSUS_LABEL[versus]}"
        read.skip(f"{label} {limit}") if top else read.put(f"min_sr_vs_{versus}", value, label)
    elif measure == "sr":
        read.put(f"{edge}_bat_sr", value, "strike rate")
    elif measure == "economy" and versus in ("lhb", "rhb"):
        label = f"economy vs {_VERSUS_LABEL[versus]}"
        read.put(f"max_econ_vs_{versus}", value, label) if top else read.skip(f"{label} {limit}")
    elif measure == "economy":
        read.put(f"{edge}_economy", value, "economy")
    elif measure == "boundary" and versus in ("fast", "spin") and not top:
        read.put(f"min_boundary_pct_{versus}", value, f"boundary % vs {_VERSUS_LABEL[versus]}")
    elif measure == "bowl_avg" and top:
        read.put("max_bowl_avg", value, "bowling average")
    elif measure == "bat_avg" and not top:
        read.put("min_bat_avg", value, "batting average")
    elif measure in ("rating", "wickets", "matches", "runs") and not top:
        read.put(f"min_{measure}", value, measure)
    else:
        name = {"bowl_sr": "bowling strike rate", "bowl_avg": "bowling average",
                "bat_avg": "batting average", "boundary": "boundary percentage"}.get(measure, measure)
        read.skip(f"{name} {limit}")


def _default_sign(measure: str, role: str | None) -> str:
    """The direction "economy of 8" or "50 wickets" means when none is given."""
    lower_is_better = measure in ("economy", "bowl_avg", "bowl_sr", "price") or (
        measure == "avg" and role == "Bowler")
    return "<=" if lower_is_better else ">="


def _numbers(read: _Reading, text: str) -> None:
    labels = [(m.start(), m.end(), m.lastgroup or "") for m in _MEASURE.finditer(text)]
    used_until = 0
    for hit in _QUANTITY.finditer(text):
        low = float(hit.group("low").replace(",", ""))
        high = float(hit.group("high").replace(",", "")) if hit.group("high") else None
        unit = hit.group("unit") or ""
        low_unit = hit.group("low_unit") or ""
        sign = hit.group("sign")
        post = (hit.group("post") or "").strip()
        start, end = hit.start("low"), hit.end()
        before, after = text[used_until:hit.start("low")], text[end:]
        shown = " ".join(hit.group(0).replace("<=", "").replace(">=", "").split())

        # A season is not a quantity: the trained knowledge answers those.
        if low.is_integer() and 2000 < low <= 2100 and not (sign or unit or post) and not re.match(
                r"\s*(?:runs|wickets)", after):
            read.fields.setdefault("_season", int(low))
            used_until = end
            continue
        counted = _UNKNOWN_UNIT.match(after)
        if re.search(r"\b(?:last|past|previous|recent)\s*$", before):
            read.skip(f"form over the last {shown}")
            used_until = end
            continue
        if counted:
            word = counted.group("unit").split()[0].split("-")[0]
            read.skip("age" if word in _AGE_WORDS else f"{shown} {counted.group('unit')}")
            used_until = end
            continue
        if re.search(r"\b(?:no\.?|number|position)\s*$", before):
            read.skip("batting position")
            used_until = end
            continue

        # The word straight after a number names it before any word ahead of it:
        # "50 wickets and economy below 8", "150+ strike rate".
        next_label = next((x for x in labels if x[0] >= end), None)
        adjacent = next_label is not None and not text[end:next_label[0]].strip(" -")
        previous = [x for x in labels if used_until <= x[0] and x[1] <= start]
        if unit and unit != "%" or low_unit:
            measure = "price"
        elif adjacent:
            measure = next_label[2]
        elif previous:
            measure = previous[-1][2]
        else:
            measure = ""
        used_until = max(end, next_label[1]) if adjacent else end

        if not measure or (measure == "price" and not (unit or low_unit)):
            read.skip(f'"{shown}"' + (" (say crore or lakh)" if measure == "price" else ""))
            continue

        if measure == "price":
            def lakh(value: float, of: str) -> int:
                return crore_to_lakh(value) if of.startswith("c") else round(value)

            first = lakh(low, low_unit or unit)
            if high is not None:
                bounds = [(">=", first), ("<=", lakh(high, unit or low_unit))]
            elif sign or post:
                bounds = [(sign or _post_sign(post, measure, read.role), first)]
            elif re.search(r"\bprice[ds]?\s*(?:of|at|is|=)?\s*(?:rs\.?|\u20b9)?\s*$", before):
                bounds = [(">=", first), ("<=", first)]  # "base price of 2 Cr" is that price
            else:
                bounds = [("<=", first)]  # "I have 2 Cr"
            for side, value in bounds:
                read.put("max_price_lakh" if side == "<=" else "min_price_lakh", value,
                         "max_price" if side == "<=" else "min_price")
        elif high is not None:
            _apply(read, measure, ">=", low)
            _apply(read, measure, "<=", high)
        else:
            _apply(read, measure, sign or _post_sign(post, measure, read.role), low)


def _post_sign(post: str, measure: str, role: str | None) -> str:
    """The direction of "150+", "7.5 or better", "120 or less"."""
    if re.search(r"less|lower|below|under|fewer|cheaper", post):
        return "<="
    if not post or "better" in post:
        return _default_sign(measure, role)
    return ">="


def _how_many(read: _Reading, text: str) -> str:
    """"top 3", "two keepers": how many players to show. Cut from the text."""
    for pattern in _HOW_MANY:
        hit = pattern.search(text)
        if not hit:
            continue
        word = hit.group("n")
        count = _COUNT_WORDS.get(word) or int(word)
        if count < 1:
            continue
        if count > MOST_SHOWN:
            read.skip(f"more than {MOST_SHOWN} players at a time")
        read.fields["limit"] = min(count, MOST_SHOWN)
        read.understood.append(f"show {read.fields['limit']}")
        a, b = hit.span("n")
        return text[:a] + " " + text[b:]
    return text


# ---------------------------------------------------------------------------
# 4. Words
# ---------------------------------------------------------------------------

#: Role words, longest first at any one position. People name what they want
#: first, so the earliest match in the question decides.
_ROLE = re.compile(
    r"(?P<ar>(?:batting |bowling |spin |pace |seam )?all[- ]?round(?:ers?|er's)?\b)"
    r"|(?P<wk>\bwicket[- ]?keep(?:ers?|ing)\b|\bkeepers?\b|\bstumpers?\b)"
    r"|(?P<bowl>\bbowl(?:ers?|ing)\b|\b(?:leg[- ]?|off[- ]?|wrist[- ]?|finger[- ]?)?spinners?\b|"
    r"\bpacers?\b|\bseamers?\b|\bquicks\b)"
    r"|(?P<bat>\bbat(?:ters?|sm[ae]n|ting)\b|\banchors?\b|\bfinishers?\b|\bopen(?:ers?|ing)\b|\bhitters?\b)"
)
_ROLES = {"ar": "All-Rounder", "wk": "Wicket Keeper", "bowl": "Bowler", "bat": "Batter"}
#: Stat names hold role words that say nothing about the role asked for.
_STAT_NAMES = re.compile(r"\b(?:batting|bowling) (?:av(?:erage|g)|strike[- ]rate|figures|record|economy)\b")

_NOT = r"(?:\bnon[- ]?|\bnot (?:an? |any )?|n't (?:an? |any )?|\bexclud(?:e|ing) (?:the |any |all )?|" \
       r"\bexcept (?:the |any )?|\bwithout (?:the |any )?|\bno |\bother than )"
_ATTRIBUTES: tuple[tuple[str, Any, Any, str, str, str], ...] = (
    # field, value if named, value if negated, words, and how each reads back
    ("overseas", True, False, r"overseas|foreign(?:ers?)?", "overseas only", "Indian only"),
    ("overseas", False, True, r"indians?|domestic|local", "Indian only", "overseas only"),
    ("cap_status", "UNCAPPED", "CAPPED", r"uncapped", "uncapped", "capped"),
    ("cap_status", "CAPPED", "UNCAPPED", r"capped", "capped", "uncapped"),
)

#: Conditions people ask for that no column in the pool can check.
_UNCHECKABLE: tuple[tuple[str, str], ...] = (
    (r"\b(?:left|right)[- ]arm|\b(?:leg|off|wrist|finger)[- ]?spin\w*|\bspinners?\b|\bspin bowl\w*|"
     r"\b(?:pacers?|seamers?|quicks)\b|\b(?:fast|pace|seam|swing|medium[- ]pace) bowl\w*|\bmystery\b",
     "bowling style"),
    (r"\b(?:left|right)[- ]hand(?:ed|ers?)?\b", "batting hand"),
    (r"\bfinishers?\b|\bopen(?:ers?|ing (?:bat\w*|pair|slot))\b|\banchors?\b|\b(?:middle|top|lower)[- ]order\b",
     "batting position"),
    (r"\byoung(?:er|sters?)?\b|\bteenagers?\b|\bunder[- ]?(?:19|23)s?\b", "age"),
    (r"\bfitness\b|\binjury[- ]free\b", "fitness"),
    (r"\bcaptain\w*\b|\bleadership\b", "captaincy"),
)
_PHASE = re.compile(r"\b(death overs?|at the death|death bowl\w*|powerplay|middle overs|slog overs)\b")

#: "by wickets", "most runs": the order asked for.
_ORDER = re.compile(
    r"\b(?:by|on|ranked by|sorted by) (?:(?:most|total|career|highest|lowest|best) )?(?P<by>{0})\b"
    r"|\b(?:most|highest|maximum) (?P<most>wickets|runs|matches)\b".format(
        "wickets|runs|matches|rating|strike[- ]rate|economy|bowling average|batting average"))
#: "lowest economy", "best strike rate", "cheapest": the same, by a rate or price.
_BEST_AT = re.compile(
    r"\b(?:best|highest|lowest|top) (?P<by>strike[- ]rate|economy|bowling average|batting average|rating)\b"
    r"|\b(?P<cheap>cheapest|least expensive)\b"
)
_ORDER_COLUMN = {"wickets": "wickets", "runs": "total_runs", "matches": "matches", "rating": "rating",
                 "strike rate": "bat_sr", "economy": "economy", "bowling average": "bowl_avg",
                 "batting average": "bat_avg", "price": "base_price"}
#: A rate means little over a handful of games, so ranking by one asks for this many.
RATE_MIN_MATCHES = 10


def _role(text: str) -> str | None:
    hit = _ROLE.search(_STAT_NAMES.sub(" ", text))
    return _ROLES[hit.lastgroup] if hit and hit.lastgroup else None


def _attributes(read: _Reading, text: str) -> None:
    text = text.replace("indian premier league", " ")
    seen: dict[str, set[Any]] = {}
    says: dict[tuple[str, Any], str] = {}
    for name, value, opposite, words, label, not_label in _ATTRIBUTES:
        for hit in re.finditer(rf"(?P<no>{_NOT})?\b(?:{words})\b(?! at\b)", text):
            picked, said = (opposite, not_label) if hit.group("no") else (value, label)
            seen.setdefault(name, set()).add(picked)
            says[name, picked] = said
    for name, values in seen.items():
        if len(values) == 1:  # "Indian and overseas" asks for both: no filter
            value = values.pop()
            read.fields[name] = value
            read.understood.append(says[name, value])


def _order(read: _Reading, text: str) -> None:
    hit = _ORDER.search(text) or _BEST_AT.search(text)
    if not hit or "_season" in read.fields:
        return  # a season's leaders are in the trained knowledge, not the career table
    named = hit.groupdict()
    word = (named.get("by") or named.get("most") or "price").replace("-", " ")
    column = _ORDER_COLUMN[word]
    read.fields["sort_by"] = column
    read.understood.append(f"ranked by {word}")
    bounded = any(k.endswith(column) for k in read.fields)
    if column in ("bat_sr", "economy", "bowl_avg", "bat_avg") and not bounded and "min_matches" not in read.fields:
        read.put("min_matches", RATE_MIN_MATCHES, "matches")


# ---------------------------------------------------------------------------
# The question
# ---------------------------------------------------------------------------


def parse_question(question: str) -> Parsed:
    """
    A question turned into filters, with what was understood and what was not.

    Each call starts from nothing: no constraint survives from a previous
    question, and this module holds no state.
    """
    lowered = question.lower()

    # "Give me the statistics of Virat Kohli (batter, Indian, capped) ...
    # against a base price of 2 Cr" is what a player card's "Ask Scout" sends.
    # It is about the named player: the name is the filter, not the description.
    if _PROFILE.search(lowered):
        named = named_players(question)
        if named:
            return _profile_of(named)

    text, versus = _opposition(lowered)
    read = _Reading(role=_role(text), versus=versus)
    if read.role:
        read.fields["role"] = read.role
        read.understood.append(f"role={read.role}")

    text = _how_many(read, _normalise(text))
    _numbers(read, text)
    _attributes(read, text)
    _order(read, text)
    season = read.fields.pop("_season", None)

    try:
        constraints = Constraints(**read.fields)
    except Exception as exc:  # noqa: BLE001 - a bound or the price window rejected it
        logger.info("rule-parsed constraints were invalid (%s); ignoring the figures", exc)
        words = {k: v for k, v in read.fields.items() if k in ("role", "cap_status", "overseas", "limit")}
        read.unused = ["the figures given, which contradict each other or are out of range"]
        read.understood = [f"{k}={v}" for k, v in words.items()]
        constraints = Constraints(**words)

    # A question that names players and sets no figure is about those players:
    # "how good is Bumrah against left-handers", "compare Gill and Jaiswal". So
    # is one that asks for no role: "is 5 Cr too much for Rinku Singh?".
    if not is_search(constraints) or (read.role is None and not _SOMEONE_ELSE.search(text)):
        named = named_players(question, surname_needs_capital=True)
        if named:
            return _profile_of(named)

    # Checked last, on a question that turned out to be a search.
    if not constraints.is_empty():
        for pattern, what in _UNCHECKABLE:
            if re.search(pattern, text):
                read.skip(what)
        phase = _PHASE.search(text)
        if phase:
            read.skip(f"{phase.group(1)}; career figures were used")
        if season and is_search(constraints):
            read.skip(f"the {season} season; these are career figures")
        if versus and not any("_vs_" in k or "boundary_pct" in k for k in read.fields):
            # "Scores quickly against pace" names a split and no figure for it.
            read.skip(f"figures against {_VERSUS_LABEL[versus]}, as no number was given")
    return Parsed(constraints, read.understood, read.unused)


def parse_constraints(question: str) -> tuple[Constraints, list[str]]:
    """The filters and, in one list, what was recognised and what could not be used."""
    parsed = parse_question(question)
    return parsed.constraints, [*parsed.understood, *(f"could not use: {u}" for u in parsed.unused)]
