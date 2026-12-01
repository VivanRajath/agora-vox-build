"""code-editor: turns spoken instructions into versions of a React site.

jnr/snr tiers return small multi-file SEARCH/REPLACE patches (fast); the
architect tier writes every file. Each result is built (builder.py) before it
is committed: a patch that fails to parse, apply or build escalates to the next
tier with the error text, ending in a full rewrite.

A new site is planned by a small team first: the researcher writes the brief
(plan() stores it as a draft the user approves), then font-knight (type and
icons), the copywriter and the photo search run in parallel, the architect
builds the project and the design critic reviews it.
"""
import asyncio
import json
import logging
import re
from collections import defaultdict
from pathlib import Path

from .. import builder, config, events, llm, site_template, steering, store
from . import copywriter, fontknight, harness, images, keywords, patches, prompts, quality, research, seo, split
from .patches import EditFailed
from .router import ESCALATION, route, site_is_3d, wants_3d

# Developers that work in the coding harness (read, write, build, fix) instead of one call.
HARNESS_TIERS = {"snr", "architect", "threejs"}
uses_three = quality.uses_three  # a scene in the site's own code (the kit itself doesn't count)


def section_check(brief: dict):
    """Acceptance test for a new site: the plan's sections are really rendered. A model's DONE ("added the menu,
    about and footer") isn't proof; the files are. 60% is enough, so a renamed section doesn't loop forever."""
    wanted = [str(x["id"]).lower() for x in brief.get("sections", []) if isinstance(x, dict) and x.get("id")]
    flat = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())  # noqa: E731  best_sellers == best-sellers == BestSellers

    def check(files: dict[str, str]) -> list[str]:
        if len(wanted) < 3:
            return []
        text = " ".join(t for p, t in files.items() if p.startswith("src/"))
        ids = {flat(m) for m in re.findall(r"""(?:id|data-section)=\{?["'`]([\w-]+)["'`]""", text)}
        names = {flat(p.rsplit("/", 1)[-1][:-4]) for p in files if p.startswith("src/components/") and p.endswith(".jsx")}
        present = [w for w in wanted if flat(w) in ids or flat(w) in names]
        if len(present) >= max(2, -(-len(wanted) * 3 // 5)):
            return []
        missing = ", ".join(w for w in wanted if w not in present)
        return [f"Only {len(present)} of the plan's {len(wanted)} sections are on the page; missing: {missing}. Build each as "
                "its own component with matching id and data-section, rendered in src/App.jsx."]
    return check


def all_checks(*checks):
    checks = [c for c in checks if c]
    return (lambda files: [p for c in checks for p in c(files)]) if checks else None


def three_check(files: dict[str, str]) -> list[str]:
    """Acceptance test for 3D work: a lit, moving scene really in the hero (quality.three_problems)."""
    return quality.three_problems(files)


def motion_check(files: dict[str, str]) -> list[str]:
    """Acceptance test for every new site: scroll motion and depth (quality.motion_problems)."""
    return quality.motion_problems(files)

log = logging.getLogger("vox-build.editor")

_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

# No emoji/pictographs or em/en dashes on generated pages, whatever the model writes.
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍⃣]")
DASH_RE = re.compile(r"\s*(?:—|&mdash;|&#8212;)\s*|–|&ndash;|&#8211;")

# Patches are small; whole projects need room. Reasoning models spend part of the budget thinking.
PATCH_MAX_TOKENS = 6000

# Groq's on-demand tier rejects any single request over 8k tokens (prompt plus the output budget),
# per key. A whole site is ~9k, so on Groq the review and repair passes see only the files they
# need, within this budget (about 4 characters a token), and write shorter replies.
FOCUS_CHARS = 12000
FOCUS_MAX_TOKENS = 2500


def _tight() -> bool:
    return config.LLM_PROVIDER == "groq"


def _focus(files: dict[str, str], wanted: list[str], budget: int = FOCUS_CHARS) -> dict[str, str]:
    """Files in priority order until the budget is spent; the first one always goes in."""
    out, used = {}, 0
    for path in dict.fromkeys(wanted):
        text = files.get(path)
        if text is None or (out and used + len(text) > budget):
            continue
        out[path] = text
        used += len(text)
    return out


def _review_files(files: dict[str, str]) -> dict[str, str]:
    """What the critic sees: the theme and layout first, then the top sections in page order."""
    if not _tight():
        return _llm_files(files)
    order = re.findall(r"<([A-Z][A-Za-z0-9]*)", files.get("src/App.jsx", ""))
    sections = [f"src/components/{name}.jsx" for name in order]
    return _focus(files, ["src/index.css", "src/App.jsx", *sections])


def _repair_files(files: dict[str, str], error: str) -> dict[str, str]:
    """What the repair pass sees: the files the build error names, then App.jsx and the data file."""
    if not _tight():
        return _llm_files(files)
    named = [p for p in re.findall(r"src/[\w./-]+\.(?:jsx|js|css)", error or "") if site_template.LLM_FILE_RE.match(p)]
    chosen = _focus(files, [*named, "src/App.jsx", "src/data/site.js", "src/index.css"])
    data = files.get("src/data/site.js", "")
    if data and "src/data/site.js" not in chosen:
        # A render crash usually means a component and site.js disagree, but site.js is often too big for
        # the budget. Give the part the crashing components read (e.g. the `hero` block); SEARCH blocks
        # copied from it still match the full file.
        excerpt = _data_excerpt(data, [p.rsplit("/", 1)[-1].removesuffix(".jsx") for p in named if "/components/" in p])
        if excerpt:
            chosen["src/data/site.js"] = excerpt
    return chosen


def _data_excerpt(data: str, components: list[str], limit: int = 6000) -> str:
    """The site.js blocks for these components ("Hero" -> the `hero: {...}` block), joined."""
    parts = []
    for name in components:
        kebab = re.sub(r"(?<!^)(?=[A-Z])", "-", name).lower()
        camel = name[:1].lower() + name[1:]
        for key in dict.fromkeys((camel, kebab, kebab.replace("-", "_"))):
            m = re.search(r"""(?m)^[ \t]*["']?""" + re.escape(key) + r"""["']?\s*:\s*\{""", data)
            if m:
                end = images._close(data, data.index("{", m.start()))
                parts.append(data[m.start(): end + 1])
                break
    return "\n\n".join(parts)[:limit]
FULL_MAX_TOKENS = 20000

# Words that point at a component even when its name isn't said.
SECTION_WORDS = {
    "Header": ("header", "nav", "navbar", "navigation", "logo", "top bar"),
    "Hero": ("hero", "headline", "banner", "main heading", "top of the page", "first section"),
    "Footer": ("footer", "bottom of the page", "credits", "copyright"),
    "Testimonials": ("testimonial", "review", "quote"),
    "Gallery": ("gallery", "photos", "pictures"),
    "Contact": ("contact", "form", "address", "phone", "map"),
    "Menu": ("menu", "dish", "price"),
}
STYLE_WORDS = ("colour", "color", "font", "theme", "palette", "background", "dark", "light", "typography")
CONTENT_WORDS = ("text", "wording", "say", "price", "hours", "phone", "address", "name", "title", "copy", "email", "rename", "spell")


# ---------------------------------------------------------------------------
# Public entry points (serialized per project)
# ---------------------------------------------------------------------------

async def plan(project_id: str, description: str) -> dict:
    """researcher only: a design brief, stored as a draft for the user to approve."""
    async with _locks[project_id]:
        events.publish(project_id, {"type": "job_started", "kind": "plan", "instruction": description, "tier": "research"})
        try:
            brief = await research.brief(_with_rules(project_id, description))
        except llm.LLMError as e:
            return _fail(project_id, description, str(e))
        if not brief:
            return _fail(project_id, description, "The researcher couldn't plan the site. Try describing it again")
        spoken = research.spoken_plan(brief)
        store.update(project_id, draft={"description": description, "brief": brief, "spoken": spoken})
        _publish_research(project_id, brief, [], planning=True)
        events.publish(project_id, {"type": "plan", "brief": _brief_card(brief), "spoken": spoken})
        events.publish(project_id, {"type": "job_planned", "summary": spoken})
        return {"ok": True, "message": spoken, "brief": brief}


async def revise(project_id: str, change: str) -> dict:
    """A change to the plan waiting for approval ("I want Indian bread photos"): added to that plan,
    everything else kept. Only a change about photos touches the brief (new photo searches); the
    rest goes to the architect as a requested change. No re-planning, so nothing else drifts."""
    async with _locks[project_id]:
        draft = store.load_meta(project_id).get("draft")
        if not draft:
            return {"ok": False, "message": "There's no plan yet. Describe the business first."}
        brief = dict(draft["brief"])
        changes = list(draft.get("changes") or []) + [change]
        note = ""
        if research.wants_images(change):
            needs = await research.image_needs(change, brief)
            if needs:
                kept = [i for i in brief.get("images", []) if isinstance(i, dict) and i.get("slot") not in {n.get("slot") for n in needs}]
                brief["images"] = (needs + kept)[:6]
                note = f" Photos: {', '.join(n['query'] for n in needs[:3])}."
        spoken = f"{draft['spoken']} Plus: {change}."
        store.update(project_id, draft={**draft, "brief": brief, "changes": changes, "spoken": spoken})
        _publish_research(project_id, brief, [], planning=True)
        events.publish(project_id, {"type": "plan", "brief": _brief_card(brief), "spoken": spoken})
        events.publish(project_id, {"type": "job_planned", "summary": spoken})
        return {"ok": True, "message": f"Added to the plan: {change}.{note} Everything else stays the same."}


def described(draft: dict) -> str:
    """The plan's description plus every change the user asked for, for the architect."""
    changes = draft.get("changes") or []
    return draft["description"] + (" Requested changes (follow these over the plan): " + "; ".join(changes) if changes else "")


async def generate(project_id: str, description: str, brief: dict | None = None) -> dict:
    """Builds a whole new site. brief is an approved draft; without one the researcher runs first."""
    async with _locks[project_id]:
        events.publish(project_id, {"type": "job_started", "kind": "generate", "instruction": description, "tier": "research" if brief is None else "team"})
        current = store.read_files(project_id)
        try:
            notes, brief = await _plan_site(project_id, description, brief)
            three = site_is_3d(" ".join([description, json.dumps(brief.get("style") or "")]), config.SITE_3D,
                               store.load_meta(project_id).get("three"))
            tier = "threejs" if three else "architect"
            events.publish(project_id, {"type": "job_stage", "tier": tier})
            files = None
            checks = all_checks(section_check(brief), motion_check, three_check if three else None)
            if config.SPLIT_BUILD:
                # Parallel parts: a planner, one small call per section across the key pool, code assembles the page.
                try:
                    # The planner's own sections are what the parallel build is checked against.
                    result = await split.build(project_id, tier, description, current, notes, brief, three,
                                               lambda planned: all_checks(section_check({"sections": planned}), motion_check, three_check if three else None))
                except llm.LLMError as e:
                    result = harness.Result(False, current, error=str(e))
                if result.ok:
                    files, summary = result.files, _clean_text(result.summary) or "Built your new website."
                else:
                    log.warning("split build gave up on %s: %s", project_id, result.error[:300])
            if files is None and config.HARNESS:
                # The coding harness: the developer writes, builds and fixes until the build passes.
                sections = ", ".join(str(x.get("id")) for x in brief.get("sections", []) if isinstance(x, dict) and x.get("id"))
                result = await harness.run(project_id, tier, f"Build this website: {description}", current, notes, fresh=True,
                                           checks=checks, review=f"the plan's sections: {sections}" if sections else "")
                if result.ok:
                    files, summary = result.files, _clean_text(result.summary) or "Built your new website."
                else:
                    log.warning("harness %s gave up on %s: %s", tier, project_id, result.error[:300])
                    events.publish(project_id, {"type": "job_escalated", "tier": "architect", "reason": _short_error(result.error)})
            if files is None:
                # One-call architect: the harness is off, or it ran out of steps.
                user = prompts.generate_user(description, notes + ("\n\n" + prompts.THREE_RULES if three else ""))
                raw = await llm.complete(prompts.GENERATE_SYSTEM, user, "architect", FULL_MAX_TOKENS)
                files, _ = patches.replace_all(current, _clean_files(patches.parse_full(raw)))
                summary = _clean_text(patches.summary(raw)) or "Built your new website."
            store.update(project_id, kind="3d" if three else "site")
            reviewed = await _review(project_id, files, brief)
            # The critic's version first; if it doesn't build, the developer's; if neither does, a repair pass.
            for candidate in ([reviewed] if reviewed is not files else []) + [files]:
                try:
                    version = await _commit(project_id, candidate, _deleted(current, candidate), summary, description, tier)
                    store.update(project_id, draft=None)
                    return _done(project_id, version)
                except EditFailed as e:
                    error = str(e)
            version = await _repair(project_id, current, files, error, summary, description)
            store.update(project_id, draft=None)
            return _done(project_id, version)
        except (llm.LLMError, EditFailed, builder.BuildToolsMissing) as e:
            return _fail(project_id, description, str(e))


async def edit(project_id: str, instruction: str) -> dict:
    async with _locks[project_id]:
        meta = store.load_meta(project_id)
        tier = route(instruction, meta.get("kind") == "3d")
        events.publish(project_id, {"type": "job_started", "kind": "edit", "instruction": instruction, "tier": tier})
        files = store.read_files(project_id)
        notes = [steering.for_builders(meta), _brief_reminder(meta.get("brief"))]
        if research.wants_images(instruction):
            events.publish(project_id, {"type": "job_stage", "tier": "research"})
            needs = await research.image_needs(instruction, meta.get("brief"))
            images = await research.find_images(project_id, needs)
            _publish_research(project_id, None, images)
            notes.insert(0, research.notes_for_prompt(None, images))
            # Fresh photos only land in the page through a patch or rewrite, so start at snr.
            tier = "snr" if tier == "jnr" else tier
            events.publish(project_id, {"type": "job_stage", "tier": tier})
        note_text = "\n\n".join(n for n in notes if n)
        tree = sorted(files)

        error = ""
        while tier:
            if tier in HARNESS_TIERS and config.HARNESS:
                try:
                    return await _edit_in_harness(project_id, tier, instruction, files, meta, note_text, error)
                except (EditFailed, llm.LLMTruncated) as e:
                    error = str(e)
                    tier = ESCALATION[tier]
                    if tier:
                        events.publish(project_id, {"type": "job_escalated", "tier": tier, "reason": _short_error(error)})
                    continue
                except builder.BuildToolsMissing as e:
                    return _fail(project_id, instruction, str(e))
                except llm.LLMError as e:
                    return _fail(project_id, instruction, str(e))
            full_rewrite = tier == "architect"
            candidate = None
            context = _context(files, instruction, meta.get("selection"), tier)
            user = prompts.edit_user(instruction, context, tree, meta.get("selection"), note_text, error)
            try:
                max_tokens = FULL_MAX_TOKENS if full_rewrite else PATCH_MAX_TOKENS
                raw = await llm.complete(prompts.edit_system(tier, full_rewrite), user, tier, max_tokens)
                if full_rewrite:
                    new_files, deleted = patches.replace_all(files, _clean_files(patches.parse_full(raw)))
                else:
                    ops = patches.parse_patch(raw, default_path=next(iter(context)) if len(context) == 1 else None)
                    new_files, deleted = patches.apply(files, ops)
                    new_files = {**new_files, **_clean_files({p: t for p, t in new_files.items() if files.get(p) != t})}
                    if tier == "jnr" and config.TEST_BREAK_JNR:
                        new_files = _break_for_test(files, new_files)
                summary = _clean_text(patches.summary(raw)) or "Updated your website."
                changed = sorted(p for p, t in new_files.items() if files.get(p) != t) + deleted
                candidate = (new_files, deleted, summary)
                version = await _commit(project_id, new_files, deleted, summary, instruction, tier, changed)
                return _done(project_id, version)
            except (EditFailed, llm.LLMTruncated) as e:
                # A patch that ran out of room or doesn't build is as useless as one that doesn't apply.
                error = str(e)
                if tier == "jnr" and error.startswith("The build failed") and candidate:
                    # A small patch that doesn't build: the build doctor usually fixes it faster than a bigger developer.
                    healed = await _doctor_commit(project_id, files, candidate, instruction, error)
                    if healed:
                        return healed
                tier = ESCALATION[tier]
                if tier:
                    events.publish(project_id, {"type": "job_escalated", "tier": tier, "reason": error[:300]})
            except builder.BuildToolsMissing as e:
                return _fail(project_id, instruction, str(e))
            except llm.LLMError as e:
                return _fail(project_id, instruction, str(e))
        return _fail(project_id, instruction, _short_error(error) or "Could not apply that change")


async def _doctor_commit(project_id: str, files: dict[str, str], candidate: tuple, instruction: str, error: str) -> dict | None:
    """Consults the build doctor on a patch that didn't build; commits its fix if that builds. None otherwise."""
    from . import doctor
    new_files, deleted, summary = candidate
    events.publish(project_id, {"type": "agent_note", "agent": "doctor", "summary": f"Build doctor called in: {_short_error(error)}"})
    cured = await doctor.consult(new_files, error.removeprefix("The build failed:\n"))
    if not cured:
        return None
    fixed, what = cured
    changed = sorted(p for p, t in fixed.items() if files.get(p) != t) + deleted
    try:
        version = await _commit(project_id, fixed, deleted, summary, instruction, "jnr", changed)
    except EditFailed:
        return None
    events.publish(project_id, {"type": "agent_note", "agent": "doctor", "summary": f"Build doctor: {what}"})
    return _done(project_id, version)


async def _edit_in_harness(project_id: str, tier: str, instruction: str, files: dict[str, str], meta: dict, notes: str, error: str) -> dict:
    """One edit by a developer in the coding harness. The files the change most likely needs start open.
    Raises EditFailed when the developer couldn't finish, so the caller escalates."""
    events.publish(project_id, {"type": "job_stage", "tier": tier})
    selection = meta.get("selection")
    parts = [notes] if notes else []
    if selection:
        where = f" inside src/components/{selection['vox_id']}.jsx" if selection.get("vox_id") else ""
        parts.append(f"The user clicked this element in the preview{where}; \"this\", \"it\" and \"here\" mean it:\n"
                     f"```html\n{(selection.get('html') or '')[:1500]}\n```")
    if error:
        parts.append(f"A previous developer's attempt failed; avoid the same mistake:\n```\n{error[:1500]}\n```")
    opened = list(_context(files, instruction, selection, "snr"))
    if tier == "threejs":
        scenes = [p for p, t in files.items() if site_template.LLM_FILE_RE.match(p) and (re.search(r"Scene|Canvas|3D|Three", p) or "<Scene3D" in t)]
        opened = scenes[:2] + opened
    checks = three_check if tier == "threejs" and wants_3d(instruction) and not uses_three(files) else None
    result = await harness.run(project_id, tier, f"Spoken instruction from the user: {instruction}", files, "\n\n".join(parts), opened, checks=checks)
    if not result.ok:
        raise EditFailed(f"The {harness.LABELS.get(tier, tier)} couldn't finish: {result.error}")
    new_files = result.files
    deleted = _deleted(files, new_files)
    changed = sorted(p for p, t in new_files.items() if files.get(p) != t) + deleted
    if not changed:
        raise EditFailed("The developer finished without changing anything")
    if tier == "threejs" and meta.get("kind") != "3d":
        store.update(project_id, kind="3d")
    version = await _commit(project_id, new_files, deleted, _clean_text(result.summary) or "Updated your website.", instruction, tier, changed)
    return _done(project_id, version)


async def change_image(project_id: str, target: str, new_subject: str = "", request: str = "") -> dict:
    """Swaps one photo: work out which one the user means (their words, the page layout, a click),
    fetch a new one that matches what they asked for, change only its path and alt text.
    No model writes code here, so the rest of the site can't change."""
    instruction = request or (f"Change the {target} photo" + (f" to {new_subject}" if new_subject else ""))
    async with _locks[project_id]:
        events.publish(project_id, {"type": "job_started", "kind": "image", "instruction": instruction, "tier": "photos"})
        files = store.read_files(project_id)
        meta = store.load_meta(project_id)
        selection = meta.get("selection")
        wish: dict = {}
        try:
            # A small model reads the user's sentence against the page's real layout
            # ("the image on the left", "the background", "make it brighter").
            slots, wish, question = await images.resolve(files, project_id, instruction, selection, meta.get("brief"))
        except (llm.LLMError, ValueError) as e:
            log.info("photo resolver unavailable, matching words instead: %s", e)
            choice = images.pick(files, target, selection)
            slots, question = choice.slots, choice.message
        if not slots:
            return _fail(project_id, instruction, question)

        old_alt = next((s.alt for s in slots if s.alt), "")
        subject = wish.get("query") or new_subject.strip() or old_alt or images.describe(slots[0])
        new_alt = wish.get("alt") or (new_subject.strip().capitalize() if new_subject.strip() else old_alt)
        slug = re.sub(r"[^a-z0-9]+", "-", subject.lower()).strip("-")[:24] or "photo"
        need = {
            "slot": slug,
            "query": " ".join(subject.split()[:7]),
            "fallback": " ".join(subject.split()[-2:]),
            "alt": new_alt,
            "avoid": [research.photo_key(slots[0].image)],
            "tone": wish.get("tone", "any"),
        }
        found = await research.find_images(project_id, [need])
        if not found:
            return _fail(project_id, instruction, f"I couldn't find a photo of {subject}. Try describing it another way")
        photo = found[0]
        _publish_research(project_id, None, found)
        new_files = images.replace(files, slots, photo["path"], new_alt if new_alt != old_alt else "")
        where = f" in {len(slots)} places" if len(slots) > 1 else ""
        summary = f"Swapped that photo{where} for {subject}."
        try:
            version = await _commit(project_id, new_files, [], summary, instruction, "photos")
        except EditFailed as e:
            return _fail(project_id, instruction, str(e))
        return _done(project_id, version)


async def undo(project_id: str) -> dict:
    async with _locks[project_id]:
        meta = store.undo(project_id)
        if meta is None:
            return {"ok": False, "message": "There is nothing to undo."}
        version = next(v for v in meta["versions"] if v["n"] == meta["current"])
        events.publish(project_id, {"type": "version", "current": meta["current"], "versions": meta["versions"], "undo": True})
        return {"ok": True, "message": f"Undone. You're back to: {version['summary']}", "version": meta["current"]}


async def restore(project_id: str, n: int) -> dict:
    async with _locks[project_id]:
        meta = store.restore(project_id, n)
        events.publish(project_id, {"type": "version", "current": meta["current"], "versions": meta["versions"]})
        return {"ok": True, "version": n}


async def ensure_preview(project_id: str, n: int) -> Path | None:
    """The built output of version n, building it from its snapshot if needed (v0, or after a restart)."""
    dest = store.preview_dir(project_id, n)
    if (dest / "index.html").is_file():
        return dest
    async with _build_locks[project_id]:
        if (dest / "index.html").is_file():
            return dest
        snap = store.project_dir(project_id) / "history" / str(n)
        if not snap.is_dir():
            return None
        files = {
            p.relative_to(snap).as_posix(): p.read_text(encoding="utf-8")
            for p in snap.rglob("*") if p.is_file() and p.suffix in store.TEXT_SUFFIXES and p.relative_to(snap).parts[0] != "public"
        }
        title, fonts = site_template.page_settings(store.load_meta(project_id))
        page_title, head_extra = seo.head(project_id, files)
        result = await builder.build(files, store.project_dir(project_id), snap / "public", page_title or title, fonts, head_extra=head_extra)
        if not result.ok:
            builder.discard(result)
            log.warning("preview build of v%d failed: %s", n, result.errors[:300])
            return None
        builder.promote(result, dest)
        return dest


_build_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def describe(project_id: str) -> str:
    meta = store.load_meta(project_id)
    files = store.read_files(project_id)
    brief = meta.get("brief") or {}
    lines = [f"Website: {brief.get('business') or 'untitled'}."]
    order = section_order(files.get("src/App.jsx", ""))
    if order:
        lines.append("Sections from top to bottom: " + ", ".join(order) + ".")
    if meta.get("selection"):
        lines.append(f"The user has selected: {meta['selection'].get('label', 'an element')}.")
    lines.append(f"There are {meta['current']} versions so far.")
    return " ".join(lines)


def section_order(app_jsx: str) -> list[str]:
    """Component names in the order App.jsx renders them."""
    body = app_jsx.split("return", 1)[-1]
    seen: list[str] = []
    for name in re.findall(r"<([A-Z][A-Za-z0-9]*)", body):
        if name not in seen and name != "Fragment":
            seen.append(name)
    return seen


# ---------------------------------------------------------------------------
# Build + commit
# ---------------------------------------------------------------------------

async def _commit(project_id: str, files: dict[str, str], deleted: list[str], summary: str, instruction: str, tier: str, changed: list[str] | None = None) -> dict:
    """Builds the candidate project; on success commits it as a new version with its preview."""
    meta = store.load_meta(project_id)
    title, fonts = site_template.page_settings(meta)
    page_title, head_extra = seo.head(project_id, files)
    seo.write_public(project_id)  # robots.txt, sitemap.xml, llms.txt and the blog ship with every build
    files = {**files, **site_template.fixed_files(title, fonts, head_extra, page_title)}
    events.publish(project_id, {"type": "tool", "name": "build", "status": "started"})
    result = await builder.build(files, store.project_dir(project_id), store.public_dir(project_id), page_title or title, fonts, head_extra=head_extra)
    if not result.ok:
        builder.discard(result)
        events.publish(project_id, {"type": "tool", "name": "build", "status": "failed", "message": _short_error(result.errors), "tier": tier})
        raise EditFailed(f"The build failed:\n{result.errors}")
    events.publish(project_id, {"type": "tool", "name": "build", "status": "done", "message": f"Built in {result.ms} ms"})
    if result.doctor:
        events.publish(project_id, {"type": "agent_note", "agent": "doctor", "summary": "Build doctor fixed: " + "; ".join(result.doctor)})
    if result.files:
        # The builder fixed the source itself (dropped an unknown class from @apply); keep that fix.
        if changed is not None:
            changed = sorted(set(changed) | {p for p in result.files if result.files[p] != files.get(p)})
        files = result.files
    changed_files = {p: t for p, t in files.items() if changed is None or p in changed or p in site_template.FIXED_FILES}
    version = store.commit(project_id, changed_files, summary, instruction, tier, deleted)
    if changed is not None:
        version["files"] = changed
        _record_files(project_id, version)
    builder.promote(result, store.preview_dir(project_id, version["n"]))
    return version


async def _repair(project_id: str, current: dict, files: dict, error: str, summary: str, description: str) -> dict:
    """One snr patch pass over a new project that doesn't build."""
    events.publish(project_id, {"type": "job_escalated", "tier": "repair", "reason": _short_error(error)})
    budget = FOCUS_MAX_TOKENS if _tight() else PATCH_MAX_TOKENS
    raw = await llm.complete(prompts.repair_system(), prompts.repair_user(_repair_files(files, error), error[:1500]), "snr", budget)
    fixed, deleted = patches.apply(files, patches.parse_patch(raw))
    return await _commit(project_id, fixed, _deleted(current, fixed), summary, description, "architect")


def _record_files(project_id: str, version: dict) -> None:
    meta = store.load_meta(project_id)
    for v in meta["versions"]:
        if v["n"] == version["n"]:
            v["files"] = version["files"]
    store.update(project_id, versions=meta["versions"])


def _deleted(before: dict, after: dict) -> list[str]:
    return [p for p in before if p not in after]


def _llm_files(files: dict[str, str]) -> dict[str, str]:
    return {p: t for p, t in files.items() if site_template.LLM_FILE_RE.match(p)}


def _context(files: dict[str, str], instruction: str, selection: dict | None, tier: str) -> dict[str, str]:
    """Only the files a change needs: the selected component, components the instruction
    names, index.css for style changes, site.js for content, App.jsx for structure."""
    own = _llm_files(files)
    if tier == "architect":
        return own
    text = f" {instruction.lower()} "
    comps = {Path(p).stem: p for p in own if p.startswith("src/components/")}
    picked: list[str] = []

    def pick(path: str | None) -> None:
        if path and path in own and path not in picked:
            picked.append(path)

    vox_id = (selection or {}).get("vox_id")
    if vox_id:
        pick(comps.get(vox_id))
    for name, path in comps.items():
        words = (name.lower(), re.sub(r"(?<!^)([A-Z])", r" \1", name).lower()) + SECTION_WORDS.get(name, ())
        if any(re.search(rf"\b{re.escape(w)}", text) for w in words):
            pick(path)
    if any(w in text for w in STYLE_WORDS):
        pick("src/index.css")
    structural = tier == "snr" or not any(p.startswith("src/components/") for p in picked)
    if structural:
        pick("src/App.jsx")
    if structural or any(w in text for w in CONTENT_WORDS):
        pick("src/data/site.js")
    return {p: own[p] for p in picked}


def _break_for_test(before: dict, after: dict) -> dict:
    """Test hook (VOX_TEST_BREAK_JNR=1): a jnr result that can't build, to show escalation."""
    for path, text in after.items():
        if path.endswith(".jsx") and before.get(path) != text:
            return {**after, path: text + "\nexport const broken = ;\n"}
    return {**after, "src/App.jsx": after["src/App.jsx"] + "\nexport const broken = ;\n"}


def _short_error(error: str) -> str:
    """First meaningful line of a build error, for logs and speech."""
    lines = [l.strip().lstrip("│┌└╵╷^≈ ").strip() for l in (error or "").splitlines()]
    lines = [l for l in lines if l and l != "Error:" and not l.startswith("tailwindcss v")]
    lines = [l for l in lines if l != "The build failed:"]
    return " ".join(lines[:2])[:240]


# ---------------------------------------------------------------------------
# Planning team
# ---------------------------------------------------------------------------

async def _plan_site(project_id: str, description: str, brief: dict | None = None) -> tuple[str, dict]:
    """Researcher (unless the brief was approved already), then the rest of the team in parallel.
    Returns (notes for the architect, brief)."""
    if brief is None:
        brief = await research.brief(_with_rules(project_id, description))
    events.publish(project_id, {"type": "job_stage", "tier": "team"})
    images, typography, (kw, copy, search) = await asyncio.gather(
        research.find_images(project_id, brief.get("images", [])),
        fontknight.pick(brief, description),
        _words(project_id, brief, description) if brief else _nothing3(),
    )
    brief["typography"] = typography
    if kw:
        brief["keywords"] = kw
    if search:
        brief["seo"] = search
    if copy:
        brief["copy"] = copy  # the split builder hands each section its own slice
    brief["images_found"] = [{k: img.get(k) for k in ("slot", "path", "alt")} for img in images]
    store.set_brief(project_id, brief)
    _publish_research(project_id, brief if brief.get("sections") else None, images)
    events.publish(project_id, {"type": "agent_note", "agent": "fontknight", "summary": fontknight.summary(typography), "fonts": typography})
    if copy:
        events.publish(project_id, {"type": "agent_note", "agent": "copywriter", "summary": copywriter.summary(copy)})
    notes = [steering.for_builders(store.load_meta(project_id)), research.notes_for_prompt(brief if brief.get("sections") else None, images), fontknight.notes_for_prompt(typography)]
    if copy:
        notes.append(copywriter.notes_for_prompt(copy))
    if search:
        notes.append(seo.notes_for_prompt(search))
    return "\n\n".join(n for n in notes if n), brief


async def _words(project_id: str, brief: dict, description: str) -> tuple[dict, dict, dict]:
    """keyword-agent first; then the copywriter and the seo-agent side by side, both working from its plan."""
    kw = await keywords.plan(brief, description)
    if kw:
        events.publish(project_id, {"type": "agent_note", "agent": "keywords", "summary": keywords.summary(kw)})
    copy, search = await asyncio.gather(
        copywriter.write(brief, description, kw),
        seo.optimize(brief, description, kw) if kw else _nothing(),
    )
    if search:
        events.publish(project_id, {"type": "agent_note", "agent": "seo", "summary": seo.summary(search)})
    return kw, copy, search


async def _nothing() -> dict:
    return {}


async def _nothing3() -> tuple[dict, dict, dict]:
    return {}, {}, {}


async def _review(project_id: str, files: dict[str, str], brief: dict) -> dict[str, str]:
    """design-critic: one patch pass over a new project. Fixes that don't apply are skipped;
    the caller falls back to the architect's files if the reviewed ones don't build."""
    if not config.DESIGN_CRITIC:
        return files
    events.publish(project_id, {"type": "job_stage", "tier": "critic"})
    try:
        budget = FOCUS_MAX_TOKENS if _tight() else PATCH_MAX_TOKENS
        raw = await llm.complete(prompts.critic_system(), prompts.critic_user(_review_files(files), "\n\n".join(n for n in (steering.for_builders(store.load_meta(project_id)), _brief_reminder(brief)) if n)), "critic", budget)
        ops = patches.parse_patch(raw)
    except (llm.LLMError, EditFailed) as e:
        events.publish(project_id, {"type": "agent_note", "agent": "critic", "summary": "Design critic signed off with no changes"})
        log.info("design critic made no changes: %s", e)
        return files
    reviewed, applied = files, 0
    for op in ops:
        for block in op.blocks or [None]:
            single = patches.Op(op.kind, op.path, [block] if block else [], op.content)
            try:
                reviewed, _ = patches.apply(reviewed, [single])
                applied += 1
            except EditFailed:
                continue  # one stale fix shouldn't throw away the others
    if not applied:
        events.publish(project_id, {"type": "agent_note", "agent": "critic", "summary": "Design critic signed off with no changes"})
        return files
    reviewed = {**reviewed, **_clean_files({p: t for p, t in reviewed.items() if files.get(p) != t})}
    note = f"Design critic made {applied} fix{'es' if applied != 1 else ''}"
    events.publish(project_id, {"type": "agent_note", "agent": "critic", "summary": note})
    return reviewed


def _publish_research(project_id: str, brief: dict | None, images: list[dict], planning: bool = False) -> None:
    parts = []
    if brief:
        sections = [s.get("id", "?") for s in brief.get("sections", []) if isinstance(s, dict)]
        parts.append(f"planned {len(sections)} sections ({', '.join(sections)})")
        if (brief.get("style") or {}).get("direction"):
            parts.append(f"art direction: {brief['style']['direction']}")
    if planning:
        # Photos are fetched when the site is built; at this point they're only search plans.
        needs = [i.get("query") for i in (brief or {}).get("images", []) if isinstance(i, dict) and i.get("query")]
        parts.append(f"planned {len(needs)} photo{'s' if len(needs) != 1 else ''}" + (f" ({'; '.join(needs[:4])})" if needs else ""))
    else:
        parts.append(f"found {len(images)} photo{'s' if len(images) != 1 else ''}")
    events.publish(project_id, {
        "type": "research_done",
        "summary": "Researcher " + ", ".join(parts),
        "palette": (brief or {}).get("palette"),
        "images": [{"path": i["path"], "alt": i["alt"]} for i in images],
    })


# ---------------------------------------------------------------------------
# Search optimisation for a site that already exists
# ---------------------------------------------------------------------------

async def optimize_seo(project_id: str) -> dict:
    """keyword-agent and seo-agent over the current site. The FAQ goes onto the page through a normal edit
    (answer engines and FAQ markup need it visible); otherwise the site is rebuilt so the new title, meta
    tags, JSON-LD, robots.txt, sitemap.xml and llms.txt take effect."""
    meta = store.load_meta(project_id)
    brief = dict(meta.get("brief") or {})
    if meta["current"] == 0 or not brief.get("business"):
        return {"ok": False, "message": "Build the website first, then I can optimise it for search."}
    instruction = "Search optimisation (SEO, AEO, GEO)"
    events.publish(project_id, {"type": "job_started", "kind": "seo", "instruction": instruction, "tier": "team"})
    context = {k: brief.get(k) for k in ("business", "industry", "audience", "location") if brief.get(k)}
    description = f"{brief['business']}: {json.dumps(context, ensure_ascii=False)}. Page today: {describe(project_id)}"
    kw = await keywords.plan(brief, description)
    if not kw:
        return _fail(project_id, instruction, "The keyword agent couldn't plan the keywords.")
    events.publish(project_id, {"type": "agent_note", "agent": "keywords", "summary": keywords.summary(kw)})
    plan_ = await seo.optimize(brief, description, kw)
    if not plan_:
        return _fail(project_id, instruction, "The SEO agent couldn't write the search details.")
    events.publish(project_id, {"type": "agent_note", "agent": "seo", "summary": seo.summary(plan_)})
    brief.update(keywords=kw, seo=plan_)
    store.set_brief(project_id, brief)

    files = store.read_files(project_id)
    if not seo.visible_faq(plan_, files):
        qa = " | ".join(f'Q: "{f["q"]}" A: "{f["a"]}"' for f in plan_["faq"])
        result = await edit(project_id, f"Add a FAQ section just before the contact section (or the footer), with exactly these questions and answers, stored in site.js: {qa}")
        if result["ok"]:
            return {**result, "message": f'Optimised for search: the title is now "{plan_["title"]}", and I added a FAQ section that answer engines can quote.'}
    async with _locks[project_id]:
        try:
            version = await _commit(project_id, files, [], f'Optimised for search: "{plan_["title"]}"', instruction, "jnr")
        except (EditFailed, builder.BuildToolsMissing) as e:
            return _fail(project_id, instruction, str(e))
    return {**_done(project_id, version), "message": f'Optimised for search: the title is now "{plan_["title"]}", with meta tags, schema markup and an llms.txt for AI search.'}


def _brief_card(brief: dict) -> dict:
    return {
        "business": brief.get("business"),
        "style": (brief.get("style") or {}).get("direction"),
        "sections": [s.get("id") for s in brief.get("sections", []) if isinstance(s, dict)],
        "palette": brief.get("palette"),
    }


def _with_rules(project_id: str, description: str) -> str:
    rules = steering.for_builders(store.load_meta(project_id))
    return f"{description}\n\n{rules}" if rules else description


def _brief_reminder(brief: dict | None) -> str:
    """Keeps palette, type and icons consistent when an edit adds new content."""
    if not brief:
        return ""
    keep = {k: brief[k] for k in ("palette", "fonts", "tone", "style") if k in brief}
    text = "Design brief to stay consistent with:\n" + json.dumps(keep)
    if brief.get("typography"):
        text += "\n\n" + fontknight.notes_for_prompt(brief["typography"])
    return text


def _done(project_id: str, version: dict) -> dict:
    meta = store.load_meta(project_id)
    events.publish(project_id, {"type": "job_done", "version": version, "current": meta["current"], "versions": meta["versions"]})
    return {"ok": True, "message": version["summary"], "version": version["n"], "tier": version["tier"]}


def _fail(project_id: str, instruction: str, reason: str) -> dict:
    reason = _short_error(reason) or reason
    log.warning("job failed for %s: %s", project_id, reason)
    events.publish(project_id, {"type": "job_failed", "instruction": instruction, "reason": reason})
    return {"ok": False, "message": f"Sorry, that change didn't work: {reason}"}


def _clean_text(text: str) -> str:
    text = EMOJI_RE.sub("", text)
    # Spaced em dashes read as a pause, so they become " - "; en dashes in ranges become plain hyphens.
    return DASH_RE.sub(lambda m: " - " if m.group(0).strip() != m.group(0) else "-", text)


def _clean_files(files: dict[str, str]) -> dict[str, str]:
    return {p: _clean_text(t) for p, t in files.items()}
