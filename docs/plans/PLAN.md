# Execution Plan: PR #48 — Hybrid `agy` Headless Subagent Backend (`hybrid_agy_v1`)

- **Design Document:** `0015-pr48-agy-hybrid-subagent.md`
- **Tier:** `brief`
- **Total Slices:** 4
- **Total Est. LOC:** 730
- **Max Slice LOC:** 360

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1 | Studio Core | `src/studio/model_routing.py`, `src/studio/test_studio_core.py` | `.venv/bin/pytest -q src/studio/test_studio_core.py` | 150 |
| S2 | Slice 2 | Agent Runtime | `src/adapters/agent_runtime/_agy_cli_chat.py`, `src/adapters/agent_runtime/transport.py`, `src/adapters/agent_runtime/__init__.py`, `src/adapters/agent_runtime/test_agent_runtime.py` | `.venv/bin/pytest -q src/adapters/agent_runtime/test_agent_runtime.py` | 360 |
| S3 | Slice 3 | Adapters | `src/adapters/studio_cli_runner.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/test_studio_adapters.py` | `.venv/bin/pytest -q src/adapters/test_studio_adapters.py src/adapters/test_episode_assembler.py` | 80 |
| S4 | Slice 4 | Remotion Kit | `lucidia_remotion_kit/src/kit/CodeAndMetrics.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `src/studio/test_remotion_linter.py` | `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/agents/test_remotion_coder.py` | 140 |

## Execution Checklist

### S1: Slice 1 (Studio Core, ~150 LOC)
- [ ] Implement scoped files: `src/studio/model_routing.py`, `src/studio/test_studio_core.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/studio/test_studio_core.py`

### S2: Slice 2 (Agent Runtime, ~360 LOC)
- [ ] Implement scoped files: `src/adapters/agent_runtime/_agy_cli_chat.py`, `src/adapters/agent_runtime/transport.py`, `src/adapters/agent_runtime/__init__.py`, `src/adapters/agent_runtime/test_agent_runtime.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/agent_runtime/test_agent_runtime.py`

### S3: Slice 3 (Adapters, ~80 LOC)
- [ ] Implement scoped files: `src/adapters/studio_cli_runner.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/test_studio_adapters.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_studio_adapters.py src/adapters/test_episode_assembler.py`

### S4: Slice 4 (Remotion Kit, ~140 LOC)
- [ ] Implement scoped files: `lucidia_remotion_kit/src/kit/CodeAndMetrics.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `src/studio/test_remotion_linter.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/agents/test_remotion_coder.py`
