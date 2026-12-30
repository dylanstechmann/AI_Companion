"""
AI Companion – Companion Mode & Affection Progression
======================================================
Deterministic, zero-extra-LLM-cost relationship progression for characters
with ``companion_mode`` enabled.

Progression spans five levels (0–100 score). All prompt text comes from
server-controlled templates so untrusted user messages are never interpolated
into system instructions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

MIN_AFFECTION_SCORE = 0
MAX_AFFECTION_SCORE = 100
MIN_TURN_DELTA = -4
MAX_TURN_DELTA = 5

ALLOWED_EMOTIONS: tuple[str, ...] = (
    "neutral",
    "happy",
    "warm",
    "playful",
    "excited",
    "thinking",
    "sad",
    "angry",
)

ALLOWED_ACTIONS: tuple[str, ...] = (
    "wave",
    "nod",
    "cheer",
    "blush",
    "spin",
)

_EMOTION_ALIASES: dict[str, str] = {
    "affectionate": "warm",
    "fond": "warm",
    "loving": "warm",
    "caring": "warm",
    "gentle": "warm",
    "tender": "warm",
    "flirty": "playful",
    "teasing": "playful",
    "amused": "playful",
    "cheeky": "playful",
    "mischievous": "playful",
    "joy": "happy",
    "joyful": "happy",
    "cheerful": "happy",
    "glad": "happy",
    "thrilled": "excited",
    "enthusiastic": "excited",
    "curious": "thinking",
    "thoughtful": "thinking",
    "reflective": "thinking",
    "sorry": "sad",
    "melancholy": "sad",
    "sympathetic": "sad",
    "upset": "angry",
    "annoyed": "angry",
    "frustrated": "angry",
    "calm": "neutral",
}

_ACTION_ALIASES: dict[str, str] = {
    "twirl": "spin",
    "dance": "cheer",
    "celebrate": "cheer",
    "smile": "blush",
    "shy": "blush",
    "agree": "nod",
    "greet": "wave",
}

# Unknown values still count as tags, so they are removed instead of shown. An action
# must be one word: "[Action: she leans closer]" is narration and stays in the reply.
# Match bounded bracketed spans first, then validate the body with a strictly linear
# non-overlapping pair grammar so adversarial inputs can never trigger ReDoS.
_BRACKET_SPAN_RE = re.compile(
    r"(?P<wrap>[*_`]{0,3})\[\s*(?P<body>[^\[\]\n]{1,160})\s*\](?P=wrap)",
    re.IGNORECASE,
)
_TAG_VALUE = r"[^\s\[\]\n,;|:/=](?:[^\[\]\n,;|:/=]{0,38}[^\s\[\]\n,;|:/=])?"
_TAG_PAIR = rf"(?:(?:emotion|mood)\s*[:=]\s*{_TAG_VALUE}|action\s*[:=]\s*[a-z_-]+)"
_VALID_TAG_BODY_RE = re.compile(
    rf"^{_TAG_PAIR}(?:[\s,;|/]+{_TAG_PAIR}){{0,4}}$",
    re.IGNORECASE,
)
_EXPRESSION_PAIR_RE = re.compile(r"(emotion|mood|action)\s*[:=]\s*([a-z_-]+)", re.IGNORECASE)
# The end of a streamed buffer that could still turn out to be a tag. Only holds
# bracket openings that can still match emotion/mood/action, up to 160 chars so
# long multi-pair tags never leak across small chunks while normal brackets stream immediately.
_UNFINISHED_TAG_RE = re.compile(
    r"[*_`]{0,3}(?:\[\s*(?:"
    r"(?:emotion|mood|action)[^\[\]\n]{0,160}(?:\][*_`]{0,3})?"
    r"|e(?:m(?:o(?:t(?:i(?:o)?)?)?)?)?"
    r"|m(?:o(?:o)?)?"
    r"|a(?:c(?:t(?:i(?:o)?)?)?)?"
    r")?)?$",
    re.IGNORECASE,
)


def _find_expression_tag(text: str) -> Optional[re.Match[str]]:
    """Return the first valid expression tag match in *text* in linear time."""
    for match in _BRACKET_SPAN_RE.finditer(text):
        body = match["body"].strip()
        if _VALID_TAG_BODY_RE.fullmatch(body):
            return match
    return None


@dataclass(frozen=True)
class AffectionLevel:
    """Definition for one relationship tier."""

    level: int
    label: str
    min_score: int
    next_level_score: Optional[int]
    perk: str
    prompt_guidance: str


AFFECTION_LEVELS: tuple[AffectionLevel, ...] = (
    AffectionLevel(
        level=1,
        label="Acquaintance",
        min_score=0,
        next_level_score=20,
        perk="Getting acquainted",
        prompt_guidance=(
            "You are still getting to know the user. Be attentive, curious, "
            "and naturally welcoming without rushing closeness."
        ),
    ),
    AffectionLevel(
        level=2,
        label="Friendly",
        min_score=20,
        next_level_score=40,
        perk="Relaxed tone & playful banter",
        prompt_guidance=(
            "You have an easy, comfortable rapport with the user. Lean into "
            "playful banter, encouragement, and natural back-and-forth."
        ),
    ),
    AffectionLevel(
        level=3,
        label="Warm",
        min_score=40,
        next_level_score=60,
        perk="Warmer affection & mood awareness",
        prompt_guidance=(
            "You share genuine warmth and fondness with the user. Notice their "
            "mood, show real care, and let affection come through naturally."
        ),
    ),
    AffectionLevel(
        level=4,
        label="Close",
        min_score=60,
        next_level_score=80,
        perk="Expressive closeness & deeper rapport",
        prompt_guidance=(
            "You and the user have a close, trusting bond. Be openly "
            "appreciative of their company, expressive, and playfully teasing "
            "when the moment fits."
        ),
    ),
    AffectionLevel(
        level=5,
        label="Devoted",
        min_score=80,
        next_level_score=None,
        perk="Full companion bond",
        prompt_guidance=(
            "You share a deep, effortless bond with the user. Be deeply "
            "attuned, affectionate, spontaneous, and fully expressive within "
            "your character's persona."
        ),
    ),
)

_NEGATION_BEFORE_RE = re.compile(
    r"(?:^|[\s,.;:!?])"
    r"(?:not|never|don't|dont|doesn't|doesnt|didn't|didnt|isn't|isnt|"
    r"aren't|arent|wasn't|wasnt|weren't|werent|hardly|barely|no)"
    r"\s+(?:[a-z']+\s+){0,2}$",
    re.IGNORECASE,
)

_WARM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(thanks|thank you|appreciate|grateful|love|adore|missed you|miss you|"
        r"sweet|sweetheart|kind(?! of)|lovely|wonderful|awesome|amazing|fantastic|"
        r"glad|happy|proud of|care about|favorite|favourite|best|hug|hugs|"
        r"cute|adorable|enjoy talking|great talking|fun talking|good morning|"
        r"good night|sweet dreams|you're great|youre great|made my day)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(?:<3|❤️|❤|💕|💖|💗|🥰|😊|😄|😍|🤗)"),
)

_INSULT = (
    r"(?:stupid|idiot|moron|useless|worthless|annoying|boring|terrible|worst|trash|"
    r"pathetic|dumb|awful)"
)

# Only hostility aimed at the companion counts. "My day was terrible" or "I feel
# worthless" is someone opening up, and must never lower affection.
_HOSTILE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:you(?:['’]?re| are| sound)|ur|are you)\s+"
        r"(?:(?:so|such|really|very|just|being|a|an|the|total|totally|complete|completely)\s+){0,3}"
        rf"{_INSULT}\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bhate (?:you|talking to you)\b|"
        r"\byou (?:(?:stupid|dumb|total|complete) )?(?:idiot|moron)\b|"
        r"\byou (?:really |just |totally )?suck(?=\s*(?:[.!?,;]|$)|\s+at\b)",
        re.IGNORECASE,
    ),
    # Orders and name-calling count when they are a whole clause: "Shut up and kiss
    # me" and "Go away with me" are not hostile.
    re.compile(
        r"(?:^|[.!?,;:\n])\s*(?:(?:just|please|now|oh|ugh)\s+)?"
        r"(?:shut up|go away|leave me alone|get lost|idiot|moron|"
        rf"(?:you\s+)?{_INSULT}\s+(?:bot|chatbot|robot|ai|machine))"
        r"(?=\s*(?:[.!?,;]|$)|\s+(?:you|already|now|please)\b)",
        re.IGNORECASE,
    ),
)

_JOKING_RE = re.compile(r"\b(?:lol|lmao|jk|just kidding|(?:ha){2,}h?|(?:he){2,}h?)\b|[😂🤣😜😝😏😉]", re.IGNORECASE)


def clamp_score(score: int) -> int:
    """Clamp an affection score into ``[0, 100]``."""
    return max(MIN_AFFECTION_SCORE, min(MAX_AFFECTION_SCORE, int(score)))


def affection_level_info(score: int) -> AffectionLevel:
    """Return the :class:`AffectionLevel` corresponding to *score*."""
    clamped = clamp_score(score)
    current = AFFECTION_LEVELS[0]
    for tier in AFFECTION_LEVELS:
        if clamped >= tier.min_score:
            current = tier
    return current


def default_relationship() -> dict[str, Any]:
    """Return the baseline Level 1 relationship snapshot."""
    tier = AFFECTION_LEVELS[0]
    return {
        "affection_score": 0,
        "affection_level": tier.level,
        "affection_label": tier.label,
        "next_level_score": tier.next_level_score,
        "streak_days": 0,
        "interaction_count": 0,
        "last_interaction_at": None,
        "level_perk": tier.perk,
    }


def serialize_relationship(row: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Convert a database relationship row (or ``None``) into an API snapshot."""
    if not row:
        return default_relationship()
    score = clamp_score(int(row.get("affection_score") or 0))
    tier = affection_level_info(score)
    return {
        "affection_score": score,
        "affection_level": tier.level,
        "affection_label": tier.label,
        "next_level_score": tier.next_level_score,
        "streak_days": max(0, int(row.get("streak_days") or 0)),
        "interaction_count": max(0, int(row.get("interaction_count") or 0)),
        "last_interaction_at": row.get("last_interaction_at") or None,
        "level_perk": tier.perk,
    }


def _parse_utc_date(timestamp: Optional[str]) -> Optional[date]:
    """Parse an ISO-8601 timestamp string into a UTC calendar date."""
    if not timestamp or not isinstance(timestamp, str):
        return None
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        logger.warning("Ignoring malformed companion last_interaction_at timestamp.")
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).date()


def _count_cue_matches(text: str, patterns: tuple[re.Pattern[str], ...]) -> int:
    """Count cue matches not immediately preceded by a negation."""
    hits = 0
    for pattern in patterns:
        for match in pattern.finditer(text):
            prefix = text[max(0, match.start() - 40) : match.start()]
            if not _NEGATION_BEFORE_RE.search(prefix):
                hits += 1
    return hits


def score_interaction(
    user_message: str,
    *,
    current_score: int = 0,
    current_streak: int = 0,
    last_interaction_at: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Compute the next affection score, streak, and delta for one completed reply."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    today = moment.astimezone(timezone.utc).date()

    old_score = clamp_score(current_score)
    old_level = affection_level_info(old_score).level

    prev_date = _parse_utc_date(last_interaction_at)
    streak_bonus = 0
    if prev_date is None:
        new_streak = 1
    elif prev_date == today:
        new_streak = max(1, int(current_streak or 1))
    elif prev_date == today - timedelta(days=1):
        new_streak = max(1, int(current_streak or 0)) + 1
        streak_bonus = 1
    else:
        new_streak = 1

    cleaned = (user_message or "").strip()
    warm_hits = _count_cue_matches(cleaned, _WARM_PATTERNS)
    hostile_hits = (
        0 if _JOKING_RE.search(cleaned) else _count_cue_matches(cleaned, _HOSTILE_PATTERNS)
    )

    if hostile_hits > 0 and hostile_hits >= warm_hits:
        raw_delta = -min(4, 1 + hostile_hits)
    elif len(cleaned) < 3 and warm_hits == 0:
        raw_delta = 0
    else:
        base = 2 if len(cleaned) >= 60 else 1
        warm_bonus = min(2, warm_hits)
        raw_delta = base + warm_bonus + streak_bonus

    delta = max(MIN_TURN_DELTA, min(MAX_TURN_DELTA, raw_delta))
    new_score = clamp_score(old_score + delta)
    actual_delta = new_score - old_score
    tier = affection_level_info(new_score)

    return {
        "affection_score": new_score,
        "affection_level": tier.level,
        "affection_label": tier.label,
        "next_level_score": tier.next_level_score,
        "streak_days": new_streak,
        "level_perk": tier.perk,
        "delta": actual_delta,
        "leveled_up": tier.level > old_level,
        "leveled_down": tier.level < old_level,
        "last_interaction_at": moment.astimezone(timezone.utc).isoformat(),
    }


def parse_expression_tag(body: str) -> tuple[Optional[str], Optional[str]]:
    """Return the recognised ``(emotion, action)`` named inside one tag's brackets."""
    emotion: Optional[str] = None
    action: Optional[str] = None
    for key, raw_value in _EXPRESSION_PAIR_RE.findall(body):
        value = raw_value.lower().replace("-", "_")
        if key.lower() == "action":
            value = _ACTION_ALIASES.get(value, value)
            action = value if value in ALLOWED_ACTIONS else action
        else:
            value = _EMOTION_ALIASES.get(value, value)
            emotion = value if value in ALLOWED_EMOTIONS else emotion
    return emotion, action


class ExpressionTagFilter:
    """Incrementally strip expression tags from a streamed turn, wherever they appear."""

    def __init__(self) -> None:
        self._buffer = ""
        self._started = False
        self._emotion = "neutral"
        self._last_visible = ""
        self._drop_leading_hspace = False

    def feed(self, chunk: str) -> tuple[str, Optional[tuple[str, Optional[str]]]]:
        """Process one streamed text delta, returning ``(visible_text, expression_or_none)``."""
        self._buffer += chunk
        return self._drain(final=False)

    def flush(self) -> tuple[str, Optional[tuple[str, Optional[str]]]]:
        """Release whatever is still held back when the turn finishes."""
        return self._drain(final=True)

    def _drain(self, *, final: bool) -> tuple[str, Optional[tuple[str, Optional[str]]]]:
        visible = ""
        expression: Optional[tuple[str, Optional[str]]] = None
        if self._drop_leading_hspace:
            self._buffer = self._buffer.lstrip(" \t")
            if self._buffer:
                self._drop_leading_hspace = False
        while match := _find_expression_tag(self._buffer):
            rest = self._buffer[match.end() :]
            # Only defer when an unmatched opening wrapper precedes the match and
            # closing wrapper characters could still arrive in the next delta.
            if (
                not final
                and not rest
                and len(match["wrap"]) < 3
                and match.start() > 0
                and self._buffer[match.start() - 1] in "*_`"
            ):
                break
            visible += self._buffer[: match.start()]
            # Drop spaces after a tag only at start-of-reply, after whitespace, or after
            # an opening markdown wrapper (e.g. "**[emotion:happy] Hi!**"), never between
            # two words or sentences like "Hello.[emotion:warm] There". Carry the drop
            # across chunk boundaries when the tag ends at the current delta boundary.
            before_stripped = (self._last_visible + visible).rstrip("*_`")
            should_strip_space = not before_stripped or before_stripped[-1].isspace()
            if should_strip_space:
                rest = rest.lstrip(" \t")
                self._drop_leading_hspace = not rest
            else:
                self._drop_leading_hspace = False
            self._buffer = rest
            emotion, action = parse_expression_tag(match["body"])
            if emotion or action:
                self._emotion = emotion or self._emotion
                expression = (self._emotion, action or (expression[1] if expression else None))

        unfinished = None if final else _UNFINISHED_TAG_RE.search(self._buffer)
        held_from = unfinished.start() if unfinished else len(self._buffer)
        visible += self._buffer[:held_from]
        self._buffer = self._buffer[held_from:]

        if not self._started:
            # A tag often sits on its own line above the reply.
            visible = visible.lstrip()
            self._started = bool(visible)
        if visible:
            self._last_visible = (self._last_visible + visible)[-8:]
        return visible, expression


def build_companion_directive(relationship: Optional[dict[str, Any]]) -> str:
    """Build the trusted system-prompt block describing the active relationship tier."""
    snap = serialize_relationship(relationship)
    tier = affection_level_info(snap["affection_score"])
    streak = snap["streak_days"]
    streak_note = f" Current conversation streak: {streak} day(s)." if streak >= 2 else ""
    emotions = ", ".join(ALLOWED_EMOTIONS)
    actions = ", ".join(ALLOWED_ACTIONS)
    return (
        "[Companion Mode — Relationship Context]\n"
        f"Current relationship level: {tier.level}/5 ({tier.label}, affection {snap['affection_score']}/100).{streak_note}\n"
        f"{tier.prompt_guidance} "
        "Keep this closeness natural in your tone and replies without mentioning numeric scores or system metadata unless asked.\n"
        f"Start your reply with a single short expression tag like [emotion:warm] or [emotion:playful, action:wave] "
        f"using emotion from ({emotions}) and an optional action from ({actions}), followed directly by your reply."
    )
