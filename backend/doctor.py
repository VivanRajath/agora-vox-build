"""build-doctor, part 1: known build errors and their cures, applied by code inside every build.

Models make the same handful of mistakes over and over (a lucide brand icon that doesn't exist, CSS
pasted into a .jsx file, `site.menu.map` before the data exists...). Sending each one back to a
model costs a step, a rate-limit wait or an escalation. So builder.build() asks heal() first: a known
error with a safe, mechanical cure is fixed in the source and the build reruns, and the developer
never sees it. Known errors without a safe cure get a diagnosis (diagnose()) appended to the build
error, so whoever fixes it knows exactly what went wrong. Errors that survive both go to the
build-doctor agent (editor/doctor.py), which reads just the failing file and writes the fix.

Every recipe is a pure function on {path: text}; nothing here calls a model.
"""
import difflib
import logging
import posixpath
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable

from . import config

log = logging.getLogger("vox-build.doctor")

LOCATION_RE = re.compile(r"(src/[\w./-]+\.(?:jsx?|css))(?::(\d+))?(?::(\d+))?")
LUCIDE = Path(config.ROOT_DIR / "runtime" / "node_modules" / "lucide-react" / "dist" / "esm" / "lucide-react.mjs")

# lucide removed every brand logo; these stand-ins exist and read well next to the link text.
BRAND_ICONS = {
    "Instagram": "Camera", "Facebook": "ThumbsUp", "Twitter": "AtSign", "X": "AtSign", "Linkedin": "Briefcase",
    "LinkedIn": "Briefcase", "Youtube": "Play", "YouTube": "Play", "Github": "GitBranch", "GitHub": "GitBranch",
    "Gitlab": "GitBranch", "Tiktok": "Music", "TikTok": "Music", "Whatsapp": "MessageCircle", "WhatsApp": "MessageCircle",
    "Pinterest": "Pin", "Dribbble": "Palette", "Behance": "Palette", "Figma": "PenTool", "Slack": "Hash", "Discord": "MessageSquare",
    "Telegram": "Send", "Spotify": "Music", "Snapchat": "Ghost", "Reddit": "MessagesSquare", "Twitch": "Tv", "Medium": "BookOpen",
    "Google": "Search", "Apple": "Smartphone", "Chrome": "Globe", "Codepen": "Code", "Yelp": "Star", "Tripadvisor": "Star",
}


@dataclass
class Recipe:
    name: str
    pattern: re.Pattern
    hint: str                                                                         # diagnosis for the developer
    cure: Callable[[dict[str, str], re.Match, str], tuple[dict[str, str], str] | None] | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def lucide_icons() -> frozenset[str]:
    """Every name lucide-react exports (from the installed package, so it always matches the build)."""
    try:
        text = LUCIDE.read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    return frozenset(re.findall(r"\bdefault as (\w+)", text))


def substitute_icon(name: str) -> str:
    icons = lucide_icons()
    for candidate in (BRAND_ICONS.get(name), BRAND_ICONS.get(name.removesuffix("Icon"))):
        if candidate and candidate in icons:
            return candidate
    close = difflib.get_close_matches(name, sorted(icons), n=1, cutoff=0.75)
    return close[0] if close else "Circle"


def locations(error: str) -> list[tuple[str, int]]:
    """(file, line) pairs the error points at, in order."""
    out = []
    for path, line, _ in LOCATION_RE.findall(error.replace("\\", "/")):
        path = path[path.index("src/"):]
        if (path, int(line or 0)) not in out:
            out.append((path, int(line or 0)))
    return out


def _files_at(files: dict[str, str], error: str) -> list[str]:
    return [p for p, _ in locations(error) if p in files]


# ---------------------------------------------------------------------------
# Cures
# ---------------------------------------------------------------------------

def _cure_missing_icon(files, m, error):
    """import { Instagram } from "lucide-react" -> import { Camera as Instagram } from "lucide-react" (JSX untouched)."""
    name = m.group(1)
    sub = substitute_icon(name)
    if sub == name:
        return None
    out, changed = dict(files), []
    block = re.compile(r"""import\s*\{([^}]*)\}\s*from\s*["']lucide-react["']""")
    for path, text in files.items():
        if "lucide-react" not in text:
            continue

        def fix(im: re.Match) -> str:
            specs = []
            for spec in im.group(1).split(","):
                parts = spec.strip().split()
                if parts and parts[0] == name:
                    alias = parts[2] if len(parts) == 3 and parts[1] == "as" else name
                    spec = f" {sub} as {alias}"
                specs.append(spec)
            return im.group(0).replace(im.group(1), ",".join(specs))

        new = block.sub(fix, text)
        if new != text:
            out[path] = new
            changed.append(path)
    return (out, f"lucide has no {name} icon; used {sub} instead ({', '.join(changed)})") if changed else None


CSS_LINE_RE = re.compile(r"^\s*@(import|tailwind|apply|theme|layer|media|font-face|keyframes)\b.*$", re.MULTILINE)


def _cure_css_in_js(files, m, error):
    """CSS (@import, @tailwind, @apply...) pasted into a .js/.jsx file: take those lines out."""
    for path in _files_at(files, error):
        if not path.endswith((".js", ".jsx")):
            continue
        text = files[path]
        stripped = CSS_LINE_RE.sub("", text)
        if stripped != text and re.search(r"\bexport\b", stripped):
            return {**files, path: stripped.lstrip("\n")}, f"took CSS lines out of {path} (CSS belongs in src/index.css)"
    return None


def _cure_bad_import_path(files, m, error):
    """./components/footer.jsx or ./components/Footer when src/components/Footer.jsx exists: fix the path."""
    spec = m.group(1)
    for path in _files_at(files, error):
        base = posixpath.dirname(path)
        wanted = posixpath.normpath(posixpath.join(base, spec))
        lower = {p.lower(): p for p in files}
        target = lower.get(wanted.lower()) or next((lower[k] for k in (wanted.lower() + ".jsx", wanted.lower() + ".js") if k in lower), None)
        if target and target != wanted:
            rel = posixpath.relpath(target, base)
            rel = rel if rel.startswith(".") else "./" + rel
            return {**files, path: files[path].replace(f'"{spec}"', f'"{rel}"').replace(f"'{spec}'", f"'{rel}'")}, f"fixed the import path {spec} -> {rel} in {path}"
    return None


SITE_RE = re.compile(r"export\s+const\s+(\w+)\s*=\s*\{")


def _cure_missing_export(files, m, error):
    """A local module that lacks the export another file imports."""
    module, name = m.group(1).replace("\\", "/"), m.group(2)
    module = module[module.index("src/"):] if "src/" in module else module
    text = files.get(module)
    if text is None:
        return None
    if name == "default":
        named = re.search(r"export\s+(?:function|const|class)\s+([A-Z]\w*)", text)
        if named:
            return {**files, module: text.rstrip() + f"\n\nexport default {named.group(1)};\n"}, f"{module} had no default export; exported {named.group(1)}"
        return None
    if re.search(rf"export\s+default\s+(function|class)\s+{name}\b", text):
        return {**files, module: text.rstrip() + f"\n\nexport {{ {name} }};\n"}, f"{module} now also exports {name} by name"
    holder = SITE_RE.search(text)
    if holder and re.search(rf"^\s*{name}\s*:", text, re.MULTILINE):
        # site.js keeps everything in one object; components often import one key of it by name.
        return {**files, module: text.rstrip() + f"\n\nexport const {name} = {holder.group(1)}.{name};\n"}, f"{module} now exports {name} from {holder.group(1)}.{name}"
    return None


def _cure_kit_export(files, m, error):
    """A name the kits don't export (StaggerItem, FadeIn, Scene...): import the nearest real export under that name."""
    module, name = m.group(1), m.group(2)
    kit = next((p for p in files if p.startswith("src/kit/") and module.replace("\\", "/").endswith(p[len("src/"):])), None)
    if not kit:
        return None
    exports = re.findall(r"export\s+(?:function|const|class)\s+(\w+)", files[kit])
    if not exports or name in exports:
        return None
    default = "Scene3D" if "Scene3D" in exports else "Reveal" if "Reveal" in exports else exports[0]
    sub = (difflib.get_close_matches(name, exports, n=1, cutoff=0.6) or [default])[0]
    out, changed = dict(files), []
    block = re.compile(rf"""import\s*\{{([^}}]*)\}}\s*from\s*["'][./]*kit/{re.escape(kit.rsplit('/', 1)[-1])}["']""")
    for path, text in files.items():
        if path.startswith("src/kit/"):
            continue

        def fix(im):
            specs = []
            for spec in im.group(1).split(","):
                parts = spec.strip().split()
                if parts and parts[0] == name:
                    spec = f" {sub} as {parts[2] if len(parts) == 3 and parts[1] == 'as' else name}"
                specs.append(spec)
            return im.group(0).replace(im.group(1), ",".join(specs))

        new = block.sub(fix, text)
        if new != text:
            out[path] = new
            changed.append(path)
    return (out, f"the kit has no {name}; used {sub} ({', '.join(changed)})") if changed else None


def _cure_at_key(files, m, error):
    """An unquoted key starting with @ in a JS object (@type: "Cafe") is a syntax error: quote it."""
    for path, line in locations(error):
        if path not in files or not path.endswith((".js", ".jsx")):
            continue
        new = re.sub(r"(^|[{,\s])(@[\w-]+)(\s*:)", r'\1"\2"\3', files[path], flags=re.MULTILINE)
        if new != files[path]:
            return {**files, path: new}, f"quoted the @ keys in {path}"
    return None


def _cure_duplicate(files, m, error):
    """The same name imported twice in one file: keep the first import line."""
    name = m.group(1)
    for path in _files_at(files, error):
        lines, seen, out = files[path].split("\n"), False, []
        for line in lines:
            if re.match(rf"\s*import\b.*\b{name}\b.*from", line):
                if seen:
                    continue
                seen = True
            out.append(line)
        if len(out) != len(lines):
            return {**files, path: "\n".join(out)}, f"removed a duplicate import of {name} in {path}"
    return None


ROUTER_IMPORT_RE = re.compile(r"""^\s*import\s*\{[^}]*\}\s*from\s*["']react-router(?:-dom)?["'];?\s*$\n?""", re.MULTILINE)


def _cure_router(files, m, error):
    """A one-page site has no router: <Link to="#menu"> / <NavLink to=...> become plain <a href>."""
    if not m.group(1).startswith("react-router"):
        return None
    out, changed = dict(files), []
    for path, text in files.items():
        if not ROUTER_IMPORT_RE.search(text):
            continue
        new = ROUTER_IMPORT_RE.sub("", text)
        new = re.sub(r"<(?:Nav)?Link\b", "<a", new)
        new = re.sub(r"</(?:Nav)?Link>", "</a>", new)
        new = re.sub(r"(<a\b[^>]*?)\bto=", r"\1href=", new)
        new = re.sub(r"(<a\b[^>]*?)\s(?:end|replace|state=\{[^}]*\})(?=[\s>/])", r"\1", new)
        out[path] = new
        changed.append(path)
    return (out, f"a one-page site needs no router: links in {', '.join(changed)} are plain <a href> now") if changed else None


def _cure_undefined_field(files, m, error):
    """Render crash reading a field of something missing ("reading 'to'" on item.link.to): optional chaining
    on the line the crash points at, so the page renders (that bit empty) instead of the whole site failing."""
    prop = m.group(1)
    for path, line in locations(error):
        if path not in files or not line:
            continue
        lines = files[path].split("\n")
        if line > len(lines):
            continue
        before = lines[line - 1]
        # The missing object is what .prop is read from (contact in contact.email). Make every access to it in
        # this file optional at once, so contact.address, contact.phone... don't each crash the next build.
        base = re.search(rf"((?<![\w$.?])[A-Za-z_$][\w$]*(?:\??\.[A-Za-z_$][\w$]*)*)(?<!\?)\.{re.escape(prop)}\b", before)
        if base and base.group(1) not in ("this", "Math", "JSON", "Object", "Array"):
            target = re.escape(base.group(1)).replace(r"\?\.", r"\??\.")
            text = files[path]
            new = re.sub(rf"(?<![\w$.?]){target}(?<!\?)\.(?=[A-Za-z_$])", lambda m: m.group(0)[:-1] + "?.", text)
            if new != text:
                return {**files, path: new}, f"{path}: {base.group(1)} is missing, so reading it is optional now (from line {line})"
        after = re.sub(rf"(?<=[\w$\])])(?<!\?)\.{re.escape(prop)}\b", f"?.{prop}", before)
        if after != before:
            lines[line - 1] = after
            return {**files, path: "\n".join(lines)}, f"{path} read .{prop} of something missing; it's optional now (line {line})"
    return None


def _cure_destructure(files, m, error):
    """Render crash "Cannot destructure property 'contact' of 'site.footer' as it is undefined":
    destructure from `?? {}` on that line, so the page renders (those bits empty)."""
    for path, line in locations(error):
        if path not in files or not line:
            continue
        lines = files[path].split("\n")
        if line > len(lines):
            continue
        before = lines[line - 1]
        after = re.sub(r"(\}\s*=\s*)([^;=?{}]+?)(\s*;?\s*)$", r"\1\2 ?? {}\3", before)
        if after == before:  # a destructured parameter: function Card({ title })
            after = re.sub(r"\(\s*\{([^}]*)\}\s*\)", r"({\1} = {})", before, count=1)
        if after != before:
            lines[line - 1] = after
            return {**files, path: "\n".join(lines)}, f"{path} destructured something missing; it falls back to {{}} now (line {line})"
    return None


def _cure_undefined_list(files, m, error):
    """Render crash "Cannot read properties of undefined (reading 'map')": guard the lists in that file."""
    method = m.group(1)
    if method not in ("map", "filter", "forEach", "slice", "length", "find", "reduce", "some", "every", "join"):
        return _cure_undefined_field(files, m, error)
    targets = _files_at(files, error) or [p for p in files if p.startswith("src/components/")]
    # site.menu.map, item?.tags.map and plain socials.map (a destructured name); not Array.from(...).map or globals.
    expr = re.compile(rf"(?<![\w$?.)\]])(?!(?:Array|Object|Math|JSON|Promise|String|Number|React|this)\b)"
                      rf"((?:[A-Za-z_$][\w$]*)(?:\??\.[A-Za-z_$][\w$]*)*)\.{method}\b")
    for path in targets:
        text = files[path]
        new = expr.sub(lambda e: f"({e.group(1)} ?? []).{method}", text)
        if new != text:
            return {**files, path: new}, f"guarded lists that may be missing (.{method} on undefined) in {path}"
    return None


# ---------------------------------------------------------------------------
# The knowledge base
# ---------------------------------------------------------------------------

RECIPES = [
    Recipe("missing-icon", re.compile(r'No matching export in "[^"]*lucide-react[^"]*" for import "(\w+)"'),
           "lucide-react has no icon by that name (it has no brand logos at all: no Instagram, Facebook, Twitter, LinkedIn, "
           "YouTube or GitHub). Use a generic icon such as Camera, AtSign, Briefcase, Play or Globe.", _cure_missing_icon),
    Recipe("kit-export", re.compile(r'No matching export in "([^"]*kit/(?:motion|three)\.jsx)" for import "(\w+)"'),
           "The kits only export what's documented: motion.jsx has Reveal, Stagger, StaggerItem, Parallax, ParallaxImage, "
           "ScrollProgress, Magnetic, Tilt, Marquee, CountUp, StickyScroll; three.jsx has Scene3D and PRESETS.", _cure_kit_export),
    Recipe("at-key", re.compile(r'(?:Expected identifier but found|Unexpected) "@"'),
           "An object key starts with @ and isn't quoted: write \"@type\": ... with quotes.", _cure_at_key),
    Recipe("css-in-js", re.compile(r'(?:Expected identifier but found|Unexpected) "@"'),
           "A .js/.jsx file contains CSS (@import, @apply, @tailwind or @theme). CSS belongs in src/index.css; a component file must be JavaScript only.",
           _cure_css_in_js),
    Recipe("bad-import-path", re.compile(r'Could not resolve "(\.[^"]+)"'),
           "An import points at a file that doesn't exist. Write that file with NEW FILE, fix the path (with the .jsx extension), "
           "or remove the import and the element that uses it.", _cure_bad_import_path),
    Recipe("missing-export", re.compile(r'No matching export in "([^"]+)" for import "(\w+)"'),
           "A file imports a name the other file doesn't export. Export it there, or import what it does export "
           "(site.js usually exports one object: import { site } and use site.menu).", _cure_missing_export),
    Recipe("duplicate-import", re.compile(r'The symbol "(\w+)" has already been declared'),
           "The same name is imported or declared twice in one file; keep one.", _cure_duplicate),
    Recipe("undefined-list", re.compile(r"Cannot read properties of undefined \(reading '(\w+)'\)"),
           "A component reads a list or field that doesn't exist in src/data/site.js. Make the names in the component and site.js match.",
           _cure_undefined_list),
    Recipe("router", re.compile(r"import '(react-router[^']*)' is not allowed"),
           "A one-page site has no router: use plain <a href=\"#section\"> links.", _cure_router),
    Recipe("destructure", re.compile(r"Cannot destructure property '?(\w+)'? of .+? as it is undefined"),
           "A component destructures content that doesn't exist in src/data/site.js. Make the names match.", _cure_destructure),
    Recipe("not-allowed", re.compile(r"import '([^']+)' is not allowed"),
           "That package isn't installed. Allowed: react, react-dom, lucide-react (icons), framer-motion (motion), three (3D). "
           "Use lucide-react instead of react-icons/heroicons, plain anchors instead of a router, template strings instead of clsx."),
    Recipe("jsx-mismatch", re.compile(r'Unexpected closing "?(\w*)"? tag does not match opening "?(\w*)"? tag|does not match opening fragment tag'),
           "A JSX closing tag doesn't match its opening tag (e.g. <> ... </main>). Open the file and make every pair match."),
    Recipe("cut-off-file", re.compile(r"Unexpected end of file|Unterminated (string|template|regular expression)|Expected \"\}\" but found end of file"),
           "The file ends early (probably cut off). Rewrite the whole file with NEW FILE."),
    Recipe("no-default-render", re.compile(r"Element type is invalid"),
           "A component is undefined when rendered: a default/named import mismatch, or a component that doesn't export default."),
    Recipe("browser-only", re.compile(r"\b(window|document|navigator|localStorage) is not defined"),
           "Code uses window/document while rendering or at module level. Move it into useEffect (the page is rendered once in Node to check it)."),
    Recipe("hooks", re.compile(r"Invalid hook call|Rendered (more|fewer) hooks"),
           "A React hook is called conditionally or outside a component. Call hooks at the top level of components only."),
]


def heal(files: dict[str, str], error: str) -> tuple[dict[str, str], list[str]] | None:
    """Applies the first known cure that matches and changes something. None when nothing applies."""
    for recipe in RECIPES:
        if not recipe.cure:
            continue
        for m in recipe.pattern.finditer(error or ""):
            try:
                cured = recipe.cure(files, m, error)
            except Exception:  # a recipe must never break a build
                log.exception("build doctor recipe %s failed", recipe.name)
                cured = None
            if cured:
                fixed, note = cured
                if fixed != files:
                    log.info("build doctor: %s", note)
                    return fixed, [note]
    return None


def diagnose(error: str) -> str:
    """What the known-errors base says about this error, for the developer who has to fix it."""
    hints = [r.hint for r in RECIPES if r.pattern.search(error or "")]
    return " ".join(dict.fromkeys(hints))
