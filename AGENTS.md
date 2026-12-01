# Vox Build agents

## Agent Hierarchy

```
Vox (Agora Conversational AI + Murf)  ── agents/vox/SOUL.md, backend/vox_llm.py
│   Talks to the user, calls tools (backend/vox_tools.py):
│   create_site · submit_brief · set_mode · plan_site · build_site · edit_site ·
│   change_image · undo_change · describe_site · check_progress · publish_site ·
│   publication_status · write_blog · optimize_seo
│
└── vox-build backend (orchestrator)  ── backend/main.py
    │
    ├── researcher ────────────────── backend/editor/research.py
    │     Design brief, art direction + real photos before building
    │
    ├── font-knight ──────────────── backend/editor/fontknight.py
    │     Real Google Fonts pairing + Lucide icons, searched from live catalogues
    │
    ├── keyword-agent ────────────── backend/editor/keywords.py
    │     Search terms customers use: primary, secondary, long-tail, local, questions, blog topics
    │
    ├── copywriter ───────────────── backend/editor/copywriter.py
    │     Headline, calls to action and section copy in the brief's tone, with the keywords worked in
    │
    ├── seo-agent ────────────────── backend/editor/seo.py
    │     SEO (title, meta, schema.org), AEO (FAQ with direct answers), GEO (facts, llms.txt, AI crawlers)
    │
    ├── blog-writer ──────────────── backend/editor/blog.py
    │     Search-optimised posts, published as static pages under /blog/
    │
    ├── design-critic ────────────── backend/editor/engine.py (_review)
    │     Reviews each new site against the design principles, patches the worst issues
    │
    ├── intent-router ────────────── backend/editor/router.py
    │     Classifies a spoken edit → tier
    │
    ├── builder ──────────────────── backend/builder.py (not an LLM)
    │     esbuild + Tailwind build; a failed build escalates the edit
    │
    ├── build-doctor ─────────────── backend/doctor.py (known errors, code) + backend/editor/doctor.py (agent)
    │     Cures known build errors inside every build; consulted on errors that keep coming back
    │
    ├── publisher ────────────────── backend/publish.py (not an LLM)
    │     GitHub main + gh-pages, Pages enabled, waits until the URL is live
    │
    └── code-editor ──────────────── backend/editor/engine.py  (+ coding harness: backend/editor/harness.py)
        ├── jnr-developer ────────── Tier jnr: small visual tweaks (fast model, one call, multi-file patches)
        ├── snr-developer ────────── Tier snr: sections, features, build fixes (standard model, in the harness)
        ├── architect ────────────── Tier architect: new sites, redesigns & fallback (top model, in the harness)
        └── threejs-developer ────── Tier threejs: 3D websites and scene edits with three.js (top model, in the harness)
```

The personas in `agents/*/SOUL.md` and `agents/code-editor/agents/*/SOUL.md`
are loaded as live system prompts, so editing them changes runtime behaviour.
Every builder also gets the shared `DESIGN_PRINCIPLES` in `backend/editor/prompts.py`.

---

## Vox (voice agent)

**Prompt:** `agents/vox/SOUL.md` plus live project state (`backend/prompts_vox.py`)
**Pipeline:** browser ⇄ Agora RTC ⇄ Agora Conversational AI Engine (ARES ASR → our `/llm/{project_id}/chat/completions` → Murf Falcon TTS)
**Model:** `VOX_LLM_TIER` (default the jnr model), with tool calling; the tool loop runs server-side and the reply streams back as SSE

| Tool | Params | Returns |
|---|---|---|
| plan_site | description | `needs_approval` + the spoken plan (brief stored as a draft) |
| build_site | changes? | `done` / `in_progress` |
| create_site | description | one-shot mode: builds straight away, `done` / `in_progress` |
| submit_brief | business_name, what_it_does, target_audience, goal, theme (+ colours, must_haves, tone, location, contact, notes) | business mode: the interview as a report, then `needs_approval` + plan |
| set_mode | mode (`oneshot` / `business`) | `done` |
| edit_site | instruction | `done` / `in_progress` / `failed` |
| change_image | target, new_subject? | swaps one photo in place (no model writes code), `done` / `in_progress` / `failed` with a question |
| undo_change | none | `done` / `failed` |
| describe_site | none | `done` + sections in order |
| check_progress | none | the latest job's state |
| publish_site | repo_name?, confirmed | `needs_approval` / `name_taken` (+ options) / `needs_github` / `in_progress` |
| publication_status | none | `in_progress` / `done` + URL / `failed` |

**Rules** (in its SOUL.md): plan before building and wait for approval; never publish without an explicit yes (and the server enforces it); on failure say what happened and offer the next option; after every action say what changed.

`in_progress` jobs finish in the background; the preview updates via SSE.

## researcher

**Persona:** `agents/researcher/SOUL.md` · **Model:** the jnr model (own rate-limit quota on Groq)
**Input:** spoken site description, or an edit that mentions photos
**Output:** a design brief (stored in the project for later edits) plus photos saved to `site/images/`

- Brief: business, industry, audience, tone, art direction (style, layout, type mood, signature detail), palette, 5-8 sections with concrete elements, image slots with search queries
- JSON mode, and one retry when the brief comes back empty or half-shaped
- Photos: Pexels when `PEXELS_API_KEY` is set, otherwise Wikimedia Commons; a simpler fallback query is tried when the specific one finds nothing; credits go in the footer
- Edits that mention photos get a fresh image search and start at the snr tier

## font-knight

**Persona:** `agents/font-knight/SOUL.md` · **Model:** the jnr model
**Input:** the brief · **Output:** heading + body families, a Google Fonts URL, Lucide icon names (stored in the brief as `typography`)

- Downloads the Google Fonts catalogue once (cached in `data/cache/`) and shows the model a shortlist of popular families per category, minus overused defaults (Inter, Roboto, Poppins...)
- Any family the model invents is rejected; display and script faces can't be the body font
- Icons: the model names concepts, font-knight searches Lucide's tag list (synonyms, then names, then tags), so only real icons are used

## copywriter

**Persona:** `agents/copywriter/SOUL.md` · **Model:** the jnr model · runs in parallel with font-knight and the photo search
**Output:** headline, subheadline, CTAs, per-section eyebrow/heading/body/items, footer line

## keyword-agent

**Persona:** `agents/keyword-agent/SOUL.md` · **Model:** the jnr model · runs first in the build team, in parallel with font-knight and the photo search
**Output:** primary keyword, secondary, long-tail and local phrases, customer questions, blog topics, search intent (stored in the brief as `keywords`)

## seo-agent

**Persona:** `agents/seo-agent/SOUL.md` · **Model:** the jnr model · runs in parallel with the copywriter, from the keyword plan
**Output:** page title, meta description, schema.org type, 5-6 FAQ answers (AEO), standalone facts and a quotable summary (GEO), contact details only where given (stored in the brief as `seo`)

- Code renders it on every build: meta + Open Graph tags, canonical URL (once the site has an address), JSON-LD (business, WebSite, FAQPage for the questions actually shown on the page), `robots.txt` that welcomes AI crawlers (GPTBot, PerplexityBot, ClaudeBot, Google-Extended...), `sitemap.xml` and `llms.txt`
- The architect is asked to show the FAQ on the page; `optimize_seo` reruns both agents on an existing site and adds the FAQ through a normal edit

## blog-writer

**Persona:** `agents/blog-writer/SOUL.md` · **Model:** the snr model · on request (`write_blog`, or typing "write a blog about ...")
**Output:** one post (title, description, direct answer, 600-900 word body, FAQ, call to action), stored in `meta["blog"]`

- Rendered by code as static HTML under `blog/<slug>/` and `blog/` in the site's fonts and colours, with BlogPosting + FAQPage JSON-LD; listed in the sitemap and `llms.txt`
- Body HTML is sanitised to article tags; with no topic, the keyword agent's next unused blog topic is written
- The first post also adds a "Blog" link to the site's header and footer (a jnr edit)

## design-critic

**Persona:** `agents/design-critic/SOUL.md` · **Model:** the snr model
**Input:** the architect's new page + brief · **Output:** up to 8 SEARCH/REPLACE fixes, applied one by one (a stale fix is skipped, a broken result keeps the architect's page). Set `DESIGN_CRITIC=0` to skip it.

## intent-router

**Input:** spoken instruction (English, written by Vox)
**Output:** `jnr` | `snr` | `architect`

- **Low** (colour, size, wording, one element) → `jnr`
- **Medium** (add/remove/move sections, forms, galleries, interactions) → `snr`
- **High** (redesign, theme change, start over) → `architect`

## code-editor

**Input:** instruction + file tree + only the relevant files of the React project + optional selected element (with its `data-vox-id`) + tier
**Output:** a new committed, built version with a one-sentence spoken summary

| Sub-agent | Default model (Anthropic) | How it works | On failure |
|---|---|---|---|
| jnr-developer | claude-haiku-5-5 | one call: FILE / NEW FILE / DELETE FILE patches | escalate to snr with the error |
| snr-developer | claude-sonnet-5-5 | coding harness, up to 14 steps | escalate to architect with the error |
| architect | claude-opus-5-5 | coding harness, up to 30 steps (new sites, redesigns) | one-call architect, then report failure |
| threejs-developer | claude-opus-5-5 | coding harness, up to 32 steps, plus the 3D rules | report failure |

### Split builder and key pool (`backend/editor/split.py`, `backend/keypool.py`)

New sites are built in parallel parts before the coding harness is involved:

```
planner (1 call: index.css, site.js, a spec per section)
   ──> section builders (1 call per section, all at once, each on the pool lane with the most room)
   ──> App.jsx assembled by code ──> build (+ build doctor) ──> acceptance checks
   ──> only if something's left: the coding harness, starting from the parallel build
```

- Each section call sees only the rules, the theme, site.js and its own spec (~3.5-5k tokens), instead of a growing project; a site is ~35-45k tokens instead of ~100k.
- Key pool: every (Groq key x model) pair is a lane with its own per-minute budget (8,000 TPM per model per organisation on the free tier, learned from `x-ratelimit-*` headers). A request reserves its estimate on the lane with the most room, the reservation becomes the real usage when the reply comes back, and a 429 rests the lane until Groq's reset. Five organisations x three models = fifteen lanes building at once.

### Coding harness (`backend/editor/harness.py`)

The snr, architect and threejs developers work like an engineer at a terminal instead of answering once:

```
READ files ──> write / patch files ──> build (esbuild, Tailwind, import whitelist, render check) ──> read errors ──> fix ──> ... ──> DONE
```

- Actions are plain text (`READ:`, `CLOSE:`, the patch protocol, `DONE:`), not JSON tool calls, which models fumble when the argument is a whole file.
- The prompt is rebuilt every step (task, tree with sizes, a one-line log of every step, the open files within a budget, the latest build result), so long jobs fit small per-request limits.
- `DONE` is accepted only on a passing build and when the acceptance checks pass: the plan's sections are on the page (new sites), and a three.js scene is really rendered (3D jobs). New sites also get one review pass against the brief before the second `DONE` is accepted.
- Rate limits and fumbled replies retry the step; unused components are pruned at the end. `HARNESS=0` goes back to one-call developers.

## build-doctor

**Persona:** `agents/build-doctor/SOUL.md` · **Model:** the snr model (only when consulted)

Two levels:

1. **Known errors, cured by code inside every build** (`backend/doctor.py`, called by `builder.build`; no model call). The cured source is committed, and the activity log says what was fixed:

| Error | Cure |
|---|---|
| `No matching export in ".../lucide-react..." for import "Instagram"` (lucide has no brand logos) | alias a real icon: `Camera as Instagram`, `ThumbsUp as Facebook`, `AtSign as Twitter`... or the nearest name |
| `Expected identifier but found "@"` (CSS pasted into a .jsx file) | take the `@import` / `@apply` / `@tailwind` lines out |
| `Could not resolve "./components/footer"` | fix the path when the file exists under another case or without the extension |
| `No matching export in "src/data/site.js" for import "menu"` | export it from the site object (`export const menu = site.menu`); a missing default export is added |
| `The symbol "Hero" has already been declared` | drop the duplicate import |
| `Cannot read properties of undefined (reading 'map')` (render check) | guard the lists in that component: `(site.menu ?? []).map` |
| Tailwind `Cannot apply unknown utility class` | drop that class from `@apply` |

   Errors without a safe cure (a package that isn't installed, mismatched JSX tags, a cut-off file, window used while rendering, bad hook calls...) get a **diagnosis** appended to the build error (`Build doctor: ...`), so the developer who fixes it knows the cause.

2. **The doctor agent** (`backend/editor/doctor.py`): when a harness developer fails on the same error twice, or a junior-dev patch doesn't build, one focused call sees only the error, the diagnosis and the failing files (plus App.jsx and site.js) and writes the smallest patch. Junior-dev patches it rescues don't escalate to a bigger developer.

The harness also keeps every complete file from a reply that was cut off at the token limit, instead of throwing the whole step away.

## threejs-developer

**Persona:** `agents/code-editor/agents/threejs-developer/SOUL.md` · **Rules:** `prompts.THREE_RULES` · **Model:** the architect model
**When:** every new site by default (`SITE_3D=always`), unless the request asks for a flat / no-3D / minimal site or the project's **3D website** switch is off (`SITE_3D=auto`: only when the request asks for 3D; `never`: off); and edits that ask for 3D ("make it 3D") or, on a 3D site (`meta.kind == "3d"`), touch the scene (scene, camera, particles, sphere, rotate, glow...)

- **3D scene kit** (`backend/kit/three.jsx`, shipped in every site as the fixed file `src/kit/three.jsx`): `<Scene3D preset colors density speed />` with eight tested presets (particles, glass, blob, globe, waves, steam, rings, shapes). Each has studio environment lighting, pointer parallax (the canvas never blocks clicks), a scroll-driven camera, a pause off screen, a still frame for reduced motion, a gradient fallback without WebGL and full cleanup. The developer picks a preset and the brief's colours instead of writing WebGL; raw `three` (0.187) is only for scenes no preset fits
- **Motion kit** (`backend/kit/motion.jsx`, `src/kit/motion.jsx`, for every developer): `Reveal`, `Stagger`, `Parallax`, `ParallaxImage`, `ScrollProgress`, `Magnetic`, `Tilt`, `Marquee`, `CountUp`, `StickyScroll` on framer-motion, all reduced-motion aware
- **Quality checks** (`backend/editor/quality.py`) block `DONE`: no scene, a scene outside the hero, a full-size photo drawn over it, hand-written scenes with OrbitControls behind `pointer-events-none`, scenes that ignore pointer and scroll, near-black unlit materials; and on every new site, sections without motion or a page without any depth
- On Groq, a harness job switches from gpt-oss to qwen after its first fake tool call (`HARNESS_STEADY_MODEL` overrides)
- WebGL fallback, capped pixel ratio, ResizeObserver, pause off screen, a still frame for reduced motion, full disposal on unmount
- Procedural forms only (no downloaded models); words stay in HTML over the canvas

OpenAI and Gemini equivalents are in `backend/config.py`.

## Legacy: repo-scanner

`agents/repo-scanner/` (framework-detector, deep-scan-agent) comes from the
original repo-sandbox-agent. It is not used by the voice runtime.

## Delegation Flow

```
Spoken request
    │
    ├── new website ───────> plan_site ──> researcher ──> spoken plan ──> (user approves or changes)
    │                        build_site ──> font-knight + photos + (keyword-agent ──> copywriter + seo-agent)
    │                                   ──> architect ──> design-critic ──> build (+ SEO head, robots, sitemap, llms.txt)
    ├── change ────────────> edit_site ──> [researcher if photos] ──> intent-router ──> jnr | snr | architect ──> build
    │                                                       (escalates on patch or build failure)
    ├── "write a blog" ────> write_blog ──> blog-writer ──> /blog/ pages (+ Blog link on the first post)
    ├── "improve my SEO" ──> optimize_seo ──> keyword-agent ──> seo-agent ──> FAQ edit or rebuild
    ├── undo ──────────────> undo_change ──> store.undo
    ├── "what's on it?" ───> describe_site ──> App.jsx section order (no LLM)
    └── "put it online" ───> publish_site ──> needs_approval ──> (user says yes) ──> publish_site(confirmed)
                             ──> GitHub main + gh-pages + Pages ──> publication_status ──> URL + QR code
```
