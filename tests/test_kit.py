"""The 3D scene kit and the motion kit (backend/kit/*.jsx) that ship inside every site."""
import asyncio

import pytest

from backend import builder, site_template

needs_tools = pytest.mark.skipif(not builder.tools_ready(), reason="run scripts/setup_build_tools.sh")

GALLERY = """import { Scene3D, PRESETS } from "./kit/three.jsx";
import { Reveal, Stagger, Parallax, ParallaxImage, ScrollProgress, Magnetic, Tilt, Marquee, CountUp, StickyScroll } from "./kit/motion.jsx";

export default function App() {
  return (
    <main>
      <ScrollProgress />
      {PRESETS.map((p) => (
        <section key={p} id={p} className="relative h-screen overflow-hidden">
          <Scene3D preset={p} colors={["#c0603c", "#f4e1c1", "#2f6f5e"]} />
          <div className="relative z-10"><Reveal as="h2">{p}</Reveal></div>
        </section>
      ))}
      <Scene3D preset="glass" />
      <Stagger className="grid" gap={0.1}><p>a</p><p>b</p></Stagger>
      <Parallax speed={0.3}><p>depth</p></Parallax>
      <ParallaxImage src="images/x.jpg" alt="x" className="h-64" />
      <Magnetic><a href="#x">Order</a></Magnetic>
      <Tilt><div>card</div></Tilt>
      <Marquee><span>dosa</span><span>idli</span></Marquee>
      <CountUp to={1200} suffix="+" />
      <StickyScroll>{(progress) => <div>{typeof progress}</div>}</StickyScroll>
    </main>
  );
}
"""


def test_kits_are_fixed_files_the_model_cannot_write():
    from backend.editor import patches
    assert {"src/kit/three.jsx", "src/kit/motion.jsx"} <= set(site_template.FIXED_FILES)
    assert not site_template.LLM_FILE_RE.match("src/kit/three.jsx")
    with pytest.raises(patches.EditFailed):
        patches.check_path("src/kit/three.jsx")
    files = site_template.fixed_files("Test", "")
    assert "export function Scene3D" in files["src/kit/three.jsx"] and "export function Parallax" in files["src/kit/motion.jsx"]


def test_every_scene_has_the_safeguards():
    kit = site_template.KIT_FILES["src/kit/three.jsx"]
    for must in ("RoomEnvironment", "pointermove", "addEventListener(\"scroll\"", "IntersectionObserver", "prefers-reduced-motion",
                 "ResizeObserver", "dispose()", "pointerEvents: \"none\"", "setPixelRatio(Math.min"):
        assert must in kit, must
    for preset in ("particles", "glass", "blob", "globe", "waves", "steam", "rings", "shapes"):
        assert f"function {preset}(" in kit


@needs_tools
def test_every_preset_and_motion_helper_builds_and_renders(tmp_path):
    files = {**site_template.STARTER_FILES, **site_template.fixed_files("Test", ""), "src/App.jsx": GALLERY}
    result = asyncio.run(builder.build(files, tmp_path, None, "Test", ""))
    builder.discard(result)
    assert result.ok, result.errors
    assert not result.doctor  # the kit needs no fixing


# --- quality checks ---------------------------------------------------------------

# What the "Lens and Layers" hero looked like: black metal rings, OrbitControls behind pointer-events-none,
# nothing listening to the pointer or scroll.
LENS_SCENE = '''import { useEffect, useRef } from "react";
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
export default function HeroScene() {
  const ref = useRef(null);
  useEffect(() => {
    const material = new THREE.MeshStandardMaterial({ color: 0x000000, metalness: 0.6 });
    material.color.setHex(0x111111);
    const controls = new OrbitControls(camera, renderer.domElement);
  }, []);
  return <div ref={ref} className="absolute inset-0 pointer-events-none" aria-hidden="true" />;
}'''


def test_quality_checks_catch_the_flat_3d_hero():
    from backend.editor import quality
    files = {
        "src/components/HeroScene.jsx": LENS_SCENE,
        "src/components/Hero.jsx": 'import HeroScene from "./HeroScene.jsx";\nexport default function Hero() { return <section id="hero"><HeroScene /></section>; }',
    }
    problems = " ".join(quality.three_problems(files))
    assert "OrbitControls on a canvas with pointer-events none" in problems
    assert "ignores the pointer and scroll" in problems
    assert "near-black colours with no environment lighting" in problems


def test_quality_checks_pass_a_kit_hero_and_catch_a_covering_photo():
    from backend.editor import quality
    good = {"src/components/Hero.jsx": '<section id="hero"><img src="a.jpg" className="absolute inset-0 opacity-20" /><Scene3D preset="steam" /></section>'}
    assert quality.three_problems(good) == []
    covered = {"src/components/Hero.jsx": '<section id="hero"><Scene3D preset="steam" /><img src="a.jpg" className="absolute inset-0 w-full" /></section>'}
    assert "drawn on top of the 3D scene" in quality.three_problems(covered)[0]
    elsewhere = {"src/components/Hero.jsx": '<section id="hero"><h1>Hi</h1></section>', "src/components/Cta.jsx": "<Scene3D />"}
    assert "isn't in the hero" in quality.three_problems(elsewhere)[0]
    # The kit file itself imports three; that alone isn't a scene on the page.
    assert not quality.uses_three({"src/kit/three.jsx": 'import * as THREE from "three";', "src/components/Hero.jsx": "<h1/>"})


def test_motion_checks():
    from backend.editor import quality
    still = {f"src/components/{n}.jsx": f'<section id="{n.lower()}"><h2>x</h2></section>' for n in ("Hero", "Menu", "About", "Visit")}
    problems = quality.motion_problems(still)
    assert "Most sections have no motion" in problems[0] and "Nothing on the page has depth" in problems[1]
    moving = {p: t.replace("<h2>x</h2>", "<Reveal><h2>x</h2></Reveal>") for p, t in still.items()}
    moving["src/components/About.jsx"] += '<ParallaxImage src="a.jpg" />'
    assert quality.motion_problems(moving) == []
