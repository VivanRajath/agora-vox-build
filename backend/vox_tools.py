"""Vox's tools: one registry used by the /llm endpoint (voice) and the typed fallback.

Each tool has a JSON schema the conversation model sees, a short filler line Vox
says while it runs, and an async handler returning {status, message}.

The track flow: plan_site -> (user approves or changes) -> build_site ->
edit_site / undo_change ... -> publish_site (needs_approval) -> user says yes ->
publish_site(confirmed) -> publication_status -> live URL.
"""
import contextvars
import logging
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from . import auth, events, github, jobs, local_site, publish, steering, store, users
from .editor import blog, engine, scroll

log = logging.getLogger("vox-build.tools")

Handler = Callable[[str, dict], Awaitable[dict]]

# What the user said this turn (set by the voice endpoint), so tools can check the model's reading of it.
turn_text: contextvars.ContextVar[str] = contextvars.ContextVar("turn_text", default="")
APPROVAL_TTL = 15 * 60


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Handler
    filler: str = "One moment."

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


TOOLS: dict[str, Tool] = {}


def tool(name: str, description: str, properties: dict | None = None, required: list[str] | None = None, filler: str = "One moment."):
    def register(fn: Handler) -> Handler:
        schema = {"type": "object", "properties": properties or {}, "required": required or []}
        TOOLS[name] = Tool(name, description, schema, fn, filler)
        return fn
    return register


# How a new site gets made. "oneshot": one request, the researcher fills in the rest and the team
# builds straight away. "business": Vox interviews the owner, the answers become a report, the
# researcher plans from it and the user approves the plan before the build.
MODES = ("business", "oneshot")
DEFAULT_MODE = "business"

# Tools the model shouldn't see in a given situation, so it can't take the other mode's path.
_HIDDEN = {
    ("blank", "oneshot"): {"plan_site", "build_site", "submit_brief", "revise_plan", "edit_site", "change_image", "undo_change", "publish_site", "publication_status", "scroll_to", "write_blog", "optimize_seo"},
    ("blank", "business"): {"plan_site", "create_site", "edit_site", "change_image", "undo_change", "publish_site", "publication_status", "scroll_to", "write_blog", "optimize_seo"},
    ("built", "oneshot"): {"create_site", "submit_brief", "revise_plan", "set_mode"},
    ("built", "business"): {"create_site", "submit_brief", "revise_plan", "set_mode"},
}


def mode(meta: dict) -> str:
    return meta.get("mode") if meta.get("mode") in MODES else DEFAULT_MODE


def specs(project_id: str | None = None) -> list[dict]:
    if not project_id:
        return [t.spec() for t in TOOLS.values()]
    meta = store.load_meta(project_id)
    hidden = _HIDDEN[("blank" if meta["current"] == 0 else "built", mode(meta))]
    return [t.spec() for t in TOOLS.values() if t.name not in hidden]


async def run(project_id: str, name: str, args: dict | None = None) -> dict:
    """Runs one tool and reports it on the project's event stream."""
    args = args or {}
    entry = TOOLS.get(name)
    if not entry:
        return {"status": "failed", "message": f"There is no tool called {name}."}
    events.publish(project_id, {"type": "tool", "name": name, "status": "started", "args": _short(args)})
    try:
        result = await entry.handler(project_id, args)
    except Exception as e:  # a tool crash must never leave the call silent
        log.exception("tool %s failed", name)
        result = {"status": "failed", "message": f"Something went wrong: {e}"}
    events.publish(project_id, {"type": "tool", "name": name, "status": result.get("status"), "message": result.get("message", "")})
    return result


def _short(args: dict) -> dict:
    return {k: (v[:160] if isinstance(v, str) else v) for k, v in args.items()}


# ---------------------------------------------------------------------------
# Plan and build
# ---------------------------------------------------------------------------

@tool(
    "plan_site",
    "Plan a new website before building it: the researcher returns business type, style, sections and palette. "
    "Always the first step for a new site. Read the plan to the user and ask whether to build it or change anything.",
    {"description": {"type": "string", "description": "One rich paragraph in English: business name, what it does, city, audience, style, colours, sections the user mentioned."}},
    ["description"],
    filler="Great, let me plan that.",
)
async def plan_site(project_id: str, args: dict) -> dict:
    description = str(args.get("description", "")).strip()
    if not description:
        return {"status": "failed", "message": "I need a short description of the business first."}
    result = await jobs.answer_voice(project_id, engine.plan(project_id, description))
    if result["status"] == "done":
        result = {"status": "needs_approval", "message": result["message"] + " Shall I build it, or change anything?"}
    return result


@tool(
    "build_site",
    "Build the website from the plan the user approved. Pass the user's requested changes to the plan, if any.",
    {"changes": {"type": "string", "description": "Changes to the plan in English (e.g. 'add a section for custom birthday cakes'), or empty."}},
    filler="Building it now. The whole team is on it.",
)
async def build_site(project_id: str, args: dict) -> dict:
    draft = store.load_meta(project_id).get("draft")
    if not draft:
        return {"status": "failed", "message": "There's no approved plan yet. Describe the business and I'll plan it first."}
    changes = str(args.get("changes") or "").strip()
    if changes:
        # Added to the approved plan (no re-planning, so the colours and sections the user heard stay).
        await engine.revise(project_id, changes)
        draft = store.load_meta(project_id)["draft"]
    coro = engine.generate(project_id, engine.described(draft), brief=draft["brief"])
    return await jobs.answer_voice(project_id, coro)


@tool(
    "revise_plan",
    "Business mode: the user wants a change to the plan you just read out (more photos of X, another section, a colour). "
    "Adds the change to that plan and keeps everything else. Read the result out and ask whether to build.",
    {"change": {"type": "string", "description": "The change, in English, in the user's terms (e.g. 'use photos of Indian breads like naan and paratha')."}},
    ["change"],
    filler="Sure, adding that to the plan.",
)
async def revise_plan(project_id: str, args: dict) -> dict:
    change = str(args.get("change") or "").strip()
    if not change:
        return {"status": "failed", "message": "What would you like to change in the plan?"}
    result = await engine.revise(project_id, change)
    if not result["ok"]:
        return {"status": "failed", "message": result["message"]}
    return {"status": "needs_approval", "message": result["message"] + " Shall I build it?"}


# ---------------------------------------------------------------------------
# Modes: one-shot and business interview
# ---------------------------------------------------------------------------

@tool(
    "create_site",
    "One-shot mode: build a whole new website from the user's single request. The researcher works out the rest "
    "(palette, typography, sections, photos), so don't ask follow-up questions. Speech recognition makes mistakes, so "
    "the first call only checks back what you heard; after the user says yes, call it again with confirmed: true.",
    {
        "description": {
            "type": "string",
            "description": "The user's request expanded into one rich English paragraph: what the site is for, the theme in "
                           "detail (mood, colours, imagery, type feel), fitting sections, and every name, place or detail they gave.",
        },
        "heard": {"type": "string", "description": "What the user asked for, in under 15 plain words, to read back to them."},
        "confirmed": {"type": "boolean", "description": "true only after the user said yes to the check-back."},
    },
    ["description", "heard"],
    filler="Got it.",
)
async def create_site(project_id: str, args: dict) -> dict:
    meta = store.load_meta(project_id)
    if meta["current"] > 0:
        return {"status": "failed", "message": "This project already has a site. Tell me what to change, or start a new project."}
    if (events.job(project_id) or {}).get("state") == "working":
        return {"status": "in_progress", "message": "I'm already building it. It will appear on screen shortly."}
    pending = meta.get("oneshot_pending") or {}
    fresh = bool(pending.get("description")) and time.time() - pending.get("ts", 0) < APPROVAL_TTL
    description = str(args.get("description") or "").strip() or (pending.get("description", "") if fresh else "")
    if not description:
        return {"status": "failed", "message": "Tell me what the website is for, in one sentence."}
    # Spoken requests get misheard ("Aranj's doomsday" for "Avengers Doomsday"), so a voice request is read
    # back first. Typed requests (no turn_text) build straight away.
    spoken = bool(turn_text.get())
    ask_first = steering.get(meta)["ask_first"]
    if spoken and ask_first and not (args.get("confirmed") is True and fresh):
        heard = str(args.get("heard") or "").strip() or description[:120]
        store.update(project_id, oneshot_pending={"description": description, "heard": heard, "ts": time.time()})
        events.publish(project_id, {"type": "plan", "spoken": f"I heard: {heard}"})
        return {
            "status": "needs_approval",
            "message": f"Just to check, you want {heard}. Shall I build it?",
            "note": "When the user agrees, in any language, call create_site with confirmed: true. Don't ask again.",
        }
    if spoken and ask_first:
        description = pending["description"]
    store.update(project_id, draft=None, oneshot_pending=None)
    return await jobs.answer_voice(project_id, engine.generate(project_id, description))


BRIEF_FIELDS = {
    "business_name": "Name of the business.",
    "what_it_does": "What the business does or sells.",
    "target_audience": "Who the customers are (age, type, why they come).",
    "goal": "What visitors should do on the site: book, buy, call, visit, enquire...",
    "theme": "Look and feel or theme, in the user's words (e.g. 'warm and rustic', 'Spider-Man style comic look').",
    "colours": "Colours the user wants, if any.",
    "must_haves": "Sections or features they asked for (menu, prices, gallery, booking form, reviews...).",
    "tone": "How the words should sound (friendly, premium, playful...).",
    "location": "City or area.",
    "contact": "Phone, email, address or opening hours they gave.",
    "notes": "Anything else they said that matters.",
}
BRIEF_REQUIRED = ["business_name", "what_it_does", "target_audience", "goal", "theme"]


def brief_report(fields: dict) -> str:
    """The interview as a detailed report: the researcher plans the site from it."""
    labels = {
        "business_name": "Business", "what_it_does": "What it does", "target_audience": "Target customers",
        "goal": "Main goal of the site", "theme": "Theme and feel", "colours": "Colours", "must_haves": "Must-have sections",
        "tone": "Tone of voice", "location": "Location", "contact": "Contact details", "notes": "Other notes",
    }
    lines = ["Business brief from a voice interview with the owner. Build the website around it."]
    lines += [f"- {labels[k]}: {fields[k]}" for k in BRIEF_FIELDS if fields.get(k)]
    return "\n".join(lines)


@tool(
    "submit_brief",
    "Business mode: after interviewing the owner, send everything you learned. The researcher turns it into a site "
    "plan; read the plan out and ask whether to build it or change anything.",
    {k: {"type": "string", "description": v} for k, v in BRIEF_FIELDS.items()},
    BRIEF_REQUIRED,
    filler="",
)
async def submit_brief(project_id: str, args: dict) -> dict:
    fields = {k: str(args.get(k) or "").strip() for k in BRIEF_FIELDS}
    # Placeholders the model fills in before the user has answered ("?", "unknown", "-") don't count.
    fields = {
        k: v for k, v in fields.items()
        if v.strip("?-. ").strip() and v.strip("?-. ").lower() not in ("none", "n/a", "na", "unknown", "not given", "not specified", "tbd")
    }
    missing = [k.replace("_", " ") for k in BRIEF_REQUIRED if not fields.get(k)]
    if missing:
        return {"status": "failed", "message": f"I still need: {', '.join(missing)}. Ask the user about that next."}
    store.update(project_id, interview=fields)
    events.publish(project_id, {"type": "report", "fields": fields})
    planned = await plan_site(project_id, {"description": brief_report(fields)})
    if planned["status"] == "needs_approval" and not steering.get(store.load_meta(project_id))["ask_first"]:
        # The user turned "ask before building" off: plan, then build straight away.
        return await build_site(project_id, {})
    return planned


@tool(
    "set_mode",
    "Switch how a new site is made: 'oneshot' builds straight away from one request; 'business' interviews the owner first.",
    {"mode": {"type": "string", "enum": list(MODES)}},
    ["mode"],
    filler="Switching.",
)
async def set_mode(project_id: str, args: dict) -> dict:
    new = str(args.get("mode", "")).strip().lower().replace("-", "").replace(" ", "")
    if new not in MODES:
        return {"status": "failed", "message": "The modes are one-shot and business."}
    store.update(project_id, mode=new)
    events.publish(project_id, {"type": "mode", "mode": new})
    if new == "oneshot":
        return {"status": "done", "message": "One-shot mode: describe the website in one go and I'll build it straight away."}
    return {"status": "done", "message": "Business mode: I'll ask you a few questions about your business first."}


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------

@tool(
    "edit_site",
    "Change the existing website. Write one self-contained English instruction. Keep the word 'this' if the user pointed at an element on screen.",
    {"instruction": {"type": "string", "description": "The change, in clear English."}},
    ["instruction"],
    filler="On it.",
)
async def edit_site(project_id: str, args: dict) -> dict:
    instruction = str(args.get("instruction", "")).strip()
    if not instruction:
        return {"status": "failed", "message": "What would you like me to change?"}
    if store.load_meta(project_id)["current"] == 0:
        return {"status": "failed", "message": "The page is still blank. Use plan_site to plan the website first."}
    return await jobs.answer_voice(project_id, engine.edit(project_id, instruction))


@tool(
    "change_image",
    "Swap ONE photo on the site for a new one, without touching anything else. Use it for any request to change, "
    "replace or swap an image, photo or picture ('change the lion image', 'use a Spider-Man picture here', 'another photo').",
    {
        "target": {"type": "string", "description": "Which photo, copied from the user's own words. Use 'this' ONLY if the user said this, that or here."},
        "new_subject": {"type": "string", "description": "What the new photo should show, 2-5 English words taken from what the user asked for. Empty if they didn't say what it should show."},
    },
    ["target"],
    filler="Finding a new photo for that.",
)
async def change_image(project_id: str, args: dict) -> dict:
    target = str(args.get("target") or "this").strip()
    said = turn_text.get()
    # Small models answer "this" whenever something is selected; the user's words decide.
    if said and re.fullmatch(r"(this|that|here)( (one|image|photo|picture))?", target.lower()) and not re.search(r"\b(this|that|here|these|those)\b", said.lower()):
        target = said
    if store.load_meta(project_id)["current"] == 0:
        return {"status": "failed", "message": "There's no site yet. Let's build it first."}
    request = said or str(args.get("request") or "")
    return await jobs.answer_voice(project_id, engine.change_image(project_id, target, str(args.get("new_subject") or "").strip(), request))


# ---------------------------------------------------------------------------
# Search: keyword-agent, seo-agent (SEO, AEO, GEO) and blog-writer
# ---------------------------------------------------------------------------

BLOG_LINK = (
    'Add a "Blog" link to the header navigation and to the footer that opens the blog. Use a plain relative link, '
    'exactly href="blog/" (no leading slash, no #, no target). Keep everything else the same.'
)


async def _blog_job(project_id: str, topic: str) -> dict:
    result = await blog.write(project_id, topic)
    if result["ok"] and not blog.has_blog_link(store.read_files(project_id)):
        await engine.edit(project_id, BLOG_LINK)  # the first post: link the blog from the site
    return result


@tool(
    "write_blog",
    "Write a search-optimised blog post for the website and publish it on the site's blog (/blog/). Use it for "
    "'write a blog', 'add a blog post about...', 'write an article'. With no topic, the keyword agent's next topic is used.",
    {"topic": {"type": "string", "description": "The post's topic or title in English, from the user's words. Empty to pick one."}},
    filler="I'll write that post. It takes about half a minute.",
)
async def write_blog(project_id: str, args: dict) -> dict:
    if store.load_meta(project_id)["current"] == 0:
        return {"status": "failed", "message": "There's no site yet. Let's build it first, then I can write blog posts."}
    return await jobs.answer_voice(project_id, _blog_job(project_id, str(args.get("topic") or "").strip()))


@tool(
    "optimize_seo",
    "Optimise the existing website for search: Google (SEO), answer engines and voice assistants (AEO, a FAQ with direct "
    "answers) and AI search like ChatGPT and Perplexity (GEO). Runs the keyword agent and the SEO agent, then updates the "
    "page title, meta tags, schema markup, robots.txt, sitemap and llms.txt. Use it for 'improve my SEO', 'help me rank', "
    "'show up on Google / in ChatGPT'.",
    filler="Let me get the keyword and SEO agents on it.",
)
async def optimize_seo(project_id: str, args: dict) -> dict:
    if store.load_meta(project_id)["current"] == 0:
        return {"status": "failed", "message": "There's no site yet. New sites get search optimisation as they're built."}
    return await jobs.answer_voice(project_id, engine.optimize_seo(project_id))


@tool(
    "steer",
    "ONLY for a standing instruction that should hold for the rest of the session: 'from now on...', 'always...', "
    "'never...', 'stop asking me', 'forget the dark theme rule'. Not for one-off requests or questions (a name idea, "
    "one change): answer or use the other tools for those. Saves or removes the rule; every agent follows it.",
    {
        "action": {"type": "string", "enum": ["add_rule", "remove_rule", "ask_first_on", "ask_first_off", "suggestions_on",
                                               "suggestions_off", "short_replies", "detailed_replies"]},
        "rule": {"type": "string", "description": "For add_rule / remove_rule: the rule in short English ('Always use a dark theme')."},
    },
    ["action"],
    filler="Noted.",
)
async def steer(project_id: str, args: dict) -> dict:
    action, rule = str(args.get("action") or ""), str(args.get("rule") or "").strip()
    meta = store.load_meta(project_id)
    s = steering.get(meta)
    if action == "add_rule":
        if not rule:
            return {"status": "failed", "message": "What should the rule be?"}
        steering.add_rule(project_id, rule)
        return {"status": "done", "message": f"Got it. From now on: {rule}. Every agent will follow that."}
    if action == "remove_rule":
        _, removed = steering.remove_rule(project_id, rule)
        return {"status": "done" if removed else "failed", "message": "Removed that rule." if removed else "I couldn't find that rule."}
    switches = {
        "ask_first_on": ("ask_first", True, "I'll check with you before building."),
        "ask_first_off": ("ask_first", False, "Okay, I'll just do it without asking first. Publishing still needs your yes."),
        "suggestions_on": ("suggestions", True, "I'll offer ideas when they help."),
        "suggestions_off": ("suggestions", False, "Okay, no suggestions. I'll do exactly what you say."),
        "short_replies": ("short", True, "Short replies from now on."),
        "detailed_replies": ("short", False, "I'll give a bit more detail."),
    }
    if action not in switches:
        return {"status": "failed", "message": "I didn't understand that instruction."}
    key, value, message = switches[action]
    s[key] = value
    steering.save(project_id, s)
    return {"status": "done", "message": message}


@tool("stop_work", "Stop the build or change that is running right now ('stop', 'cancel that', 'wait, don't').", filler="Stopping.")
async def stop_work(project_id: str, args: dict) -> dict:
    if jobs.stop(project_id):
        return {"status": "done", "message": "Stopped. Nothing was changed. What would you like instead?"}
    return {"status": "done", "message": "Nothing is running right now."}


@tool("undo_change", "Undo the last change to the website.", filler="Undoing that.")
async def undo_change(project_id: str, args: dict) -> dict:
    result = await engine.undo(project_id)
    return {"status": "done" if result["ok"] else "failed", "message": result["message"]}


@tool("describe_site", "Describe what is on the website now: name, sections in order, the selected element.", filler="Let me look.")
async def describe_site(project_id: str, args: dict) -> dict:
    return {"status": "done", "message": engine.describe(project_id)}


@tool(
    "scroll_to",
    "Scroll the website preview to a section, so the user can see it. Use it for 'go to', 'scroll to', 'show me', 'take me to' a part of the page, and for 'next section', 'scroll down', 'go back up', 'top', 'bottom'.",
    {"section": {"type": "string", "description": "The section in the user's words, in English: 'menu', 'contact', 'reviews', 'the bread part'; or next, previous, top, bottom"}},
    ["section"],
    filler="",
)
async def scroll_to(project_id: str, args: dict) -> dict:
    target = (args.get("section") or "").strip()
    direction = scroll.move(target)
    if direction:
        events.publish(project_id, {"type": "scroll_section", "direction": direction})
        return {"status": "done", "message": {"top": "Back at the top.", "bottom": "At the bottom of the page.", "next": "Here's the next section.", "previous": "Here's the section above."}[direction]}
    found = scroll.sections(store.read_files(project_id))
    sec = scroll.match(target, found)
    if not sec:
        names = ", ".join(scroll._split(s["name"]) for s in found) or "none yet"
        return {"status": "failed", "message": f"I couldn't find a section like '{target}'. The sections are: {names}. Ask which one they mean."}
    events.publish(project_id, {"type": "scroll_section", "vox_id": sec["name"], "id": sec["id"]})
    return {"status": "done", "message": f"Showing the {scroll._split(sec['name'])} section."}


STAGE_SPEECH = {
    "research": "the researcher is planning the design",
    "team": "Font Knight is choosing fonts, the copywriter is writing and the researcher is finding photos",
    "architect": "the architect is building the site",
    "critic": "the design critic is polishing it",
    "repair": "the senior developer is fixing a build error",
    "jnr": "the developer is making the change",
    "snr": "the senior developer is making the change",
}


@tool("check_progress", "How the latest background plan, build or edit is going. Call it when a tool said in_progress, or the user asks if it's done.", filler="Let me check.")
async def check_progress(project_id: str, args: dict) -> dict:
    job = events.job(project_id)
    if not job:
        return {"status": "idle", "message": "Nothing is being built right now."}
    if job["state"] == "working":
        stage = STAGE_SPEECH.get(job.get("stage"), "it is still working")
        return {"status": "in_progress", "message": f"Still working: {stage}. It should be ready in a few seconds."}
    if job["state"] == "failed":
        return {"status": "failed", "message": f"The last job didn't work: {job.get('reason', 'unknown error')}"}
    if job["state"] == "planned":
        return {"status": "needs_approval", "message": f"The plan is ready. {job.get('summary', '')} Shall I build it, or change anything?"}
    return {"status": "done", "message": f"Finished. {job.get('summary', '')}"}


# ---------------------------------------------------------------------------
# Publish (human in the loop, enforced here)
# ---------------------------------------------------------------------------

def _owner_token(project_id: str) -> str:
    return users.github_token(users.get(store.load_meta(project_id).get("owner")))


def _ours(meta: dict, full: str) -> bool:
    """A repo this project already published or pushed to may be updated."""
    known = {(meta.get("published") or {}).get("repo"), (meta.get("github") or {}).get("repo")}
    return full.lower() in {k.lower() for k in known if k}


@tool(
    "publish_site",
    "Put the website online on GitHub Pages. Call it first WITHOUT confirmed to get what will happen, read that to the user "
    "and ask. Only after the user clearly says yes, call it again with confirmed: true and the same repo_name.",
    {
        "repo_name": {"type": "string", "description": "GitHub repository name (lowercase, hyphens), e.g. sweet-crumbs. Optional the first time."},
        "confirmed": {"type": "boolean", "description": "true only if the user explicitly said yes to the summary you just read out."},
    },
    ["confirmed"],
    filler="Let me get that ready.",
)
async def publish_site(project_id: str, args: dict) -> dict:
    meta = store.load_meta(project_id)
    if meta["current"] == 0:
        return {"status": "failed", "message": "There's nothing to publish yet. Let's build the site first."}
    token = _owner_token(project_id)
    if not token:
        # No GitHub: put it online on this server at /<website-name>/, after the user's yes.
        return await _publish_local(project_id, args)
    if (meta.get("publish") or {}).get("state") in ("pushing", "deploying", "checking"):
        return {"status": "in_progress", "message": "It's already being published. Ask me for the publication status."}

    published = meta.get("published") or {}
    default = published.get("repo", "").split("/")[-1] or publish.repo_slug((meta.get("brief") or {}).get("business", ""))
    name = publish.repo_slug(str(args.get("repo_name") or "")) if args.get("repo_name") else default
    if not publish.valid_repo_name(name):
        return {"status": "failed", "message": "That repository name won't work. Try letters, numbers and hyphens."}
    owner = await github.login(token)
    full = f"{owner}/{name}"

    if not _ours(meta, full) and await github.repo_exists(token, owner, name):
        city = ((meta.get("brief") or {}).get("location") or "")
        options = await publish.suggestions(token, owner, name, city)
        store.update(project_id, publish_approval=None)
        events.publish(project_id, {"type": "approval", "action": "publish", "state": "name_taken", "repo": full, "options": options})
        return {
            "status": "name_taken",
            "message": f"You already have a repository called {name}. I could use {' or '.join(options) or 'another name'}. Which one?",
            "options": options,
        }

    url = f"https://{owner.lower()}.github.io/{name}/"
    approval = meta.get("publish_approval") or {}
    approved = args.get("confirmed") is True and approval.get("repo") == full and time.time() - approval.get("ts", 0) < APPROVAL_TTL
    if not approved:
        # First call (or a confirmation that doesn't match what the user was told): ask.
        store.update(project_id, publish_approval={"repo": full, "ts": time.time()})
        if _ours(meta, full) and published:
            summary = f"I'll update your live site at {url} with the latest version."
        else:
            summary = f"I'll create a public GitHub repository called {name} under your account {owner}, and put the site live at {url}."
        events.publish(project_id, {"type": "approval", "action": "publish", "state": "needs_approval", "repo": full, "url": url, "message": summary})
        return {"status": "needs_approval", "message": summary + " Shall I go ahead?", "repo_name": name}

    store.update(project_id, publish_approval=None)
    events.publish(project_id, {"type": "approval", "action": "publish", "state": "approved", "repo": full})
    jobs.run(project_id, publish.run(project_id, token, owner, name))
    return {"status": "in_progress", "message": f"Publishing now. GitHub usually takes under a minute; I'll tell you when {url} is live."}


async def _publish_local(project_id: str, args: dict) -> dict:
    slug = local_site.slug_for(project_id)
    url = f"{local_site.BASE_URL}/{slug}/"
    approval = store.load_meta(project_id).get("publish_approval") or {}
    approved = args.get("confirmed") is True and approval.get("repo") == f"local/{slug}" and time.time() - approval.get("ts", 0) < APPROVAL_TTL
    if not approved:
        store.update(project_id, publish_approval={"repo": f"local/{slug}", "ts": time.time()})
        summary = f"I'll put the current version online at {url}."
        events.publish(project_id, {"type": "approval", "action": "publish", "state": "needs_approval", "repo": f"local/{slug}", "url": url, "message": summary})
        return {"status": "needs_approval", "message": summary + " Shall I go ahead?", "repo_name": slug}
    store.update(project_id, publish_approval=None)
    built = await engine.ensure_preview(project_id, store.load_meta(project_id)["current"])
    if built is None:
        return {"status": "failed", "message": "This version couldn't be built, so I can't put it online."}
    site = local_site.publish(None, project_id, built)
    return {"status": "done", "message": f"It's online at {site['url']}. The link is on screen."}


@tool("publication_status", "Whether the site is live yet after publish_site, and its address.", filler="Checking.")
async def publication_status(project_id: str, args: dict) -> dict:
    meta = store.load_meta(project_id)
    state = meta.get("publish") or {}
    published = meta.get("published") or {}
    if state.get("state") in publish.STATE_SPEECH:
        return {"status": "in_progress", "message": f"Not yet: {publish.STATE_SPEECH[state['state']]}."}
    if state.get("state") == "failed":
        return {"status": "failed", "message": f"Publishing didn't work: {state.get('reason', 'unknown error')}"}
    if published.get("url"):
        stale = published.get("version") != meta["current"]
        note = " It shows an older version; say republish to update it." if stale else ""
        return {"status": "done", "message": f"Your site is live at {published['url']}.{note}", "url": published["url"]}
    return {"status": "idle", "message": "The site isn't published yet."}


# ---------------------------------------------------------------------------
# Typed fallback
# ---------------------------------------------------------------------------

UNDO_WORDS = ("undo", "undo that", "go back")
GO_AHEAD = ("build it", "go ahead", "yes", "yes build it", "looks good", "build", "build the site", "approve", "ok build it")
PUBLISH_WORDS = ("publish", "put it online", "go live", "republish", "publish it", "deploy")


def typed_tool(project_id: str, text: str) -> tuple[str, dict]:
    """Maps a typed command straight to a tool, without the conversation model."""
    words = text.lower().strip(" .!")
    meta = store.load_meta(project_id)
    if words in UNDO_WORDS:
        return "undo_change", {}
    if words in PUBLISH_WORDS:
        return "publish_site", {"confirmed": False}
    if meta.get("oneshot_pending") and meta["current"] == 0 and words in GO_AHEAD:
        return "create_site", {"description": meta["oneshot_pending"]["description"], "heard": "", "confirmed": True}
    if meta.get("draft"):
        if words in GO_AHEAD:
            return "build_site", {}
        return "revise_plan", {"change": text}
    swap = re.match(r"(change|replace|swap|use)\b.*?\b(image|photo|picture|pic)s?\b(?:\s+(?:to|with|for)\s+(?:a|an)?\s*(?P<subject>.+))?", words)
    if meta["current"] > 0 and swap:
        target = re.sub(r"^(change|replace|swap|use)\s+|\s*\b(to|with|for)\b.*$", "", words) or "this"
        return "change_image", {"target": target, "new_subject": (swap.group("subject") or "").strip(), "request": text}
    post = re.match(r"(?:please\s+)?(?:write|add|create|make)\s+(?:a\s+|an\s+|another\s+|one\s+more\s+)?(?:new\s+)?(?:blog(?:\s+post)?|article|post)\b(?:\s+(?:about|on|for|called|titled)\s+(?P<topic>.+))?$", words)
    if meta["current"] > 0 and post:
        return "write_blog", {"topic": (post.group("topic") or "").strip()}
    if meta["current"] > 0 and re.search(r"\b(seo|aeo|geo|search engine|rank(ing)? (on|in|higher)|show up (on|in) (google|chatgpt|ai))\b", words):
        return "optimize_seo", {}
    go = re.match(r"(?:please\s+)?(?:scroll(?:\s+(?:down|up|back))?|go(?:\s+back)?|jump|take me)\s+to\s+(?P<target>.+)$", words)
    if meta["current"] > 0 and (go or words in {"scroll down", "scroll up", "next section", "previous section", "go back up"}):
        return "scroll_to", {"section": go.group("target") if go else words}
    if meta["current"] == 0:
        # Typing is already "one request", so one-shot builds it; business plans it for approval.
        if mode(meta) == "oneshot":
            return "create_site", {"description": text, "heard": text}
        return "plan_site", {"description": text}
    return "edit_site", {"instruction": text}
