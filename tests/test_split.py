"""The key pool (backend/keypool.py) and the split builder (backend/editor/split.py)."""
import asyncio
import json
import time

import pytest

from backend import builder, config, keypool, llm, site_template, store
from backend.editor import engine, split

needs_tools = pytest.mark.skipif(not builder.tools_ready(), reason="run scripts/setup_build_tools.sh")


# --- key pool ------------------------------------------------------------------------

def _pool(keys=2, models=("big", "small"), tpm=8000):
    pool = keypool.Pool()
    lanes = pool.lanes_for("groq", [{"api_key": f"k{i}"} for i in range(keys)], list(models))
    for lane in lanes:
        lane.tpm = tpm
    return pool, lanes


def test_lanes_are_keys_times_models_and_parallel_work_spreads():
    pool, lanes = _pool(keys=5, models=("big", "mid", "small"))
    assert len(lanes) == 15  # five organisations x three models
    picked = [asyncio.run(pool.acquire(lanes, 5000))[0] for _ in range(5)]
    # Five 5k requests: the asked-for model on five different keys, each lane used once this minute.
    assert {l.model for l in picked} == {"big"} and len({l.key_index for l in picked}) == 5
    sixth, _ = asyncio.run(pool.acquire(lanes, 5000))
    assert sixth.model == "mid"  # every "big" lane is full this minute: spill to the sibling model, don't wait


def test_settle_replaces_the_estimate_with_real_usage_and_learns_limits():
    pool, lanes = _pool(keys=1, models=("big",))
    lane, rid = asyncio.run(pool.acquire(lanes, 6000))
    assert lane.room(time.monotonic()) == 2000
    pool.settle(lane, rid, 2500, {"x-ratelimit-limit-tokens": "12000", "x-ratelimit-remaining-requests": "990"})
    assert lane.tpm == 12000 and lane.requests_left == 990 and lane.room(time.monotonic()) == 9500


def test_a_rate_limited_lane_rests_until_groq_resets_it():
    pool, lanes = _pool(keys=2, models=("big",))
    lane, rid = asyncio.run(pool.acquire(lanes, 1000))
    pool.cool(lane, rid, {"retry-after": "30"})
    other, _ = asyncio.run(pool.acquire(lanes, 1000))
    assert other is not lane and lane.room(time.monotonic()) == 0


def test_groq_reset_durations():
    assert keypool.parse_duration("7.66s") == pytest.approx(7.66)
    assert keypool.parse_duration("1m2.5s") == pytest.approx(62.5)
    assert keypool.parse_duration("120ms") == pytest.approx(0.12)
    assert keypool.parse_duration("12") == 12


def test_a_request_bigger_than_any_lane_does_not_wait_forever():
    pool, lanes = _pool(keys=1, models=("big",), tpm=8000)
    lane, _ = asyncio.run(asyncio.wait_for(pool.acquire(lanes, 20000), 2))
    assert lane is lanes[0]


# --- split builder -----------------------------------------------------------------------

PLAN = """SUMMARY: Built a warm South Indian cafe site.
NEW FILE: src/index.css
```css
@import "tailwindcss";
@theme { --color-primary: #7a3e1d; --color-accent: #e0a458; --color-background: #fff8ef; --color-text: #2b1b12; }
body { @apply bg-background text-text; }
```
SITE:
```json
{"name": "Filter Kaapi", "tagline": "Coffee, slowly", "nav": [{"label": "Menu", "href": "#menu"}], "contact": {"phone": ""},}
```
SECTIONS:
```json
[{"name": "Header", "id": "header", "spec": "A slim bar with the name and links.", "fields": "none"},
 {"name": "Hero", "id": "hero", "spec": "Full screen, steam scene behind the headline.", "fields": "title, cta"},
 {"name": "Menu", "id": "menu", "spec": "A two-column list with prices, in <Stagger>.", "fields": "items [{name, price}]"},
 {"name": "Footer", "id": "footer", "spec": "One line.", "fields": "line"}]
```"""

CONTENT = {"header": {}, "hero": {"title": "Filter coffee, the slow way", "cta": "See the menu"},
           "menu": {"items": [{"name": "Filter Kaapi", "price": "Rs 60"}, {"name": "Masala Dosa", "price": "Rs 120"}]},
           "footer": {"line": "Open daily, 7 AM to 10 PM"}}
BODIES = {
    "Header": '<header id="header" data-section="header" data-vox-id="Header" className="p-4"><Reveal>{site.name}</Reveal>{Object.keys(site.header).length}</header>',
    "Hero": '<section id="hero" data-section="hero" data-vox-id="Hero" className="relative min-h-screen overflow-hidden"><Scene3D preset="steam" /><div className="relative z-10"><Reveal as="h1">{site.hero.title}</Reveal></div></section>',
    "Menu": '<section id="menu" data-section="menu" data-vox-id="Menu"><Stagger>{site.menu.items.map((m) => <p key={m.name}>{m.name} {m.price}</p>)}</Stagger><Parallax><p>Since 1994</p></Parallax></section>',
    "Footer": '<footer id="footer" data-section="footer" data-vox-id="Footer"><Reveal>{site.footer.line}</Reveal></footer>',
}


def _section_reply(name: str) -> str:
    return (f"DATA:\n```json\n{json.dumps(CONTENT[name.lower()])}\n```\n"
            f'NEW FILE: src/components/{name}.jsx\n```jsx\nimport {{ site }} from "../data/site.js";\n'
            'import { Reveal, Stagger, Parallax } from "../kit/motion.jsx";\nimport { Scene3D } from "../kit/three.jsx";\n'
            f"export default function {name}() {{\n  return {BODIES[name]};\n}}\n```")


def test_the_plan_is_parsed_into_theme_basics_and_sections():
    files, basics, sections, summary = split.parse_plan(PLAN, dict(site_template.STARTER_FILES))
    assert "--color-primary: #7a3e1d" in files["src/index.css"]
    assert basics["name"] == "Filter Kaapi"  # a trailing comma in the JSON is forgiven
    assert [s["name"] for s in sections] == ["Header", "Hero", "Menu", "Footer"] and sections[2]["key"] == "menu"
    assert summary == "Built a warm South Indian cafe site."
    assert split.data_key("visit-us", "Visit") == "visitUs" and split.data_key("contact", "Contact") == "contactSection"


def test_site_js_and_app_jsx_are_assembled_by_code():
    js = split.site_js({"name": "Filter Kaapi", "nav": []}, {"menu": {"items": [{"name": "Idli"}]}})
    assert js.startswith("export const site = {") and '"menu": {' in js and '"name": "Filter Kaapi"' in js
    app = split.app_jsx([{"name": n} for n in ("Header", "Hero", "Menu", "Footer")])
    assert app.index("<Header />") < app.index("<main>") < app.index("<Hero />") < app.index("<Menu />") < app.index("</main>") < app.index("<Footer />")
    assert 'import Menu from "./components/Menu.jsx";' in app and "<ScrollProgress />" in app


@needs_tools
def test_a_site_is_built_in_parallel_parts(monkeypatch):
    from backend.editor import copywriter, fontknight, keywords, research
    monkeypatch.setattr(config, "SPLIT_BUILD", True)
    monkeypatch.setattr(config, "DESIGN_CRITIC", False)

    async def brief(description):
        return {"business": "Filter Kaapi", "sections": [{"id": s} for s in ("header", "hero", "menu", "footer")], "palette": {}, "images": []}

    async def nothing(*a, **k):
        return {}

    async def pick(*a):
        return {"heading": "Fraunces", "body": "Karla", "link": site_template.DEFAULT_FONTS, "css": {"heading": "Fraunces", "body": "Karla"}, "icons": []}

    async def no_images(*a):
        return []

    monkeypatch.setattr(research, "brief", brief)
    monkeypatch.setattr(research, "find_images", no_images)
    monkeypatch.setattr(fontknight, "pick", pick)
    monkeypatch.setattr(copywriter, "write", nothing)
    monkeypatch.setattr(keywords, "plan", nothing)
    calls, bad_menu = [], [True]

    async def complete(system, user, tier, max_tokens=0, json_mode=False):
        await asyncio.sleep(0.2)  # parallel sections overlap; sequential ones would add up
        if "lead designer planning a website" in system:
            calls.append(("plan", time.monotonic()))
            return PLAN
        name = next(n for n in BODIES if f"src/components/{n}.jsx" in system)
        calls.append((name, time.monotonic()))
        assert "Your spec:" in user and "Filter Kaapi" in user
        assert ("3D rules" in system) == (name == "Hero")  # only the scene's section gets the 3D rules
        if name == "Menu" and bad_menu:
            bad_menu.clear()
            return "DATA:\n```json\n{not json\n```"  # re-asked, not built
        return _section_reply(name)

    monkeypatch.setattr(llm, "complete", complete)
    pid = store.create()["id"]
    result = asyncio.run(engine.generate(pid, "a 3D landing page for a South Indian cafe called Filter Kaapi"))
    assert result["ok"], result
    first = [t for n, t in calls if n != "plan"][:4]
    assert calls[0][0] == "plan" and max(first) - min(first) < 0.15  # all sections were asked for at the same time
    assert [n for n, _ in calls].count("Menu") == 2  # the bad reply was asked again
    files = store.read_files(pid)
    assert files["src/App.jsx"] == split.app_jsx([{"name": n} for n in ("Header", "Hero", "Menu", "Footer")])
    assert '"Masala Dosa"' in files["src/data/site.js"] and '"name": "Filter Kaapi"' in files["src/data/site.js"]
    assert store.load_meta(pid)["versions"][-1]["summary"] == "Built a warm South Indian cafe site."
    assert "RoomEnvironment" in store.preview_dir(pid, 1).joinpath("bundle.js").read_text(encoding="utf-8")


def test_a_section_may_read_its_content_any_usual_way():
    assert split.reads_key("const { hours } = site;", "hours")
    assert split.reads_key("site?.hours.days.map(...)", "hours") and split.reads_key('site["hours"]', "hours")
    assert not split.reads_key("site.menu.items", "hours")


def test_dressed_up_labels_and_wrapped_content_are_accepted():
    raw = '**DATA:**\n```json\n{"about": {"heading": "Brewed for the early miles"}}\n```\n\n**NEW FILE: src/components/About.jsx**\n```jsx\nx\n```'
    data = split.unwrap(split._json(split._fenced("DATA", raw)), "about", "About")
    assert data == {"heading": "Brewed for the early miles"}
    assert split._json(split._fenced("DATA", "### DATA\n```json\n[1, 2]\n```")) == [1, 2]
    assert split.unwrap({"items": [1]}, "menu", "Menu") == {"items": [1]}  # a real field isn't unwrapped


def test_a_cut_off_component_is_asked_for_alone_with_the_content_kept(monkeypatch):
    replies = ['DATA:\n```json\n{"title": "Run, then coffee"}\n```\nNEW FILE: src/components/Hero.jsx\n```jsx\nimport { site } from "../data/site.js";\nexport default function He',
               '```jsx\nimport { site } from "../data/site.js";\nexport default function Hero() { return <h1>{site.hero.title}</h1>; }\n```']
    asks = []

    async def complete(system, user, tier, max_tokens=0, json_mode=False):
        asks.append(user)
        return replies.pop(0)

    monkeypatch.setattr(llm, "complete", complete)
    data, component, lane, _ = asyncio.run(split._section("architect", {"name": "Hero", "id": "hero", "key": "hero", "spec": "s", "fields": "title"},
                                                          [], "", {}, "a cafe", {}, False))
    assert data == {"title": "Run, then coffee"} and "site.hero.title" in component and "2 tries" in lane
    assert "is accepted" in asks[1] and "ONLY the component" in asks[1]
