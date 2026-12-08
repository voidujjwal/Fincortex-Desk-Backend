"""Read structured values out of the agents' text.

Every function returns None (or an empty list) when the agent did not state
the value. Nothing here invents a number: a missing value stays missing so
the UI can show it as not reported.

Matching is on whole words and on the labelled lines the prompts ask for
(e.g. 'CONVICTION: 72%'), never on fragments such as "buy" inside "buyback".
"""

from __future__ import annotations

import re
from typing import Any, Optional

RATINGS = ("BUY", "OVERWEIGHT", "HOLD", "UNDERWEIGHT", "SELL")
_RATING_RE = r"(BUY|OVERWEIGHT|HOLD|UNDERWEIGHT|SELL)"

ACTION_FOR_RATING = {
    "BUY": "BUY",
    "OVERWEIGHT": "BUY",
    "HOLD": "HOLD",
    "UNDERWEIGHT": "SELL",
    "SELL": "SELL",
}


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "\n".join(str(v) for v in value)
    return str(value)


def _last(pattern: str, text: str, flags: int = re.IGNORECASE) -> Optional[re.Match]:
    last = None
    for m in re.finditer(pattern, text, flags):
        last = m
    return last


def _clean(s: str) -> str:
    return re.sub(r"[*_`]+", "", s).strip()


# ---------------------------------------------------------------- ratings


def normalize_rating(value: Any) -> Optional[str]:
    """A short rating string from the graph (e.g. 'Buy', '**SELL**') -> 'BUY'.

    Only accepts text that is essentially one rating word, so a long report
    that merely mentions several ratings is not mistaken for one.
    """
    t = _clean(_text(value)).upper().strip(" .:\n")
    if t in RATINGS:
        return t
    words = re.findall(r"[A-Z]+", t)
    found = {w for w in words if w in RATINGS}
    if len(words) <= 4 and len(found) == 1:
        return found.pop()
    return None


def rating_from_report(text: Any) -> Optional[str]:
    """The rating an agent stated on a labelled line, last one wins."""
    t = _clean(_text(text))
    if not t:
        return None
    m = _last(rf"FINAL\s+TRANSACTION\s+PROPOSAL\s*:\s*{_RATING_RE}\b", t)
    if m:
        return m.group(1).upper()
    m = _last(rf"\bRATING\s*:\s*{_RATING_RE}\b", t)
    if m:
        return m.group(1).upper()
    return None


def action_for(rating: Optional[str]) -> Optional[str]:
    return ACTION_FOR_RATING.get(rating or "")


# ------------------------------------------------------------- confidence


def _pct(raw: str) -> Optional[float]:
    try:
        v = float(raw)
    except ValueError:
        return None
    return v if 0 <= v <= 100 else None


def trader_confidence(text: Any) -> Optional[float]:
    """'CONFIDENCE SCORE: **84%**' as the trader prompt requires."""
    m = _last(r"CONFIDENCE\s+SCORE\s*:\s*(\d{1,3}(?:\.\d+)?)\s*%", _clean(_text(text)))
    return _pct(m.group(1)) if m else None


def conviction(text: Any) -> Optional[float]:
    """'CONVICTION: 72%' from a bull or bear researcher, last round wins."""
    m = _last(r"\bCONVICTION\s*:\s*(\d{1,3}(?:\.\d+)?)\s*%", _clean(_text(text)))
    return _pct(m.group(1)) if m else None


def key_arguments(text: Any, limit: int = 4) -> list[str]:
    """Bullets under the last 'KEY ARGUMENTS:' heading."""
    t = _text(text)
    m = _last(r"KEY\s+ARGUMENTS\s*:?\s*\**\s*\n", t)
    if not m:
        return []
    out: list[str] = []
    for line in t[m.end():].splitlines():
        line = line.strip()
        if not line:
            if out:
                break
            continue
        bullet = re.match(r"^(?:[-*•]|\d+[.)])\s+(.*)$", line)
        if not bullet:
            break
        item = _clean(bullet.group(1))
        if item:
            out.append(item[:160])
        if len(out) >= limit:
            break
    return out


# ------------------------------------------------------------ debate judge


def debate_winner(judge_text: Any) -> Optional[str]:
    """'bull' | 'bear' | 'tie' from the research manager, or None.

    Uses the explicit 'DEBATE WINNER:' line, else the manager's own stated
    recommendation (a Buy recommendation sides with the bull case).
    """
    t = _clean(_text(judge_text))
    if not t:
        return None
    m = _last(r"DEBATE\s+WINNER\s*:\s*(BULL|BEAR|NEITHER)\b", t)
    if m:
        return {"BULL": "bull", "BEAR": "bear", "NEITHER": "tie"}[m.group(1).upper()]
    # "Recommendation: Sell", "recommendation is Buy", "recommendation for
    # TSLA is Sell", "decision: BUY".
    m = _last(
        r"\b(?:RECOMMENDATION|DECISION)(?:\s+FOR\s+[A-Z0-9.\-]+)?\s*(?::|\s+IS\b)\s*(?:TO\s+)?(BUY|SELL|HOLD)\b",
        t,
    )
    if m:
        return {"BUY": "bull", "SELL": "bear", "HOLD": "tie"}[m.group(1).upper()]
    return None


# -------------------------------------------------------------------- risk


def risk_level(text: Any) -> Optional[str]:
    """'RISK LEVEL: High' from the portfolio manager."""
    m = _last(r"\bRISK\s+LEVEL\s*:\s*(LOW|MEDIUM|HIGH|CRITICAL)\b", _clean(_text(text)))
    return m.group(1).capitalize() if m else None


def risk_score(text: Any) -> Optional[int]:
    """An explicit 'Risk score: 62/100' if the agent gave one."""
    m = _last(r"\bRISK\s+SCORE\s*:?\s*(\d{1,3})\s*(?:/\s*100)?\b", _clean(_text(text)))
    if not m:
        return None
    v = int(m.group(1))
    return v if 0 <= v <= 100 else None


def risk_reward(text: Any) -> Optional[str]:
    """'RISK/REWARD: 1:2.5' -> '1:2.5'."""
    m = _last(
        r"\bRISK\s*(?:/|-|TO|\s)\s*REWARD(?:\s+RATIO)?(?:\s+(?:OF|IS))?\s*:?\s*(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)",
        _clean(_text(text)),
    )
    return f"{m.group(1)}:{m.group(2)}" if m else None


_HORIZONS = {"INTRADAY": "Intraday", "SWING": "Swing", "POSITION": "Position", "LONG TERM": "Long term", "LONG-TERM": "Long term"}


def time_horizon(text: Any) -> Optional[str]:
    """'TIME HORIZON: Swing' -> 'Swing'."""
    m = _last(r"\bTIME\s+HORIZON\s*:\s*(INTRADAY|SWING|POSITION|LONG[\s-]TERM)\b", _clean(_text(text)))
    if not m:
        return None
    return _HORIZONS.get(re.sub(r"\s+", " ", m.group(1).upper()), None)
