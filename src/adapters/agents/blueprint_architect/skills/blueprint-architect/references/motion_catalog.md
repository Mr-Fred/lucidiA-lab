# Director's Motion Grammar Catalog v1 (15 Curated Presets)

Use these 15 executable presets to direct film language by topic mood in each beat's `visual_intent` (while keeping `camera_action` in `focus_zoom` / `dock_and_zoom` / `step_reveal`). Downstream `remotion_coder` maps them to optional props on `StageFrame`, `FlowDiagram`, `ComparisonSplit`, `FeatureGrid`, `CodeWindow`, `MockupFrame`, and `MetricBars` — and smart palette defaults apply automatically even when omitted.

## 1. Camera Moves (5 Presets — `StageFrame.cameraMove`)

| Preset ID | Visual Behavior | Best Used For |
| :--- | :--- | :--- |
| `spatial_pan_left` | Beat slides in from `+140px` X with `1.0 -> 0.985 -> 1.0` settle; outgoing beat pans `-120px` X (mirrors on `RTL`). | Sequential pipeline steps, cause -> effect progression (default on Beats `2..N`). |
| `spatial_pan_right` | Reverse horizontal spatial slide across the studio canvas. | Stepping back to compare or contrasting alternatives. |
| `depth_zoom_push` | Smooth `0.93 -> 1.0` Z-depth push-in (`0.95 -> 1.0` on Beat 1) with clean opacity dissolve. | Opening hooks, major thesis reveals, chapter intros (default on Beat 1). |
| `isometric_tilt_3d` | `perspective(1200px) rotateX(6deg) rotateY(-5deg)` settling to `(2deg, -2deg)` with soft depth shadow. | Architecture diagrams, hardware/systems deep-dives, `MetricBars`. |
| `parallax_drift` | Foreground UI drifts `+18px` while backdrop/atmosphere drifts `-24px` across the beat. | Calm editorial storytelling, reflective takeaways. |

## 2. Choreography (4 Presets — `choreography` / `spotlightStyle` / `animateNumbers`)

| Preset ID | Visual Behavior | Best Used For |
| :--- | :--- | :--- |
| `spring_cascade` | Cards/items enter with staggered `~120ms` FPS-scaled spring offsets + `18px` Y-lift. | `FeatureGrid`, bullet lists, multi-step takeaways. |
| `bracket_lock_on` | Luminous cyan/accent L-shaped HUD corner brackets snap around the active spotlighted node/card. | Active spotlight in `FlowDiagram`, `ComparisonSplit`, `FeatureGrid` (default on `STUDIO_DARK`). |
| `clip_mask_wipe` | Clean directional `clipPath: inset(...)` reveal synchronized to beat entry (RTL-aware). | `MockupFrame`, `CodeWindow`, crisp technical reveals. |
| `metric_roll_up` | Numeric values in `MetricBars` roll smoothly from `0 -> target` over the first `40%` of each cue window. | Benchmarks, speedups, latency/throughput wins (enabled by default). |

## 3. Atmospheres (3 Presets — `StageFrame.atmosphere`)

| Preset ID | Visual Behavior | Best Used For |
| :--- | :--- | :--- |
| `glass_bokeh_particles` | Subtle deterministic drifting luminous dust motes + frosted-glass specular card top edges. | `studio_dark` tech promos, AI/web-dev explainers (default on `STUDIO_DARK`). |
| `circuit_grid_parallax` | Low-opacity (`0.06–0.09`) architectural circuit/dot grid with slow diagonal parallax drift. | Systems, hardware, TPU/GPU, distributed architecture. |
| `editorial_paper_grain` | Warm radial studio vignette + crisp inset editorial registration rules. | `editorial_light` essays, Stripe-style calm explainers (default on `EDITORIAL_LIGHT`). |

## 4. Paired Procedural Micro-SFX (3 Presets — Automatic Audio Post-Prod)

| Preset ID | Audio Behavior | Triggered On |
| :--- | :--- | :--- |
| `camera_whoosh` | Bandpass-filtered pink-noise sweep (`220Hz -> 900Hz -> 300Hz`, `0.28s`, `-20 dBFS`). | Every `spatial_pan_*` / beat transition boundary. |
| `ui_tick` | Crisp damped `1800Hz` sine + transient click (`0.045s`, `-22 dBFS`). | Card/node spotlight transitions (`spring_cascade` / `bracket_lock_on`). |
| `lock_on_ping` | Soft harmonic two-tone chime (`523Hz + 784Hz`, `0.35s`, `-18 dBFS`). | Final takeaway / hero metric beat & multi-chapter boundaries. |

## 5. Recommended Topic-to-Mood Pairings

- **Systems / Hardware / Distributed Architecture:** `circuit_grid_parallax` + `isometric_tilt_3d` (diagram/benchmark beats) + `spatial_pan_left` (pipeline) + `metric_roll_up`.
- **DevTools / Code Walkthrough Short (`studio_dark`):** `glass_bokeh_particles` + `depth_zoom_push` (Beat 1) + `spatial_pan_left` + `clip_mask_wipe` (`CodeWindow`/`MockupFrame`) + `bracket_lock_on`.
- **Editorial Technical Essay (`editorial_light`):** `editorial_paper_grain` + `depth_zoom_push` (Beat 1) + `spatial_pan_left` / `parallax_drift` + `spring_cascade`.
