"""blog-writer: search-optimised blog posts, published as static pages under /blog/.

The React site is one page that renders in the browser; a crawler (or an AI engine) reads a
plain HTML page far more reliably. So posts are not React components: the model writes the
article once (stored in meta["blog"]), and code renders blog/index.html and
blog/<slug>/index.html with the site's fonts and colours, BlogPosting + FAQPage JSON-LD and a
canonical URL. seo.write_public writes them into public/, so every build and publish ships them.
"""
import html
import json
import logging
import re
import time
from html.parser import HTMLParser

from .. import events, llm, store
from . import keywords, prompts, seo
from .research import parse_json

log = logging.getLogger("vox-build.blog")

POST_SHAPE = """{
  "title": "post title with the main keyword, under 65 characters",
  "description": "meta description under 155 characters",
  "keyword": "the main search phrase this post targets",
  "answer": "2-3 sentences that directly answer the post's question (shown first; answer engines quote it)",
  "body_html": "the article, 600-900 words, using only <p>, <h2>, <h3>, <ul>, <ol>, <li>, <strong>, <em>, <a>",
  "faq": [{"q": "a related question", "a": "40-60 words, answer first"}],
  "cta": "one sentence inviting the reader to the business, with a verb (order, book, visit)"
}
2 or 3 FAQ entries. No <h1> in body_html: the title is the page's only h1."""

ALLOWED_TAGS = {"p", "h2", "h3", "ul", "ol", "li", "strong", "em", "a", "br", "blockquote"}


class _Sanitizer(HTMLParser):
    """Keeps only simple article markup; links keep an http(s) or relative href and nothing else."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "iframe"):
            self.skip += 1
        if self.skip or tag not in ALLOWED_TAGS:
            return
        if tag == "a":
            href = dict(attrs).get("href") or ""
            if re.match(r"^(https?://|/|\.\.?/|#|[a-z0-9-]+/?$)", href, re.I) and not href.lower().startswith("javascript"):
                self.out.append(f'<a href="{html.escape(href, quote=True)}">')
            else:
                self.out.append("<a>")
        else:
            self.out.append(f"<{tag}>")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "iframe"):
            self.skip = max(0, self.skip - 1)
            return
        if not self.skip and tag in ALLOWED_TAGS and tag != "br":
            self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data, quote=False))


def sanitize(body: str) -> str:
    parser = _Sanitizer()
    parser.feed(body or "")
    parser.close()
    return "".join(parser.out).strip()


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:70].strip("-") or "post"


def next_topic(meta: dict) -> str:
    """A topic from the keyword plan that hasn't been written yet."""
    brief = meta.get("brief") or {}
    done = {_norm(p.get(k, "")) for p in meta.get("blog") or [] for k in ("topic", "title")}
    for topic in (brief.get("keywords") or {}).get("blog_topics", []):
        if _norm(topic) not in done:
            return topic
    return ""


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


async def write(project_id: str, topic: str = "") -> dict:
    """Writes one post and publishes it into the site. Returns {ok, message, post?}."""
    meta = store.load_meta(project_id)
    brief = dict(meta.get("brief") or {})
    if not brief.get("business"):
        return {"ok": False, "message": "Build the website first, then I can write blog posts for it."}
    kw = brief.get("keywords") or {}
    if not kw:
        kw = await keywords.plan(brief, brief.get("business", ""))
        if kw:
            brief["keywords"] = kw
            store.set_brief(project_id, brief)
    topic = (topic or "").strip() or next_topic(store.load_meta(project_id)) or f"A guide to {kw.get('primary') or brief.get('industry') or brief['business']}"
    events.publish(project_id, {"type": "job_started", "kind": "blog", "instruction": f"Blog post: {topic}", "tier": "blog"})

    system = f"{prompts.soul('blog')}\n\nReturn ONLY a JSON object with this shape:\n{POST_SHAPE}"
    context = {k: brief.get(k) for k in ("business", "industry", "audience", "tone", "location") if brief.get(k)}
    facts = (brief.get("seo") or {}).get("facts") or []
    user = (
        f"Topic: {topic}\nBusiness: {json.dumps(context, ensure_ascii=False)}\n"
        f"Keyword plan: {json.dumps({k: kw.get(k) for k in ('primary', 'secondary', 'local', 'questions') if kw.get(k)}, ensure_ascii=False)}\n"
        + (f"Facts about the business (use where relevant, keep consistent): {json.dumps(facts, ensure_ascii=False)}\n" if facts else "")
        + "Link back to the home page with href=\"../../\" where it fits naturally."
    )
    try:
        data = parse_json(await llm.complete(system, user, "blog", 6000, json_mode=True))
    except (llm.LLMError, ValueError) as e:
        log.warning("blog writer failed: %s", e)
        events.publish(project_id, {"type": "job_failed", "reason": f"The blog post couldn't be written: {e}"})
        return {"ok": False, "message": f"I couldn't write that post: {e}"}
    body = sanitize(str(data.get("body_html") or ""))
    title = str(data.get("title") or topic).strip()[:90]
    if len(re.sub(r"<[^>]+>", " ", body).split()) < 150:
        events.publish(project_id, {"type": "job_failed", "reason": "The blog post came back too short"})
        return {"ok": False, "message": "The post came back too short. Want me to try again?"}

    meta = store.load_meta(project_id)
    posts = list(meta.get("blog") or [])
    taken = {p["slug"] for p in posts}
    slug, n = slugify(title), 2
    while slug in taken:
        slug, n = f"{slugify(title)}-{n}", n + 1
    post = {
        "slug": slug,
        "topic": topic,
        "title": title,
        "description": str(data.get("description") or "").strip()[:170],
        "keyword": str(data.get("keyword") or kw.get("primary") or "").strip(),
        "answer": str(data.get("answer") or "").strip(),
        "body": body,
        "faq": [{"q": str(f["q"]).strip(), "a": str(f["a"]).strip()} for f in (data.get("faq") or []) if isinstance(f, dict) and f.get("q") and f.get("a")][:4],
        "cta": str(data.get("cta") or "").strip(),
        "date": time.strftime("%Y-%m-%d"),
    }
    posts.append(post)
    store.update(project_id, blog=posts)
    _refresh(project_id)
    words = len(re.sub(r"<[^>]+>", " ", body).split())
    message = f'I wrote "{title}". It\'s on the site\'s blog now.'
    events.publish(project_id, {"type": "agent_note", "agent": "blog", "summary": f'Blog writer published "{title}" ({words} words) at blog/{slug}/'})
    # The same event as a finished edit: the busy state clears, the preview reloads, and a voice call announces it.
    meta = store.load_meta(project_id)
    events.publish(project_id, {"type": "job_done", "version": {"n": meta["current"], "summary": message, "tier": "blog"},
                                "current": meta["current"], "versions": meta["versions"]})
    return {"ok": True, "message": message, "post": post}


def delete(project_id: str, slug: str) -> bool:
    meta = store.load_meta(project_id)
    posts = [p for p in meta.get("blog") or [] if p["slug"] != slug]
    if len(posts) == len(meta.get("blog") or []):
        return False
    store.update(project_id, blog=posts)
    _refresh(project_id)
    return True


def _refresh(project_id: str) -> None:
    """Writes the blog (and the sitemap and llms.txt that list it) into public/ and the live preview."""
    meta = store.load_meta(project_id)
    preview = store.preview_dir(project_id, meta["current"])
    seo.write_public(project_id, None, *([preview] if (preview / "index.html").is_file() else []))


def has_blog_link(files: dict[str, str]) -> bool:
    return bool(re.search(r"""href=\{?["'`](\./)?blog/?["'`]""", " ".join(files.values())))


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _style(meta: dict) -> tuple[str, str]:
    """(fonts link tag, CSS) in the site's own fonts and colours."""
    brief = meta.get("brief") or {}
    palette = brief.get("palette") or {}
    typo = brief.get("typography") or {}
    css_fonts = typo.get("css") or {}
    heading = css_fonts.get("heading") or "Georgia, serif"
    body = css_fonts.get("body") or "system-ui, sans-serif"
    link = typo.get("link") or ""
    c = lambda k, d: palette.get(k) if re.fullmatch(r"#[0-9a-fA-F]{3,8}", palette.get(k) or "") else d  # noqa: E731
    fonts = f'<link rel="stylesheet" href="{html.escape(link, quote=True)}" />' if link else ""
    css = f"""
    :root {{ --bg: {c('background', '#fbfaf7')}; --text: {c('text', '#1c1c1c')}; --accent: {c('primary', '#8a4b2a')}; --surface: {c('surface', '#ffffff')}; }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; background: var(--bg); color: var(--text); font: 18px/1.7 {body}; }}
    header, main, footer {{ max-width: 720px; margin: 0 auto; padding: 0 20px; }}
    header {{ padding-top: 28px; display: flex; justify-content: space-between; gap: 16px; font-size: 15px; }}
    header a {{ color: var(--text); text-decoration: none; font-weight: 600; }}
    h1, h2, h3 {{ font-family: {heading}; line-height: 1.2; }}
    h1 {{ font-size: clamp(32px, 6vw, 46px); margin: 40px 0 12px; }}
    h2 {{ font-size: 28px; margin-top: 44px; }}
    a {{ color: var(--accent); }}
    .meta {{ opacity: .65; font-size: 15px; }}
    .answer {{ background: var(--surface); border-left: 4px solid var(--accent); padding: 16px 20px; border-radius: 6px; font-size: 19px; }}
    .cta {{ margin: 48px 0; padding: 24px; background: var(--accent); color: #fff; border-radius: 10px; }}
    .cta a {{ color: #fff; font-weight: 700; }}
    details {{ border-bottom: 1px solid rgba(0,0,0,.1); padding: 12px 0; }}
    summary {{ cursor: pointer; font-weight: 600; }}
    .card {{ display: block; padding: 22px 0; border-bottom: 1px solid rgba(0,0,0,.1); text-decoration: none; color: inherit; }}
    .card h2 {{ margin: 0 0 6px; font-size: 24px; color: var(--accent); }}
    footer {{ padding: 40px 20px 60px; font-size: 14px; opacity: .6; }}
    """
    return fonts, css


def _page(meta: dict, title: str, description: str, canonical: str, body: str, ld: list[dict], home: str) -> str:
    fonts, css = _style(meta)
    name = html.escape((meta.get("brief") or {}).get("business") or "Home")
    esc = lambda s: html.escape(s or "", quote=True)  # noqa: E731
    canon = f'<link rel="canonical" href="{esc(canonical)}" />\n    <meta property="og:url" content="{esc(canonical)}" />' if canonical else ""
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>{esc(title)}</title>
    <meta name="description" content="{esc(description)}" />
    <meta name="robots" content="index, follow, max-snippet:-1, max-image-preview:large" />
    <meta property="og:type" content="article" />
    <meta property="og:title" content="{esc(title)}" />
    <meta property="og:description" content="{esc(description)}" />
    {canon}
    {fonts}
    <style>{css}</style>
    {seo.script_ld(ld)}
  </head>
  <body>
    <header><a href="{home}">{name}</a><a href="{home}blog/">Blog</a></header>
    <main>
{body}
    </main>
    <footer>&copy; {time.strftime('%Y')} {name}</footer>
  </body>
</html>
"""


def pages(meta: dict, base: str) -> dict[str, str]:
    """blog/index.html and one page per post. Empty when there are no posts."""
    posts = meta.get("blog") or []
    if not posts:
        return {}
    brief = meta.get("brief") or {}
    name = brief.get("business") or "Our"
    org = {"@type": "Organization", "name": name, **({"url": base} if base else {})}
    out = {}
    for post in posts:
        url = f"{base}blog/{post['slug']}/" if base else ""
        faq = "".join(f"<details><summary>{html.escape(f['q'])}</summary><p>{html.escape(f['a'])}</p></details>" for f in post.get("faq", []))
        body = (
            f"<article>\n<h1>{html.escape(post['title'])}</h1>\n"
            f'<p class="meta">{html.escape(post["date"])} &middot; {html.escape(name)}</p>\n'
            + (f'<p class="answer">{html.escape(post["answer"])}</p>\n' if post.get("answer") else "")
            + post["body"]
            + (f"\n<h2>Frequently asked questions</h2>\n{faq}" if faq else "")
            + (f'\n<div class="cta"><p>{html.escape(post["cta"])}</p><a href="../../">Visit {html.escape(name)}</a></div>' if post.get("cta") else "")
            + "\n</article>"
        )
        ld = [{
            "@context": "https://schema.org", "@type": "BlogPosting", "headline": post["title"],
            "description": post.get("description", ""), "datePublished": post["date"], "dateModified": post["date"],
            "author": org, "publisher": org, "keywords": post.get("keyword", ""),
            **({"mainEntityOfPage": url, "url": url} if url else {}),
        }]
        if post.get("faq"):
            ld.append({"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
                {"@type": "Question", "name": f["q"], "acceptedAnswer": {"@type": "Answer", "text": f["a"]}} for f in post["faq"]]})
        out[f"blog/{post['slug']}/index.html"] = _page(meta, post["title"], post.get("description", ""), url, body, ld, "../../")

    cards = "\n".join(
        f'<a class="card" href="{p["slug"]}/"><h2>{html.escape(p["title"])}</h2>'
        f'<p>{html.escape(p.get("description", ""))}</p><p class="meta">{html.escape(p["date"])}</p></a>'
        for p in reversed(posts)
    )
    index_ld = [{"@context": "https://schema.org", "@type": "Blog", "name": f"{name} blog", "publisher": org,
                 **({"url": f"{base}blog/"} if base else {}),
                 "blogPost": [{"@type": "BlogPosting", "headline": p["title"], **({"url": f"{base}blog/{p['slug']}/"} if base else {})} for p in posts]}]
    out["blog/index.html"] = _page(
        meta, f"Blog | {name}", f"Guides and answers from {name}.", f"{base}blog/" if base else "",
        f"<h1>{html.escape(name)} blog</h1>\n{cards}", index_ld, "../",
    )
    return out
