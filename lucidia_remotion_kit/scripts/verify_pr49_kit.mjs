#!/usr/bin/env node
/**
 * Empirical Node + esbuild SSR verification probe for PR #49 Remotion Kit invariants:
 * - Light-first resolvePalette() default (#FAF7F2 / #1E293B) & studio_dark explicit override
 * - Locked 16 runtime exports in src/kit/index.ts
 * - Zero forbidden tokens (Math.sin, Math.cos, blur(, feTurbulence, -1080px, [0.22, 1], [0.25, 1])
 * - Gate A 4% safe-box transform margins on 16:9 & 9:16 across all camera presets
 * - Ken Burns 1.05->1.11 pan floor (zero blank edge exposure)
 * - AmbientBackdrop editorial_paper_grain clipped [6%, 94%] bead bounds across frames
 * - FlowDiagram vertical chevron rotate(90deg) lock at frame 0 & mid-beat
 * - MetricBars formatMetricValue smart spacing (4.3x, 60fps, 1 Maps supply)
 * - ComparisonSplit negative/warning polarity (never emerald/check unless positive)
 * - MockupFrame diff + highlight sweep & - line-through
 * - StageFrame LTR/RTL header wipe & zero NaN across all SSR renders
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";
import esbuild from "../node_modules/esbuild/lib/main.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const kitRoot = path.resolve(__dirname, "..");
const srcKit = path.join(kitRoot, "src", "kit");
const require = createRequire(import.meta.url);
const React = require(path.join(kitRoot, "node_modules/react"));
const ReactDOMServer = require(path.join(kitRoot, "node_modules/react-dom/server"));

// 1. Scan all kit *.ts(x) files for forbidden tokens.
const kitFiles = fs
  .readdirSync(srcKit)
  .filter((f) => f.endsWith(".ts") || f.endsWith(".tsx"))
  .sort();
assert.equal(kitFiles.length, 12, `Expected 12 src/kit TS/TSX files, got ${kitFiles.length}: ${kitFiles}`);
function countTsFiles(dir) {
  let n = 0;
  for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
    if (ent.name === "node_modules" || ent.name.startsWith(".")) continue;
    const full = path.join(dir, ent.name);
    if (ent.isDirectory()) n += countTsFiles(full);
    else if (ent.name.endsWith(".ts") || ent.name.endsWith(".tsx")) n += 1;
  }
  return n;
}
assert.equal(countTsFiles(kitRoot), 16, `Expected ts_files == 16 in lucidia_remotion_kit`);
const forbiddenTokens = [
  "Math.sin(",
  "Math.cos(",
  "feTurbulence",
  "blur(",
  "-1080px",
  "[0.22, 1]",
  "[0.25, 1]",
];
for (const fname of kitFiles) {
  const body = fs.readFileSync(path.join(srcKit, fname), "utf8");
  for (const tok of forbiddenTokens) {
    assert(!body.includes(tok), `Forbidden token ${tok} found in ${fname}`);
  }
}

// 2. Bundle kit modules into CJS in memory with controllable frame/videoConfig mock.
const mockRemotionPlugin = {
  name: "mock-remotion",
  setup(build) {
    build.onResolve({ filter: /^remotion$/ }, () => ({ path: "remotion", namespace: "mock" }));
    build.onLoad({ filter: /.*/, namespace: "mock" }, () => ({
      contents: `
        const React = require("react");
        globalThis.__MOCK_FRAME = globalThis.__MOCK_FRAME ?? 0;
        globalThis.__MOCK_CFG = globalThis.__MOCK_CFG ?? { width: 1080, height: 1920, fps: 60, durationInFrames: 300 };
        exports.useCurrentFrame = () => globalThis.__MOCK_FRAME;
        exports.useVideoConfig = () => globalThis.__MOCK_CFG;
        exports.AbsoluteFill = ({ style, children }) => React.createElement("div", { style }, children);
        exports.Img = (p) => React.createElement("img", p);
        exports.OffthreadVideo = (p) => React.createElement("video", p);
        exports.staticFile = (p) => p;
        exports.interpolate = (v, inp, out, opts) => {
          let x = v;
          if (opts && opts.extrapolateLeft === "clamp" && x < inp[0]) x = inp[0];
          if (opts && opts.extrapolateRight === "clamp" && x > inp[inp.length - 1]) x = inp[inp.length - 1];
          for (let i = 0; i < inp.length - 1; i++) {
            const a = inp[i], b = inp[i + 1];
            if (x <= b || i === inp.length - 2) {
              const t = b === a ? 0 : (x - a) / (b - a);
              return out[i] + t * (out[i + 1] - out[i]);
            }
          }
          return out[out.length - 1];
        };
        exports.spring = ({ frame = 0, fps = 60, config = {} }) => {
          if (frame <= 0) return 0;
          const t = frame / Math.max(1, fps);
          const stiffness = config.stiffness ?? 150;
          const damping = config.damping ?? 20;
          const tau = Math.sqrt(stiffness) / (damping * 0.85);
          return Math.min(1, 1 - Math.exp(-t * Math.max(6, tau * 12)));
        };
      `,
      loader: "js",
    }));
  },
};

async function loadModule(entryRel) {
  const res = await esbuild.build({
    entryPoints: [path.join(srcKit, entryRel)],
    bundle: true,
    platform: "node",
    format: "cjs",
    write: false,
    external: ["react", "react-dom"],
    plugins: [mockRemotionPlugin],
  });
  const mod = { exports: {} };
  const fn = new Function("require", "module", "exports", res.outputFiles[0].text);
  fn(require, mod, mod.exports);
  return mod.exports;
}

const kit = await loadModule("index.ts");
const mp = await loadModule("motionPresets.ts");
const ab = await loadModule("AmbientBackdrop.tsx");
const cm = await loadModule("CodeAndMetrics.tsx");
const ml = await loadModule("MediaLayer.tsx");

// 3. Locked 16 runtime exports in index.ts.
const runtimeKeys = Object.keys(kit).sort();
assert.equal(runtimeKeys.length, 16, `Expected 16 runtime exports, got ${runtimeKeys.length}: ${runtimeKeys}`);

// 4. Pillar A: resolvePalette defaults to EDITORIAL_LIGHT (#FAF7F2 / #1E293B); dark override works.
for (const raw of [undefined, null, "", "auto", "unknown_theme"]) {
  const p = kit.resolvePalette(raw);
  assert.equal(p.name, "editorial_light");
  assert.equal(p.background, "#FAF7F2");
  assert.equal(p.text_primary, "#1E293B");
}
assert.equal(kit.resolvePalette("studio_dark").name, "studio_dark");
assert.equal(kit.resolvePalette("dark").name, "studio_dark");
assert.equal(mp.isDarkPalette(undefined), false);

// 5. Gate A 4% safe-box pixel bounds across all camera presets on 16:9 (1920x1080) & 9:16 (1080x1920).
const presets = [
  "depth_zoom_push",
  "whip_slide_transition",
  "spatial_pan_left",
  "spatial_pan_right",
  "directional_curtain_wipe",
  "isometric_hud_tilt",
  "parallax_drift",
];
for (const aspectProfile of ["LANDSCAPE_16X9", "PORTRAIT_9X16"]) {
  const W = aspectProfile === "LANDSCAPE_16X9" ? 1920 : 1080;
  const H = aspectProfile === "LANDSCAPE_16X9" ? 1080 : 1920;
  const safe = kit.SAFE_ZONES[aspectProfile];
  const padX = safe.paddingX + (aspectProfile === "PORTRAIT_9X16" ? 12 : 28);
  const padTop = safe.paddingTop;
  const minSafeX = W * 0.04;
  const minSafeY = H * 0.04;
  for (const preset of presets) {
    // Check steady mid-beat frames (after entry wipe/slide completes, before exit fade starts).
    for (const f of [45, 150, 250]) {
      const res = mp.resolveCameraTransform({
        preset,
        frame: f,
        fps: 60,
        beatDurationInFrames: 300,
        transitionFrames: 14,
        isOpeningBeat: false,
        isClosingBeat: false,
        direction: "LTR",
        aspectProfile,
      });
      assert(!res.transform.includes("NaN"), `NaN in ${preset}@${f}`);
      const scaleMatch = res.transform.match(/scale\(([-0-9.]+)\)/);
      const s = scaleMatch ? Number(scaleMatch[1]) : 1.0;
      const txPxMatches = [...res.transform.matchAll(/translateX\(([-0-9.]+)px\)/g)];
      const tx = txPxMatches.reduce((acc, m) => acc + Number(m[1]), 0);
      const halfW = W / 2 - padX;
      const halfH = H / 2 - padTop;
      const leftMargin = W / 2 - halfW * s + tx;
      const rightMargin = W / 2 - halfW * s - tx;
      const topMargin = H / 2 - halfH * s;
      assert(leftMargin >= minSafeX - 0.5, `${aspectProfile} ${preset}@${f} leftMargin=${leftMargin.toFixed(1)} < ${minSafeX}`);
      assert(rightMargin >= minSafeX - 0.5, `${aspectProfile} ${preset}@${f} rightMargin=${rightMargin.toFixed(1)} < ${minSafeX}`);
      assert(topMargin >= minSafeY - 0.5, `${aspectProfile} ${preset}@${f} topMargin=${topMargin.toFixed(1)} < ${minSafeY}`);
    }
  }
}

// 6. Ken Burns pan floor on MediaLayer (scale >= 1.05 at frame 0 so ±16px pan never exposes blank edge).
for (const f of [0, 150, 300]) {
  globalThis.__MOCK_FRAME = f;
  globalThis.__MOCK_CFG = { width: 1920, height: 1080, fps: 60, durationInFrames: 300 };
  const html = ReactDOMServer.renderToStaticMarkup(
    React.createElement(ml.SplitMediaPanel, {
      asset: { src: "bg.png", kind: "keyframe", mode: "pip_card", kenBurns: true },
      palette: kit.EDITORIAL_LIGHT,
      aspectProfile: "LANDSCAPE_16X9",
      direction: "LTR",
      beatDurationInFrames: 300,
    }),
  );
  assert(!html.includes("NaN"), `NaN in SplitMediaPanel@${f}`);
  const m = html.match(/translate\(([-0-9.]+)px,\s*([-0-9.]+)px\)\s*scale\(([-0-9.]+)\)/);
  assert(m, `Missing Ken Burns translate+scale at frame ${f}: ${html}`);
  const panX = Math.abs(Number(m[1]));
  const scale = Number(m[3]);
  assert(scale >= 1.05, `Ken Burns scale ${scale} < 1.05 at frame ${f}`);
  assert(((scale - 1) * 760) / 2 > panX, `Ken Burns pan ${panX}px exceeds scale slack at frame ${f}`);
}

// 7. AmbientBackdrop editorial_paper_grain clipped [6%, 94%] track bounds across frames.
for (const f of [0, 90, 374, 375, 1000]) {
  globalThis.__MOCK_FRAME = f;
  const html = ReactDOMServer.renderToStaticMarkup(
    React.createElement(ab.AmbientBackdrop, {
      preset: "editorial_paper_grain",
      palette: kit.EDITORIAL_LIGHT,
      direction: "LTR",
    }),
  );
  assert(!html.includes("NaN"), `NaN in AmbientBackdrop@${f}`);
  assert(html.includes("left:6%;right:6%;height:4px;overflow:hidden"), `Missing clipped bead track@${f}`);
  assert(html.includes("translateX(-50%)"), `Missing centered bead translateX@${f}`);
}

// 8. FlowDiagram vertical chevron strictly locked to rotate(90deg) at frame 0 & mid-beat.
for (const f of [0, 45, 150, 240]) {
  globalThis.__MOCK_FRAME = f;
  globalThis.__MOCK_CFG = { width: 1080, height: 1920, fps: 60, durationInFrames: 300 };
  const html = ReactDOMServer.renderToStaticMarkup(
    React.createElement(kit.FlowDiagram, {
      palette: kit.EDITORIAL_LIGHT,
      aspectProfile: "PORTRAIT_9X16",
      direction: "LTR",
      nodes: [
        { id: "a", label: "Step 1", icon: "code" },
        { id: "b", label: "Step 2", icon: "check" },
        { id: "c", label: "Step 3", icon: "clock" },
      ],
      edges: [
        ["a", "b"],
        ["b", "c"],
      ],
    }),
  );
  assert(!html.includes("NaN"), `NaN in FlowDiagram@${f}`);
  const rotMatches = html.match(/transform:rotate\(90deg\)/g) || [];
  assert.equal(rotMatches.length, 2, `Expected 2 rotate(90deg) vertical arrows@${f}, got ${rotMatches.length}`);
  assert(!html.includes("rotate(-90deg)") && !html.includes("rotate(270deg)"), `Upward arrow leak@${f}`);
}

// 9. MetricBars formatMetricValue smart unit spacing.
assert.equal(cm.formatMetricValue(4.3, "x"), "4.3x");
assert.equal(cm.formatMetricValue(60, "fps"), "60fps");
assert.equal(cm.formatMetricValue(98.5, "%"), "98.5%");
assert.equal(cm.formatMetricValue(12, "ms"), "12ms");
assert.equal(cm.formatMetricValue(1, "Maps supply to demand"), "1 Maps supply to demand");
assert.equal(cm.formatMetricValue(3, " stages"), "3 stages");

// 10. ComparisonSplit negative/warning polarity never forces emerald/check unless positive.
globalThis.__MOCK_FRAME = 180;
const negHtml = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.ComparisonSplit, {
    palette: kit.EDITORIAL_LIGHT,
    aspectProfile: "LANDSCAPE_16X9",
    leftTitle: "Before",
    leftItems: ["Slow"],
    leftTone: "warning",
    rightTitle: "Broken",
    rightItems: ["Crash"],
    rightTone: "negative",
  }),
);
assert(negHtml.includes("#E11D48"), "Missing negative rose accent #E11D48 on light mode");
assert(!negHtml.includes(kit.EDITORIAL_LIGHT.accent_positive), "Negative card must not use emerald accent_positive");
const posHtml = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.ComparisonSplit, {
    palette: kit.EDITORIAL_LIGHT,
    aspectProfile: "LANDSCAPE_16X9",
    leftTitle: "Before",
    leftItems: ["Slow"],
    leftTone: "warning",
    rightTitle: "Fixed",
    rightItems: ["Fast"],
    rightTone: "positive",
  }),
);
assert(posHtml.includes(kit.EDITORIAL_LIGHT.accent_positive), "Positive card must use emerald accent_positive");

// 11. MockupFrame diff + sweep & - line-through; HeroCallout & FeatureGrid non-blank at frame 0.
globalThis.__MOCK_FRAME = 180;
const diffHtml = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.MockupFrame, {
    variant: "diff",
    title: "patch.ts",
    lines: ["- oldCall()", "+ newCall()"],
    palette: kit.EDITORIAL_LIGHT,
    aspectProfile: "LANDSCAPE_16X9",
  }),
);
assert(diffHtml.includes("line-through"), "Missing line-through on removed diff line");
assert(diffHtml.includes("scaleX("), "Missing highlight sweep scaleX on added diff line");

globalThis.__MOCK_FRAME = 0;
const heroHtml = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.HeroCallout, {
    palette: kit.EDITORIAL_LIGHT,
    aspectProfile: "PORTRAIT_9X16",
    title: "Hello World",
    subtitle: "Sub",
  }),
);
assert(!heroHtml.includes("opacity:0;") && !heroHtml.includes("NaN"), "HeroCallout must be non-blank at frame 0");

// 12. StageFrame LTR & RTL header wipe + zero NaN.
for (const direction of ["LTR", "RTL"]) {
  globalThis.__MOCK_FRAME = 20;
  const sfHtml = ReactDOMServer.renderToStaticMarkup(
    React.createElement(
      kit.StageFrame,
      {
        palette: kit.EDITORIAL_LIGHT,
        aspectProfile: "LANDSCAPE_16X9",
        direction,
        fontFamily: "Inter",
        header: "Architecture",
        progress: 0.4,
        attributionFooter: "Source: Example",
        beatDurationInFrames: 300,
      },
      React.createElement("div", null, "Body"),
    ),
  );
  assert(!sfHtml.includes("NaN"), `NaN in StageFrame ${direction}`);
  assert(sfHtml.includes("scaleX(") && sfHtml.includes("scaleY("), `Missing header wipe in StageFrame ${direction}`);
  assert(sfHtml.includes(direction === "RTL" ? "270deg" : "90deg"), `Wrong RTL/LTR gradient angle in StageFrame ${direction}`);
}

// 13. PR #51 ghost placeholder slots on FlowDiagram & FeatureGrid (frame 0 vs late active frame).
globalThis.__MOCK_FRAME = 0;
globalThis.__MOCK_CFG = { width: 1080, height: 1920, fps: 60, durationInFrames: 300 };
const flowF0 = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.FlowDiagram, {
    palette: kit.EDITORIAL_LIGHT,
    aspectProfile: "PORTRAIT_9X16",
    direction: "LTR",
    nodes: [
      { id: "a", label: "Node Alpha", icon: "code" },
      { id: "b", label: "Node Beta", icon: "check" },
      { id: "c", label: "Node Gamma", icon: "clock" },
    ],
    edges: [
      ["a", "b"],
      ["b", "c"],
    ],
  }),
);
assert(flowF0.includes("Node Alpha"), "FlowDiagram item 0 must be readable at frame 0");
assert(!flowF0.includes("Node Beta") && !flowF0.includes("Node Gamma"), "Ghost FlowDiagram slots must hide spoiler text at frame 0");
assert.equal((flowF0.match(/data-slot-state="ghost"/g) || []).length, 2, "Expected 2 FlowDiagram ghost slots at frame 0");
assert.equal((flowF0.match(/data-slot-state="active"/g) || []).length, 1, "Expected 1 active FlowDiagram slot at frame 0");
assert(flowF0.includes("1.5px dashed"), "Expected 1.5px dashed border on ghost FlowDiagram slots");
assert(flowF0.includes('stroke-dasharray="4 4"'), "Expected dashed guide stroke on ghost FlowDiagram connectors");
assert(!flowF0.includes("<circle"), "Ghost FlowDiagram connector must not emit packet pulse at frame 0");

globalThis.__MOCK_FRAME = 240;
const flowLate = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.FlowDiagram, {
    palette: kit.EDITORIAL_LIGHT,
    aspectProfile: "PORTRAIT_9X16",
    direction: "LTR",
    nodes: [
      { id: "a", label: "Node Alpha", icon: "code" },
      { id: "b", label: "Node Beta", icon: "check" },
      { id: "c", label: "Node Gamma", icon: "clock" },
    ],
    edges: [
      ["a", "b"],
      ["b", "c"],
    ],
  }),
);
assert(flowLate.includes("Node Alpha") && flowLate.includes("Node Beta") && flowLate.includes("Node Gamma"));
assert.equal((flowLate.match(/data-slot-state="ghost"/g) || []).length, 0, "Expected 0 ghost slots at late frame");

// Edge controls: RTL FlowDiagram and explicit empty cueFrames array produce zero NaN.
globalThis.__MOCK_FRAME = 0;
globalThis.__MOCK_CFG = { width: 1920, height: 1080, fps: 60, durationInFrames: 300 };
const flowRtl = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.FlowDiagram, {
    palette: kit.EDITORIAL_LIGHT,
    aspectProfile: "LANDSCAPE_16X9",
    direction: "RTL",
    cueFrames: [],
    nodes: [
      { id: "a", label: "RTL A" },
      { id: "b", label: "RTL B" },
    ],
  }),
);
assert(!flowRtl.includes("NaN") && flowRtl.includes("scaleX(-1)") && flowRtl.includes('data-slot-state="ghost"'));

// FeatureGrid frame 0 ghost slots vs late active frame.
globalThis.__MOCK_FRAME = 0;
globalThis.__MOCK_CFG = { width: 1080, height: 1920, fps: 60, durationInFrames: 300 };
const gridF0 = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.FeatureGrid, {
    palette: kit.EDITORIAL_LIGHT,
    aspectProfile: "PORTRAIT_9X16",
    cards: [
      { title: "Card One", body: "Visible immediately", icon: "cpu" },
      { title: "Card Two", body: "Spoiler body two", icon: "layers" },
      { title: "Card Three", body: "Spoiler body three", icon: "check" },
    ],
  }),
);
assert(gridF0.includes("Card One") && gridF0.includes("Visible immediately"));
assert(!gridF0.includes("Card Two") && !gridF0.includes("Spoiler body two") && !gridF0.includes("Card Three"));
assert.equal((gridF0.match(/data-slot-state="ghost"/g) || []).length, 2, "Expected 2 FeatureGrid ghost slots at frame 0");
assert(gridF0.includes("1.5px dashed") && !gridF0.includes("NaN"));

globalThis.__MOCK_FRAME = 240;
const gridLate = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.FeatureGrid, {
    palette: kit.EDITORIAL_LIGHT,
    aspectProfile: "PORTRAIT_9X16",
    cards: [
      { title: "Card One", body: "Visible immediately", icon: "cpu" },
      { title: "Card Two", body: "Spoiler body two", icon: "layers" },
      { title: "Card Three", body: "Spoiler body three", icon: "check" },
    ],
  }),
);
assert(gridLate.includes("Card One") && gridLate.includes("Card Two") && gridLate.includes("Card Three"));
assert.equal((gridLate.match(/data-slot-state="ghost"/g) || []).length, 0, "Expected 0 FeatureGrid ghost slots at late frame");

// 14. Defensive EDITORIAL_LIGHT fallback when palette is omitted at runtime (zero TypeError).
globalThis.__MOCK_FRAME = 0;
globalThis.__MOCK_CFG = { width: 1080, height: 1920, fps: 60, durationInFrames: 300 };
const flowNoPal = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.FlowDiagram, {
    aspectProfile: "PORTRAIT_9X16",
    direction: "LTR",
    nodes: [
      { id: "a", label: "First" },
      { id: "b", label: "Second" },
    ],
    edges: [["a", "b"]],
  }),
);
const gridNoPal = ReactDOMServer.renderToStaticMarkup(
  React.createElement(kit.FeatureGrid, {
    aspectProfile: "PORTRAIT_9X16",
    cards: [
      { title: "One", body: "Alpha" },
      { title: "Two", body: "Beta" },
    ],
  }),
);
assert(flowNoPal.includes('data-slot-state="ghost"') && !flowNoPal.includes("NaN"));
assert(gridNoPal.includes('data-slot-state="ghost"') && !gridNoPal.includes("NaN"));

// 15. PR #52 editorial_light ghost-slot contrast bump & studio_dark separation.
const ghostLight = mp.resolveGhostSlotStyle(kit.EDITORIAL_LIGHT, false);
assert.equal(ghostLight.opacity, 0.3, `Expected editorial_light ghost opacity 0.3, got ${ghostLight.opacity}`);
assert.equal(ghostLight.border, "1.5px dashed #94A3B8");
assert.equal(ghostLight.backgroundColor, "rgba(15, 23, 42, 0.045)");
const ghostDark = mp.resolveGhostSlotStyle(kit.STUDIO_DARK, true);
assert.equal(ghostDark.opacity, 0.24, `Expected studio_dark ghost opacity 0.24, got ${ghostDark.opacity}`);
assert(gridF0.includes("opacity:0.82") && gridF0.includes("opacity:0.58"), "Expected GhostCardSkeleton bars 0.82/0.58");

console.log("PR49_KIT_SSR_VERIFY_PASS | exports=16 | ts_files=16 | checks=15/15");
