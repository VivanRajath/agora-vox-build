"""'Scroll to the menu': finds the section the user means, so the preview can scroll to it.

Matching is plain code, no model call: the section's component name ("FeaturedProducts"), its id,
everyday words for common sections ("reviews" -> Testimonials) and the words in the section itself
("the bread part" -> the section whose text mentions bread). Moves like "next", "up" or "top" are
handled by the page, which knows where the user is.
"""
import re
from difflib import SequenceMatcher

from . import engine

# Everyday words people use for common sections.
SYNONYMS = {
    "hero": {"top", "home", "banner", "start", "beginning", "intro", "welcome", "header", "main"},
    "header": {"top", "navigation", "nav", "menu bar"},
    "about": {"about", "story", "who", "history", "us", "owner", "founder"},
    "menu": {"menu", "food", "dishes", "items", "products", "catalogue", "catalog"},
    "products": {"products", "items", "shop", "store", "catalogue", "catalog", "goods"},
    "services": {"services", "what we do", "offerings", "work"},
    "gallery": {"gallery", "photos", "pictures", "images", "pics"},
    "lookbook": {"gallery", "photos", "pictures", "looks", "lookbook"},
    "prices": {"pricing", "prices", "price", "rates", "cost"},
    "testimonials": {"testimonials", "reviews", "customers", "feedback", "ratings", "say"},
    "reviews": {"reviews", "testimonials", "feedback", "ratings"},
    "contact": {"contact", "reach", "call", "phone", "email", "address", "location", "map", "visit", "find", "directions", "hours"},
    "location": {"location", "address", "map", "visit", "find", "directions"},
    "pricing": {"pricing", "prices", "price", "plans", "rates", "cost"},
    "faq": {"faq", "questions", "help"},
    "team": {"team", "staff", "people"},
    "footer": {"footer", "bottom", "end"},
    "features": {"features", "benefits", "why"},
    "offers": {"offers", "deals", "discounts", "sale", "specials"},
}
MOVES = {
    "top": {"top", "start", "beginning", "up top", "first"},
    "bottom": {"bottom", "end", "last"},
    "next": {"next", "down", "below", "further"},
    "previous": {"previous", "back", "up", "above", "before", "last one"},
}
FILLER = re.compile(r"\b(the|a|an|to|section|part|area|block|page|bit|our|my|of|please|scroll|go|take|me|show|jump|move|one)\b")


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1}


def _split(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).lower()


def sections(files: dict[str, str]) -> list[dict]:
    """The page's sections top to bottom: component name, id and the text it shows."""
    found = []
    for name in engine.section_order(files.get("src/App.jsx", "")):
        source = next((s for p, s in files.items() if p.startswith("src/") and f'data-vox-id="{name}"' in s), "")
        sid = re.search(r'\bid="([^"]+)"', source)
        text = " ".join(re.findall(r">([^<>{}]{3,})<", source)) + " " + " ".join(re.findall(r'"([A-Za-z][^"]{6,})"', source))
        found.append({"name": name, "id": sid.group(1) if sid else name.lower(), "text": text.lower()})
    return found


def move(target: str) -> str | None:
    t = FILLER.sub(" ", target.lower()).strip()
    t = re.sub(r"\s+", " ", t)
    if not t:
        return None
    for direction, words in MOVES.items():
        if t in words:
            return direction
    # "go back up", "further down": every word points the same way.
    for direction, words in MOVES.items():
        if set(t.split()) <= {w for phrase in words for w in phrase.split()} - {"up"} | ({"up"} if direction == "previous" else set()):
            return direction
    return None


def match(target: str, found: list[dict]) -> dict | None:
    """The best section for what the user said, or None when nothing fits well enough."""
    t = re.sub(r"\s+", " ", FILLER.sub(" ", target.lower())).strip()
    want = _words(t)
    if not want:
        return None
    best, best_score = None, 0.0
    for sec in found:
        label = _split(sec["name"])
        names = _words(label) | _words(sec["id"].replace("-", " "))
        score = 0.0
        if t in (label, sec["id"].replace("-", " ")):
            score = 10
        score += 4 * len(want & names)
        for key in names:
            score += 3 * len(want & SYNONYMS.get(key, set()))
        score += max((SequenceMatcher(None, t, n).ratio() for n in names | {label}), default=0) * 3
        # Words that appear in the section's own text ("the bread part").
        score += 3 * sum(1 for w in want if len(w) > 3 and re.search(rf"\b{re.escape(w)}", sec["text"]))
        if score > best_score:
            best, best_score = sec, score
    return best if best_score >= 3 else None
