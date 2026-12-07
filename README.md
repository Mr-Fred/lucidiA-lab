# Lucidia Lab

Clean-room, multi-lingual, AI-assisted technical explainer pipeline. Lucidia Lab
curates evergreen CS/AI sources, triages them for specific learner cohorts, and
hands approved briefs to a studio that re-renders animated explainers natively
per locale (never dubbed), with human-in-the-loop review gates.

## Phase 1 architecture

Hexagonal layout (details in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)):

- `src/curation/` — pure functional core (`deps = []`): URL/SSRF policy, HTML
  normalizer and prompt-injection fencing, lifecycle FSM, locale policy, triage
  scoring, and the immutable `SynthesisBrief` handoff contract.
- `src/ports/` — `typing.Protocol` ports for storage, fetching, robots policy
  and LLM triage. Adapters (PR #2) and pipelines/CLI (PR #3) build on these.

## Development

```bash
pip install -e ".[dev]"
pytest -q          # hermetic suite, sockets blocked
ruff check .
mypy src
```

## License

[MIT](LICENSE)
