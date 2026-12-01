"""Acceptance checks the coding harness runs before it accepts DONE.

A passing build only proves the code compiles and renders. These checks look for what makes a site
read as modern and 3D, the things models skip when nobody checks: a scene that is really in the
hero, lit and moving with the pointer and scroll, not hidden under a photo; and scroll motion on
the rest of the page. Each problem is phrased as an instruction, because it goes straight back to
the developer. Checks run on the files App.jsx really renders (harness.prune_unused).
"""
import re

THREE_IMPORT_RE = re.compile(r"""from\s+["']three(?:["']|/)""")
KIT_SCENE_RE = re.compile(r"<Scene3D\b")
SCENE_COMPONENT_RE = re.compile(r"""import\s+(\w*(?:Scene|Canvas|3D|Three|Globe|Orb)\w*)\s+from\s+["']\./""")
MOTION_RE = re.compile(r"<(Reveal|Stagger|Parallax|ParallaxImage|Magnetic|Tilt|Marquee|CountUp|StickyScroll|motion\.\w+)\b")
PARALLAX_RE = re.compile(r"<(Parallax|ParallaxImage|StickyScroll|Tilt)\b|useScroll\(|<Scene3D\b")
HEX_RE = re.compile(r"(?:0x|#)([0-9a-fA-F]{6})\b")


def _own(files: dict[str, str]) -> dict[str, str]:
    """The site's own code: not the kits, not the fixed files."""
    return {p: t for p, t in files.items() if p.startswith("src/") and not p.startswith("src/kit/") and p.endswith((".js", ".jsx"))}


def uses_three(files: dict[str, str]) -> bool:
    """A 3D scene in the site's own code: the kit's <Scene3D> or a component that imports three."""
    return any(KIT_SCENE_RE.search(t) or THREE_IMPORT_RE.search(t) for t in _own(files).values())


def _hero(files: dict[str, str]) -> str | None:
    own = _own(files)
    if "src/components/Hero.jsx" in own:
        return "src/components/Hero.jsx"
    return next((p for p, t in own.items() if re.search(r"""id=\{?["'`]hero["'`]""", t)), None)


def _luminance(hex6: str) -> float:
    r, g, b = (int(hex6[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def three_problems(files: dict[str, str]) -> list[str]:
    own = _own(files)
    if not uses_three(files):
        return ["There is no 3D scene on the page, and this is a 3D site. Put the kit's scene in the hero: "
                'import { Scene3D } from "../kit/three.jsx" and render <Scene3D preset="..." /> as the first child of the hero '
                "section (relative, min-h-screen, overflow-hidden), with the content in a relative z-10 wrapper."]
    problems = []
    hero = _hero(files)
    if hero:
        text = own[hero]
        imported = SCENE_COMPONENT_RE.findall(text)
        if not KIT_SCENE_RE.search(text) and not any(re.search(rf"<{name}\b", text) for name in imported):
            problems.append(f"The 3D scene isn't in the hero ({hero}). The hero is what visitors see first: render <Scene3D> there.")
        cover = re.search(r"<img\b[^>]*\babsolute\b[^>]*\binset-0\b[^>]*>", text, re.DOTALL)
        scene_at = KIT_SCENE_RE.search(text)
        if cover and scene_at and cover.start() > scene_at.start() and not re.search(r"opacity-(0|5|10|15|20)\b", cover.group(0)):
            problems.append(f"In {hero}, a full-size photo is drawn on top of the 3D scene and hides it. Remove it, put it beside "
                            "the headline, or place it before <Scene3D> at opacity-20 or less.")
    # Hand-written scenes: the mistakes that made earlier 3D sites look flat.
    for path, text in own.items():
        if not THREE_IMPORT_RE.search(text):
            continue
        if "OrbitControls" in text and re.search(r"pointer-events-none|pointerEvents:\s*[\"']none", text):
            problems.append(f"{path} uses OrbitControls on a canvas with pointer-events none, so it never moves. Use a window "
                            "pointermove listener for parallax instead (or the kit's <Scene3D>, which has it built in).")
        if not re.search(r"pointermove|mousemove|addEventListener\(\s*[\"']scroll|getBoundingClientRect|useScroll", text):
            problems.append(f"{path} ignores the pointer and scroll, so the scene feels static. Ease the camera toward the pointer "
                            "and move it with scroll (or use the kit's <Scene3D>, which does both).")
        colors = [_luminance(h) for h in HEX_RE.findall(text)]
        if colors and max(colors) < 0.2 and "RoomEnvironment" not in text and "environment" not in text:
            problems.append(f"{path} uses only near-black colours with no environment lighting, so the scene renders as dark shapes. "
                            "Use the brief's palette and scene.environment from RoomEnvironment (or the kit's <Scene3D>).")
    return problems


def motion_problems(files: dict[str, str]) -> list[str]:
    """Every new site: scroll motion on most of the page, and at least one element with depth."""
    own = _own(files)
    sections = [p for p in own if p.startswith("src/components/")]
    moving = [p for p in sections if MOTION_RE.search(own[p])]
    problems = []
    if len(sections) >= 3 and len(moving) < max(2, len(sections) // 2):
        still = ", ".join(p.rsplit("/", 1)[-1] for p in sections if p not in moving)
        problems.append(f"Most sections have no motion ({still}). Wrap their headings and blocks in <Reveal> and their grids in "
                        '<Stagger>, from "../kit/motion.jsx".')
    if sections and not any(PARALLAX_RE.search(own[p]) for p in sections):
        problems.append('Nothing on the page has depth while scrolling. Add a <ParallaxImage> or <Parallax> (and <Tilt> on cards), '
                        'from "../kit/motion.jsx".')
    return problems
