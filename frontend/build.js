const esbuild = require('esbuild');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

const args = process.argv.slice(2);
const isDev = args.includes('--dev');
const isWatch = args.includes('--watch');

const jsOutdir = path.resolve(__dirname, '..', 'specivo', 'static', 'dist', 'js');
const cssOutdir = path.resolve(__dirname, '..', 'specivo', 'static', 'dist', 'css');

// Bundle definitions. Each entry knows its source, output dir, output filename,
// and whether it is a JS or CSS bundle. The build loop and manifest writer
// treat them uniformly.
//
// Two JS bundles on every page, matching the historical load order:
// alpine-init.min.js registers all Alpine components/stores and must run
// BEFORE alpine.min.js; app.min.js wires the vanilla (non-Alpine) modules on
// DOMContentLoaded and runs after Alpine. Page-specific bundles follow them.
const bundles = [
  {
    type: 'js',
    entryPoints: ['js/alpine-init.js'],
    outdir: jsOutdir,
    outfile: path.join(jsOutdir, 'alpine-init.min.js'),
  },
  {
    type: 'js',
    entryPoints: ['js/app.js'],
    outdir: jsOutdir,
    outfile: path.join(jsOutdir, 'app.min.js'),
  },
  // The AI spend report charts, with Apache ECharts tree-shaken in. A bundle
  // of its own, loaded only by the report pages (pages/ai_usage/report.html),
  // so the chart library never weighs on other pages. The banner keeps the
  // ECharts copyright header (its sources use plain /* */ headers, which
  // minifying drops; zrender's and tslib's /*! */ headers are kept as is).
  {
    type: 'js',
    entryPoints: ['js/spend-chart.js'],
    outdir: jsOutdir,
    outfile: path.join(jsOutdir, 'spend-chart.min.js'),
    banner: {
      js: [
        '/*! Apache ECharts | Copyright 2017-2026 The Apache Software Foundation |',
        ' * Licensed under the Apache License, Version 2.0; this product includes software',
        ' * developed at The Apache Software Foundation (https://www.apache.org/).',
        ' * Parts derived from d3.js, Copyright 2010-2016 Mike Bostock (BSD-3-Clause).',
        ' * Full texts: /static/vendor/LICENSES/ */',
      ].join('\n'),
    },
  },
  // The link graph view (issue Graph tab, wiki page Graph block, project
  // Graph page), with ECharts' graph series tree-shaken in
  // (lib/echarts-graph.js). Loaded only by the graph views: the project page
  // from its chart_js block, the tab and the block on first opening
  // (modules/link-graph-loader.js). Same ECharts banner as the spend charts.
  {
    type: 'js',
    entryPoints: ['js/link-graph.js'],
    outdir: jsOutdir,
    outfile: path.join(jsOutdir, 'link-graph.min.js'),
    banner: {
      js: [
        '/*! Apache ECharts | Copyright 2017-2026 The Apache Software Foundation |',
        ' * Licensed under the Apache License, Version 2.0; this product includes software',
        ' * developed at The Apache Software Foundation (https://www.apache.org/).',
        ' * Parts derived from d3.js, Copyright 2010-2016 Mike Bostock (BSD-3-Clause).',
        ' * Full texts: /static/vendor/LICENSES/ */',
      ].join('\n'),
    },
  },
  // The project timeline (Gantt), with ECharts' custom series, dataZoom,
  // markLine and markArea tree-shaken in (lib/echarts-gantt.js). Loaded only
  // by the timeline page, from its chart_js block. Same ECharts banner.
  {
    type: 'js',
    entryPoints: ['js/timeline.js'],
    outdir: jsOutdir,
    outfile: path.join(jsOutdir, 'timeline.min.js'),
    banner: {
      js: [
        '/*! Apache ECharts | Copyright 2017-2026 The Apache Software Foundation |',
        ' * Licensed under the Apache License, Version 2.0; this product includes software',
        ' * developed at The Apache Software Foundation (https://www.apache.org/).',
        ' * Parts derived from d3.js, Copyright 2010-2016 Mike Bostock (BSD-3-Clause).',
        ' * Full texts: /static/vendor/LICENSES/ */',
      ].join('\n'),
    },
  },
  {
    type: 'css',
    entryPoints: ['css/specivo.css'],
    outdir: cssOutdir,
    outfile: path.join(cssOutdir, 'specivo.min.css'),
  },
];

const sharedOptions = {
  bundle: true,
  minify: !isDev,
  sourcemap: isDev,
  target: ['es2018'],
  // Stylesheet url()s (fonts, icons) are written relative to the bundle in
  // dist/css/ ("../../fonts/..."), so they resolve under the URL prefix
  // (STEALTH_PREFIX) like the bundle itself. Keep esbuild from resolving or
  // relocating them.
  external: ['../../fonts/*', '../../img/*'],
};

function contentHash(filePath) {
  const content = fs.readFileSync(filePath);
  return crypto.createHash('md5').update(content).digest('hex').slice(0, 8);
}

function cleanOldHashed(outdir, baseName) {
  const ext = path.extname(baseName);
  const stem = baseName.slice(0, -ext.length);
  const pattern = new RegExp(`^${stem}\\.[0-9a-f]{8}${ext.replace('.', '\\.')}$`);
  for (const file of fs.readdirSync(outdir)) {
    if (pattern.test(file)) {
      fs.unlinkSync(path.join(outdir, file));
    }
  }
}

function writeManifest(outdir, entries) {
  const manifest = {};
  for (const entry of entries) {
    const baseName = path.basename(entry.outfile);
    const filePath = entry.outfile;
    if (!fs.existsSync(filePath)) continue;

    const hash = contentHash(filePath);
    const ext = path.extname(baseName);
    const stem = baseName.slice(0, -ext.length);
    const hashedName = `${stem}.${hash}${ext}`;

    cleanOldHashed(outdir, baseName);
    fs.copyFileSync(filePath, path.join(outdir, hashedName));

    manifest[baseName] = hashedName;
  }

  const manifestPath = path.join(outdir, 'manifest.json');
  fs.writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + '\n');
  console.log(`Wrote ${path.relative(process.cwd(), manifestPath)}:`, manifest);
}

// Watch mode rebuilds each bundle in place under its logical name, and the app
// reads manifests only at startup, so a content hash would go stale on the
// first rebuild. Map every bundle to its logical name instead, and drop hashed
// copies left behind by an earlier one-off build.
function writeWatchManifest(outdir, entries) {
  const manifest = {};
  for (const entry of entries) {
    const baseName = path.basename(entry.outfile);
    cleanOldHashed(outdir, baseName);
    manifest[baseName] = baseName;
  }

  const manifestPath = path.join(outdir, 'manifest.json');
  const content = JSON.stringify(manifest, null, 2) + '\n';
  const current = fs.existsSync(manifestPath) ? fs.readFileSync(manifestPath, 'utf8') : null;
  if (current !== content) {
    fs.writeFileSync(manifestPath, content);
    console.log(`Wrote ${path.relative(process.cwd(), manifestPath)}:`, manifest);
  }
}

// One manifest per output dir (so the template tag can load each
// independently and asset types stay decoupled).
function writeManifests() {
  const byOutdir = new Map();
  for (const bundle of bundles) {
    if (!byOutdir.has(bundle.outdir)) byOutdir.set(bundle.outdir, []);
    byOutdir.get(bundle.outdir).push(bundle);
  }
  for (const [outdir, entries] of byOutdir.entries()) {
    if (isWatch) {
      writeWatchManifest(outdir, entries);
    } else {
      writeManifest(outdir, entries);
    }
  }
}

async function build() {
  // Ensure output dirs exist.
  for (const bundle of bundles) {
    fs.mkdirSync(bundle.outdir, { recursive: true });
  }

  // In watch mode, rewrite the manifests after every rebuild, so a one-off
  // build run in between cannot leave a hashed manifest behind.
  let watching = false;
  const watchManifestPlugin = {
    name: 'watch-manifest',
    setup(pluginBuild) {
      pluginBuild.onEnd(() => {
        if (watching) writeManifests();
      });
    },
  };

  for (const bundle of bundles) {
    const opts = {
      ...sharedOptions,
      entryPoints: bundle.entryPoints,
      outfile: bundle.outfile,
      ...(bundle.banner ? { banner: bundle.banner } : {}),
    };

    if (isWatch) {
      const ctx = await esbuild.context({ ...opts, plugins: [watchManifestPlugin] });
      // Build once before watching so the manifests point at real files. A
      // build error must not kill the watcher: esbuild has logged it already.
      await ctx.rebuild().catch(() => {});
      await ctx.watch();
      console.log(`Watching ${bundle.entryPoints[0]}...`);
    } else {
      await esbuild.build(opts);
      console.log(`Built ${path.relative(process.cwd(), bundle.outfile)}`);
    }
  }

  writeManifests();
  if (isWatch) {
    watching = true;
    console.log('Watching for changes.');
  } else {
    console.log(isDev ? 'Dev build complete.' : 'Production build complete.');
  }
}

build().catch((err) => {
  console.error(err);
  process.exit(1);
});
