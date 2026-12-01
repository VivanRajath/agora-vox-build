"""build-doctor: known build errors cured by code (backend/doctor.py) and the doctor agent (editor/doctor.py)."""
import asyncio

import pytest

from backend import builder, doctor, llm, site_template, store
from backend.editor import harness

needs_tools = pytest.mark.skipif(not builder.tools_ready(), reason="run scripts/setup_build_tools.sh")


def _site(**components):
    files = {**site_template.STARTER_FILES, **site_template.fixed_files("Test", "")}
    files.update(components)
    return files


# --- known errors, cured by code -------------------------------------------------

def test_lucide_knows_its_icons_and_has_no_brand_logos():
    icons = doctor.lucide_icons()
    assert {"Camera", "MapPin", "AtSign"} <= icons and "Instagram" not in icons
    assert doctor.substitute_icon("Instagram") == "Camera" and doctor.substitute_icon("Facebook") == "ThumbsUp"
    assert doctor.substitute_icon("MapPinn") == "MapPin"  # a typo gets the nearest real icon


def test_missing_brand_icon_is_aliased_to_a_real_one():
    files = {"src/components/Footer.jsx": 'import { Instagram, MapPin as Pin } from "lucide-react";\nexport default function Footer() { return <Instagram />; }'}
    error = 'X [ERROR] No matching export in "../../runtime/node_modules/lucide-react/dist/esm/lucide-react.mjs" for import "Instagram"'
    fixed, notes = doctor.heal(files, error)
    assert 'import { Camera as Instagram, MapPin as Pin } from "lucide-react"' in fixed["src/components/Footer.jsx"]
    assert "<Instagram />" in fixed["src/components/Footer.jsx"] and "no Instagram icon; used Camera" in notes[0]


@needs_tools
def test_a_real_build_with_a_brand_icon_passes_after_the_doctor(tmp_path):
    files = _site(**{
        "src/components/Hero.jsx": 'import { Instagram, Facebook } from "lucide-react";\nexport default function Hero() { return <section id="hero"><Instagram /><Facebook /></section>; }\n',
    })
    result = asyncio.run(builder.build(files, tmp_path, None, "Test", ""))
    builder.discard(result)
    assert result.ok, result.errors
    assert "Camera as Instagram" in result.files["src/components/Hero.jsx"] and "ThumbsUp as Facebook" in result.files["src/components/Hero.jsx"]
    assert len(result.doctor) == 2


def test_css_pasted_into_a_component_is_taken_out():
    files = {"src/components/Footer.jsx": '@import "tailwindcss";\n@apply p-4;\nexport default function Footer() { return <footer>Hi, mail us at a@b.co</footer>; }'}
    error = 'X [ERROR] Expected identifier but found "@"\n\n    src/components/Footer.jsx:1:0:'
    fixed, notes = doctor.heal(files, error)
    assert fixed["src/components/Footer.jsx"].startswith("export default function Footer()") and "a@b.co" in fixed["src/components/Footer.jsx"]
    # A file that is only CSS has nothing to save: no cure, just the diagnosis.
    assert doctor.heal({"src/components/Footer.jsx": "@apply p-4;"}, error) is None
    assert "CSS belongs in src/index.css" in doctor.diagnose(error)


def test_wrong_import_path_is_corrected():
    files = {"src/App.jsx": 'import Footer from "./components/footer";\n', "src/components/Footer.jsx": "export default function Footer() {}"}
    error = 'X [ERROR] Could not resolve "./components/footer"\n\n    src/App.jsx:1:19:'
    fixed, notes = doctor.heal(files, error)
    assert 'from "./components/Footer.jsx"' in fixed["src/App.jsx"]
    # A file that truly doesn't exist isn't invented: the developer gets told what to do.
    assert doctor.heal({"src/App.jsx": 'import X from "./components/Nope.jsx";'}, 'Could not resolve "./components/Nope.jsx"\n src/App.jsx:1:1') is None
    assert "Write that file with NEW FILE" in doctor.diagnose('Could not resolve "./components/Nope.jsx"')


def test_missing_exports_are_added():
    site = 'export const site = {\n  name: "Cafe",\n  menu: [{ name: "Dosa" }],\n};\n'
    fixed, _ = doctor.heal({"src/data/site.js": site}, 'No matching export in "src/data/site.js" for import "menu"')
    assert fixed["src/data/site.js"].endswith("export const menu = site.menu;\n")
    assert doctor.heal({"src/data/site.js": site}, 'No matching export in "src/data/site.js" for import "reviews"') is None
    comp = {"src/components/Hero.jsx": "export function Hero() { return null; }"}
    fixed, _ = doctor.heal(comp, 'No matching export in "src/components/Hero.jsx" for import "default"')
    assert fixed["src/components/Hero.jsx"].endswith("export default Hero;\n")


def test_duplicate_imports_are_removed():
    files = {"src/App.jsx": 'import Hero from "./components/Hero.jsx";\nimport Hero from "./components/Hero.jsx";\nexport default function App() {}'}
    fixed, _ = doctor.heal(files, 'X [ERROR] The symbol "Hero" has already been declared\n\n    src/App.jsx:2:7:')
    assert fixed["src/App.jsx"].count("import Hero") == 1


def test_errors_without_a_safe_cure_get_a_diagnosis():
    assert "closing tag doesn't match" in doctor.diagnose('X [ERROR] Unexpected closing "main" tag does not match opening fragment tag')
    assert "lucide-react instead of react-icons" in doctor.diagnose("src/App.jsx: import 'react-icons/fa' is not allowed")
    assert doctor.diagnose("something nobody has seen") == ""


@needs_tools
def test_build_errors_carry_the_diagnosis(tmp_path):
    files = _site(**{"src/App.jsx": 'import { FaBeer } from "react-icons/fa";\nexport default function App() { return <FaBeer />; }\n'})
    result = asyncio.run(builder.build(files, tmp_path, None, "Test", ""))
    builder.discard(result)
    assert not result.ok and "Build doctor: That package isn't installed" in result.errors


# --- cut-off replies ----------------------------------------------------------------

def test_only_complete_files_are_kept_from_a_cut_off_reply():
    partial = 'NEW FILE: src/index.css\n```css\nbody {}\n```\nNEW FILE: src/data/site.js\n```js\nexport const site = {\n  name: "Caf'
    kept = harness.complete_part(partial)
    assert kept.endswith("body {}\n```") and "site.js" not in kept
    assert harness.complete_part("NEW FILE: x\n```jsx\nhalf") == ""


def test_harness_keeps_complete_files_when_the_reply_is_cut_off(monkeypatch):
    pid = store.create()["id"]
    replies = []

    async def chat(system, messages, tier, tools=None, max_tokens=0, json_mode=False, model=None):
        replies.append(messages[0]["content"])
        if len(replies) == 1:
            raise llm.LLMTruncated("cut", 'NEW FILE: src/index.css\n```css\n@import "tailwindcss";\n```\nNEW FILE: src/App.jsx\n```jsx\nexport def')
        raise llm.LLMError("stop here")

    monkeypatch.setattr(llm, "chat", chat)

    async def fake_build(self):
        self.build_ok, self.dirty = True, False
        return "build passed"

    monkeypatch.setattr(harness.Session, "build", fake_build)
    result = asyncio.run(harness.run(pid, "snr", "x", store.read_files(pid)))
    assert "kept the complete files: wrote src/index.css" in result.log[0]
    assert result.files["src/index.css"].startswith('@import "tailwindcss";')


# --- the doctor agent -----------------------------------------------------------------

def test_the_same_error_twice_calls_the_doctor_agent(monkeypatch):
    from backend.editor import doctor as agent
    pid = store.create()["id"]
    s = harness.Session(pid, "architect", "x", store.read_files(pid))
    s.build_ok, s.build_error, s.repeats = False, "X [ERROR] Something odd\n\n    src/App.jsx:1:1:", 2
    called = []

    async def consult(files, error):
        called.append(error)
        return {**files, "src/App.jsx": "export default function App() { return null; }\n"}, "Fixed the odd thing."

    async def fake_build(self):
        self.build_ok, self.dirty = True, False
        return "build passed"

    monkeypatch.setattr(agent, "consult", consult)
    monkeypatch.setattr(harness.Session, "build", fake_build)
    note = asyncio.run(s.consult_doctor())
    assert note == "build doctor: Fixed the odd thing.; build passed" and len(called) == 1
    s.build_ok = False
    assert asyncio.run(s.consult_doctor()) == ""  # once per error, not every step


def test_doctor_agent_sees_only_the_failing_files_and_patches(monkeypatch):
    from backend.editor import doctor as agent
    files = {"src/App.jsx": 'import Hero from "./components/Hero.jsx";\nexport default function App() { return <Hero/>; }\n',
             "src/components/Hero.jsx": "export default function Hero() { return <section>{oops}</section>; }\n",
             "src/components/Menu.jsx": "export default function Menu() {}\n", "src/data/site.js": "export const site = {};\n"}
    seen = {}

    async def complete(system, user, tier, max_tokens=0, json_mode=False):
        seen["tier"], seen["system"], seen["user"] = tier, system, user
        return ("SUMMARY: Removed the undefined variable.\nFILE: src/components/Hero.jsx\n<<<<<<< SEARCH\n"
                "<section>{oops}</section>\n=======\n<section />\n>>>>>>> REPLACE")

    monkeypatch.setattr(llm, "complete", complete)
    fixed, what = asyncio.run(agent.consult(files, "ReferenceError: oops is not defined\n at Hero (src/components/Hero.jsx:1:40)"))
    assert seen["tier"] == "doctor" and "Build Doctor Soul" in seen["system"]
    assert "FILE: src/components/Hero.jsx" in seen["user"] and "FILE: src/components/Menu.jsx" not in seen["user"]
    assert "<section />" in fixed["src/components/Hero.jsx"] and what == "Removed the undefined variable."


def test_react_router_links_become_plain_anchors():
    files = {"src/components/Header.jsx": 'import { Link, NavLink } from "react-router-dom";\nexport default function Header() {\n  return <nav><Link to="#menu">Menu</Link><NavLink to="#visit" end>Visit</NavLink></nav>;\n}\n'}
    fixed, notes = doctor.heal(files, "src/components/Header.jsx: import 'react-router-dom' is not allowed (only react...)")
    text = fixed["src/components/Header.jsx"]
    assert "react-router" not in text and '<a href="#menu">Menu</a>' in text and '<a href="#visit">Visit</a>' in text
    assert "no router" in notes[0]


def test_a_missing_field_on_the_crash_line_becomes_optional():
    files = {"src/components/Header.jsx": 'export default function Header() {\n  return <nav>{site.nav.map((item) => (\n    <a key={item.label} href={item.link.to}>{item.label}</a>\n  ))}</nav>;\n}\n'}
    error = "TypeError: Cannot read properties of undefined (reading 'to')\nat Header (src/components/Header.jsx:3:40)"
    fixed, notes = doctor.heal(files, error)
    assert "href={item.link?.to}" in fixed["src/components/Header.jsx"] and "line 3" in notes[0]
    assert "item.label" in fixed["src/components/Header.jsx"]  # other lines untouched


def test_unknown_kit_exports_and_at_keys():
    from backend import site_template
    files = {**site_template.KIT_FILES,
             "src/components/Menu.jsx": 'import { Stagger, FadeUp } from "../kit/motion.jsx";\nexport default function Menu() { return <FadeUp />; }'}
    fixed, notes = doctor.heal(files, 'X [ERROR] No matching export in "src/kit/motion.jsx" for import "FadeUp"\n\n    src/components/Menu.jsx:1:19:')
    assert "Reveal as FadeUp" in fixed["src/components/Menu.jsx"] and "the kit has no FadeUp" in notes[0]
    js = {"src/data/site.js": 'export const site = {\n  schema: { @type: "CafeOrCoffeeShop", name: "Loka" },\n};\n'}
    fixed, _ = doctor.heal(js, 'X [ERROR] Expected identifier but found "@"\n\n    src/data/site.js:2:12:')
    assert '"@type": "CafeOrCoffeeShop"' in fixed["src/data/site.js"]


@pytest.mark.skipif(not builder.tools_ready() or not builder.NODE, reason="build tools")
def test_the_render_check_sees_crashes_on_pages_that_use_the_motion_kit(tmp_path):
    """framer-motion used to crash first inside the check (no addEventListener), which hid real page crashes."""
    files = _site(**{"src/App.jsx": 'import { Reveal } from "./kit/motion.jsx";\nimport { site } from "./data/site.js";\n'
                                    'export default function App() {\n  const { contact } = site.footer;\n  return <Reveal>{contact}</Reveal>;\n}\n'})
    files["src/data/site.js"] = "export const site = {};\n"
    # The exact crash from the live Coffee Loka site: now seen by the check, and cured by the doctor.
    result = asyncio.run(builder.build(files, tmp_path, None, "Test", ""))
    builder.discard(result)
    assert result.ok and "site.footer ?? {}" in result.files["src/App.jsx"] and "destructured" in result.doctor[0]
    # A crash with no cure fails the build, with the error for the developer.
    files["src/App.jsx"] = 'import { Reveal } from "./kit/motion.jsx";\nexport default function App() {\n  throw new Error("boom");\n}\n'
    result = asyncio.run(builder.build(files, tmp_path, None, "Test", ""))
    builder.discard(result)
    assert not result.ok and "crashes when it renders" in result.errors and "src/App.jsx" in result.errors


def test_every_read_of_a_missing_object_becomes_optional_at_once():
    files = {"src/components/Footer.jsx": "export default function Footer() {\n  const { contact } = site.footer ?? {};\n"
                                          "  return <p>{contact.address}{contact.hours}<a href={contact.email}>{contact.phone}</a></p>;\n}\n"}
    fixed, notes = doctor.heal(files, "TypeError: Cannot read properties of undefined (reading 'address')\nat Footer (src/components/Footer.jsx:3:16)")
    text = fixed["src/components/Footer.jsx"]
    assert "contact?.address" in text and "contact?.hours" in text and "contact?.email" in text and "contact?.phone" in text
    assert "contact is missing" in notes[0]
