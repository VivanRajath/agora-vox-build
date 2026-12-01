
import asyncio
import logging
import os
import posixpath
import re
import shutil
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import config, doctor, site_template

log = logging.getLogger("vox-build.builder")

RUNTIME_DIR = Path(os.getenv("SITE_RUNTIME_DIR", config.ROOT_DIR / "runtime"))
EXE = ".exe" if os.name == "nt" else ""
ESBUILD = Path(os.getenv("ESBUILD_BIN", RUNTIME_DIR / "bin" / f"esbuild{EXE}"))
TAILWIND = Path(os.getenv("TAILWIND_BIN", RUNTIME_DIR / "bin" / f"tailwindcss{EXE}"))
TIMEOUT = 30
# Known-error cures per build (build doctor, unknown @apply classes). The render check shows one crash at a time,
# and each cure costs only a rebuild, so a page with several mismatches is healed in one go.
MAX_FIXES = 10

IMPORT_RE = re.compile(
    r"""(?:^|[;\s])(?:import\s+(?:[\w*{}\s,$]+\s+from\s+)?|export\s+(?:\*|\{[^}]*\})\s+from\s+)["']([^"']+)["']"""
    r"""|\bimport\s*\(\s*["']([^"']+)["']\s*\)|\brequire\s*\(\s*["']([^"']+)["']\s*\)""",
    re.MULTILINE,
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


@dataclass
class BuildResult:
    ok: bool
    errors: str = ""
    out_dir: Path | None = None
    ms: int = 0
    stage: Path | None = field(default=None, repr=False)
    # Set when the builder fixed the source itself (build doctor, an unknown class dropped from @apply): commit these.
    files: dict | None = field(default=None, repr=False)
    doctor: list = field(default_factory=list)  # what the build doctor fixed, for the activity log


class BuildToolsMissing(RuntimeError):
    pass


def tools_ready() -> bool:
    return ESBUILD.is_file() and TAILWIND.is_file() and (RUNTIME_DIR / "node_modules" / "react").is_dir()


# ---------------------------------------------------------------------------
# Import whitelist
# ---------------------------------------------------------------------------

def check_imports(files: dict[str, str]) -> list[str]:
    """Problems with what the LLM-owned files import; empty when everything is allowed."""
    problems = []
    for path, text in files.items():
        if not path.endswith((".js", ".jsx")) or path in site_template.FIXED_FILES:
            continue
        for match in IMPORT_RE.finditer(text):
            spec = next(g for g in match.groups() if g)
            if spec.startswith("."):
                target = posixpath.normpath(posixpath.join(posixpath.dirname(path), spec))
                if not target.startswith("src/"):
                    problems.append(f"{path}: import {spec!r} points outside src/")
                continue
            package = "/".join(spec.split("/")[:2]) if spec.startswith("@") else spec.split("/")[0]
            if package not in site_template.ALLOWED_PACKAGES:
                problems.append(f"{path}: import {spec!r} is not allowed (only react, react-dom, lucide-react, framer-motion, three (and three/addons/...) and relative files)")
    return problems


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

def _run(cmd: list[str], cwd: Path, env: dict | None = None) -> tuple[int, str]:
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
    return proc.returncode, ANSI_RE.sub("", (proc.stderr or "") + (proc.stdout or "")).strip()


def _build_sync(stage: Path, public_dir: Path | None, title: str, fonts_url: str, head_extra: str = "") -> BuildResult:
    start = time.perf_counter()
    out = stage / "_out"
    out.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "NODE_PATH": str(RUNTIME_DIR / "node_modules")}
    # Independent steps, so they run side by side (Tailwind's startup dominates).
    with ThreadPoolExecutor(max_workers=2) as pool:
        bundle = pool.submit(_run, [
            str(ESBUILD), "src/main.jsx", "--bundle", f"--outfile={out / 'bundle.js'}",
            "--format=iife", "--jsx=automatic", "--loader:.js=jsx", "--loader:.css=empty",
            "--define:process.env.NODE_ENV=\"production\"", "--minify", "--target=es2020",
            "--log-level=error", "--log-limit=6", "--color=false",
        ], stage, env)
        css = pool.submit(_run, [str(TAILWIND), "-i", "src/index.css", "-o", str(out / "styles.css"), "--minify"], stage)
        code, text = bundle.result()
        css_code, css_text = css.result()
    if code != 0:
        return BuildResult(False, _tidy(text, stage), ms=_ms(start), stage=stage)
    code, text = css_code, css_text
    if code != 0 or not (out / "styles.css").is_file():
        return BuildResult(False, "Tailwind: " + tailwind_message(_tidy(text, stage)), ms=_ms(start), stage=stage)
    crash = _render_check(stage, env)
    if crash:
        return BuildResult(False, crash, ms=_ms(start), stage=stage)
    (out / "index.html").write_text(site_template.built_html(title, fonts_url, head_extra), encoding="utf-8")
    if public_dir and public_dir.is_dir():
        shutil.copytree(public_dir, out, dirs_exist_ok=True)
    return BuildResult(True, out_dir=out, ms=_ms(start), stage=stage)


# Code that compiles can still crash when React renders it ("Cannot read properties of undefined
# (reading 'map')" when a component and site.js disagree), and then the whole page is blank. So every
# build also renders the App once in Node; a crash fails the build like a compile error, and the
# error (with the component file) goes to the next developer tier or the repair pass.
RENDER_CHECK = """
import { renderToString } from "react-dom/server";
import App from "./src/App.jsx";
console.error = () => {};
try {
  renderToString(<App />);
  process.stdout.write("RENDER_OK");
} catch (e) {
  process.stdout.write("RENDER_ERROR " + (e && e.stack ? e.stack : String(e)));
}
"""
# Browser globals some components read while rendering; Node lacks them, which isn't the site's fault.
RENDER_SHIM = (
    "globalThis.window=globalThis.window||globalThis;"
    "globalThis.matchMedia=globalThis.matchMedia||(()=>({matches:false,addEventListener(){},removeEventListener(){},addListener(){},removeListener(){}}));"
    "globalThis.innerWidth=globalThis.innerWidth||1280;globalThis.innerHeight=globalThis.innerHeight||800;"
    "for(const n of ['HTMLElement','SVGElement','Element','Node','Image','Event','CustomEvent'])globalThis[n]=globalThis[n]||class{};"
    # With window defined, framer-motion believes it's in a browser and listens for resize while rendering; without
    # these no-ops it crashed inside the library first, which the check ignores, so real page crashes went unseen.
    "globalThis.addEventListener=globalThis.addEventListener||(()=>{});"
    "globalThis.removeEventListener=globalThis.removeEventListener||(()=>{});"
    "globalThis.dispatchEvent=globalThis.dispatchEvent||(()=>true);"
)
ENVIRONMENT_ERRORS = re.compile(
    r"\b(document|navigator|location|localStorage|sessionStorage|IntersectionObserver|ResizeObserver|MutationObserver|"
    r"requestAnimationFrame|cancelAnimationFrame|getComputedStyle|HTMLElement|SVGElement|Element|Node|DOMRect|CSS|scrollTo)\b"
)
NODE = shutil.which("node")


def _render_check(stage: Path, env: dict) -> str:
    """Empty when the page renders (or the check can't run here); otherwise the crash, for the next developer."""
    if not NODE:
        return ""
    (stage / "_render_check.jsx").write_text(RENDER_CHECK, encoding="utf-8")
    code, text = _run([
        str(ESBUILD), "_render_check.jsx", "--bundle", "--platform=node", "--format=cjs", "--outfile=_render_check.cjs",
        "--jsx=automatic", "--loader:.js=jsx", "--loader:.css=empty", "--sourcemap=inline", f"--banner:js={RENDER_SHIM}",
        "--define:process.env.NODE_ENV=\"production\"", "--log-level=error", "--color=false",
    ], stage, env)
    if code != 0:
        return ""  # the browser bundle built, so this is the check's problem, not the site's
    try:
        code, text = _run([NODE, "--enable-source-maps", "_render_check.cjs"], stage, env)
    except subprocess.TimeoutExpired:
        return "The page never finished rendering (an endless loop while rendering?)."
    if "RENDER_OK" in text or "RENDER_ERROR" not in text:
        return ""
    error = text.split("RENDER_ERROR", 1)[1].strip()
    first = error.splitlines()[0] if error else "unknown error"
    if ENVIRONMENT_ERRORS.search(first):
        return ""  # e.g. "document is not defined": fine in the browser
    stack = [ln.strip() for ln in error.splitlines()[1:] if ln.strip().startswith("at ")]
    # Only the site's own code counts: a crash that starts inside a library (framer-motion reaching for
    # window.addEventListener...) is Node missing browser pieces, not a broken page.
    if not stack or "src/" not in stack[0].replace("\\", "/"):
        return ""
    frames = [ln for ln in stack if "src/" in ln.replace("\\", "/")][:4]
    where = "\n".join(_tidy(f, stage) for f in frames)
    return f"The page builds but crashes when it renders, so it shows a blank screen:\n{first}\n{where}".strip()


BOX_CHARS = "│┌└╵╷─┐┘├┤^≈"
UNKNOWN_APPLY_RE = re.compile(r"Cannot apply unknown utility class `([^`]+)`")


def tailwind_message(text: str) -> str:
    """Tailwind prints its real error inside a box ("│ Error: Cannot apply unknown utility class `x`")
    after a version banner; keep the message, drop the decoration."""
    lines = []
    for raw in text.splitlines():
        line = raw.strip().lstrip(BOX_CHARS).strip()
        if not line or line.startswith("tailwindcss v") or line == "Error:":
            continue
        lines.append(line.removeprefix("Error: "))
    return "\n".join(dict.fromkeys(lines))[:600] or text[:600]


def drop_unknown_apply(files: dict[str, str], utility: str) -> dict[str, str] | None:
    """Removes a class Tailwind doesn't know from every @apply (with any variant, e.g. hover:x).
    None when it wasn't found, so the caller doesn't loop."""
    out, changed = dict(files), False
    rule = re.compile(r"@apply\s+([^;]*);")

    def fix(m: re.Match) -> str:
        nonlocal changed
        kept = [t for t in m.group(1).split() if t != utility and not t.endswith(":" + utility) and t.lstrip("!") != utility]
        if len(kept) == len(m.group(1).split()):
            return m.group(0)
        changed = True
        return f"@apply {' '.join(kept)};" if kept else ""

    for path, text in files.items():
        if path.endswith(".css") and "@apply" in text:
            out[path] = rule.sub(fix, text)
    return out if changed else None


def _tidy(text: str, stage: Path) -> str:
    """Error text for the next developer: stage paths stripped, kept short."""
    text = text.replace(str(stage) + os.sep, "").replace(str(stage), "").replace("\\", "/")
    return text[:2500] or "the build failed without an error message"


def _ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


async def build(files: dict[str, str], work_dir: Path, public_dir: Path | None, title: str, fonts_url: str, _fixes: int = 0, head_extra: str = "") -> BuildResult:
    """Builds a full set of source files in a fresh staging folder under work_dir.

    The caller promotes result.out_dir on success and must call discard(result) either way."""
    if not tools_ready():
        raise BuildToolsMissing("The site builder isn't installed. Run scripts/setup_build_tools.sh")
    problems = check_imports(files)
    stage = work_dir / f".stage-{uuid.uuid4().hex[:8]}"
    if problems:
        result = BuildResult(False, "\n".join(problems))
    else:
        for rel, text in files.items():
            target = stage / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        try:
            result = await asyncio.to_thread(_build_sync, stage, public_dir, title, fonts_url, head_extra)
        except subprocess.TimeoutExpired:
            result = BuildResult(False, "the build timed out", stage=stage)
    if not result.ok and _fixes < MAX_FIXES:
        # build-doctor: a known error with a safe cure is fixed in the source and built again.
        healed = doctor.heal(files, result.errors)
        if healed:
            fixed, notes = healed
            result.stage = stage
            discard(result)
            result = await build(fixed, work_dir, public_dir, title, fonts_url, _fixes=_fixes + 1, head_extra=head_extra)
            result.files = result.files or fixed
            result.doctor = notes + result.doctor
            return result
    unknown = UNKNOWN_APPLY_RE.search(result.errors or "") if not result.ok else None
    fixed = drop_unknown_apply(files, unknown.group(1)) if unknown and _fixes < MAX_FIXES else None
    if fixed is not None:
        # "@apply bg-brand" with no --color-brand: drop that one class instead of failing the whole site.
        log.info("dropping unknown utility %r from @apply and rebuilding", unknown.group(1))
        result.stage = stage
        discard(result)
        result = await build(fixed, work_dir, public_dir, title, fonts_url, _fixes=_fixes + 1, head_extra=head_extra)
        result.files = result.files or fixed
        result.doctor = [f"dropped the unknown Tailwind class {unknown.group(1)} from @apply"] + result.doctor
        return result
    if result.ok:
        log.info("build ok in %d ms", result.ms)
    else:
        first = next((l.strip() for l in (result.errors or "").splitlines() if l.strip() and "[ERROR]" in l), (result.errors or "").strip()[:200])
        log.info("build failed in %d ms: %s", result.ms, first[:240])
        hint = doctor.diagnose(result.errors)
        if hint and "Build doctor:" not in result.errors:
            result.errors = f"{result.errors}\n\nBuild doctor: {hint}"
    result.stage = stage
    return result


def promote(result: BuildResult, dest: Path) -> None:
    """Moves a successful build's output to dest and cleans up its staging folder."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(result.out_dir), str(dest))
    discard(result)


def discard(result: BuildResult) -> None:
    if result.stage:
        shutil.rmtree(result.stage, ignore_errors=True)
