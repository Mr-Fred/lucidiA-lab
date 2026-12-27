# lucidiA-lab — Governance & Rules Index

- **Always-on entrypoint:** [`AGENTS.md`](../AGENTS.md)
- **Always-on project invariants (`<= 800` tokens):** [`.agents/rules/PROJECT_RULES.md`](rules/PROJECT_RULES.md)
- **Compiled project TPM subagent:** [`.agents/agents/lucidia-lab-tpm/agent.md`](agents/lucidia-lab-tpm/agent.md)
- **Harness configuration:** [`.agents/harness.json`](harness.json)
- **On-demand product brief:** [`.agents/PRODUCT_BRIEF.md`](PRODUCT_BRIEF.md)
- **On-demand architecture & layout:** [`.agents/PROJECT_STRUCTURE.md`](PROJECT_STRUCTURE.md)
- **On-demand dependency policy:** [`.agents/DEPENDENCIES.md`](DEPENDENCIES.md)
- **On-demand quickstart & commands:** [`.agents/GETTING_STARTED.md`](GETTING_STARTED.md)
- **Authoritative v1 architecture spec:** [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md)
- **Design, plan, and ADR directories:** `docs/designs/`, `docs/plans/`, `docs/adr/`

## Adding Scoped Rules

Keep `.agents/rules/PROJECT_RULES.md` concise (`<= 800` tokens). Place any future domain- or workflow-specific rules directly inside `.agents/rules/` (flat — never nested subdirectories) with `trigger: model_decision` or `trigger: glob` frontmatter so they stay out of the startup `always_on` pool.
