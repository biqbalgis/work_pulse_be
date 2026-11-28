"""
Client codes: 2–5 capital letters, unique in the workspace, e.g. "CNRL". Purchase order numbers carry them
("26-CNRL-00001"), so a code that's in use never changes or gets reused.

A new client gets one automatically from its name unless the user types their own:
  - several words: the first letter of each word, up to 4 ("Canadian Natural Resources Limited" -> CNRL);
  - one word: its first 3 letters ("Suncor" -> SUN);
  - fewer than 3 letters: filled from the next letters of the (last) word ("Ovintiv Canada" -> OCA), then "X";
  - already taken: the next letters of the name, one at a time, up to 5 (SPL -> SPLT -> SPLTD), then the last
    letter A-Z (SUNCA, SUNCB, ...), then any free 5-letter code starting with the same 3 letters.
"""

import re
from itertools import product
from string import ascii_uppercase

CODE_MIN = 2
CODE_MAX = 5
CODE_PATTERN = re.compile(rf"^[A-Z]{{{CODE_MIN},{CODE_MAX}}}$")
CODE_RULES = f"A client code is {CODE_MIN} to {CODE_MAX} letters (A-Z), e.g. CNRL."


def normalize_code(value):
    """What someone typed, as stored: trimmed and in capitals."""
    return (value or "").strip().upper()


def is_valid_code(value):
    return bool(CODE_PATTERN.match(value or ""))


def _words(name):
    # Apostrophes join a word ("O'Neil" is one word); every other non-letter splits words; digits are dropped.
    cleaned = re.sub(r"['’]", "", name or "")
    return [w.upper() for w in re.findall(r"[A-Za-z]+", cleaned)]


def code_candidates(name):
    """Codes for `name`, best first: the base code, then longer ones from the next letters of the name."""
    words = _words(name)
    if not words:
        base, extra = "", ""
    elif len(words) == 1:
        base, extra = words[0][:3], words[0][3:]
    else:
        initials = [w[0] for w in words[:4]]
        base, extra = "".join(initials), words[min(len(words), 4) - 1][1:]
    while len(base) < 3 and extra:
        base, extra = base + extra[0], extra[1:]
    base = (base + "XXX")[:max(3, len(base))]

    candidates = [base]
    while extra and len(candidates[-1]) < CODE_MAX:
        candidates.append(candidates[-1] + extra[0])
        extra = extra[1:]
    longest = candidates[-1]
    stem = longest if len(longest) < CODE_MAX else longest[:-1]
    candidates += [stem + letter for letter in ascii_uppercase]
    candidates += [base[:3] + a + b for a, b in product(ascii_uppercase, repeat=2)]
    seen = set()
    return [c for c in candidates if not (c in seen or seen.add(c))]


def suggest_client_code(name, workspace_id, exclude_client_id=None):
    """The first free code for `name` in the workspace (deleted clients keep theirs reserved)."""
    from .models import Client

    taken = Client.all_objects.filter(workspace_id=workspace_id)
    if exclude_client_id:
        taken = taken.exclude(pk=exclude_client_id)
    taken = {normalize_code(c) for c in taken.values_list("code", flat=True)}
    for candidate in code_candidates(name):
        if candidate not in taken:
            return candidate
    # 26 x 26 codes for these first 3 letters are all taken: any free code at all.
    for letters in product(ascii_uppercase, repeat=3):
        candidate = "".join(letters)
        if candidate not in taken:
            return candidate
    raise ValueError("No free client code is left.")
