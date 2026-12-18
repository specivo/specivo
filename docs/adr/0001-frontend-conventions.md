# ADR-0001: Frontend Conventions

**Date:** 2026-04-04
**Revised:** 2026-06-20 — adopted an esbuild asset pipeline (previously zero-build); the
JavaScript and CSS monoliths were split into modular sources.
**Revised:** 2026-09-08 — recorded server-side syntax highlighting and HTML sanitization in §7,
and the charting/icon vendors in §9.
**Revised:** 2026-09-15 — generated bundles are no longer committed: `specivo/static/dist/` is
gitignored and built in the Docker image, in CI and by the dev watcher container (§1, §9).
**Revised:** 2026-11-06 — vendored D3 for Observable Plot; charts load both on demand (§9).
**Revised:** 2026-11-07 — Apache ECharts replaces Observable Plot and D3 as the chart library: an
npm dependency, tree-shaken into a page-specific bundle (§1, §12).
**Revised:** 2026-11-21 — every URL the UI writes carries the `STEALTH_PREFIX`: `{{ base }}` in
templates, `spUrl()` in JS, bundle-relative stylesheet URLs (§13).
**Revised:** 2026-11-24 — the link graph view gets its own ECharts bundle (`link-graph.min.js`,
graph series) and its own tree-shaken entry, `lib/echarts-graph.js` (§1, §12).
**Revised:** 2026-11-28 — web pages page with `page`/`per_page`, never `offset`/`limit` (§8).
**Revised:** 2026-12-05 — the project timeline (Gantt) gets its own ECharts bundle (`timeline.min.js`,
custom series) and tree-shaken entry, `lib/echarts-gantt.js` (§1, §12).
**Revised:** 2026-12-05 — rescheduling on the timeline (drag, bar stand-ins, the table's rows and a
date form) lives in the same bundle and goes through the shared reschedule preview dialog (§12).
**Status:** Accepted
**Deciders:** Maintainers

## Context

Specivo uses server-rendered Jinja2 templates with Alpine.js for reactivity, HTMX for partial
updates, and Bootstrap 5 for layout utilities. As the UI grew, patterns were needed for JavaScript
organization, CSS class naming (to avoid Bootstrap collisions), CSP compliance, and PWA support.

The project originally shipped a deliberate **zero-build** frontend: a single hand-written
`specivo.css` and a single `specivo.js`, hashed at app startup. Those files grew past 3,000 and
5,000 lines respectively and became write-only — duplicated rules, 50+ Alpine components in one
file, mixed concerns. As anticipated in the original ADR ("split with esbuild when it exceeds
~1000 lines"), we adopted a small build step: **esbuild** bundles modular sources into
content-hashed artifacts. The runtime stays Node-free. Those artifacts were first committed; since
2026-09-15 they are generated wherever they are needed and never committed (see §1).

## Decision

### 1. esbuild Asset Pipeline

Custom CSS/JS live as modular **sources** under `frontend/` and are bundled by **esbuild** into
generated, content-hashed artifacts under `specivo/static/dist/`. The stack:

- **Jinja2** — server-side HTML rendering with theme support
- **Alpine.js 3.14** — lightweight reactivity (`x-data`, `x-model`, `x-show`)
- **HTMX 2.0** — HTML-over-the-wire partial updates
- **Bootstrap 5.3** — grid, utilities only (NOT Bootstrap JS components)
- **esbuild** — the only build tool (single Go binary; build time only: image build stage,
  CI, dev watcher)
- **Apache ECharts** — the chart library, a pinned npm dependency bundled by esbuild (§12)

Six bundles are produced:

| Source entry | Bundle | Role |
|--------------|--------|------|
| `frontend/css/specivo.css` | `dist/css/specivo.min.css` | all custom styles |
| `frontend/js/alpine-init.js` | `dist/js/alpine-init.min.js` | registers every Alpine component + store |
| `frontend/js/app.js` | `dist/js/app.min.js` | vanilla (non-Alpine) modules |
| `frontend/js/spend-chart.js` | `dist/js/spend-chart.min.js` | AI spend report and My AI usage charts (ECharts); loaded only by those pages |
| `frontend/js/link-graph.js` | `dist/js/link-graph.min.js` | link graph view (ECharts graph series); loaded only by the graph views |
| `frontend/js/timeline.js` | `dist/js/timeline.min.js` | project timeline (ECharts custom series) and rescheduling on it; loaded only by the timeline page |

- **Content hashing + manifest:** esbuild writes `<name>.<hash>.<ext>` plus a `manifest.json`
  per output dir. At startup the app loads the manifests (`load_asset_manifests()` in `specivo/web/assets.py`)
  into the `versioned` Jinja global; templates resolve the served filename via
  `{{ versioned['specivo.min.css'] }}`. This replaced the old Python startup SHA hashing.
- **Generated, never committed:** `specivo/static/dist/` is gitignored. The bundles are built
  wherever they are needed:
  - **Docker image** — a multi-stage `Dockerfile`: a `node:24-slim` stage (on the build host's
    native platform, since the output is platform-independent) runs `npm ci && npm run build`;
    the Python stage copies `dist/` in after the source. The runtime image and end users never
    need Node. `.dockerignore` keeps any local `dist/` and `node_modules` out of the context.
  - **CI** — the `test` and `test-e2e` jobs build the frontend before pytest; the `frontend` job
    runs ESLint on the sources (`npm run lint`, `make lint-js` locally) and is a standalone build
    check. The release workflow builds through the `Dockerfile`.
  - **Development** — the `frontend` service in `docker-compose.dev.yml` runs `npm run watch`
    into the host's `specivo/static/dist/`, which the `api` container's `./specivo` mount serves;
    `make dev-up` starts it and `api` waits for its first build. `make frontend-build` does a
    one-off build with host Node, or a Node container when `npm` is absent.
- **Missing bundles:** the app still starts — templates fall back to the unhashed names — but logs
  a WARNING at startup naming `make frontend-build`. Integration tests that fetch bundles skip
  without a build (CI sets `SPECIVO_REQUIRE_BUNDLES=1`, so there they fail instead); the E2E
  session fails fast.
- **Watch mode** rebuilds bundles in place under their logical names and writes manifests mapping
  each name to itself: the app reads manifests only at startup, so a hash would go stale on the
  first rebuild.

**Why not commit them:** committed bundles put minified diff noise in every frontend change,
caused `dist/` merge conflicts between parallel branches, and needed a CI staleness guard to stay
honest. A multi-stage image keeps the runtime Node-free without any of that.

*History:* from 2026-06-20 to 2026-09-15 `dist/` was committed so the single-stage image needed
no Node, and CI failed on `git diff --exit-code specivo/static/dist/` when bundles were stale.

**Dev workflow:** edit under `frontend/`; with `make dev-up` running, bundles rebuild on save (or
run `npm run watch` / `make frontend-build` yourself). Commit only the sources. See
`frontend/README.md`.

### 2. Alpine.js Component Pattern

Each Alpine component is an exported factory in its own file under `frontend/js/components/`, and
is registered in `frontend/js/alpine-init.js`. Templates reference components by name only.

**`frontend/js/components/issue-form.js`:**
```javascript
export function issueForm(initial) {
    return {
        subject: initial.subject || '',
        async submitForm() { /* spFetch() call */ }
    };
}
```

**`frontend/js/alpine-init.js`:**
```javascript
import { issueForm } from './components/issue-form';
document.addEventListener('alpine:init', function () {
    Alpine.data('issueForm', issueForm);
});
```

**`frontend/js/app.js`** wires non-Alpine concerns: each vanilla module under
`frontend/js/modules/` exports an `initX()` called on `DOMContentLoaded`.

Shared helpers (`spFetch`, `_getCsrfToken`, autocomplete anchoring) live in
`frontend/js/lib/globals.js` and are attached to `window` so component bodies — and inline Alpine
components in templates — can call them by bare name.

The registration name string passed to `Alpine.data(...)` must match the `x-data="name(...)"` in
templates. Bundle load order is load-bearing: `alpine-init.min.js` is deferred **before**
`alpine.3.14.min.js` so components register before `alpine:init` fires; EasyMDE loads before
`alpine-init` so `markdownEditor` sees `window.EasyMDE`.

**What stays inline in templates:**
- Simple data objects: `x-data="{ expanded: false }"`
- Simple assignments: `@click="showCreate = true"`
- Property access and comparisons: `x-show="tab === 'general'"`
- Object class bindings: `:class="{ active: tab === 'general' }"`

**What must be in registered components** (so it survives a future switch to the Alpine CSP build —
see §5):
- String methods: `.trim()`, `.toUpperCase()`, `.substring()`, `.includes()`
- Global functions: `Object.keys()`, `JSON.stringify()`, `Math.max()`
- `async`/`await` and `fetch()` calls
- Arrow functions, destructuring, template literals, spread operator

**Naming:** `camelCase` for components (`projectCreateModal`, `wikiForm`), kebab-case file names
(`project-create-modal.js`), verb-first for methods (`submit`, `loadKeys`, `toggleModule`).

### 3. x-data Attribute Quoting (CRITICAL)

When passing server-rendered data to Alpine components via `tojson`, **always use single-quoted
`x-data` attributes**:

```html
<!-- CORRECT: single-quoted attribute, tojson outputs double quotes safely -->
<div x-data='wikiForm({ mode: {{ mode | tojson }}, projectKey: {{ project.key | tojson }} })'>

<!-- WRONG: double-quoted attribute breaks when tojson outputs double quotes -->
<div x-data="wikiForm({ mode: {{ mode | tojson }} })">
```

`tojson` outputs `"value"` with double quotes. If the HTML attribute also uses double quotes, the
attribute is truncated and Alpine fails silently.

### 4. CSS Organization & Naming

CSS is split into cascade-ordered partials under `frontend/css/`, imported by a single entry
`frontend/css/specivo.css` whose `@import` order matches the original monolith textually so the
bundled cascade is unchanged. esbuild inlines the imports into one `specivo.min.css`.

```
frontend/css/
  specivo.css         # entry: @import list in documented cascade order
  tokens.css base.css layout.css            # foundations (+ @font-face, design tokens)
  sidebar.css header.css chrome.css         # chrome
  cards.css buttons.css badges.css tables.css   # components
  kanban.css activity.css dashboard.css sprints.css versions.css metadata.css ...  # features
  pages/<name>.css                          # page-specific
  animations.css responsive.css ...         # trailing utilities (order matters)
```

**Cascade order matters** — some later rules intentionally layer on earlier ones (e.g. the
animation block re-declares `.project-card { animation }` after the base `.project-card`). Do not
reorder/merge partials without checking the cascade; the entry file documents this.

**`sp-` prefix:** all custom classes that could collide with Bootstrap use the `sp-` prefix
(`.sp-btn`, `.sp-btn-primary`, `.sp-pagination`, `.sp-modal`, `.sp-scrim`, …). When in doubt,
prefix. Design tokens are `--sp-*` CSS custom properties in `tokens.css`.

**Deferred cleanup** (tracked here, not yet done): many page/feature classes predate the prefix
rule and keep unprefixed names (`.project-card`, `.filter-tab`, `.velocity-chart`); renaming them
touches many templates and is deferred. The `.sp-modal-*` child rules (header/body/footer/close)
still layer across `base.css` and `metadata.css`; only the `.sp-modal`/`.sp-scrim` containers have
been consolidated into `base.css`.

### 5. No Inline JavaScript (CSP-oriented conventions)

Custom JS lives only in the bundles — no `<script>` code blocks or inline event handlers in
templates:

**Forbidden:**
```html
<script>doSomething();</script>          <!-- NO inline script -->
<button onclick="save()">                <!-- NO inline handler -->
<tr onmouseover="this.style.background='...'">
```

**Instead:**
```html
<button data-font="font-md">A</button>   <!-- data attribute + module in app.js -->
<tr class="sp-row-hover">                 <!-- CSS :hover, not inline -->
<button @click="save()">                  <!-- Alpine directive, processed by Alpine -->
```

**Current CSP (accurate):** the served header is
`script-src 'self' 'unsafe-eval' 'unsafe-inline'`, and templates load the standard Alpine build
(`alpine.3.14.min.js`). The stricter `script-src 'self'` with the Alpine **CSP** build
(`alpine.csp.3.14.min.js`, already vendored) is the **target**, not the current state — tightening
it is out of scope for the esbuild migration. The conventions above (no inline handlers,
data-attributes, component-registered logic) keep that switch a drop-in change later. esbuild's
output introduces no new `eval`/`new Function`.

### 6. PWA Support

Specivo is installable as a Progressive Web App:

- **`/manifest.json`** — dynamic FastAPI route, uses `brand_name` from DB settings
- **`/static/sw.js`** — service worker (cache-first for vendor assets, network-first for pages)
- **Meta tags** in `base.html`: `<link rel="manifest">`, `theme-color`, `mobile-web-app-capable`
- **Service worker registration** in `frontend/js/modules/service-worker.js` (run from `app.js`)

The manifest reflects the current `brand_name` setting without rebuilding. Both live under the
URL prefix (§13): the manifest's `start_url` and `scope` are `{prefix}/`, and the service worker
reads its prefix from its own path.

### 7. Markdown Rendering

User-authored content (wiki pages, issue descriptions, comments) is stored as raw Markdown and
rendered server-side:

- **Library:** Python `markdown` with extensions: `fenced_code`, `tables`, `toc`, `codehilite`
- **Bare URLs** (`https://…`, `http://…`, `www.…`, `mailto:…`) are linked GFM-style by an inline
  pattern of our own, so code spans and blocks keep them as text, existing links are not linked
  twice and trailing punctuation stays outside the link. Python-Markdown has no autolink extension
  for bare URLs, and `pymdownx.magiclink` would add a dependency for this one feature.
- **Sanitization:** rendered HTML goes through `nh3.clean()` with an explicit allowlist before it
  is wrapped in `Markup`. The content is user-authored, so rendering and sanitizing are one step —
  never mark Markdown-derived HTML safe without it (`specivo/services/markdown_service.py`).
- **Bounded cost:** Python-Markdown is not linear on every input (unclosed `[` or `<`, repeated
  headings, deep nesting), so `specivo/services/markdown_budget.py` guards every render. A linear
  pre-scan estimates the cost and a cooperative deadline backs it up; text over either limit is
  shown as plain text with a notice, never dropped. Stored Markdown fields are capped at 256 Ki
  characters (`MAX_MARKDOWN_CHARS`), checked on write and by the preview endpoint.
- **Jinja2 filter:** `{{ content.text | markdown }}` — returns sanitized `Markup`
- **Diagrams:** a ```` ```mermaid ```` fence renders as `<pre class="sp-mermaid">` holding the
  escaped source; `frontend/js/modules/mermaid.js` loads the vendored Mermaid build only on pages
  that hold one and draws it client-side (`securityLevel: 'strict'`, no HTML labels)
- **CSS:** `.wiki-content`, `.editor-preview`, `.prose` classes style rendered HTML
- **Editing:** the `markdownEditor` component (`frontend/js/components/markdown-editor.js`) wraps
  EasyMDE; EasyMDE must load before `alpine-init.min.js`

### 8. Pagination

Paginated pages take one 1-based `page` parameter and, where the reader can pick the page size,
`per_page` (`?page=3&per_page=50`); never `offset`/`limit`, which stay in the REST API and the
MCP tools only. `specivo/web/pagination.py` holds the dependency (`page_params()`, shared
`LIST_PAGING` and `TABLE_PAGING`) that returns a `Paging` with `offset`/`limit` for the services,
and `tests/integration/test_web_page_param.py` fails on a web route that declares `offset` or
`limit` (the JSON suggestion endpoints of `filterCombobox` are allow-listed there).

The `pagination(total, paging, base_url, query)` macro in `components/macros.html` renders a
three-part bar:

```
26–43 of 43 · Page 2 of 2          « 1 [2] »          Show [25 ▾]
(info)                            (page links)       (page size)
```

- **`.sp-pagination`** / **`.sp-pagination-info`** / **`.sp-pagination-pages`** /
  **`.sp-pagination-size`** — the bar's parts. Links leave `page` out on page 1 and `per_page`
  out at the default size, and keep the filters passed in `query`.
- A page past the end of a non-empty list renders a notice with a link to the last page
  (`data-testid="pagination-past-end"`) instead of the bar; list templates show it in place of
  their empty state.
- The page-size `<select>` is driven by `data-pagination-per-page` + a listener in
  `frontend/js/modules/page-size.js` (no inline `onchange`); a new size starts at page one.

### 9. Static Asset Organization

```
frontend/                          # esbuild SOURCE (build time only: image stage, CI, dev)
  build.js package.json            # esbuild driver + scripts (esbuild devDep, echarts dep)
  css/ js/                         # modular partials and ES modules (see §2, §4)
specivo/static/
  dist/                            # GENERATED build output (gitignored), served at runtime
    css/specivo.min.<hash>.css  +  manifest.json
    js/{alpine-init,app,spend-chart,link-graph}.min.<hash>.js  +  manifest.json
  sw.js                            # service worker (PWA)
  vendor/                          # third-party — immutable
                                   #   bootstrap, alpine (standard + csp builds), htmx
                                   #   (+ json-enc ext), easymde, font-awesome,
                                   #   mermaid (diagrams, loaded on demand by
                                   #   modules/mermaid.js)
    LICENSES/                      # licence texts of everything shipped, vendored or
                                   #   bundled (ECharts, zrender, tslib included)
  fonts/                           # self-hosted WOFF2 — immutable
  img/                             # SVG favicon
```

`frontend/node_modules/` and all of `specivo/static/dist/` are gitignored.

### 10. Template Resolution Order

1. Custom theme from `data/themes/{name}/` (user-provided, optional)
2. Built-in theme from `specivo/templates/themes/{name}/` (if not "default")
3. Default theme `specivo/templates/themes/default/` (always present)
4. Custom error pages from `data/errors/` (optional: 403.html, 404.html, 500.html)
5. Shared templates `specivo/templates/_shared/` (error pages, email templates)

Default templates are baked into the Docker image. Custom themes/errors are in the external data
mount. Missing directories are silently skipped.

### 11. Brand Customization

The `brand_name` DB setting (default: "Specivo") replaces the hardcoded product name in:
- Sidebar brand text
- Login page heading
- All page `<title>` tags (via `{{ brand_name }}` template variable)
- PWA manifest (`/manifest.json`)

Cached in memory at startup, updated instantly when admin changes it. "Powered by Specivo" footer
keeps the product name (not the instance brand).

### 12. Charts: Apache ECharts

Charts use **Apache ECharts** (Apache-2.0; its renderer zrender is BSD-3-Clause), pinned to an
exact version in `frontend/package.json` and bundled by esbuild, not vendored:

- **Tree-shaken.** `frontend/js/lib/echarts.js` registers only the parts in use (bar and line charts; grid,
  tooltip, legend, dataset and aria components; the SVG renderer) and re-exports named functions.
  Charts import ECharts through it, never from `echarts` itself, and never re-export the
  `echarts/core` namespace, which would keep all of core in the bundle.
- **Page-specific bundle.** A chart page gets its own esbuild entry (today
  `frontend/js/spend-chart.js` → `dist/js/spend-chart.min.js`, shared by the AI spend reports
  and My AI usage) and loads it from the
  `{% block chart_js %}` of `base.html`, only when there is something to draw. Other pages never
  download the library. A chart inside an htmx partial (the issue page's AI usage tab) names
  the bundle in a `data-sp-chart-src` attribute instead; `frontend/js/modules/issue-ai-usage.js`
  loads it once when such content is swapped in, and the bundle's own htmx hooks draw later swaps.
- **The link graph view** (the issue's Graph tab, the wiki page's Graph block, the project's
  Graph page) uses the graph series (force layout), registered in a module of its own,
  `frontend/js/lib/echarts-graph.js`: registering it in `lib/echarts.js` would put it in the spend
  chart bundle as well. Its bundle, `link-graph.min.js`, is loaded by the project page's
  `chart_js` block and, for the tab and the block, by `frontend/js/modules/link-graph-loader.js`
  on first opening (from a `data-sp-graph-src` path, as for the issue's AI usage tab). Node titles
  are drawn as plain-text labels (no `rich` styles) and DOM tooltips, never as HTML.
- **The project timeline** (Gantt, `/projects/{key}/timeline/`) draws with the custom series:
  `renderItem` builds the bars, milestones, open bars, parent brackets and dependency lines from
  `api.coord`/`api.size`; `markLine` marks today and version dates, `markArea` sprints, and
  `dataZoom` (slider, Ctrl + wheel) moves the time axis, which runs in UTC days (`useUTC`) so a
  reader's time zone never shifts a bar. `frontend/js/lib/echarts-gantt.js` registers only
  `CustomChart`, grid, tooltip, dataZoom (inside and slider), markLine, markArea, aria and the SVG
  renderer; its bundle, `timeline.min.js`, is loaded by the timeline page's `chart_js` block only.
  The lib module also names each mark's SVG element through zrender's metadata hook
  (`registerSSRDataGetter`, the one ECharts' SSR mode uses): a mark's node carries
  `ecmeta_sp_mark` (kind) and `ecmeta_sp_ref` (issue key), so tests query marks by kind and key.
  The geometry is pure functions in `frontend/js/modules/timeline-layout.js` (dates to pixels,
  lanes, dependency points, mark per shape), shared with drag to reschedule; the chart option
  (model, theme, tooltips, `renderItem`) is `timeline-chart.js`, and `timeline.js` mounts it, keeps
  the zoom and follows htmx (swaps, cleanup, history restore). Each overdue, at-risk or closed
  mark gets a shape after it (filled triangle, hollow triangle, check), so its state is not
  colour alone. A table of the same rows, rendered by the server, is the accessible and
  narrow-screen representation: dates, status, progress, every link ("Follows", "Starts before
  … ends") and the versions and sprints the chart marks.
- **Rescheduling on the timeline** is in the same bundle, as extensions of the chart through
  `window.spTimeline` (its one registry): `modules/timeline-drag.js` (pointer),
  `timeline-keys.js` (keyboard and the date form), `timeline-reschedule.js` (the outcome) and the
  pure `timeline-drag-rules.js`. Drag uses plain pointer events on the chart's SVG, no drag library
  and no ECharts `graphic` component: a press on a mark the reader may move (found by its
  `ecmeta_sp_*` attributes) is captured on the canvas and kept from ECharts, so the inside dataZoom
  does not pan and zrender starts no click; a press that does not travel is a click and opens the
  issue. The ghost is a DOM box in an overlay over the chart, snapped to days and throttled with
  `requestAnimationFrame`; the bar itself never moves before the server has the dates. Drag is on
  only at `(min-width: 769px) and (any-pointer: fine)`. Keyboard users get one button per bar in a
  vertical toolbar with a roving tabindex (the buttons take no pointer events), focusable table rows
  and an "Edit dates" button per row; both open a date form read from the server. Every change, by
  drag or form, goes through the shared reschedule preview dialog (`sp:reschedule-preview`) with the
  row's `lock_version`, and the server's `apply` writes it: the timeline never writes dates itself.
- **SVG renderer**, so charts are sharp at any zoom and need no `<canvas>`.
- **Theme from CSS custom properties.** Colours, text and font are read at draw time
  (`--sp-text-*`, `--sp-border`, `--sp-bg-elevated`, `--sp-font-body`, and the series palette
  `--sp-chart-1`…`--sp-chart-8` in `tokens.css`); charts redraw when root theme attributes or
  `prefers-color-scheme` change.
- **CSP.** No inline script and no `eval`/`new Function` (the geo JSON parser that has one is not
  bundled). Data comes from a `data-` attribute; tooltips are built as DOM nodes with
  `textContent`, never as HTML strings, so stored names cannot inject markup. ECharts sets
  inline `style` on its own container, tooltip and SVG nodes, which `style-src 'unsafe-inline'`
  allows.
- **Accessible.** The chart element keeps `role="img"` and its translated `aria-label`, passed to
  the ECharts aria component as the description; the table under each chart holds the same
  numbers.
- **Offline.** The bundle makes no network requests; the image build (`npm ci`) fetches the
  package, so air-gapped installs run the prebuilt image as before.
- **Licences.** ECharts' `LICENSE` and `NOTICE`, its d3-derived part, zrender's and tslib's
  licences are in `specivo/static/vendor/LICENSES/` and `THIRD-PARTY-NOTICES.md`; a banner keeps
  the ECharts copyright at the top of the bundle.

### 13. URL prefix (`STEALTH_PREFIX`)

The whole instance, pages, static files and API included, can be served under a secret path
(`STEALTH_PREFIX`, read only through `base_path()` / `prefixed()` in `specivo/core/app_url.py`).
Every URL the UI writes must carry it; without a prefix all of this renders exactly as before.

- **Templates:** a root-relative URL starts with the `base` global: `href="{{ base }}/projects/"`,
  `'{{ base }}/issue/' + key` in an Alpine expression, `base ~ '/search/'` in a Jinja expression.
  A URL from a variable goes through the idempotent `| prefixed` filter.
- **JS:** `base.html` writes `<meta name="sp-base" content="{{ base }}">`; `spUrl(path)` (in
  `frontend/js/lib/globals.js`) adds the prefix to a root-relative path and leaves a prefixed or
  absolute one alone. `spFetch()` applies it itself, so its callers pass application paths;
  navigation, `htmx.ajax`, links built in JS and Alpine `:href`/`:src` bindings use `spUrl()`.
- **CSS:** `url()` in `frontend/css` is relative to the bundle (`../../fonts/...`), never `/static/`.
- **Server side:** redirects go through `redirect_to()` (`specivo/web/deps.py`); rendered Markdown
  gets the prefix in the sanitizer.
- **Guard:** `scripts/check_static_rules.py` fails on a URL that would leave the prefix; real
  exceptions are allow-listed there with their reason. `tests/e2e/test_stealth_prefix.py` crawls
  a prefixed instance.

## Consequences

**Positive:**
- Modular, navigable source — one Alpine component per file, CSS partitioned by cascade layer
- Minified, content-hashed bundles; manifests drive cache busting (no manual versioning)
- Runtime stays Node-free (bundles built in a discarded image stage); one build tool (esbuild)
  and one bundled library (ECharts)
- No generated files in git: no bundle diff noise or `dist/` merge conflicts, and no committed
  artifact that can drift from source
- No Bootstrap class collisions — `sp-` prefix is unambiguous
- PWA installable with dynamic branding

**Negative:**
- A build step exists: a fresh checkout has no bundles, so pages load unstyled and E2E cannot run
  until `make frontend-build` (or `make dev-up`) has built them
- Building the image pulls a Node base image for the build stage
- Alpine logic that uses string/global methods must stay in registered components to remain
  compatible with a future CSP-build switch
- Some CSS still uses unprefixed class names and layered `.sp-modal-*` children (see §4 deferred)

## Not Chosen

- **React/Vue/Svelte SPA** — too heavy for a server-rendered admin UI
- **Webpack/Vite** — esbuild is a single binary with one dependency; no need for a larger toolchain
- **CSS Modules / Tailwind** — Tailwind adds a heavier Node build; the `sp-` prefix + partials
  give enough isolation
- **Bootstrap JS components** — modals, dropdowns replaced with Alpine.js for lighter weight
- **Committing built bundles** — used from 2026-06-20 to 2026-09-15 (see §1): diff noise, `dist/`
  merge conflicts and a CI staleness guard, all avoidable with a multi-stage image build
- **Node in the runtime image** — the Node build stage is discarded; only `dist/` is copied into
  the Python image
- **Client-side syntax highlighting (Prism/Highlight.js)** — highlighting is done server-side by
  the `codehilite` Markdown extension (Pygments) instead, so no JS highlighter ships to the browser
  and no extra bundle is parsed on every page with a code block
