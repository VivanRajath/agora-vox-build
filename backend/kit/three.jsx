// Vox Build 3D kit: tested three.js scenes for hero sections. Fixed file: written by Vox Build, not by the model.
//
//   import { Scene3D } from "../kit/three.jsx";
//   <section className="relative min-h-screen overflow-hidden">
//     <Scene3D preset="glass" />                        {/* fills the section, behind the content */}
//     <div className="relative z-10">...headline...</div>
//   </section>
//
// Presets: particles, glass, blob, globe, waves, steam, rings, shapes.
// Every scene: studio environment lighting, eased pointer parallax (the canvas never blocks clicks),
// a camera that moves with scroll, paused off screen and in hidden tabs, one still frame for
// prefers-reduced-motion, a gradient fallback without WebGL, and full cleanup on unmount.
// Colours: the `colors` prop, else the site's theme (--color-primary, --color-accent...).
import { useEffect, useRef } from "react";
import * as THREE from "three";
import { RoomEnvironment } from "three/addons/environments/RoomEnvironment.js";

export const PRESETS = ["particles", "glass", "blob", "globe", "waves", "steam", "rings", "shapes"];

const THEME_VARS = ["--color-primary", "--color-accent", "--color-secondary", "--color-highlight", "--color-surface", "--color-text"];
const DEFAULT_COLORS = ["#7c5cff", "#ff7ab6", "#3ec5ff", "#ffd36e"];

function themeColors() {
  const css = getComputedStyle(document.documentElement);
  const found = THEME_VARS.map((name) => css.getPropertyValue(name).trim()).filter((v) => /^#|^rgb|^hsl|^oklch/.test(v));
  return found.length >= 2 ? found : DEFAULT_COLORS;
}

function toColor(value) {
  const color = new THREE.Color();
  try {
    color.setStyle(value);
  } catch {
    color.set("#888888");
  }
  return color;
}

function pageIsDark() {
  const bg = getComputedStyle(document.body).backgroundColor || "";
  const m = bg.match(/\d+(\.\d+)?/g);
  if (!m || m.length < 3) return false;
  const [r, g, b] = m.map(Number);
  return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255 < 0.45;
}

const rand = (a, b) => a + Math.random() * (b - a);

// ---------------------------------------------------------------------------
// Presets: each returns { group, update(t, state, dt) }.
// ---------------------------------------------------------------------------

function particles({ palette, density, dark }) {
  const group = new THREE.Group();
  const count = Math.round(7000 * density);
  const positions = new Float32Array(count * 3);
  const colors = new Float32Array(count * 3);
  const arms = 3;
  for (let i = 0; i < count; i++) {
    const radius = Math.pow(Math.random(), 0.7) * 4.5;
    const angle = ((i % arms) / arms) * Math.PI * 2 + radius * 0.9;
    const spread = 0.35 * radius * Math.pow(Math.random(), 2);
    positions[i * 3] = Math.cos(angle) * radius + rand(-spread, spread);
    positions[i * 3 + 1] = rand(-spread, spread) * 0.5;
    positions[i * 3 + 2] = Math.sin(angle) * radius + rand(-spread, spread);
    const c = palette[0].clone().lerp(palette[1], radius / 4.5);
    colors.set([c.r, c.g, c.b], i * 3);
  }
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute("color", new THREE.BufferAttribute(colors, 3));
  const material = new THREE.PointsMaterial({
    size: dark ? 0.035 : 0.05, vertexColors: true, transparent: true, opacity: dark ? 0.9 : 0.85,
    depthWrite: false, blending: dark ? THREE.AdditiveBlending : THREE.NormalBlending, sizeAttenuation: true,
  });
  group.add(new THREE.Points(geometry, material));
  group.rotation.x = 0.55;
  return {
    group,
    update(t, s) {
      group.rotation.y = t * 0.08;
      group.rotation.x = 0.55 + s.py * 0.15;
    },
  };
}

function glass({ palette, density }) {
  const group = new THREE.Group();
  const shapes = [
    new THREE.IcosahedronGeometry(0.9, 0), new THREE.TorusKnotGeometry(0.55, 0.2, 160, 24), new THREE.TorusGeometry(0.62, 0.24, 48, 96),
    new THREE.OctahedronGeometry(0.85, 0), new THREE.SphereGeometry(0.62, 64, 64), new THREE.CapsuleGeometry(0.35, 0.8, 8, 24),
  ];
  const items = [];
  const n = Math.max(4, Math.round(8 * density));
  for (let i = 0; i < n; i++) {
    const material = new THREE.MeshPhysicalMaterial({
      color: palette[i % palette.length], metalness: 0.05, roughness: 0.12, transmission: 0.55, thickness: 1.2,
      ior: 1.4, iridescence: 0.7, iridescenceIOR: 1.3, clearcoat: 1, clearcoatRoughness: 0.08, envMapIntensity: 1.4,
    });
    const mesh = new THREE.Mesh(shapes[i % shapes.length], material);
    const angle = (i / n) * Math.PI * 2;
    mesh.position.set(Math.cos(angle) * rand(1.8, 3.4), rand(-1.6, 1.6), Math.sin(angle) * rand(0.5, 1.5) - 0.8);
    mesh.scale.setScalar(rand(0.55, 1.1));
    mesh.rotation.set(rand(0, 6), rand(0, 6), 0);
    items.push({ mesh, base: mesh.position.y, phase: rand(0, 6), spin: rand(0.15, 0.45) });
    group.add(mesh);
  }
  const key = new THREE.DirectionalLight(0xffffff, 2.2);
  key.position.set(3, 4, 5);
  group.add(key, new THREE.AmbientLight(0xffffff, 0.35));
  return {
    group,
    update(t, s, dt) {
      for (const it of items) {
        it.mesh.rotation.x += dt * it.spin;
        it.mesh.rotation.y += dt * it.spin * 0.7;
        it.mesh.position.y = it.base + Math.sin(t * 0.9 + it.phase) * 0.22;
      }
      group.rotation.y = s.px * 0.25;
    },
  };
}

const BLOB_VERTEX = `
uniform float uTime; uniform float uAmp;
varying vec3 vNormal; varying vec3 vView; varying float vShift;
void main() {
  vec3 p = position;
  float d = sin(p.x * 2.1 + uTime) * sin(p.y * 2.4 + uTime * 1.3) * sin(p.z * 1.8 + uTime * 0.8)
          + 0.5 * sin(p.x * 4.3 - uTime * 1.1) * sin(p.y * 3.7 + uTime * 0.6);
  p += normal * d * uAmp;
  vShift = d;
  vNormal = normalize(normalMatrix * normal);
  vec4 mv = modelViewMatrix * vec4(p, 1.0);
  vView = -mv.xyz;
  gl_Position = projectionMatrix * mv;
}`;
const BLOB_FRAGMENT = `
uniform vec3 uA; uniform vec3 uB; uniform vec3 uC;
varying vec3 vNormal; varying vec3 vView; varying float vShift;
void main() {
  float rim = pow(1.0 - max(dot(normalize(vNormal), normalize(vView)), 0.0), 2.2);
  vec3 color = mix(uA, uB, clamp(vShift * 0.6 + 0.5, 0.0, 1.0));
  color = mix(color, uC, rim * 0.85);
  gl_FragColor = vec4(color, 1.0);
  #include <tonemapping_fragment>
  #include <colorspace_fragment>
}`;

function blob({ palette }) {
  const group = new THREE.Group();
  const uniforms = {
    uTime: { value: 0 }, uAmp: { value: 0.28 },
    uA: { value: palette[0] }, uB: { value: palette[1] }, uC: { value: palette[2] || palette[0] },
  };
  const mesh = new THREE.Mesh(new THREE.SphereGeometry(1.7, 160, 160), new THREE.ShaderMaterial({ uniforms, vertexShader: BLOB_VERTEX, fragmentShader: BLOB_FRAGMENT }));
  group.add(mesh);
  return {
    group,
    update(t, s) {
      uniforms.uTime.value = t;
      uniforms.uAmp.value = 0.24 + Math.abs(s.px) * 0.12;
      mesh.rotation.y = t * 0.12;
      mesh.rotation.x = s.py * 0.3;
      mesh.scale.setScalar(1 + Math.sin(t * 0.6) * 0.03);
    },
  };
}

function globe({ palette, density }) {
  const group = new THREE.Group();
  const R = 1.9;
  const n = Math.round(2200 * density);
  const positions = new Float32Array(n * 3);
  for (let i = 0; i < n; i++) {
    const y = 1 - (i / (n - 1)) * 2;
    const r = Math.sqrt(1 - y * y);
    const phi = i * Math.PI * (3 - Math.sqrt(5));
    positions.set([Math.cos(phi) * r * R, y * R, Math.sin(phi) * r * R], i * 3);
  }
  const dots = new THREE.BufferGeometry();
  dots.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  group.add(new THREE.Points(dots, new THREE.PointsMaterial({ color: palette[0], size: 0.03, transparent: true, opacity: 0.9 })));
  const wire = new THREE.LineSegments(
    new THREE.WireframeGeometry(new THREE.IcosahedronGeometry(R * 1.005, 3)),
    new THREE.LineBasicMaterial({ color: palette[1], transparent: true, opacity: 0.18 }),
  );
  group.add(wire);
  const pulses = [];
  const pulseGeometry = new THREE.SphereGeometry(0.045, 12, 12);
  for (let i = 0; i < Math.round(14 * density); i++) {
    const a = new THREE.Vector3().randomDirection().multiplyScalar(R);
    const b = new THREE.Vector3().randomDirection().multiplyScalar(R);
    const mid = a.clone().add(b).normalize().multiplyScalar(R * rand(1.3, 1.6));
    const curve = new THREE.QuadraticBezierCurve3(a, mid, b);
    const color = palette[(i % (palette.length - 1)) + 1] || palette[1];
    group.add(new THREE.Line(new THREE.BufferGeometry().setFromPoints(curve.getPoints(48)), new THREE.LineBasicMaterial({ color, transparent: true, opacity: 0.55 })));
    const pulse = new THREE.Mesh(pulseGeometry, new THREE.MeshBasicMaterial({ color }));
    group.add(pulse);
    pulses.push({ curve, pulse, offset: Math.random(), speed: rand(0.15, 0.35) });
  }
  group.rotation.z = 0.35;
  return {
    group,
    update(t, s) {
      group.rotation.y = t * 0.12 + s.px * 0.3;
      for (const p of pulses) p.pulse.position.copy(p.curve.getPoint((t * p.speed + p.offset) % 1));
    },
  };
}

const WAVES_VERTEX = `
uniform float uTime; uniform float uSize;
varying float vHeight;
void main() {
  vec3 p = position;
  p.y = sin(p.x * 0.55 + uTime) * 0.45 + cos(p.z * 0.5 + uTime * 0.8) * 0.45 + sin((p.x + p.z) * 0.3 + uTime * 0.5) * 0.3;
  vHeight = p.y;
  vec4 mv = modelViewMatrix * vec4(p, 1.0);
  gl_PointSize = uSize * (6.0 / -mv.z);
  gl_Position = projectionMatrix * mv;
}`;
const WAVES_FRAGMENT = `
uniform vec3 uA; uniform vec3 uB;
varying float vHeight;
void main() {
  float d = length(gl_PointCoord - 0.5);
  if (d > 0.5) discard;
  gl_FragColor = vec4(mix(uA, uB, clamp(vHeight * 0.6 + 0.5, 0.0, 1.0)), 1.0 - d * 1.6);
  #include <colorspace_fragment>
}`;

function waves({ palette, density }) {
  const group = new THREE.Group();
  const side = Math.round(140 * Math.sqrt(density));
  const positions = new Float32Array(side * side * 3);
  for (let x = 0; x < side; x++) {
    for (let z = 0; z < side; z++) {
      positions.set([(x / side - 0.5) * 16, 0, (z / side - 0.5) * 16], (x * side + z) * 3);
    }
  }
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  const uniforms = { uTime: { value: 0 }, uSize: { value: 6 }, uA: { value: palette[0] }, uB: { value: palette[1] } };
  group.add(new THREE.Points(geometry, new THREE.ShaderMaterial({ uniforms, vertexShader: WAVES_VERTEX, fragmentShader: WAVES_FRAGMENT, transparent: true, depthWrite: false })));
  group.position.y = -1.4;
  group.rotation.x = 0.18;
  return {
    group,
    update(t, s) {
      uniforms.uTime.value = t;
      group.rotation.y = s.px * 0.15;
    },
  };
}

const STEAM_VERTEX = `
uniform float uTime; uniform float uSize;
attribute float aSeed;
varying float vAlpha; varying float vMix;
void main() {
  float life = fract(aSeed * 7.13 + uTime * (0.08 + aSeed * 0.06));
  vec3 p = position;
  p.y = -1.6 + life * 4.2;
  p.x += sin(life * 6.0 + aSeed * 40.0) * 0.35 * life + sin(uTime * 0.7 + aSeed * 10.0) * 0.1;
  vAlpha = sin(life * 3.14159) * 0.85;
  vMix = life;
  vec4 mv = modelViewMatrix * vec4(p, 1.0);
  gl_PointSize = uSize * (0.4 + life * 1.6) * (6.0 / -mv.z);
  gl_Position = projectionMatrix * mv;
}`;
const STEAM_FRAGMENT = `
uniform vec3 uA; uniform vec3 uB;
varying float vAlpha; varying float vMix;
void main() {
  float d = length(gl_PointCoord - 0.5);
  if (d > 0.5) discard;
  float soft = smoothstep(0.5, 0.0, d);
  gl_FragColor = vec4(mix(uA, uB, vMix), soft * soft * vAlpha * 0.4);
  #include <colorspace_fragment>
}`;

function steam({ palette, density, dark }) {
  const group = new THREE.Group();
  const n = Math.round(1400 * density);
  const positions = new Float32Array(n * 3);
  const seeds = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    positions.set([rand(-1.5, 1.5), 0, rand(-0.8, 0.8)], i * 3);
    seeds[i] = Math.random();
  }
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute("aSeed", new THREE.BufferAttribute(seeds, 1));
  const uniforms = { uTime: { value: 0 }, uSize: { value: 26 }, uA: { value: palette[0] }, uB: { value: palette[1] } };
  group.add(new THREE.Points(geometry, new THREE.ShaderMaterial({
    uniforms, vertexShader: STEAM_VERTEX, fragmentShader: STEAM_FRAGMENT, transparent: true, depthWrite: false,
    blending: dark ? THREE.AdditiveBlending : THREE.NormalBlending,
  })));
  // Floating flecks (beans, spice, sprinkles) orbiting the plume.
  const flecks = [];
  const fleckGeometry = new THREE.SphereGeometry(0.09, 16, 12);
  fleckGeometry.scale(1, 0.7, 0.75);
  for (let i = 0; i < Math.round(14 * density); i++) {
    const mesh = new THREE.Mesh(fleckGeometry, new THREE.MeshStandardMaterial({ color: palette[(i % 2) + 1] || palette[0], roughness: 0.45, metalness: 0.1 }));
    group.add(mesh);
    flecks.push({ mesh, r: rand(1.4, 2.6), speed: rand(0.15, 0.35), y: rand(-1.2, 1.6), phase: rand(0, 6) });
  }
  group.add(new THREE.AmbientLight(0xffffff, 0.6));
  const light = new THREE.DirectionalLight(0xffffff, 1.6);
  light.position.set(2, 3, 4);
  group.add(light);
  return {
    group,
    update(t, s) {
      uniforms.uTime.value = t;
      for (const f of flecks) {
        const a = t * f.speed + f.phase;
        f.mesh.position.set(Math.cos(a) * f.r, f.y + Math.sin(t * 0.8 + f.phase) * 0.2, Math.sin(a) * f.r * 0.6);
        f.mesh.rotation.set(t * 0.5 + f.phase, t * 0.3, 0);
      }
      group.rotation.y = s.px * 0.25;
    },
  };
}

function rings({ palette, density }) {
  const group = new THREE.Group();
  const items = [];
  const n = Math.max(3, Math.round(6 * density));
  for (let i = 0; i < n; i++) {
    const material = new THREE.MeshPhysicalMaterial({
      color: palette[i % palette.length], metalness: 0.85, roughness: 0.18, clearcoat: 1, clearcoatRoughness: 0.1, envMapIntensity: 1.6,
    });
    const mesh = new THREE.Mesh(new THREE.TorusGeometry(0.9 + i * 0.32, 0.05 + (i % 2) * 0.03, 32, 180), material);
    mesh.rotation.set(Math.PI / 2 + rand(-0.4, 0.4), rand(-0.4, 0.4), 0);
    items.push({ mesh, speed: (i % 2 ? -1 : 1) * rand(0.1, 0.3) });
    group.add(mesh);
  }
  const core = new THREE.Mesh(new THREE.SphereGeometry(0.55, 64, 64), new THREE.MeshPhysicalMaterial({
    color: palette[1] || palette[0], transmission: 0.8, thickness: 1, roughness: 0.05, iridescence: 1, envMapIntensity: 1.5,
  }));
  group.add(core);
  return {
    group,
    update(t, s, dt) {
      items.forEach((it, i) => {
        it.mesh.rotation.z += dt * it.speed;
        it.mesh.rotation.x = Math.PI / 2 + Math.sin(t * 0.4 + i) * 0.35 + s.py * 0.2;
      });
      group.rotation.y = s.px * 0.4;
    },
  };
}

function shapes({ palette, density }) {
  const group = new THREE.Group();
  const geometries = [
    new THREE.SphereGeometry(0.32, 32, 24), new THREE.TorusGeometry(0.28, 0.12, 20, 48),
    new THREE.CapsuleGeometry(0.14, 0.42, 6, 16), new THREE.BoxGeometry(0.42, 0.42, 0.42), new THREE.ConeGeometry(0.3, 0.5, 24),
  ];
  const items = [];
  const n = Math.round(26 * density);
  for (let i = 0; i < n; i++) {
    const material = new THREE.MeshStandardMaterial({ color: palette[i % palette.length], roughness: 0.38, metalness: 0.08, envMapIntensity: 1 });
    const mesh = new THREE.Mesh(geometries[i % geometries.length], material);
    mesh.position.set(rand(-5, 5), rand(-2.6, 2.6), rand(-3, 1.2));
    mesh.rotation.set(rand(0, 6), rand(0, 6), rand(0, 6));
    mesh.scale.setScalar(rand(0.7, 1.4));
    items.push({ mesh, base: mesh.position.y, phase: rand(0, 6), spin: rand(0.2, 0.6) });
    group.add(mesh);
  }
  const light = new THREE.DirectionalLight(0xffffff, 1.8);
  light.position.set(3, 5, 4);
  group.add(light, new THREE.AmbientLight(0xffffff, 0.45));
  return {
    group,
    update(t, s, dt) {
      for (const it of items) {
        it.mesh.rotation.x += dt * it.spin;
        it.mesh.rotation.z += dt * it.spin * 0.5;
        it.mesh.position.y = it.base + Math.sin(t + it.phase) * 0.18;
      }
      group.position.x = s.px * 0.35;
    },
  };
}

const BUILDERS = { particles, glass, blob, globe, waves, steam, rings, shapes };

// ---------------------------------------------------------------------------
// The component
// ---------------------------------------------------------------------------

export function Scene3D({
  preset = "particles", colors, density = 1, speed = 1, interactive = true, scroll = true,
  className = "", style, fallback,
}) {
  const ref = useRef(null);
  const colorKey = Array.isArray(colors) ? colors.join(",") : "";

  useEffect(() => {
    const host = ref.current;
    if (!host) return undefined;
    let renderer;
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, powerPreference: "high-performance" });
    } catch {
      return undefined; // no WebGL: the gradient fallback stays
    }
    const reduce = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)").matches : false;
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.05;
    const canvas = renderer.domElement;
    canvas.style.cssText = "position:absolute;inset:0;width:100%;height:100%;display:block";
    host.appendChild(canvas);

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 200);
    const pmrem = new THREE.PMREMGenerator(renderer);
    const environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
    scene.environment = environment;

    const source = Array.isArray(colors) && colors.length ? colors : themeColors();
    const palette = source.map(toColor);
    while (palette.length < 3) palette.push(palette[palette.length - 1].clone().offsetHSL(0.08, 0, 0.12));
    const build = BUILDERS[preset] || BUILDERS.particles;
    const world = build({ palette, density: Math.max(0.2, Math.min(2, density)), dark: pageIsDark() });
    scene.add(world.group);

    const state = { px: 0, py: 0, tx: 0, ty: 0, scroll: 0 };
    const onPointer = (e) => {
      state.tx = (e.clientX / window.innerWidth) * 2 - 1;
      state.ty = (e.clientY / window.innerHeight) * 2 - 1;
    };
    const onScroll = () => {
      const r = host.getBoundingClientRect();
      state.scroll = Math.min(1, Math.max(0, -r.top / Math.max(1, r.height)));
    };
    if (interactive && !reduce) window.addEventListener("pointermove", onPointer, { passive: true });
    if (scroll) {
      window.addEventListener("scroll", onScroll, { passive: true });
      onScroll();
    }

    const resize = () => {
      const w = host.clientWidth || 1;
      const h = host.clientHeight || 1;
      renderer.setSize(w, h, false);
      camera.aspect = w / h;
      // Narrow screens: step back so the scene still fits.
      camera.position.z = (w < h ? 8.5 : 6.2);
      camera.updateProjectionMatrix();
    };
    const resizer = new ResizeObserver(resize);
    resizer.observe(host);
    resize();

    let last = performance.now();
    let t = 0;
    let frame = 0;
    let visible = true;
    const render = () => {
      const now = performance.now();
      const dt = Math.min((now - last) / 1000, 0.05);
      last = now;
      t += dt * speed;
      state.px += (state.tx - state.px) * 0.05;
      state.py += (state.ty - state.py) * 0.05;
      camera.position.x = state.px * 0.6;
      camera.position.y = -state.py * 0.35 - state.scroll * 0.8;
      world.group.position.z = state.scroll * -2.5;
      camera.lookAt(0, -state.scroll * 0.4, 0);
      world.update(t, state, dt);
      renderer.render(scene, camera);
    };
    const loop = () => {
      frame = requestAnimationFrame(loop);
      if (visible && !document.hidden) render();
    };
    const watcher = new IntersectionObserver(([entry]) => { visible = entry.isIntersecting; });
    watcher.observe(host);
    if (reduce) render();
    else loop();

    return () => {
      cancelAnimationFrame(frame);
      resizer.disconnect();
      watcher.disconnect();
      window.removeEventListener("pointermove", onPointer);
      window.removeEventListener("scroll", onScroll);
      scene.traverse((obj) => {
        if (obj.geometry) obj.geometry.dispose();
        const materials = Array.isArray(obj.material) ? obj.material : obj.material ? [obj.material] : [];
        materials.forEach((m) => { if (m.map) m.map.dispose(); m.dispose(); });
      });
      environment.dispose();
      pmrem.dispose();
      renderer.dispose();
      canvas.remove();
    };
  }, [preset, colorKey, density, speed, interactive, scroll]);

  const glow = fallback || "radial-gradient(60% 60% at 30% 35%, color-mix(in srgb, var(--color-primary, #7c5cff) 35%, transparent), transparent 70%), radial-gradient(50% 50% at 75% 65%, color-mix(in srgb, var(--color-accent, #ff7ab6) 30%, transparent), transparent 70%)";
  return (
    <div
      ref={ref}
      aria-hidden="true"
      className={className}
      style={{ position: "absolute", inset: 0, overflow: "hidden", pointerEvents: "none", background: glow, ...style }}
    />
  );
}

export default Scene3D;
