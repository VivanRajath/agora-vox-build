"""The coding harness (backend/editor/harness.py) and the three.js developer."""
import asyncio

import pytest

from backend import builder, config, llm, site_template, store
from backend.editor import engine, harness, prompts
from backend.editor.router import route, wants_3d

needs_tools = pytest.mark.skipif(not builder.tools_ready(), reason="run scripts/setup_build_tools.sh")

CSS = """NEW FILE: src/index.css
```css
@import "tailwindcss";
@theme { --color-background: #fff7ec; --color-text: #2b1b12; --font-display: "Fraunces", serif; --font-sans: "Instrument Sans", sans-serif; }
body { @apply bg-background text-text font-sans; }
```
NEW FILE: src/data/site.js
```js
export const site = { name: "Sweet Crumbs", tagline: "Cakes baked this morning." };
```"""

BROKEN_APP = """NEW FILE: src/components/Hero.jsx
```jsx
import { site } from "../data/site.js";
export default function Hero() {
  return <section id="hero" data-section="hero" data-vox-id="Hero"><h1 className="font-display text-5xl">{site.name}</h1><p>{site.tagline}</p></section>;
}
```
NEW FILE: src/App.jsx
```jsx
import Hero from "./components/Hero.jsx";
import Footer from "./components/Footer.jsx";
export default function App() { return <main><Hero /><Footer /></main>; }
```"""

FIX = """NEW FILE: src/components/Footer.jsx
```jsx
import { Parallax, Reveal } from "../kit/motion.jsx";
export default function Footer() {
  return <footer id="footer" data-section="footer" data-vox-id="Footer" className="p-8"><Parallax speed={0.1}><Reveal>Sweet Crumbs</Reveal></Parallax></footer>;
}
```"""

# The hero a 3D site should have: the kit's scene behind the words, with motion.
KIT_HERO = """NEW FILE: src/components/Hero.jsx
```jsx
import { Scene3D } from "../kit/three.jsx";
import { Reveal } from "../kit/motion.jsx";
import { site } from "../data/site.js";
export default function Hero() {
  return <section id="hero" data-section="hero" data-vox-id="Hero" className="relative min-h-screen overflow-hidden"><Scene3D preset="rings" /><div className="relative z-10"><Reveal as="h1">{site.name}</Reveal></div></section>;
}
```"""


def _script(monkeypatch, replies: list, seen: list):
    """A fake developer that answers each harness step from a script."""
    async def chat(system, messages, tier, tools=None, max_tokens=0, json_mode=False, model=None):
        seen.append((tier, system, messages[0]["content"]))
        return llm.Reply(replies.pop(0) if replies else "DONE: Finished.")
    monkeypatch.setattr(llm, "chat", chat)


def _quiet_team(monkeypatch):
    from backend.editor import copywriter, fontknight, keywords, research

    async def brief(description):
        return {"business": "Sweet Crumbs", "sections": [{"id": "hero"}, {"id": "footer"}], "palette": {"primary": "#6b3e26"}, "images": []}

    async def pick(brief, description):
        return {"heading": "Fraunces", "body": "Instrument Sans", "link": site_template.DEFAULT_FONTS, "css": {"heading": "Fraunces", "body": "Instrument Sans"}, "icons": []}

    async def nothing(*a, **k):
        return {}

    async def no_images(pid, needs):
        return []

    monkeypatch.setattr(research, "brief", brief)
    monkeypatch.setattr(research, "find_images", no_images)
    monkeypatch.setattr(fontknight, "pick", pick)
    monkeypatch.setattr(copywriter, "write", nothing)
    monkeypatch.setattr(keywords, "plan", nothing)
    monkeypatch.setattr(config, "DESIGN_CRITIC", False)
    monkeypatch.setattr(config, "HARNESS", True)


# --- routing -------------------------------------------------------------------

@pytest.mark.parametrize("text,three_site,tier", [
    ("make a 3D website for my gym", False, "threejs"),
    ("add a three.js particle background", False, "threejs"),
    ("make the sphere spin faster", True, "threejs"),
    ("make the sphere spin faster", False, "jnr"),
    ("make the heading blue", True, "jnr"),
    ("add a gallery section", False, "snr"),
    ("redesign the whole site", False, "architect"),
])
def test_routing(text, three_site, tier):
    assert route(text, three_site) == tier


def test_3d_detection_does_not_fire_on_ordinary_words():
    assert wants_3d("An immersive 3D experience") and not wants_3d("a bakery with 3 dozen cakes")


# --- the loop ----------------------------------------------------------------------

@needs_tools
def test_new_site_is_written_built_fixed_and_finished(monkeypatch):
    _quiet_team(monkeypatch)
    seen = []
    _script(monkeypatch, [CSS, BROKEN_APP, FIX, "DONE: Built it.", "DONE: Built a warm bakery site with a hero and footer."], seen)
    pid = store.create()["id"]
    result = asyncio.run(engine.generate(pid, "a bakery called Sweet Crumbs"))
    assert result["ok"], result
    prompts_seen = [user for _, _, user in seen]
    assert "This is a new site" in prompts_seen[0] and "Your log so far:\n(nothing yet" in prompts_seen[0]
    # The missing Footer broke the build; the next step showed the error and the developer fixed it.
    assert "LATEST BUILD FAILED" in prompts_seen[2] and "Footer.jsx" in prompts_seen[2]
    assert "Latest build: passed." in prompts_seen[3]
    # The first DONE on a new site gets a review pass against the brief before it's accepted.
    assert "Not yet: review pass" in prompts_seen[4] and "the plan's sections: hero, footer" in prompts_seen[4]
    meta = store.load_meta(pid)
    assert meta["versions"][-1]["tier"] == "architect" and meta["kind"] == "site"
    assert meta["versions"][-1]["summary"] == "Built a warm bakery site with a hero and footer."
    files = store.read_files(pid)
    assert "src/components/Footer.jsx" in files and "Sweet Crumbs" in files["src/data/site.js"]
    assert store.preview_dir(pid, 1).joinpath("bundle.js").is_file()


@needs_tools
def test_done_is_refused_while_the_build_fails(monkeypatch):
    pid = store.create()["id"]
    seen = []
    _script(monkeypatch, [CSS + "\n" + BROKEN_APP + "\nDONE: All done.", FIX, "DONE: Fixed the footer."], seen)
    result = asyncio.run(harness.run(pid, "architect", "Build this website: a bakery", store.read_files(pid), fresh=True))
    assert result.ok and result.steps == 3 and result.summary == "Fixed the footer."
    assert "DONE refused: the build is failing" in seen[1][2]


def test_reads_open_files_and_failed_patches_reopen_them(monkeypatch):
    pid = store.create()["id"]
    files = store.read_files(pid)
    s = harness.Session(pid, "snr", "x", files)
    assert s.apply_reads("READ: src/App.jsx\nREAD: src/nope.jsx") == ["opened src/App.jsx", "READ src/nope.jsx: no such file"]
    assert "FILE: src/App.jsx" in s.open_block()
    notes = s.apply_changes("FILE: src/components/Hero.jsx\n<<<<<<< SEARCH\nnot in the file\n=======\nx\n>>>>>>> REPLACE")
    assert notes[0].startswith("FAILED patch src/components/Hero.jsx") and "src/components/Hero.jsx" in s.open
    assert s.apply_reads("CLOSE: src/App.jsx") == ["closed src/App.jsx"] and "src/App.jsx" not in s.open


def test_prompt_is_rebuilt_not_grown(monkeypatch):
    """Step 20 costs about what step 2 costs: the log is one line a step and open files have a budget."""
    pid = store.create()["id"]
    s = harness.Session(pid, "architect", "Build this website", store.read_files(pid))
    s.log = [f"step {i}: wrote src/components/Section{i}.jsx (2.0 KB); build passed" for i in range(60)]
    s.files.update({f"src/components/Big{i}.jsx": "x" * 5000 for i in range(20)})
    s.open = list(s.files)
    monkeypatch.setattr(config, "LLM_PROVIDER", "groq")
    s.budget = harness.budget()
    user = s.user(5)
    assert user.count("\nstep ") <= 25 and len(user) < 16000
    assert "Open but not shown this step" in user


def test_unused_components_are_pruned():
    files = {
        "src/App.jsx": 'import Hero from "./components/Hero.jsx";\nexport default function App() { return <Hero />; }',
        "src/components/Hero.jsx": 'import Badge from "./Badge.jsx";\nexport default function Hero() { return <Badge />; }',
        "src/components/Badge.jsx": "export default function Badge() { return null; }",
        "src/components/Starter.jsx": "export default function Starter() { return null; }",
        "src/index.css": "", "src/data/site.js": "",
    }
    assert sorted(harness.prune_unused(files)) == ["src/App.jsx", "src/components/Badge.jsx", "src/components/Hero.jsx", "src/data/site.js", "src/index.css"]


def test_gives_up_after_idle_replies(monkeypatch):
    pid = store.create()["id"]
    _script(monkeypatch, ["I think I'll make it nice.", "Hmm.", "Let me think."], [])
    result = asyncio.run(harness.run(pid, "snr", "make it nice", store.read_files(pid)))
    assert not result.ok and "no actions recognised" in result.log[0]


# --- three.js developer -----------------------------------------------------------

SCENE = """NEW FILE: src/components/HeroScene.jsx
```jsx
import { useEffect, useRef } from "react";
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";

export default function HeroScene() {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    let renderer;
    try { renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true }); } catch { return; }
    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 100);
    camera.position.z = 4;
    const mesh = new THREE.Mesh(new THREE.TorusKnotGeometry(1, 0.3, 128, 16), new THREE.MeshStandardMaterial({ color: "#6b3e26" }));
    scene.add(mesh, new THREE.AmbientLight(0xffffff, 1));
    const controls = new OrbitControls(camera, renderer.domElement);
    el.appendChild(renderer.domElement);
    let frame = requestAnimationFrame(function loop() { mesh.rotation.y += 0.01; controls.update(); renderer.render(scene, camera); frame = requestAnimationFrame(loop); });
    return () => { cancelAnimationFrame(frame); controls.dispose(); renderer.dispose(); el.removeChild(renderer.domElement); };
  }, []);
  return <div ref={ref} aria-hidden="true" className="absolute inset-0" />;
}
```
NEW FILE: src/components/Hero.jsx
```jsx
import HeroScene from "./HeroScene.jsx";
import { site } from "../data/site.js";
export default function Hero() {
  return <section id="hero" data-section="hero" data-vox-id="Hero" className="relative min-h-screen"><HeroScene /><h1 className="relative font-display text-6xl">{site.name}</h1></section>;
}
```
NEW FILE: src/App.jsx
```jsx
import Hero from "./components/Hero.jsx";
export default function App() { return <main><Hero /></main>; }
```"""


# A site with no 3D at all: what the live 3D developer first handed in.
FLAT_APP = """NEW FILE: src/components/Hero.jsx
```jsx
import { site } from "../data/site.js";
export default function Hero() {
  return <section id="hero" data-section="hero" data-vox-id="Hero"><h1>{site.name}</h1></section>;
}
```
NEW FILE: src/App.jsx
```jsx
import Hero from "./components/Hero.jsx";
export default function App() { return <main><Hero /></main>; }
```"""


@needs_tools
def test_3d_site_goes_to_the_threejs_developer_and_bundles_three(monkeypatch):
    _quiet_team(monkeypatch)
    seen = []
    _script(monkeypatch, [CSS, FLAT_APP, "DONE: Built it.", SCENE, "DONE: Built it.", KIT_HERO, "DONE: Built it.",
                          "DONE: Built a 3D bakery site with polished rings in the hero."], seen)
    pid = store.create()["id"]
    result = asyncio.run(engine.generate(pid, "a 3D website for Sweet Crumbs bakery"))
    assert result["ok"], result
    tier, system, _ = seen[0]
    assert tier == "threejs" and prompts.THREE_RULES in system and "Three.js Developer Soul" in system
    assert "<Scene3D" in system and "Motion kit" in system  # both kits are in the developer's rules
    # A flat site isn't accepted as a 3D site.
    assert "DONE refused, the task isn't met yet:" in seen[3][2] and "There is no 3D scene on the page" in seen[3][2]
    assert "Nothing on the page has depth while scrolling" in seen[3][2]  # and the page needs motion too
    # A hand-written scene that ignores the pointer and scroll (what made earlier sites look flat) isn't either.
    assert "ignores the pointer and scroll" in seen[5][2]
    assert "Not yet: review pass" in seen[7][2]
    meta = store.load_meta(pid)
    assert meta["kind"] == "3d" and meta["versions"][-1]["tier"] == "threejs"
    assert "src/components/HeroScene.jsx" not in store.read_files(pid)  # the abandoned scene was pruned
    bundle = store.preview_dir(pid, 1).joinpath("bundle.js").read_text(encoding="utf-8")
    assert "WebGLRenderer" in bundle and "RoomEnvironment" in bundle  # the kit's scene was bundled

    # On a 3D site, an edit about the scene goes back to the three.js developer, with the scene's file open.
    seen.clear()
    _script(monkeypatch, ['FILE: src/components/Hero.jsx\n<<<<<<< SEARCH\n<Scene3D preset="rings" />\n=======\n<Scene3D preset="rings" speed={2} />\n>>>>>>> REPLACE',
                          "DONE: The rings spin faster now."], seen)
    result = asyncio.run(engine.edit(pid, "make the shape spin faster"))
    assert result["ok"] and result["tier"] == "threejs", result
    assert "FILE: src/components/Hero.jsx" in seen[0][2]
    assert "speed={2}" in store.read_files(pid)["src/components/Hero.jsx"]


def test_module_level_webgl_fails_the_render_check_rule_is_in_the_prompt():
    assert "never at module level" in prompts.THREE_RULES and "Use the 3D scene kit first" in prompts.THREE_RULES
    assert "three/addons" in prompts.SITE_RULES and "src/kit/" in prompts.SITE_RULES


def test_section_check_needs_most_of_the_plan_on_the_page():
    check = engine.section_check({"sections": [{"id": s} for s in ("hero", "menu", "about", "visit", "footer")]})
    only_hero = {"src/App.jsx": "", "src/components/Hero.jsx": '<section id="hero" data-section="hero">'}
    problem = check(only_hero)[0]
    assert "Only 1 of the plan's 5 sections" in problem and "missing: menu, about, visit, footer" in problem
    most = {**only_hero, "src/components/Menu.jsx": "", "src/components/About.jsx": '<section id={"about"}>'}
    assert check(most) == []  # 3 of 5 is enough: a renamed section mustn't loop forever
    assert engine.section_check({"sections": [{"id": "hero"}]})(only_hero) == []


def test_fumbled_tool_calls_are_retried_with_a_plain_text_nudge(monkeypatch):
    pid = store.create()["id"]
    seen, calls = [], []

    async def chat(system, messages, tier, tools=None, max_tokens=0, json_mode=False, model=None):
        calls.append(messages[0]["content"])
        if len(calls) == 1:
            raise llm.LLMError("Model API error (400): Tool choice is none, but model called a tool")
        return llm.Reply("READ: src/App.jsx")

    monkeypatch.setattr(llm, "chat", chat)
    s = harness.Session(pid, "snr", "x", store.read_files(pid))
    assert asyncio.run(harness._ask(s, 1, 5, "Senior dev")) == "READ: src/App.jsx"
    assert "You have no tools" in calls[1] and "You have no tools" not in calls[0] and s.nudge == ""


@needs_tools
def test_a_model_that_stops_responding_falls_back_to_the_one_call_architect(monkeypatch):
    _quiet_team(monkeypatch)
    from backend.editor import engine as eng

    async def chat(*a, **k):
        raise llm.LLMError("Model API error (400): something permanent")

    full = CSS.replace("NEW FILE", "FILE") + "\n" + BROKEN_APP.replace("NEW FILE", "FILE") + "\n" + FIX.replace("NEW FILE", "FILE")

    async def complete(system, user, tier, max_tokens=0, json_mode=False):
        assert tier == "architect"
        return "SUMMARY: Built the site in one go.\n" + full

    monkeypatch.setattr(llm, "chat", chat)
    monkeypatch.setattr(llm, "complete", complete)
    pid = store.create()["id"]
    result = asyncio.run(eng.generate(pid, "a bakery called Sweet Crumbs"))
    assert result["ok"] and result["message"] == "Built the site in one go.", result


@pytest.mark.parametrize("text,setting,switch,three", [
    ("A landing page for a South Indian cafe called Filter Kaapi", "always", None, True),   # the default: modern 3D
    ("A landing page for a South Indian cafe called Filter Kaapi", "auto", None, False),
    ("A landing page for a South Indian cafe called Filter Kaapi", "always", False, False),  # the 3D switch is off
    ("A landing page for a cafe, no 3D please", "always", None, False),
    ("A minimal site for my law firm", "always", True, False),                              # the request's words win
    ("An immersive 3D site for a gym", "auto", None, True),
    ("An immersive 3D site for a gym", "never", None, False),                                # 3D turned off on this server
])
def test_new_sites_are_3d_by_default_unless_asked_otherwise(text, setting, switch, three):
    from backend.editor.router import site_is_3d
    assert site_is_3d(text, setting, switch) is three


def test_the_3d_switch_is_saved():
    from fastapi.testclient import TestClient
    from backend.main import app
    pid = store.create()["id"]
    client = TestClient(app)
    assert client.post(f"/api/projects/{pid}/three", json={"on": False}).json()["three"] is False
    assert client.post(f"/api/projects/{pid}/three", json={"on": "yes"}).status_code == 400
    assert "site_3d" in client.get("/api/config").json()


def test_a_job_switches_away_from_a_model_that_fakes_tool_calls(monkeypatch):
    pid = store.create()["id"]
    models = []

    async def chat(system, messages, tier, tools=None, max_tokens=0, json_mode=False, model=None):
        models.append(model)
        if model is None:
            raise llm.LLMError("Model API error (400): Tool choice is none, but model called a tool")
        return llm.Reply("READ: src/App.jsx")

    monkeypatch.setattr(llm, "chat", chat)
    monkeypatch.setattr(config, "LLM_PROVIDER", "groq")
    monkeypatch.setattr(config, "HARNESS_STEADY_MODEL", "")
    s = harness.Session(pid, "architect", "x", store.read_files(pid))
    assert asyncio.run(harness._ask(s, 1, 5, "Architect")) == "READ: src/App.jsx"
    assert models == [None, config.DEFAULT_MODELS["groq"]["jnr"]] and s.model == config.DEFAULT_MODELS["groq"]["jnr"]
    asyncio.run(harness._ask(s, 2, 5, "Architect"))
    assert models[-1] == s.model  # the rest of the job stays on the steady model


def test_section_names_match_across_spellings():
    """The researcher said best_sellers, the planner best-sellers, the component BestSellers.jsx: the same section."""
    check = engine.section_check({"sections": [{"id": s} for s in ("hero", "best_sellers", "morning_brews", "location_hours")]})
    files = {"src/components/Hero.jsx": '<section id="hero">', "src/components/BestSellers.jsx": '<section id="best-sellers">',
             "src/components/MorningBrews.jsx": "<section>", "src/components/LocationHours.jsx": '<section data-section="location-hours">'}
    assert check(files) == []
