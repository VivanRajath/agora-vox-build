"""seo-agent: search optimisation for every site, across SEO, AEO and GEO.

  SEO  (search engines)      title, meta description, Open Graph, canonical, schema.org JSON-LD,
                             robots.txt and sitemap.xml
  AEO  (answer engines)      a FAQ whose answers lead with the answer, shown on the page and marked
                             up as FAQPage, so featured snippets and voice assistants can quote it
  GEO  (generative engines)  standalone business facts and a quotable summary in llms.txt, and a
                             robots.txt that lets AI search crawlers (GPTBot, PerplexityBot,
                             ClaudeBot...) read the site

The model writes the words once per site (optimize); code renders them on every build (head,
public_files), so nothing here can break the React build. Blog pages come from blog.py.
"""
import html
import json
import logging
import re
import shutil
import time
from pathlib import Path

from .. import llm, site_template, store
from . import prompts
from .research import parse_json

log = logging.getLogger("vox-build.seo")

SEO_SHAPE = """{
  "title": "page title: primary keyword first, then the business name, under 60 characters",
  "description": "meta description under 155 characters: primary keyword, the place, a reason to click",
  "schema_type": "the most specific schema.org type: Bakery, Restaurant, CafeOrCoffeeShop, BarOrPub, Dentist, MedicalClinic, HairSalon, BeautySalon, HealthClub, Store, ClothingStore, Florist, AutoRepair, LegalService, AccountingService, RealEstateAgent, TravelAgency, School, Hotel, ProfessionalService, LocalBusiness or Organization",
  "faq": [{"q": "a question customers really ask", "a": "40-60 words: the answer in the first sentence, then detail"}],
  "facts": ["6-10 short standalone factual statements about the business an AI assistant could cite"],
  "summary": "2-3 sentences describing the business that an AI assistant could quote word for word",
  "contact": {"address": "", "city": "", "region": "", "country": "", "phone": "", "email": "", "hours": ["Mo-Sa 09:00-21:00"], "price_range": "$$"}
}
5 or 6 FAQ entries, built from the keyword plan's questions. In "contact", fill a field only if the user or the brief
gave it; leave it empty otherwise (never invent a phone number, address or email)."""

SCHEMA_TYPE_RE = re.compile(r"^[A-Z][A-Za-z]{2,40}$")
# Crawlers of AI search and answer engines, welcomed by name in robots.txt (GEO).
AI_CRAWLERS = (
    "GPTBot", "OAI-SearchBot", "ChatGPT-User", "PerplexityBot", "ClaudeBot", "Claude-SearchBot",
    "Google-Extended", "Applebot-Extended", "Bingbot",
)


# ---------------------------------------------------------------------------
# The agent
# ---------------------------------------------------------------------------

def _clean(data: dict) -> dict:
    faq = [
        {"q": str(f.get("q", "")).strip(), "a": str(f.get("a", "")).strip()}
        for f in (data.get("faq") or []) if isinstance(f, dict) and f.get("q") and f.get("a")
    ][:8]
    contact = data.get("contact") if isinstance(data.get("contact"), dict) else {}
    hours = contact.get("hours") if isinstance(contact.get("hours"), list) else []
    schema_type = str(data.get("schema_type") or "")
    return {
        "title": str(data.get("title") or "").strip()[:70],
        "description": str(data.get("description") or "").strip()[:170],
        "schema_type": schema_type if SCHEMA_TYPE_RE.match(schema_type) else "LocalBusiness",
        "faq": faq,
        "facts": [str(f).strip() for f in (data.get("facts") or []) if str(f).strip()][:12],
        "summary": str(data.get("summary") or "").strip(),
        "contact": {
            **{k: str(contact.get(k) or "").strip() for k in ("address", "city", "region", "country", "phone", "email", "price_range")},
            "hours": [str(h).strip() for h in hours if str(h).strip()][:7],
        },
    }


async def optimize(brief: dict, description: str, kw: dict, copy: dict | None = None) -> dict:
    """The SEO / AEO / GEO plan for a site, or {} if the model fails."""
    system = f"{prompts.soul('seo')}\n\nReturn ONLY a JSON object with this shape:\n{SEO_SHAPE}"
    context = {k: brief.get(k) for k in ("business", "industry", "audience", "tone", "location", "contact", "sections") if brief.get(k)}
    parts = [f"Website: {description}", f"Brief: {json.dumps(context, ensure_ascii=False)}", f"Keyword plan: {json.dumps(kw, ensure_ascii=False)}"]
    if copy:
        parts.append(f"Copy already on the page: {json.dumps({k: copy.get(k) for k in ('headline', 'subheadline', 'footer')}, ensure_ascii=False)}")
    try:
        raw = await llm.complete(system, "\n".join(parts), "seo", 3000, json_mode=True)
        data = _clean(parse_json(raw))
    except (llm.LLMError, ValueError) as e:
        log.warning("seo agent failed: %s", e)
        return {}
    return data if data["title"] and data["description"] else {}


def notes_for_prompt(plan: dict) -> str:
    """For the architect: the FAQ must be visible on the page (FAQPage markup must match what people see)."""
    if not plan.get("faq"):
        return ""
    return (
        "FAQ from the SEO agent (answer engine optimisation): include a FAQ section, usually just before the contact or "
        "footer section, with these questions and answers word for word (store them in site.js). Render each question "
        "as a heading or summary and its answer as plain text right under it; a native <details>/<summary> accordion "
        "is fine.\n" + json.dumps(plan["faq"], indent=1, ensure_ascii=False)
    )


def summary(plan: dict) -> str:
    return (
        f'SEO agent wrote the title "{plan["title"]}", {len(plan.get("faq", []))} answer-ready FAQs and '
        f'{len(plan.get("facts", []))} facts for AI search'
    )


# ---------------------------------------------------------------------------
# Rendering (code, every build)
# ---------------------------------------------------------------------------

def base_url(meta: dict) -> str:
    """Where the site lives, if it has been put online: GitHub Pages first, then this server."""
    url = (meta.get("published") or {}).get("url") or (meta.get("local_site") or {}).get("url") or ""
    return url.rstrip("/") + "/" if url else ""


def _text(files: dict[str, str]) -> str:
    return " ".join(t for p, t in files.items() if p.startswith("src/"))


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def visible_faq(plan: dict, files: dict[str, str]) -> list[dict]:
    """The FAQ entries whose question is really on the page; only those get FAQPage markup."""
    page = _norm(_text(files))
    return [f for f in plan.get("faq", []) if _norm(f["q"])[:60] and _norm(f["q"])[:60] in page]


def _hero_image(project_id: str) -> str:
    images = store.public_dir(project_id) / "images"
    if images.is_dir():
        for p in sorted(images.iterdir()):
            if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp") and "hero" in p.stem.lower():
                return f"images/{p.name}"
        for p in sorted(images.iterdir()):
            if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                return f"images/{p.name}"
    return ""


def json_ld(meta: dict, plan: dict, faq: list[dict], base: str, image: str = "") -> list[dict]:
    brief = meta.get("brief") or {}
    name = brief.get("business") or "My website"
    contact = plan.get("contact") or {}
    business = {
        "@context": "https://schema.org",
        "@type": plan.get("schema_type") or "LocalBusiness",
        "name": name,
        "description": plan.get("summary") or plan.get("description", ""),
    }
    if base:
        business["url"] = base
        if image:
            business["image"] = base + image
    address = {k: v for k, v in (("streetAddress", contact.get("address")), ("addressLocality", contact.get("city")),
                                  ("addressRegion", contact.get("region")), ("addressCountry", contact.get("country"))) if v}
    if address:
        business["address"] = {"@type": "PostalAddress", **address}
    for key, field in (("telephone", "phone"), ("email", "email"), ("priceRange", "price_range")):
        if contact.get(field):
            business[key] = contact[field]
    if contact.get("hours"):
        business["openingHours"] = contact["hours"]
    keywords = (brief.get("keywords") or {})
    terms = [keywords.get("primary", "")] + keywords.get("secondary", [])
    if any(terms):
        business["keywords"] = ", ".join(t for t in terms if t)
    graph = [business, {"@context": "https://schema.org", "@type": "WebSite", "name": name, **({"url": base} if base else {})}]
    if faq:
        graph.append({
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": [{"@type": "Question", "name": f["q"], "acceptedAnswer": {"@type": "Answer", "text": f["a"]}} for f in faq],
        })
    return graph


def script_ld(data) -> str:
    # "</" inside a string would end the script tag early.
    return '<script type="application/ld+json">' + json.dumps(data, ensure_ascii=False).replace("</", "<\\/") + "</script>"


def head(project_id: str, files: dict[str, str], base: str | None = None) -> tuple[str, str]:
    """(page title, extra <head> tags) for the site's index.html. Empty when there's no SEO plan yet."""
    meta = store.load_meta(project_id)
    plan = (meta.get("brief") or {}).get("seo") or {}
    if not plan:
        return "", ""
    base = base_url(meta) if base is None else base
    name = (meta.get("brief") or {}).get("business") or ""
    image = _hero_image(project_id)
    esc = lambda s: html.escape(s or "", quote=True)  # noqa: E731
    tags = [
        f'<meta name="description" content="{esc(plan["description"])}" />',
        '<meta name="robots" content="index, follow, max-snippet:-1, max-image-preview:large" />',
        '<meta property="og:type" content="website" />',
        f'<meta property="og:title" content="{esc(plan["title"])}" />',
        f'<meta property="og:description" content="{esc(plan["description"])}" />',
        f'<meta property="og:site_name" content="{esc(name)}" />',
        '<meta name="twitter:card" content="summary_large_image" />',
    ]
    if base:
        tags += [f'<link rel="canonical" href="{esc(base)}" />', f'<meta property="og:url" content="{esc(base)}" />']
        if image:
            tags.append(f'<meta property="og:image" content="{esc(base + image)}" />')
    if meta.get("blog"):
        tags.append('<link rel="alternate" type="text/html" title="Blog" href="blog/" />')
    tags.append(script_ld(json_ld(meta, plan, visible_faq(plan, files), base, image)))
    return plan["title"], "\n    ".join(tags)


def robots_txt(base: str) -> str:
    lines = ["User-agent: *", "Allow: /", "", "# AI search and answer engines are welcome to read and cite this site."]
    for bot in AI_CRAWLERS:
        lines += [f"User-agent: {bot}", "Allow: /", ""]
    if base:
        lines.append(f"Sitemap: {base}sitemap.xml")
    return "\n".join(lines).rstrip() + "\n"


def sitemap_xml(meta: dict, base: str) -> str:
    today = time.strftime("%Y-%m-%d")
    urls = [(base, today, "1.0")] + [(f"{base}blog/", today, "0.6")] * bool(meta.get("blog"))
    urls += [(f"{base}blog/{p['slug']}/", p.get("date") or today, "0.7") for p in meta.get("blog") or []]
    body = "".join(
        f"  <url><loc>{html.escape(u)}</loc><lastmod>{d}</lastmod><priority>{pr}</priority></url>\n" for u, d, pr in urls
    )
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{body}</urlset>\n'


def llms_txt(meta: dict, plan: dict, base: str) -> str:
    """The llms.txt convention: a plain markdown summary of the site for AI assistants (GEO)."""
    brief = meta.get("brief") or {}
    name = brief.get("business") or "This business"
    lines = [f"# {name}", "", f"> {plan.get('summary') or plan.get('description', '')}", ""]
    if plan.get("facts"):
        lines += ["## Key facts", ""] + [f"- {f}" for f in plan["facts"]] + [""]
    contact = plan.get("contact") or {}
    details = [f"- {label}: {contact[k]}" for k, label in (("address", "Address"), ("city", "City"), ("phone", "Phone"),
                                                           ("email", "Email"), ("price_range", "Price range")) if contact.get(k)]
    if contact.get("hours"):
        details.append(f"- Opening hours: {', '.join(contact['hours'])}")
    if details:
        lines += ["## Contact", ""] + details + [""]
    lines += ["## Pages", "", f"- [Home]({base or './'}): {plan.get('description', '')}"]
    for post in meta.get("blog") or []:
        lines.append(f"- [{post['title']}]({base}blog/{post['slug']}/): {post.get('description', '')}")
    lines.append("")
    if plan.get("faq"):
        lines += ["## Frequently asked questions", ""]
        for f in plan["faq"]:
            lines += [f"### {f['q']}", "", f["a"], ""]
    return "\n".join(lines).rstrip() + "\n"


def public_files(project_id: str, base: str | None = None) -> dict[str, str]:
    """Every search file the site serves next to index.html: robots, sitemap, llms.txt and the blog."""
    from . import blog  # blog renders with this module's helpers
    meta = store.load_meta(project_id)
    plan = (meta.get("brief") or {}).get("seo") or {}
    base = base_url(meta) if base is None else base
    files = {}
    if plan:
        files["robots.txt"] = robots_txt(base)
        files["llms.txt"] = llms_txt(meta, plan, base)
        if base:
            files["sitemap.xml"] = sitemap_xml(meta, base)
    files.update(blog.pages(meta, base))
    return files


def write_public(project_id: str, base: str | None = None, *also: Path) -> None:
    """Writes the search files into the site's public/ folder (so every build ships them) and into
    any built folders given (the live preview, a publish)."""
    files = public_files(project_id, base)
    targets = [store.public_dir(project_id), *also]
    for root in targets:
        if (root / "blog").is_dir():
            shutil.rmtree(root / "blog")  # a deleted post must not linger
        for rel, text in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    if not files.get("sitemap.xml"):
        for root in targets:
            (root / "sitemap.xml").unlink(missing_ok=True)


def finalize(project_id: str, out: Path, base: str) -> None:
    """Before a publish: the search files and index.html head with the site's real address
    (canonical URL, og:url, sitemap), written into the folder that goes online."""
    write_public(project_id, base, out)
    meta = store.load_meta(project_id)
    title, extra = head(project_id, store.read_files(project_id), base)
    if title:
        _, fonts = site_template.page_settings(meta)
        (out / "index.html").write_text(site_template.built_html(title, fonts, extra), encoding="utf-8")
