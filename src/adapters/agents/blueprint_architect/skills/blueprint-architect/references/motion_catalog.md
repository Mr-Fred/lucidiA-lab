# Director's Motion Grammar Catalog v2 (Physics Tiers, Bucket A, Bucket B & Mood Playbooks)

Authoritative machine-readable catalog: `references/motion_grammar_v2.json`. Select **one coherent Mood Playbook per script** so `energy_tier`, `atmosphere`, `cameraMove`, `choreography`, `media_cue.broll_preset_id`, and procedural SFX match harmoniously across all beats (while keeping `SceneBeatSpec.camera_action` in `focus_zoom` / `dock_and_zoom` / `step_reveal`).

## 1. Three Calibrated Spring Physics Tiers (`StageFrame.energyTier`)

| Energy Tier | `spring()` Config | Feel / Lineage | Best For |
| :--- | :--- | :--- | :--- |
| `calm_editorial` | `stiffness: 60, damping: 14, mass: 1` | Smooth, unhurried settle (Vox, Johnny Harris) | Multi-minute essays, historical framing, trade-off comparisons |
| `cinematic_dramatic` | `stiffness: 170, damping: 26, mass: 1` | Balanced momentum & precision (Apple, Linear, Stripe) | 2.5D architecture reveals, launches, chapter intros (`16:9` default) |
| `punchy_explainer` | `stiffness: 300, damping: 30, mass: 1` | Instant lock, zero float (Fireship, Hyperplexed) | High-retention `9:16` Shorts, failure->fix code diffs (`9:16` default) |

- **Cascade Stagger Calibration:** `staggered_spring_cascade` / `spring_cascade` uses `{ stiffness: 150, damping: 22, mass: 1 }` with `75ms` (`~4.5` frames @ 60fps) stagger.

## 2. Bucket A Executable Presets (v1 + 5 Net-New QA-Sanitized v2 Presets)

- **Camera Moves (`StageFrame.cameraMove`):**
  - `spatial_pan_left` / `spatial_pan_right`: Bounded `+140px / -120px` horizontal pan (RTL-mirrored).
  - `depth_zoom_push`: Safety-capped `scale(0.92 -> 1.0)` incoming / `scale(1.0 -> 1.08)` outgoing.
  - `isometric_hud_tilt` (`isometric_tilt_3d`): Safety-capped `perspective(1200px) rotateX(6deg -> 2deg) rotateY(-8deg -> -2deg)` with soft depth shadow.
  - `parallax_drift`: Calm foreground `+18px` / backdrop `-24px` linear drift.
  - `whip_slide_transition` *(v2)*: `250ms cubic-bezier(0.16, 1, 0.3, 1)` viewport-relative `+28% -> 0` incoming / `0 -> -24%` outgoing (RTL-mirrored; never `-1080px`).
  - `directional_curtain_wipe` *(v2)*: `600ms cubic-bezier(0.65, 0, 0.35, 1)` `clipPath: inset(...)` reveal (RTL-mirrored).
- **Choreography (`choreography` / `spotlightStyle` / `animateNumbers`):**
  - `staggered_spring_cascade` (`spring_cascade`), `luminous_bracket_lock_on` (`bracket_lock_on`), `clip_path_mask_reveal` (`clip_mask_wipe`), `numeric_counter_rollup` (`metric_roll_up`), `packet_pulse_flow` (`FlowDiagram`).
  - `focus_dimming_spotlight` *(v2)*: Active node `opacity(1.0)` + accent border; inactive siblings `opacity(0.72) saturate(0.7)` (strictly zero CSS blur).
- **Atmospheres (`StageFrame.atmosphere`):**
  - `drifting_bokeh_particles` (`glass_bokeh_particles`), `architectural_parallax_grid` (`circuit_grid_parallax`), `editorial_paper_grain` (lightweight CSS radial vignette + rules, zero SVG noise).
  - `radial_spotlight_sweep` *(v2)*: Soft CSS radial gradient sweeping `-35% -> +35%` on a `3.6s` continuous loop (RTL-mirrored).
- **Micro-SFX (Automatic Post-Prod):**
  - `whoosh_tactile_paper` (`camera_whoosh`, `-20 dBFS`), `ui_tick_crisp` (`ui_tick`, `-22 dBFS`), `lock_on_ping_glass` (`lock_on_ping`, `-18 dBFS`).
  - `chapter_riser_subbass` *(v2)*: `30Hz -> 80Hz` sub-sine + `120Hz` mobile-audible harmonic (`1800ms`, clamped `-15 dBFS`).

## 3. Bucket B — 13 Track B Camera-Language Templates (`media_cue.broll_preset_id`)

| `broll_preset_id` | Palette Fit | Optical Composition | Scrim / UI Note |
| :--- | :--- | :--- | :--- |
| `macro_silicon_flyover` | `studio_dark` | 85mm macro over obsidian & amber circuitry | Center-weighted radial vignette scrim |
| `isometric_chip_cutaway` | `editorial_light` | 50mm isometric 3D titanium/ceramic cutaway | Clean staging for `FlowDiagram` / `MetricBars` |
| `server_rack_dolly_in` | `studio_dark` | 24mm corridor of monolith racks, cyan/magenta glow | Dark center vanishing point frames text |
| `cosmic_scale_pullback` | `both` | Wide orbital pullback around monumental geometry | Dark scrim on bright volumetric rays |
| `cellular_network_drift` | `editorial_light` | Microscopic translucent interconnected spheres | Naturally low contrast, UI safe |
| `factory_belt_isometric` | `editorial_light` | 45-deg tilt-shift mechanical conveyor loop | Bottom-up linear scrim under cards |
| `dark_glass_caustics` | `studio_dark` | Macro fluid light refractions on obsidian glass | Safest backdrop for `CodeWindow` / `MockupFrame` |
| `fiber_optic_surge` | `studio_dark` | Ultra-wide glowing fiber-optic conduit surge | Reserve for Beat 1 hooks / chapter cuts |
| `monolithic_obelisk_orbit` | `both` | Low-angle orbit around minimalist monolith | Upper 2/3 negative space for hero titles |
| `neon_wireframe_tunnel` | `studio_dark` | Geometric vanishing-point wireframe horizon | Align `FlowDiagram` to vanishing point |
| `archival_film_projector` | `editorial_light` | 16mm sepia analog optical archive study | Avoid stacking paper grain when active |
| `blueprint_grid_pan` | `editorial_light` | Top-down macro cyanotype architectural plan | High-opacity light scrim behind copy |
| `museum_pedestal_dolly` | `editorial_light` | 50mm gallery tracking shot of porcelain sculpture | Clean anchor for `ComparisonSplit` beats |

## 4. Five Director Mood Playbooks (Light-First `editorial_light` Default, Pick ONE Per Script)

All 5 playbooks default to `editorial_light` (bright ceramic, brushed aluminum, frosted glass, warm ivory optics; explicit `--palette studio_dark` switches to each playbook's `dark_broll_presets`) and pair `atmosphere` + `alt_atmosphere` across `>= 3`-beat scenes:

1. **Systems / Hardware Architecture Deep Dive (`systems_hardware_deep_dive`, `cinematic_dramatic` / `calm_editorial`):** `architectural_parallax_grid` + `editorial_paper_grain`, `isometric_chip_cutaway` / `factory_belt_isometric` (dark: `macro_silicon_flyover`), `depth_zoom_push` -> `spatial_pan_left` / `isometric_hud_tilt`, `packet_pulse_flow` + `focus_dimming_spotlight`, `ui_tick_crisp` + `chapter_riser_subbass`.
2. **Failure -> Fix Code Walkthrough (`failure_fix_code_walkthrough`, `punchy_explainer`):** `radial_spotlight_sweep` + `editorial_paper_grain`, `cellular_network_drift` / `isometric_chip_cutaway` (dark: `dark_glass_caustics`), `whip_slide_transition` -> `spatial_pan_left`, `luminous_bracket_lock_on` + `MockupFrame variant="diff"`, `whoosh_tactile_paper` + `lock_on_ping_glass`.
3. **Developer Tool / API Launch Short (`devtool_api_launch_short`, `punchy_explainer` / `cinematic_dramatic`):** `editorial_paper_grain` + `radial_spotlight_sweep`, `monolithic_obelisk_orbit` / `cellular_network_drift` (dark: `fiber_optic_surge`), `isometric_hud_tilt` -> `depth_zoom_push`, `staggered_spring_cascade` + `luminous_bracket_lock_on`, `ui_tick_crisp`.
4. **Algorithm / Math Visual Proof (`algorithm_math_visual_proof`, `calm_editorial`):** `editorial_paper_grain` + `architectural_parallax_grid`, `blueprint_grid_pan` (dark: `neon_wireframe_tunnel`), `directional_curtain_wipe` + `spatial_pan_left`, `clip_path_mask_reveal`, `whoosh_tactile_paper`.
5. **Editorial Explainer / Trade-Off Comparison (`editorial_explainer_tradeoff`, `calm_editorial`):** `editorial_paper_grain` + `radial_spotlight_sweep`, `museum_pedestal_dolly` (dark: `cosmic_scale_pullback`), `parallax_drift` -> `spatial_pan_left`, `numeric_counter_rollup` + `ComparisonSplit`, `whoosh_tactile_paper`.
