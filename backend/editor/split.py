"""Split builder: a new site built in small parts, in parallel, and assembled by code.

On a free Groq lane a request may hold ~8k tokens (prompt and reply together), and the coding harness
re-sends the rules and the project every step (~100k tokens, 8-10 minutes a site). Here no call
writes much, and each sees only what its part needs:

  1. planner (one small call): src/index.css (the theme), the site basics (name, nav, contact) and a
     spec per section listing the content fields it needs. ~3.5k tokens
  2. sections (one call each, all at once): that section's content as JSON and its component. The
     key pool (keypool.py) puts each on the (key x model) lane with the most room, so five
     organisations' keys build five sections at the same time. ~4-5k tokens each
  3. code: src/data/site.js is assembled from the sections' JSON (validated, so a bad answer is
     re-asked, not built), src/App.jsx from the plan; the build runs with the build doctor
  4. only what's still wrong goes back to a model: the doctor for a broken file, the coding harness
     for a failed acceptance check
"""
import asyncio
import json
import logging
import re
import time

from .. import events, keypool, llm
from . import harness, patches, prompts
from .patches import EditFailed

log = logging.getLogger("vox-build.split")

NAME_RE = re.compile(r"^[A-Z][A-Za-z0-9]{1,30}$")
RESERVED = {"App", "Fragment", "React"}


def _fenced(label: str, raw: str) -> str | None:
    """The fenced block after a label. Models dress labels up (**DATA:**, ### DATA, DATA), so all of those count."""
    m = re.search(rf"(?:^|\n)[#*_ \t]*{label}[*_ \t]*:?[*_ \t]*\n?\s*```(?:json)?\s*(.*?)\s*```", raw or "", re.DOTALL)
    return m.group(1) if m else None


def unwrap(data, key: str, name: str):
    """{"about": {...}} for the About section is the content itself, one level too deep."""
    if isinstance(data, dict) and len(data) == 1:
        (k, v), = data.items()
        if isinstance(v, (dict, list)) and re.sub(r"[^a-z0-9]", "", k.lower()) in (key.lower(), name.lower()):
            return v
    return data


def _json(text: str | None):
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        # Models leave trailing commas; one forgiving pass.
        try:
            return json.loads(re.sub(r",(\s*[}\]])", r"\1", text))
        except ValueError:
            return None


# ---------------------------------------------------------------------------
# 1. The plan
# ---------------------------------------------------------------------------

THEME_RULE = """src/index.css starts with @import "tailwindcss"; then one @theme block with the palette as --color-primary,
--color-secondary, --color-accent, --color-background, --color-surface and --color-text, and the fonts as --font-display and
--font-sans; then a few base rules (body colours and font, smooth scrolling). Tailwind v4: @apply only Tailwind's own
utilities and the ones the @theme defines."""

PLAN_PROTOCOL = """You are the lead designer planning a website for a team. Each developer builds ONE section, in parallel,
from your spec alone (plus the theme and the site basics), and writes that section's content too. So every spec must be
complete: layout, visual treatment, motion, and exactly which content fields the section needs.

Output exactly this, and nothing else:
SUMMARY: <one short past-tense sentence about the site, friendly enough to be spoken aloud>
NEW FILE: src/index.css
```css
<the theme>
```
SITE:
```json
{"name": "...", "tagline": "...", "nav": [{"label": "Menu", "href": "#menu"}], "contact": {"phone": "", "email": "", "address": "", "hours": ""}, "socials": []}
```
SECTIONS:
```json
[{"name": "Hero", "id": "hero", "spec": "...", "fields": "title, subtitle, cta {label, href}, image {src, alt}"}]
```
SECTIONS: 5 to 8 entries in page order, Header first and Footer last. name: a PascalCase component name. id: the section id
(nav hrefs point at these). spec: 2 to 4 sentences: the layout (vary it from section to section: split, bento grid, full-bleed
image, cards, timeline, marquee strip...), the visual treatment and motion (motion-kit helpers; the <Scene3D> preset and colours
where there's a scene), and what it shows. fields: the content fields it needs, briefly typed. Fill contact only with details
the brief gives (leave the rest empty)."""

SCENE_SUMMARY = """3D: this is a 3D site. The hero's spec must use the kit's <Scene3D preset="..." colors={[...]} /> behind the
headline. Presets: particles (cosmic, tech, music), glass (design, beauty, fashion, SaaS), blob (wellness, AI, abstract),
globe (travel, logistics, global), waves (calm, ocean, fintech), steam (coffee, tea, cafes, bakeries, food), rings
(photography, jewellery, luxury), shapes (kids, events, desserts, playful). Other sections get depth from the motion kit."""


def parse_plan(raw: str, files: dict[str, str]) -> tuple[dict[str, str], dict, list[dict], str]:
    """(files with index.css written, site basics, sections, summary). Raises EditFailed on an unusable plan."""
    raw = (raw or "").replace("\r\n", "\n")
    head = raw.split("SITE:", 1)[0]
    ops = [op for op in patches.parse_patch(head) if op.path == "src/index.css"] if patches.HEADER_RE.search(head) else []
    if not ops:
        raise EditFailed("the plan must write src/index.css")
    planned, _ = patches.apply(files, ops)
    basics = _json(_fenced("SITE", raw))
    sections = _json(_fenced("SECTIONS", raw))
    if not isinstance(basics, dict):
        raise EditFailed("the SITE block isn't a JSON object")
    if not isinstance(sections, list):
        raise EditFailed("the SECTIONS block isn't a JSON list")
    seen, clean = set(), []
    for s in sections:
        name = str(s.get("name", "")).strip() if isinstance(s, dict) else ""
        if not NAME_RE.match(name) or name in seen or name in RESERVED:
            continue
        seen.add(name)
        sid = re.sub(r"[^a-z0-9-]", "", str(s.get("id") or name).lower()) or name.lower()
        clean.append({"name": name, "id": sid, "key": data_key(sid, name), "spec": str(s.get("spec") or "")[:900],
                      "fields": str(s.get("fields") or "")[:400]})
    if len(clean) < 3:
        raise EditFailed("the plan has fewer than three usable sections")
    return planned, basics, clean, patches.summary(raw)


def data_key(section_id: str, name: str) -> str:
    """site.js key for a section: "visit-us" -> "visitUs"; never one of the site basics."""
    parts = [p for p in re.split(r"[-_\s]+", section_id) if p] or [name.lower()]
    key = parts[0] + "".join(p.capitalize() for p in parts[1:])
    return key + "Section" if key in ("name", "tagline", "nav", "contact", "socials") else key


# ---------------------------------------------------------------------------
# 2. Sections
# ---------------------------------------------------------------------------

# What one section's developer needs, and nothing about files it doesn't write.
SECTION_RULES = """Rules (React 18 + Tailwind CSS v4, bundled with esbuild; a build error fails the whole site):
- Theme utilities from the @theme: bg-primary, text-accent, bg-surface, bg-background, text-text, font-display, font-sans.
- Valid JSX: className, self-closing void elements (<img />), style as an object, a key on every mapped element. No document.querySelector, no innerHTML.
- Motion kit, use it: import { Reveal, Stagger, Parallax, ParallaxImage, Magnetic, Tilt, Marquee, CountUp } from "../kit/motion.jsx". Headings and blocks in <Reveal>, grids and lists in <Stagger>, photos as <ParallaxImage src alt className="h-80 rounded-2xl" />, cards in <Tilt>, the main button in <Magnetic>, stats in <CountUp to={n} />.
- Images: src exactly as given (relative, no leading slash). Icons: lucide-react, only the listed names.
- Responsive (mobile first, sm:/md:/lg:), generous spacing, strong hierarchy, accessible contrast and alt text. A layout that fits the content, different from the other sections.
- No emoji, no em or en dashes, no lorem ipsum. All copy lives in the DATA, none in the component."""

SECTION_PROTOCOL = """You build ONE section of a website that a team is building in parallel: you write its content and its
component. Output exactly this, and nothing else:
DATA:
```json
{{ the content of this section: the fields in the spec, real specific copy in the brand's voice }}
```
NEW FILE: src/components/{name}.jsx
```jsx
<the complete component>
```
The DATA becomes site.{key} in src/data/site.js, next to the site basics, shaped exactly as given: site.name and
site.tagline (strings), site.nav (a list of {{label, href}}), site.contact ({{phone, email, address, hours}}), site.socials
(a list); read them with those field names only. The component is a default export function {name}, imports {{ site }} from "../data/site.js", reads its content
from site.{key} (and the basics), and its root element is a <{tag}> with id="{id}" data-section="{id}" data-vox-id="{name}".
Imports allowed: react, framer-motion, lucide-react, "../kit/motion.jsx", "../kit/three.jsx", "../data/site.js"."""


def _copy_for(brief: dict, section: dict) -> str:
    copy = brief.get("copy") or {}
    match = next((c for c in copy.get("sections") or [] if isinstance(c, dict) and str(c.get("id", "")).lower() in (section["id"], section["key"].lower())), None)
    parts = []
    if section["id"] == "hero":
        parts.append({k: copy.get(k) for k in ("headline", "subheadline", "primary_cta", "secondary_cta") if copy.get(k)})
    if match:
        parts.append(match)
    if section["name"] == "Footer" and copy.get("footer"):
        parts.append({"footer": copy["footer"]})
    return "Copy from the copywriter (use it; trim to fit):\n" + json.dumps(parts, ensure_ascii=False)[:1800] if any(parts) else ""


def _images(brief: dict) -> str:
    imgs = [i for i in brief.get("images_found") or [] if i.get("path")]
    return ("Photos you may use (src exactly as given):\n" + "\n".join(f'- {i["slot"]}: src="{i["path"]}" alt="{i.get("alt", "")}"' for i in imgs)) if imgs else ""


def _icons(brief: dict) -> str:
    icons = [i.get("name") if isinstance(i, dict) else str(i) for i in ((brief.get("typography") or {}).get("icons") or [])]
    icons = [i for i in icons if i]
    return "Icons (lucide-react named imports, only these): " + ", ".join(icons) if icons else ""


async def _section(tier: str, section: dict, plan: list[dict], theme: str, basics: dict, description: str,
                   brief: dict, three: bool) -> tuple[dict, str, str, int]:
    """(content, component source, lane, tokens) for one section."""
    name, key = section["name"], section["key"]
    tag = "header" if name in ("Header", "Nav", "Navbar", "Navigation") else "footer" if name == "Footer" else "section"
    scene = three and (section["id"] == "hero" or "Scene3D" in section["spec"])
    system = "\n\n".join([SECTION_RULES, prompts.DESIGN_PRINCIPLES] + ([prompts.THREE_RULES] if scene else [])
                         + [SECTION_PROTOCOL.format(name=name, key=key, tag=tag, id=section["id"])])
    user = "\n\n".join(p for p in (
        f"Website: {description}",
        f"The page, in order: {', '.join(s['name'] for s in plan)}. You build {name}; the others are being built at the same time.",
        f"Your spec: {section['spec']}\nFields: {section['fields']}",
        f"Site basics (site.name, site.tagline, site.nav, site.contact, site.socials):\n{json.dumps(basics, ensure_ascii=False)[:1200]}",
        "Theme (src/index.css):\n```css\n" + theme[:1200] + "\n```",
        _copy_for(brief, section),
        _images(brief),
        _icons(brief),
    ) if p)
    path = f"src/components/{name}.jsx"
    tokens = 0
    kept = None  # content accepted from an earlier try: later tries only write the component
    ask = user
    for attempt in range(3):
        try:
            raw = await llm.complete(system, ask, tier, 3200)
        except llm.LLMTruncated as e:
            raw = e.partial
        tokens += (llm.last_call.get() or {}).get("tokens", 0)
        data = unwrap(_json(_fenced("DATA", raw)), key, name)
        if not isinstance(data, (dict, list)):
            data = kept
        component = next((op.content for op in _ops(raw) if op.kind == "create" and (op.path == path or op.path.endswith(f"/{name}.jsx"))), None)
        if component is None and kept is not None:
            fence = patches.FENCE_RE.search(raw or "")  # a component-only reply may skip the NEW FILE header
            component = fence.group(1) if fence and "export default" in fence.group(1) else None
        if isinstance(data, (dict, list)) and component and reads_key(component, key):
            lane = (llm.last_call.get() or {}).get("lane", "")
            return data, component.rstrip() + "\n", lane + (f", {attempt + 1} tries" if attempt else ""), tokens
        why = ("the DATA block wasn't valid JSON" if not isinstance(data, (dict, list)) else
               "the component was missing or cut off" if not component else f"the component doesn't read site.{key}")
        log.warning("section %s try %d rejected: %s | reply starts: %r", name, attempt + 1, why, (raw or "")[:200])
        if isinstance(data, (dict, list)):
            # The content is good: keep it, and ask only for the component (a short reply, nothing rewritten).
            kept = data
            ask = (user + "\n\nYour content for this section is accepted, it becomes site." + key + ":\n```json\n"
                   + json.dumps(data, ensure_ascii=False)[:2500] + "\n```\nNow reply with ONLY the component: "
                   f"NEW FILE: src/components/{name}.jsx and its fenced jsx block, reading site.{key}.")
        else:
            ask = user + f"\n\nYour last reply couldn't be used: {why}. Follow the output format exactly: DATA then NEW FILE."
    raise EditFailed(f"no usable section came back for {name}")


def reads_key(component: str, key: str) -> bool:
    """The component reads its content: site.hours, site?.hours, site["hours"] or const { hours } = site."""
    text = component.replace("site?.", "site.")
    return bool(re.search(rf"""site\.{key}\b|site\[["']{key}["']\]|\{{[^}}]*\b{key}\b[^}}]*\}}\s*=\s*site\b""", text))


def _ops(raw: str) -> list:
    if not patches.HEADER_RE.search(raw or ""):
        return []
    try:
        return patches.parse_patch(raw)
    except EditFailed:
        return []


# ---------------------------------------------------------------------------
# 3. Assembly by code
# ---------------------------------------------------------------------------

def site_js(basics: dict, contents: dict[str, object]) -> str:
    site = {k: basics.get(k) for k in ("name", "tagline", "nav", "contact", "socials") if basics.get(k) is not None}
    site.update(contents)
    return "export const site = " + json.dumps(site, indent=2, ensure_ascii=False) + ";\n"


def app_jsx(sections: list[dict]) -> str:
    """src/App.jsx from the plan: written by code, so the page structure can't be broken by a model."""
    names = [s["name"] for s in sections]
    top = [n for n in names if n in ("Header", "Nav", "Navbar", "Navigation")][:1]
    bottom = [n for n in names if n == "Footer"][:1]
    middle = [n for n in names if n not in top + bottom]
    imports = "\n".join(f'import {n} from "./components/{n}.jsx";' for n in names)
    body = "\n".join(f"        <{n} />" for n in middle)
    return (
        f'import {{ ScrollProgress }} from "./kit/motion.jsx";\n{imports}\n\n'
        "export default function App() {\n  return (\n    <>\n      <ScrollProgress />\n"
        + "".join(f"      <{n} />\n" for n in top)
        + f"      <main>\n{body}\n      </main>\n"
        + "".join(f"      <{n} />\n" for n in bottom)
        + "    </>\n  );\n}\n"
    )


def _say(project_id: str, message: str) -> None:
    events.publish(project_id, {"type": "tool", "name": "split", "status": "done", "message": message})


async def build(project_id: str, tier: str, description: str, files: dict[str, str], notes: str, brief: dict,
                three: bool, checks_for=None) -> harness.Result:
    """Builds a new site in parallel parts. Result.ok only when it builds and passes the checks
    (or the coding harness fixed what didn't)."""
    start = time.monotonic()
    tokens = 0
    _say(project_id, "Planner: theme, site basics and a spec for every section")
    # 1. Plan: small on purpose.
    system = "\n\n".join([THEME_RULE, prompts.DESIGN_PRINCIPLES] + ([SCENE_SUMMARY] if three else []) + [PLAN_PROTOCOL])
    context = {k: brief.get(k) for k in ("business", "industry", "audience", "tone", "style", "palette", "location", "contact") if brief.get(k)}
    context["sections"] = [s.get("id") for s in brief.get("sections", []) if isinstance(s, dict)]
    fonts = (brief.get("typography") or {}).get("css") or {}
    user = f"Build this website: {description}\n\nBrief: {json.dumps(context, ensure_ascii=False)[:2500]}\n\nFonts: {json.dumps(fonts)}"
    plan = None
    for attempt in range(3):
        try:
            raw = await llm.complete(system, user, tier, 2600)
            tokens += (llm.last_call.get() or {}).get("tokens", 0)
            planned, basics, plan, summary = parse_plan(raw, files)
            break
        except (EditFailed, llm.LLMTruncated) as e:
            log.info("plan attempt %d failed: %s", attempt + 1, e)
            user += f"\n\nYour last plan couldn't be used ({e}). Follow the output format exactly, and keep the specs short."
    if plan is None:
        return harness.Result(False, files, error="the planner's plan couldn't be used")
    checks = checks_for([{"id": s["id"]} for s in plan]) if checks_for else None  # checked against this plan
    _say(project_id, f"Plan ready: {', '.join(s['name'] for s in plan)}. Building all {len(plan)} sections in parallel")

    # 2. Sections, all at once across the key pool's lanes.
    theme = planned.get("src/index.css", "")

    async def one(section):
        t0 = time.monotonic()
        data, component, lane, used = await _section(tier, section, plan, theme, basics, description, brief, three)
        _say(project_id, f"{section['name']} built on {lane or 'the model'} ({used / 1000:.1f}k tokens, {time.monotonic() - t0:.0f} s)")
        return data, component, used

    results = await asyncio.gather(*(one(s) for s in plan), return_exceptions=True)
    built = {p: t for p, t in planned.items() if not p.startswith("src/components/")}
    contents, done, missing = {}, [], []
    for section, r in zip(plan, results):
        if isinstance(r, BaseException):
            missing.append(section["name"])
            log.warning("section %s failed: %s", section["name"], r)
            continue
        data, component, used = r
        contents[section["key"]] = data
        built[f"src/components/{section['name']}.jsx"] = component
        done.append(section)
        tokens += used
    built["src/data/site.js"] = site_js(basics, contents)
    built["src/App.jsx"] = app_jsx(done)

    # 3. Build (the build doctor cures known errors), then the acceptance checks.
    session = harness.Session(project_id, tier, description, built, notes)
    note = await session.build()
    for _ in range(2):
        if session.build_ok is not False:
            break
        await harness._consult(session)
    built = session.files
    problems = (checks(harness.prune_unused(built)) if checks else []) if session.build_ok else []
    if missing:
        problems.insert(0, f"These planned sections still need building: {', '.join(missing)}; add each with its content in site.js and render it in App.jsx.")
    lanes = len({u["lane"] for u in keypool.POOL.usage() if u["calls"]})
    events.publish(project_id, {"type": "agent_note", "agent": "split",
                                "summary": f"Parallel build: {len(done)} of {len(plan)} sections on {lanes} lane{'s' if lanes != 1 else ''}, "
                                           f"{tokens / 1000:.1f}k tokens, {time.monotonic() - start:.0f} s, "
                                           + ("build passing" if session.build_ok else "build failing")})
    if session.build_ok and not problems:
        return harness.Result(True, harness.prune_unused(built), summary or "Built your new website.", steps=len(plan) + 1)

    # 4. Only what's left goes to the coding harness, starting from the parallel build.
    task = (f"Finish this website: {description}. A team built it in parallel; "
            + ("the build fails, fix it. " if session.build_ok is False else "")
            + ("Fix these problems: " + " ".join(problems) if problems else ""))
    _say(project_id, "Handing what's left to the coding agent: " + (problems[0][:160] if problems else _first(session.build_error)))
    result = await harness.run(project_id, tier, task, built, notes[:2000], ["src/App.jsx", "src/data/site.js"], checks=checks)
    if result.ok:
        if result.summary in ("", "Updated your website."):
            result.summary = summary
        return result
    # The coding agent couldn't finish the checks. A site that builds is still kept: starting the whole
    # site again from scratch costs far more than it can gain on small per-minute limits.
    for candidate in (result.files, built):
        check = harness.Session(project_id, tier, description, candidate, notes)
        await check.build()
        if check.build_ok:
            _say(project_id, "Kept the parallel build; still open: " + (problems[0][:140] if problems else "nothing"))
            return harness.Result(True, harness.prune_unused(check.files), summary or "Built your new website.", steps=len(plan) + 1)
    return harness.Result(False, built, error=result.error or "the parallel build doesn't build", steps=-1)


def _first(error: str) -> str:
    return next((l.strip() for l in (error or "").splitlines() if l.strip()), "")[:160]
