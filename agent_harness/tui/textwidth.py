"""Unicode display-width utilities for terminal rasterization."""

from __future__ import annotations

from functools import lru_cache
import unicodedata

# Emoji code point ranges that render as 2 cells in modern terminals even when
# unicodedata.east_asian_width reports "N" or "A".
_WIDE_EMOJI_RANGES: tuple[tuple[int, int], ...] = (
    (0x1F300, 0x1FAFF),  # Misc Symbols & Pictographs, Emoticons, Transport, Supplemental
    (0x1F004, 0x1F004),  # Mahjong tile
    (0x1F0CF, 0x1F0CF),  # Playing card black joker
    (0x1F18E, 0x1F18E),  # Negative squared AB
    (0x1F191, 0x1F19A),  # Squared CL..VS
    (0x1F1E6, 0x1F1FF),  # Regional indicator symbols (flags)
    (0x1F201, 0x1F202),  # Squared Katakana
    (0x1F21A, 0x1F21A),
    (0x1F22F, 0x1F22F),
    (0x1F232, 0x1F23A),
    (0x1F250, 0x1F251),
    (0x231A, 0x231B),    # Watch, hourglass
    (0x23E9, 0x23EC),    # Media arrows
    (0x23F0, 0x23F0),    # Alarm clock
    (0x23F3, 0x23F3),    # Hourglass flowing
    (0x2614, 0x2615),    # Umbrella, hot beverage
    (0x2648, 0x2653),    # Zodiac
    (0x267F, 0x267F),    # Wheelchair
    (0x2693, 0x2693),    # Anchor
    (0x26A1, 0x26A1),    # High voltage
    (0x26AA, 0x26AB),    # Circles
    (0x26BD, 0x26BE),    # Soccer, baseball
    (0x26C4, 0x26C5),    # Snowman, sun behind cloud
    (0x26CE, 0x26CE),    # Ophiuchus
    (0x26D4, 0x26D4),    # No entry
    (0x26EA, 0x26EA),    # Church
    (0x26F2, 0x26F3),    # Fountain, golf
    (0x26F5, 0x26F5),    # Sailboat
    (0x26FA, 0x26FA),    # Tent
    (0x26FD, 0x26FD),    # Fuel pump
    (0x2705, 0x2705),    # Check mark button
    (0x270A, 0x270B),    # Raised fist/hand
    (0x2728, 0x2728),    # Sparkles
    (0x274C, 0x274C),    # Cross mark
    (0x274E, 0x274E),    # Cross mark button
    (0x2753, 0x2755),    # Question/exclamation
    (0x2757, 0x2757),    # Exclamation
    (0x2795, 0x2797),    # Plus/minus/divide
    (0x27B0, 0x27B0),    # Curly loop
    (0x27BF, 0x27BF),    # Double curly loop
    (0x2B1B, 0x2B1C),    # Large squares
    (0x2B50, 0x2B50),    # Star
    (0x2B55, 0x2B55),    # Heavy large circle
)


def _is_wide_emoji(cp: int) -> bool:
    for lo, hi in _WIDE_EMOJI_RANGES:
        if lo <= cp <= hi:
            return True
    return False


@lru_cache(maxsize=4096)
def char_width(ch: str) -> int:
    """Return terminal cell width of a single Unicode character (0, 1, or 2)."""
    if not ch:
        return 0
    cp = ord(ch[0])
    # Fast path for printable ASCII
    if 0x20 <= cp <= 0x7E:
        return 1
    # C0 / DEL / C1 control characters
    if cp < 0x20 or (0x7F <= cp <= 0x9F):
        return 0
    # Variation selectors and zero-width joiners/spaces
    if (0xFE00 <= cp <= 0xFE0F) or (0xE0100 <= cp <= 0xE01EF) or cp in (0x200B, 0x200C, 0x200D, 0xFEFF):
        return 0
    cat = unicodedata.category(ch[0])
    if cat in ("Mn", "Me", "Cf"):
        return 0
    eaw = unicodedata.east_asian_width(ch[0])
    if eaw in ("W", "F"):
        return 2
    if _is_wide_emoji(cp):
        return 2
    return 1


def text_width(s: str) -> int:
    """Return total terminal display width of string s."""
    total = 0
    for ch in s:
        total += char_width(ch)
    return total


def slice_to_width(s: str, max_width: int) -> str:
    """Return the longest prefix of s whose display width does not exceed max_width."""
    if max_width <= 0 or not s:
        return ""
    out: list[str] = []
    used = 0
    for ch in s:
        w = char_width(ch)
        if w == 0:
            if out or used < max_width:
                out.append(ch)
            continue
        if used + w > max_width:
            break
        out.append(ch)
        used += w
    return "".join(out)
