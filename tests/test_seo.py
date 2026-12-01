"""keyword-agent, seo-agent (SEO / AEO / GEO) and blog-writer."""
import asyncio
import json
import re

from backend import llm, site_template, store, vox_tools
from backend.editor import blog, keywords, seo

KW = {
    "primary": "birthday cakes Indiranagar", "secondary": ["custom cakes Bangalore", "eggless cakes"],
    "long_tail": ["order eggless birthday cake online"], "local": ["bakery in Indiranagar"],
    "questions": ["Where can I get an eggless cake near me?"],
    "blog_topics": ["How to choose a birthday cake", "Eggless cakes that taste great"], "intent": "Order a cake.",
}
PLAN = {
    "title": "Birthday Cakes in Indiranagar | Sweet Crumbs", "description": "Custom and eggless birthday cakes baked fresh in Indiranagar.",
    "schema_type": "Bakery",
    "faq": [{"q": "Do you make eggless cakes?", "a": "Yes. Every cake on our menu can be made eggless at no extra cost."},
            {"q": "Do you deliver?", "a": "Yes, across Bangalore."}],
    "facts": ["Sweet Crumbs is a bakery in Indiranagar, Bangalore.", "Cakes start at Rs 650."],
    "summary": "Sweet Crumbs bakes custom birthday cakes in Indiranagar.",
    "contact": {"address": "", "city": "Bangalore", "region": "", "country": "IN", "phone": "", "email": "", "hours": ["Mo-Su 09:00-21:00"], "price_range": "$$"},
}


def _site(with_faq=True, posts=None):
    meta = store.create()
    pid = meta["id"]
    store.update(pid, brief={"business": "Sweet Crumbs", "palette": {"primary": "#8a4b2a"}, "keywords": KW, "seo": PLAN}, blog=posts or [])
    faq = 'export const faq = [{ q: "Do you make eggless cakes?", a: "Yes." }];' if with_faq else ""
    files = {"src/data/site.js": f"export const site = {{}};\n{faq}", "src/App.jsx": "export default function App() { return null; }"}
    return pid, files


def _ld(head_html: str) -> list:
    return json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', head_html, re.S).group(1))


# --- keyword agent -------------------------------------------------------------

def test_keyword_plan_is_cleaned_and_feeds_the_copywriter(monkeypatch):
    async def fake(system, user, tier, max_tokens=0, json_mode=False):
        assert tier == "keywords" and "Keyword Agent" in system
        return json.dumps({**KW, "secondary": ["custom cakes Bangalore", "", 5], "extra": "ignored"})

    monkeypatch.setattr(llm, "complete", fake)
    kw = asyncio.run(keywords.plan({"business": "Sweet Crumbs"}, "a bakery"))
    assert kw["primary"] == "birthday cakes Indiranagar" and kw["secondary"] == ["custom cakes Bangalore", "5"]
    assert "extra" not in kw
    assert '"birthday cakes Indiranagar"' in keywords.notes_for_copy(kw) and "Never stuff" in keywords.notes_for_copy(kw)


def test_keyword_agent_failure_does_not_stop_the_build(monkeypatch):
    async def broken(*a, **k):
        raise llm.LLMError("rate limited")

    monkeypatch.setattr(llm, "complete", broken)
    assert asyncio.run(keywords.plan({}, "x")) == {}


# --- seo agent: SEO -----------------------------------------------------------

def test_seo_plan_rejects_odd_schema_types(monkeypatch):
    async def fake(*a, **k):
        return json.dumps({**PLAN, "schema_type": "<script>"})

    monkeypatch.setattr(llm, "complete", fake)
    plan = asyncio.run(seo.optimize({"business": "Sweet Crumbs"}, "a bakery", KW))
    assert plan["schema_type"] == "LocalBusiness" and plan["title"] == PLAN["title"]


def test_head_has_meta_tags_and_json_ld():
    pid, files = _site()
    title, extra = seo.head(pid, files, base="")
    assert title == PLAN["title"]
    assert f'<meta name="description" content="{PLAN["description"]}" />' in extra
    assert 'og:title' in extra and "canonical" not in extra  # no address until it's put online
    ld = _ld(extra)
    assert ld[0]["@type"] == "Bakery" and ld[0]["name"] == "Sweet Crumbs" and ld[0]["openingHours"] == ["Mo-Su 09:00-21:00"]
    assert "telephone" not in ld[0]  # nothing invented
    assert ld[0]["address"] == {"@type": "PostalAddress", "addressLocality": "Bangalore", "addressCountry": "IN"}


def test_published_address_adds_canonical_and_sitemap():
    pid, files = _site()
    store.update(pid, published={"url": "https://ana.github.io/sweet-crumbs/"})
    _, extra = seo.head(pid, files)
    assert '<link rel="canonical" href="https://ana.github.io/sweet-crumbs/" />' in extra
    out = seo.public_files(pid)
    assert "Sitemap: https://ana.github.io/sweet-crumbs/sitemap.xml" in out["robots.txt"]
    assert "<loc>https://ana.github.io/sweet-crumbs/</loc>" in out["sitemap.xml"]


def test_head_goes_into_index_html():
    html = site_template.fixed_files("Sweet Crumbs", "", '<meta name="description" content="x" />', "Cakes | Sweet Crumbs")["index.html"]
    assert "<title>Cakes | Sweet Crumbs</title>" in html and '<meta name="description" content="x" />' in html
    assert '"name": "sweet-crumbs"' in site_template.fixed_files("Sweet Crumbs", "", "", "Cakes | Sweet Crumbs")["package.json"]


def test_json_ld_cannot_close_the_script_tag():
    assert "</script>" not in seo.script_ld({"x": "</script><script>alert(1)"})[:-9]


# --- seo agent: AEO -------------------------------------------------------------

def test_faq_markup_only_for_questions_shown_on_the_page():
    pid, files = _site(with_faq=True)
    assert [f["q"] for f in seo.visible_faq(PLAN, files)] == ["Do you make eggless cakes?"]
    faq_ld = [d for d in _ld(seo.head(pid, files, base="")[1]) if d["@type"] == "FAQPage"]
    assert len(faq_ld) == 1 and len(faq_ld[0]["mainEntity"]) == 1
    pid, files = _site(with_faq=False)
    assert not [d for d in _ld(seo.head(pid, files, base="")[1]) if d["@type"] == "FAQPage"]


def test_architect_is_told_to_show_the_faq():
    note = seo.notes_for_prompt(PLAN)
    assert "FAQ section" in note and "Do you make eggless cakes?" in note


# --- seo agent: GEO -------------------------------------------------------------

def test_robots_welcomes_ai_crawlers_and_llms_txt_summarises_the_site():
    pid, _ = _site()
    out = seo.public_files(pid, base="")
    for bot in ("GPTBot", "PerplexityBot", "ClaudeBot", "Google-Extended"):
        assert f"User-agent: {bot}\nAllow: /" in out["robots.txt"]
    assert "sitemap.xml" not in out  # needs an absolute address
    llms = out["llms.txt"]
    assert llms.startswith("# Sweet Crumbs\n\n> Sweet Crumbs bakes custom birthday cakes")
    assert "- Cakes start at Rs 650." in llms and "### Do you make eggless cakes?" in llms


def test_search_files_are_written_into_public(tmp_path):
    pid, _ = _site()
    seo.write_public(pid, "", tmp_path)
    assert (store.public_dir(pid) / "llms.txt").is_file() and (tmp_path / "robots.txt").is_file()


# --- blog writer ----------------------------------------------------------------

POST = {
    "title": "How to Choose a Birthday Cake in Bangalore", "description": "A quick guide.", "keyword": "birthday cake Bangalore",
    "answer": "Pick the flavour first, then the size: plan 100 g per guest.",
    "body_html": "<h2>How big should it be?</h2><p>" + "Plan about 100 grams per guest. " * 40 + "</p>"
                 '<script>alert(1)</script><p onclick="x()">Safe <a href="javascript:alert(1)">bad</a> <a href="../../">home</a></p>',
    "faq": [{"q": "How early should I order?", "a": "Two days ahead."}], "cta": "Order your cake today.",
}


def test_sanitize_keeps_article_markup_only():
    clean = blog.sanitize(POST["body_html"])
    assert "<script" not in clean and "alert(1)" not in clean and "onclick" not in clean and "javascript:" not in clean
    assert '<a href="../../">home</a>' in clean and "<h2>How big should it be?</h2>" in clean


def test_blog_post_is_written_rendered_and_listed(monkeypatch):
    pid, _ = _site()
    store.update(pid, current=1)
    seen = {}

    async def fake(system, user, tier, max_tokens=0, json_mode=False):
        seen["tier"], seen["user"] = tier, user
        return json.dumps(POST)

    monkeypatch.setattr(llm, "complete", fake)
    result = asyncio.run(blog.write(pid))
    assert result["ok"] and seen["tier"] == "blog"
    assert "Topic: How to choose a birthday cake" in seen["user"]  # the keyword agent's first unused topic
    post = store.load_meta(pid)["blog"][0]
    assert post["slug"] == "how-to-choose-a-birthday-cake-in-bangalore"
    assert blog.next_topic(store.load_meta(pid)) == "Eggless cakes that taste great"

    public = store.public_dir(pid)
    page = (public / "blog" / post["slug"] / "index.html").read_text(encoding="utf-8")
    assert "<h1>How to Choose a Birthday Cake in Bangalore</h1>" in page and "<script>alert" not in page
    ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.S).group(1))
    assert [d["@type"] for d in ld] == ["BlogPosting", "FAQPage"]
    assert post["slug"] in (public / "blog" / "index.html").read_text(encoding="utf-8")
    assert f"(blog/{post['slug']}/)" in (public / "llms.txt").read_text(encoding="utf-8")

    asyncio.run(blog.write(pid, "How to Choose a Birthday Cake in Bangalore"))
    assert [p["slug"] for p in store.load_meta(pid)["blog"]][1].endswith("-2")
    assert blog.delete(pid, post["slug"]) and not (public / "blog" / post["slug"]).exists()


def test_blog_link_detection():
    assert blog.has_blog_link({"src/components/Header.jsx": '<a href="blog/">Blog</a>'})
    assert blog.has_blog_link({"src/components/Footer.jsx": "<a href={'./blog/'}>Blog</a>"})
    assert not blog.has_blog_link({"src/components/Header.jsx": '<a href="#menu">Menu</a>'})


# --- voice and typed commands ---------------------------------------------------

def test_typed_commands_reach_the_new_agents():
    meta = store.create()
    store.update(meta["id"], current=1)
    assert vox_tools.typed_tool(meta["id"], "write a blog post about eggless cakes") == ("write_blog", {"topic": "eggless cakes"})
    assert vox_tools.typed_tool(meta["id"], "Write a blog") == ("write_blog", {"topic": ""})
    assert vox_tools.typed_tool(meta["id"], "improve my SEO")[0] == "optimize_seo"
    assert vox_tools.typed_tool(meta["id"], "make the header blue")[0] == "edit_site"


def test_new_tools_are_hidden_until_there_is_a_site():
    meta = store.create()
    names = {s["name"] for s in vox_tools.specs(meta["id"])}
    assert "write_blog" not in names and "optimize_seo" not in names
    store.update(meta["id"], current=1)
    names = {s["name"] for s in vox_tools.specs(meta["id"])}
    assert {"write_blog", "optimize_seo"} <= names
