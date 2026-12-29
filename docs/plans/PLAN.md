# Execution Plan: PR #49 — Living Kinetic Motion & Editorial Light Polish

- **Design Document:** `0016-pr49-kinetic-motion-upgrade.md`
- **Tier:** `brief`
- **Total Slices:** 2
- **Total Est. LOC:** 480
- **Max Slice LOC:** 260

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1 | Motion Core | `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/StageFrame.tsx`, `src/studio/test_remotion_linter.py` | `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py` | 220 |
| S2 | Slice 2 | Kit Components & Prompt | `lucidia_remotion_kit/src/kit/HeroCallout.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `src/adapters/agents/remotion_coder/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/test_remotion_coder.py` | `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/agents/test_remotion_coder.py` | 260 |

## Execution Checklist

### S1: Slice 1 (Motion Core, ~220 LOC)
- [ ] Implement scoped files: `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/StageFrame.tsx`, `src/studio/test_remotion_linter.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py`

### S2: Slice 2 (Kit Components & Prompt, ~260 LOC)
- [ ] Implement scoped files: `lucidia_remotion_kit/src/kit/HeroCallout.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `src/adapters/agents/remotion_coder/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/test_remotion_coder.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/agents/test_remotion_coder.py`
