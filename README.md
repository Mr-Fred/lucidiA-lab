# Lucidia Lab

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Mr-Fred/lucidiA-lab/blob/main/notebooks/colab_gpu_studio_runbook.ipynb)

Clean-room, multi-lingual, AI-assisted technical explainer pipeline. Lucidia Lab
curates evergreen CS/AI sources, triages them for specific learner cohorts, and
hands approved briefs to a studio that re-renders animated explainers natively
per locale (never dubbed), with human-in-the-loop review gates.

## Run on Google Colab GPU (`USD 0.00`)

Launch [notebooks/colab_gpu_studio_runbook.ipynb](https://colab.research.google.com/github/Mr-Fred/lucidiA-lab/blob/main/notebooks/colab_gpu_studio_runbook.ipynb) on a Colab Pro+ L4 (`24 GB`) or A100 (`40/80 GB`) GPU runtime to execute the zero-API-cost `local_ollama_gpu_v1` Studio pipeline (`gemma4:26b` + `gemma4:31b`, Piper TTS, Faster-Whisper, Manim CE, and FFmpeg) with fail-closed preflight verification, interactive Gate 2 review, and WAL-safe Google Drive export.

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
