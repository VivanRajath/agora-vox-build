"""intent-router: classifies a voice edit into a tier.

Runs on keywords rather than an LLM call because every extra round trip is
dead air on a voice call. Misroutes are cheap: a jnr/snr patch that fails to
apply escalates to the next tier automatically (see engine.py).

3D work goes to the three.js developer: a new site whose request asks for 3D,
and any edit that asks for 3D or (on a 3D site) touches the scene.
"""
import re

ARCHITECT_KEYWORDS = [
    "redesign", "start over", "from scratch", "completely", "whole site", "entire site",
    "whole page", "entire page", "rebuild", "overhaul", "restructure", "new layout",
    "different style", "change the theme", "new theme", "make it look like", "dark mode",
    "light mode", "rewrite",
]

SNR_KEYWORDS = [
    "add a", "add an", "add some", "add section", "new section", "create", "insert",
    "gallery", "form", "testimonial", "pricing", "faq", "footer", "navbar", "nav bar",
    "menu", "remove the", "delete", "get rid of", "move", "reorder", "swap", "animation",
    "animate", "carousel", "slider", "map", "contact", "button that", "link to", "every",
    "all the", "each",
]

# Asking for 3D, anywhere.
THREE_D_RE = re.compile(r"\b(3d|3-d|three[ .-]?js|webgl|three[- ]dimensional|immersive)\b", re.IGNORECASE)
# On a site that already has a 3D scene, words that are about the scene.
SCENE_RE = re.compile(
    r"\b(scene|canvas|camera|particles?|orb|sphere|cube|torus|globe|planet|mesh|geometry|shader|glow|bloom|"
    r"rotate|rotation|spin|orbit|float(ing)?|parallax|depth|lighting|lights?|3d)\b", re.IGNORECASE)


# Asking for a site without 3D.
FLAT_RE = re.compile(
    r"\b(no|without|skip|don'?t want( any)?|not)\s+(3d|3-d|three[ .-]?js|webgl|3d (effects|scenes?|graphics))\b"
    r"|\b(flat|2d|plain|minimal(ist)?|simple|lightweight|text[- ]only)\s+(site|website|page|landing page|design)\b",
    re.IGNORECASE,
)


def wants_3d(text: str) -> bool:
    return bool(THREE_D_RE.search(text or "")) and not wants_flat(text)


def wants_flat(text: str) -> bool:
    return bool(FLAT_RE.search(text or ""))


def site_is_3d(description: str, setting: str = "always", switch: bool | None = None) -> bool:
    """Whether a new site gets the three.js developer.
    SITE_3D=never turns 3D off; otherwise the request's own words win, then the project's 3D switch, then the setting."""
    if setting == "never" or wants_flat(description):
        return False
    if wants_3d(description):
        return True
    if switch is not None:
        return switch
    return setting == "always"


def route(instruction: str, three_site: bool = False) -> str:
    text = instruction.lower()
    if wants_3d(text) or (three_site and SCENE_RE.search(text)):
        return "threejs"
    if any(kw in text for kw in ARCHITECT_KEYWORDS):
        return "architect"
    if any(kw in text for kw in SNR_KEYWORDS) or len(text.split()) > 25:
        return "snr"
    return "jnr"


ESCALATION = {"jnr": "snr", "snr": "architect", "architect": None, "threejs": None}
