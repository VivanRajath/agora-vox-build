"""keyword-agent: the search terms a new site is built around, before any copy is written.

The copywriter works the keywords into the page, the SEO agent writes the title, meta description
and FAQ from them, and the blog writer picks its topics from them. The plan is kept in the brief
(brief["keywords"]) so later blog posts and SEO passes use the same terms.
"""
import json
import logging

from .. import llm
from . import prompts
from .research import parse_json

log = logging.getLogger("vox-build.keywords")

KEYWORDS_SHAPE = """{
  "primary": "the one search phrase the home page should rank for, 2-5 words",
  "secondary": ["4-6 related phrases"],
  "long_tail": ["4-6 longer phrases with clear intent: buy, book, visit, compare"],
  "local": ["2-4 phrases with the city or neighbourhood; empty if the business isn't local"],
  "questions": ["5-7 questions customers ask search engines and AI assistants, phrased as they'd say them"],
  "blog_topics": ["4-5 blog post titles that answer real questions and lead back to the business"],
  "intent": "one sentence: what searchers want and what should make them choose this business"
}"""

LIST_KEYS = ("secondary", "long_tail", "local", "questions", "blog_topics")


def _clean(data: dict) -> dict:
    out = {"primary": str(data.get("primary") or "").strip(), "intent": str(data.get("intent") or "").strip()}
    for key in LIST_KEYS:
        items = data.get(key) if isinstance(data.get(key), list) else []
        out[key] = [str(i).strip() for i in items if str(i).strip()][:8]
    return out


async def plan(brief: dict, description: str) -> dict:
    """The keyword plan, or {} if the model fails (the site still gets built without it)."""
    system = f"{prompts.soul('keywords')}\n\nReturn ONLY a JSON object with this shape:\n{KEYWORDS_SHAPE}"
    context = {k: brief.get(k) for k in ("business", "industry", "audience", "tone", "location", "sections") if brief.get(k)}
    try:
        raw = await llm.complete(system, f"Website: {description}\nBrief: {json.dumps(context, ensure_ascii=False)}", "keywords", 2000, json_mode=True)
        data = _clean(parse_json(raw))
    except (llm.LLMError, ValueError) as e:
        log.warning("keyword agent failed: %s", e)
        return {}
    return data if data["primary"] else {}


def all_terms(kw: dict) -> list[str]:
    terms = [kw.get("primary", "")] + kw.get("secondary", []) + kw.get("local", []) + kw.get("long_tail", [])
    return list(dict.fromkeys(t for t in terms if t))


def notes_for_copy(kw: dict) -> str:
    """For the copywriter: where the keywords belong, without stuffing."""
    if not kw:
        return ""
    return (
        f'Search keywords (from the keyword agent). Put the primary keyword "{kw["primary"]}" naturally in the headline '
        "or subheadline, and use the secondary and local phrases where they read naturally in section headings and body "
        "text. Never stuff them; the copy must still sound human.\n" + json.dumps(
            {k: kw[k] for k in ("primary", "secondary", "local") if kw.get(k)}, ensure_ascii=False)
    )


def summary(kw: dict) -> str:
    extra = len(kw.get("secondary", [])) + len(kw.get("long_tail", [])) + len(kw.get("local", []))
    return f'Keyword agent targets "{kw["primary"]}" plus {extra} related searches and {len(kw.get("questions", []))} customer questions'
