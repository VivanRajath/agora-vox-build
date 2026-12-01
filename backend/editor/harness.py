"""Coding harness: developers that work like an engineer at a terminal, not in one shot.

A single model call that writes a whole site can't see whether its code builds, so the result is
simple and fragile. In the harness the developer works in steps:

    read the files it needs  ->  write or patch files  ->  build  ->  read the errors  ->  fix  ->  ...  ->  DONE

Every step with changes is built for real (esbuild, Tailwind, the import whitelist and a render check
in Node, the same build that gates a commit), and the result is shown in the next step. DONE is only
accepted on a passing build.

The prompt is rebuilt from state every step rather than grown as a chat: the task, the project
tree with sizes, a one-line log of every earlier step, the files the developer has open (within a
character budget) and the latest build result. So a 30-step job fits small per-request limits
(Groq's free tier rejects requests over ~8k tokens) as well as large ones, and actions are plain-text
blocks (prompts.HARNESS_PROTOCOL, the patch protocol plus READ / CLOSE / DONE) rather than JSON tool
calls, which models fumble when the argument is a whole source file.
"""
import asyncio
import logging
import posixpath
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from .. import builder, config, events, llm, site_template, store
from . import patches, prompts
from .patches import EditFailed

log = logging.getLogger("vox-build.harness")

READ_RE = re.compile(r"^[ \t]*(READ|CLOSE):[ \t]*`?([^\s`]+)`?[ \t]*$", re.MULTILINE)
DONE_RE = re.compile(r"^[ \t]*DONE:[ \t]*(.+)$", re.MULTILINE)
LOCAL_IMPORT_RE = re.compile(r"""(?:import|from)\s*(?:[\w*{}\s,$]+\s+from\s+)?["'](\.[^"']+)["']""")

LABELS = {"architect": "Architect", "snr": "Senior dev", "threejs": "3D developer"}


@dataclass
class Budget:
    open_chars: int      # file content shown per step
    notes_chars: int     # research / copy / SEO notes shown per step
    reply_tokens: int    # the developer's reply per step


def budget() -> Budget:
    if config.LLM_PROVIDER == "groq":  # per-request limit ~8k tokens, prompt and reply together
        return Budget(open_chars=5000, notes_chars=2000, reply_tokens=3000)
    return Budget(open_chars=60000, notes_chars=20000, reply_tokens=16000)


@dataclass
class Result:
    ok: bool
    files: dict[str, str]
    summary: str = ""
    error: str = ""
    steps: int = 0
    log: list[str] = field(default_factory=list)


class Session:
    """One developer's job: the working copy, what it has open, its log and the last build."""

    def __init__(self, project_id: str, tier: str, task: str, files: dict[str, str], notes: str = "",
                 open_files: list[str] | None = None, fresh: bool = False):
        self.project_id = project_id
        self.tier = tier
        self.task = task
        self.notes = notes
        self.files = dict(files)
        self.start = dict(files)
        self.open: list[str] = [p for p in (open_files or []) if p in self.files]
        self.log: list[str] = []
        self.build_ok: bool | None = None   # None: nothing built yet
        self.build_error = ""
        self.dirty = False                 # changes since the last build
        self.changed_any = False
        self.fresh = fresh                 # a new site: the starter files must be replaced
        self.budget = budget()
        self.nudge = ""                    # a one-off correction for the next request (after a fumbled reply)
        self.repeats = 0                   # builds in a row that failed with the same error
        self.model: str | None = None      # None: the tier's model; set when switching away from one that fumbles
        self.consulted: set[str] = set()   # errors the build doctor was already called for

    # -- prompt --------------------------------------------------------------

    def system(self) -> str:
        parts = [prompts.soul(self.tier) or prompts.soul("architect"), prompts.SITE_RULES, prompts.DESIGN_PRINCIPLES]
        if self.tier == "threejs":
            parts.append(prompts.THREE_RULES)
        parts.append(prompts.HARNESS_PROTOCOL)
        return "\n\n".join(p for p in parts if p)

    def tree(self) -> str:
        lines = []
        for path in sorted(self.files):
            if site_template.LLM_FILE_RE.match(path):
                mark = " (open)" if path in self.open else ""
                lines.append(f"- {path}  {len(self.files[path]) / 1000:.1f} KB{mark}")
        fixed = ", ".join(site_template.FIXED_FILES)
        return "Project files you can edit:\n" + "\n".join(lines) + f"\n(Fixed files, never write them: {fixed}. Photos live in public/images/.)"

    def open_block(self) -> str:
        if not self.open:
            return "No files open. READ the ones you need."
        shown, used, skipped = [], 0, []
        for path in reversed(self.open):  # the most recently opened files first
            text = self.files.get(path)
            if text is None:
                continue
            if shown and used + len(text) > self.budget.open_chars:
                skipped.append(path)
                continue
            shown.append((path, text))
            used += len(text)
        out = "Open files:\n\n" + prompts.files_block(dict(reversed(shown)))
        if skipped:
            out += "\n\n(Open but not shown this step, too large together: " + ", ".join(skipped) + ". CLOSE files you're done with.)"
        return out

    def user(self, steps_left: int) -> str:
        parts = [f"Task: {self.task}"]
        if self.notes:
            notes = self.notes if len(self.notes) <= self.budget.notes_chars else self.notes[: self.budget.notes_chars] + "\n(notes cut short)"
            parts.append(notes)
        if self.fresh and not self.changed_any:
            parts.append(
                "This is a new site: the files in the tree are a placeholder starter. Write the whole project (src/index.css, "
                "src/data/site.js, src/App.jsx and one component per section) with NEW FILE, a few files per step, starting "
                "with index.css and site.js. Delete starter components you don't use."
            )
        parts.append(self.tree())
        parts.append("Your log so far:\n" + ("\n".join(self.log[-25:]) if self.log else "(nothing yet: this is your first step)"))
        if self.build_ok is False:
            parts.append(f"LATEST BUILD FAILED. Fix this first:\n```\n{self.build_error[:2500]}\n```")
        elif self.build_ok:
            parts.append("Latest build: passed.")
        parts.append(self.open_block())
        if self.nudge:
            parts.append(self.nudge)
        parts.append(f"Steps left: {steps_left}. Reply with actions only.")
        return "\n\n".join(parts)

    # -- actions ---------------------------------------------------------------

    def apply_reads(self, raw: str) -> list[str]:
        notes = []
        for kind, path in READ_RE.findall(raw):
            path = path.lstrip("./")
            if kind == "CLOSE":
                if path in self.open:
                    self.open.remove(path)
                    notes.append(f"closed {path}")
            elif path in self.files:
                if path in self.open:
                    self.open.remove(path)
                self.open.append(path)
                notes.append(f"opened {path}")
            else:
                notes.append(f"READ {path}: no such file")
        return notes

    def apply_changes(self, raw: str) -> list[str]:
        if not patches.HEADER_RE.search(raw):
            return []
        try:
            ops = patches.parse_patch(raw)
        except EditFailed as e:
            return [f"changes not applied: {e}. Write a whole file as NEW FILE: <path> followed by a ```jsx fenced block, "
                    "or patch with FILE: <path> and SEARCH/REPLACE blocks"]
        notes = []
        for op in ops:  # one at a time, so one bad patch doesn't throw away the others
            try:
                self.files, deleted = patches.apply(self.files, [op])
            except EditFailed as e:
                notes.append(f"FAILED {op.kind} {op.path}: {e}")
                if op.path in self.files and op.path not in self.open:
                    self.open.append(op.path)  # so the next try can copy the exact text
                continue
            self.files = {**self.files, **_clean(self.files, op.path)}
            self.dirty = self.changed_any = True
            if op.kind == "delete":
                if op.path in self.open:
                    self.open.remove(op.path)
                notes.append(f"deleted {op.path}")
            else:
                if op.path not in self.open:
                    self.open.append(op.path)
                verb = "patched" if op.kind == "patch" else "wrote"
                notes.append(f"{verb} {op.path} ({len(self.files[op.path]) / 1000:.1f} KB)")
        return notes

    async def consult_doctor(self) -> str:
        """The same error twice in a row: call the build doctor agent instead of a third try."""
        return await _consult(self)

    async def build(self) -> str:
        meta = store.load_meta(self.project_id)
        title, fonts = site_template.page_settings(meta)
        candidate = {**self.files, **site_template.fixed_files(title, fonts)}
        result = await builder.build(candidate, store.project_dir(self.project_id), store.public_dir(self.project_id), title, fonts)
        builder.discard(result)
        if result.files:  # the build doctor fixed the source; keep its fix (even if another error remains)
            self.files = {p: t for p, t in result.files.items() if p not in site_template.FIXED_FILES or p in self.files}
        signature = _first_line(result.errors) if not result.ok else ""
        self.repeats = self.repeats + 1 if signature and signature == _first_line(self.build_error) and self.build_ok is False else (1 if signature else 0)
        self.build_ok, self.build_error = result.ok, result.errors
        self.dirty = False
        cured = f"build doctor fixed: {'; '.join(result.doctor)}; " if result.doctor else ""
        return cured + ("build passed" if self.build_ok else f"build FAILED: {_first_line(self.build_error)}")


Checks = Callable[[dict[str, str]], list[str]]

REVIEW = (
    "Not yet: review pass. The build passes; now look at the work as the brief's client would. Re-read the open files "
    "against the task, the notes and the design principles, and improve whatever is plain or generic: a hero that "
    "isn't memorable, sections that all share one layout, missing imagery or motion, weak spacing or contrast, copy "
    "that ignores the notes, anything from the plan that's missing{extra}. Make the improvements, then DONE again."
)


def complete_part(text: str) -> str:
    """The part of a cut-off reply that ends on a closed code fence, so only whole files are applied."""
    text = (text or "").replace("\r\n", "\n")
    fences = [m.start() for m in re.finditer(r"^```[\w.+-]*[ \t]*$", text, re.MULTILINE)]
    if len(fences) < 2:
        return ""
    keep = len(fences) - (len(fences) % 2)  # fences pair up as open/close; an odd one out is the cut-off file
    end = text.index("\n", fences[keep - 1]) if "\n" in text[fences[keep - 1]:] else len(text)
    return text[:end]


async def _consult(s: "Session") -> str:
    from . import doctor
    signature = _first_line(s.build_error)
    if signature in s.consulted:
        return ""
    s.consulted.add(signature)
    _event(s.project_id, "Build doctor", 0, f"called in for: {signature[:160]}")
    cured = await doctor.consult(s.files, s.build_error)
    if not cured:
        return "build doctor couldn't find a safe fix"
    s.files, what = cured
    s.dirty = s.changed_any = True
    return f"build doctor: {what}; " + await s.build()


async def run(project_id: str, tier: str, task: str, files: dict[str, str], notes: str = "",
              open_files: list[str] | None = None, fresh: bool = False,
              checks: Checks | None = None, review: str | None = None) -> Result:
    """Runs one developer in the harness until DONE on a passing build, or the step / time limit.

    checks: acceptance tests on the finished files (problems block DONE, e.g. "no three.js scene").
    review: for new sites, the first DONE is answered with a review pass (this text names what to compare against)."""
    s = Session(project_id, tier, task, files, notes, open_files, fresh)
    max_steps = config.HARNESS_STEPS.get(tier, 14)
    # Free-tier rate limits make every step wait for the next minute's quota, so Groq gets longer.
    deadline = time.monotonic() + config.HARNESS_SECONDS * (2 if config.LLM_PROVIDER == "groq" else 1)
    idle, reviewed, refusals, stopped = 0, review is None, 0, ""
    who = LABELS.get(tier, tier)
    for step in range(1, max_steps + 1):
        if time.monotonic() > deadline:
            s.log.append(f"step {step}: out of time")
            break
        try:
            raw = await _ask(s, step, max_steps, who)
        except llm.LLMTruncated as e:
            # Keep every file that was complete before the cut, instead of throwing the whole reply away.
            kept = s.apply_changes(complete_part(e.partial))
            if s.dirty:
                kept.append(await s.build())
            note = "your reply was cut off (too long)" + (f"; kept the complete files: {'; '.join(kept)}" if kept else "; nothing was complete")
            s.log.append(f"step {step}: {note}. Write at most two files per step.")
            _event(project_id, who, step, note)
            continue
        except llm.LLMError as e:
            # The model can't be reached any more (quota, repeated fumbles): stop cleanly with what works.
            stopped = str(e)
            s.log.append(f"step {step}: stopped, the model is unavailable: {stopped[:200]}")
            _event(project_id, who, step, f"stopped: {stopped[:160]}")
            break
        notes = s.apply_reads(raw) + s.apply_changes(raw)
        done = DONE_RE.search(raw)
        if s.dirty:
            notes.append(await s.build())
        if s.build_ok is False and s.repeats >= 2:
            notes.append(await s.consult_doctor())
        if not notes and not done:
            idle += 1
            s.log.append(f"step {step}: no actions recognised. Reply with READ:, file changes or DONE:.")
            if idle >= 3:
                break
            continue
        idle = 0
        if done:
            summary = done.group(1).strip()
            if s.build_ok is None and s.changed_any:
                notes.append(await s.build())
            if s.fresh and not s.changed_any:
                notes.append("DONE refused: the site hasn't been written yet")
            elif s.build_ok is False:
                notes.append("DONE refused: the build is failing")
            else:
                problems = checks(prune_unused(s.files)) if checks else []
                if problems and refusals < 3:
                    refusals += 1
                    notes.append("DONE refused, the task isn't met yet: " + " ".join(problems))
                elif not reviewed:
                    reviewed = True
                    for path in ("src/App.jsx", *_hero(s.files)):
                        if path in s.files and path not in s.open:
                            s.open.append(path)
                    notes.append(REVIEW.format(extra=f" ({review})" if review else ""))
                else:
                    return _finish(s, step, summary, who)
        line = f"step {step}: " + "; ".join(notes)
        s.log.append(line)
        _event(project_id, who, step, "; ".join(notes))
        log.info("[%s] %s %s", project_id, tier, line[:300])

    # Out of steps, time or model: a passing build that meets the checks is still usable work.
    if s.changed_any and s.build_ok is None:
        await s.build()
    if s.changed_any and s.build_ok and not (checks and checks(prune_unused(s.files))):
        return _finish(s, len(s.log), "", who)
    if stopped:
        error = f"the model stopped responding ({stopped[:200]})"
    elif s.build_ok is False:
        error = s.build_error
    else:
        error = "the developer ran out of steps before finishing"
    return Result(False, s.files, error=error, steps=len(s.log), log=s.log)


TRANSIENT = ("rate", "limit", "too many", "called a tool", "tool call", "failed_generation", "overloaded", "timeout", "could not reach", "503", "502")
FUMBLES = 6  # fumbled replies per step before giving up on the model
# Rate limits are per minute (Groq's free tier: ~8k tokens a minute per model), so waits add up to more than one.
RATE_WAITS = (10, 20, 40, 60)


async def _ask(s: Session, step: int, max_steps: int, who: str) -> str:
    """One developer step. A multi-step job meets rate limits and model fumbles that a single call rarely
    does, so those wait and retry the step instead of failing the job."""
    busy = fumbles = 0
    while True:
        try:
            reply = await llm.chat(s.system(), [{"role": "user", "content": s.user(max_steps - step + 1)}], s.tier,
                                   max_tokens=s.budget.reply_tokens, model=s.model)
            s.nudge = ""
            return reply.text or ""
        except llm.LLMTruncated:
            raise
        except llm.LLMError as e:
            text = str(e).lower()
            if not any(m in text for m in TRANSIENT):
                raise
            if "tool" in text or "failed_generation" in text:
                # The model answered with a tool call it doesn't have (gpt-oss on Groq reaches for its built-in
                # browser and python tools). Switch the rest of this job to a model that doesn't, and say so.
                fumbles += 1
                if fumbles > FUMBLES:
                    raise
                steady = steady_model()
                if steady and s.model != steady:
                    s.model = steady
                    _event(s.project_id, who, step, f"the model fumbled its reply; switching this job to {steady}")
                else:
                    _event(s.project_id, who, step, "the model fumbled its reply, asking again")
                s.nudge = ("Your last reply tried to call a function tool. You have no tools: write the actions "
                           "(READ:, NEW FILE:, FILE:, DONE:) as plain text in your reply.")
                continue
            if busy >= len(RATE_WAITS):
                raise
            wait = RATE_WAITS[busy]
            busy += 1
            _event(s.project_id, who, step, f"model busy, retrying in {wait} s")
            await asyncio.sleep(wait)


def steady_model() -> str | None:
    """A model that writes plain text reliably, for jobs whose model keeps faking tool calls.
    On Groq that's the jnr model (qwen); HARNESS_STEADY_MODEL overrides it. None elsewhere."""
    if config.HARNESS_STEADY_MODEL:
        return config.HARNESS_STEADY_MODEL
    if config.LLM_PROVIDER == "groq":
        return config.DEFAULT_MODELS["groq"]["jnr"]
    return None


def _hero(files: dict[str, str]) -> list[str]:
    return [p for p in files if re.search(r"components/(Hero|.*Scene)\w*\.jsx$", p)][:2]


def _finish(s: Session, step: int, summary: str, who: str) -> Result:
    files = prune_unused(s.files)
    _event(s.project_id, who, step, f"done after {step} step{'s' if step != 1 else ''}, build passing")
    return Result(True, files, summary or "Updated your website.", steps=step, log=s.log)


def _event(project_id: str, who: str, step: int, message: str) -> None:
    events.publish(project_id, {"type": "tool", "name": "harness", "status": "done", "message": f"{who}, step {step}: {message[:240]}"})


def _first_line(error: str) -> str:
    line = next((l.strip() for l in (error or "").splitlines() if l.strip()), "unknown error")
    return line[:200]


def _clean(files: dict[str, str], path: str) -> dict[str, str]:
    from .engine import _clean_files  # no emoji or em dashes on generated pages
    return _clean_files({path: files[path]}) if path in files else {}


def prune_unused(files: dict[str, str]) -> dict[str, str]:
    """Drops components nothing imports (starter leftovers, abandoned attempts), following imports from App.jsx."""
    seen, queue = set(), ["src/main.jsx", "src/App.jsx"]
    while queue:
        path = queue.pop()
        if path in seen or path not in files:
            continue
        seen.add(path)
        for spec in LOCAL_IMPORT_RE.findall(files[path]):
            queue.append(posixpath.normpath(posixpath.join(posixpath.dirname(path), spec)))
    return {p: t for p, t in files.items() if not (p.startswith("src/components/") and p not in seen)}
