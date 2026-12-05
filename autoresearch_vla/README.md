# Embodied VLA Automated Ideation & Experiment Harness (`autoresearch_vla`)

Integrates `Kaimen-Inc/Co-Scientist` (upstream multi-round tournament ideation) and `aiming-lab/AutoResearchClaw` (Path 3A autonomous experiment synthesis, diagnosis, and Stage 15 Pivot/Refine) with local Mac `agy 1.5.24` subscription auth and remote `ssh3` (`RTX 4090`, `/mnt/bigdata`) RoboMME VLA evaluation.

## Architecture & Security Invariants

1. **Mac-Only Subscription Execution**: All `agy` invocations (`agy -p --json-schema` in Co-Scientist and `agy acp --stdio --dangerously-skip-permissions --include-default-customizations=false` in AutoResearchClaw with stateless per-call `session/new` isolation) execute strictly on the local Mac with metered API keys (`GEMINI_API_KEY`, `GOOGLE_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`) scrubbed from child environments. No subscription credentials or proxies are placed on `ssh3`.
2. **Bounded SQLite Memory (`compact_memory.sqlite3`) & Co-Scientist State Sync**: Replaces 10.3 GB shadow provenance snapshots and raw context injection with a ~18.6 MB SQLite FTS5 + dense cosine RRF index over all `ledger.tsv` rows, `Status: ready` AwR revisions, and `ssh3` empirical benchmark runs. Agents query top-K items on demand via `literature_prior_ideas`, while `loop_controller` writes empirical outcomes back to `compact_memory.sqlite3` and updates Co-Scientist `hypotheses.state` (`pinned` on `PROCEED`, `rejected` on `PIVOT`) plus `system_feedback` directives.
3. **Read-Only Evaluation Seal, Zero-VRAM `meta` Device Check & `/mnt/bigdata` Storage Guard (`prepare_eval.py`)**:
   - Deployed on `ssh3` at `/mnt/bigdata/qinning/autoresearch/robomme_harness/prepare_eval.py` (`chmod 444`).
   - Verifies SHA-256 of `prepare_eval.py` and the held-out split manifest (`readonly_manifest.json`) before every run (`exit 97` on tamper).
   - Enforces `<= 4M` parameters, zero-VRAM PyTorch `meta`-device forward+backward placement (`cls().to("meta")` under strict ATen dispatch catching hardcoded CPU/CUDA tensors, CPU index tensors in `gather`/`index_select`, unregistered buffers in `__init__`, and data-dependent `.item()`/`nonzero` control flow), strict future-perturbation and prefix-truncation causality (`atol <= 1e-5`), and vectorized throughput (`T=256` forward+backward `< 600 ms`).
   - Blocks output paths outside `/mnt/bigdata` on `ssh3` to protect the 94%-full `/` partition, injects `HF_ENDPOINT=https://hf-mirror.com` and `XLA_PYTHON_CLIENT_PREALLOCATE=false`, checks `nvidia-smi` free VRAM, and verifies headless Vulkan offscreen rendering frame variance (`frame_std > 1.0`).
4. **Reproducible `external/` Customizations (`autoresearch_vla/external_patches/`)**: Tracks unified git patches + verbatim overlay files and SHA-256 digests against pinned upstream commits of `Co-Scientist` and `AutoResearchClaw` via `autoresearch_vla/bootstrap_external.py`.

## Quick Commands

```bash
# 1. Idempotently apply or verify tracked patches + overlays on external/ clones
python3 -m autoresearch_vla.bootstrap_external apply --clone-missing
python3 -m autoresearch_vla.bootstrap_external verify

# 2. End-to-end health check across Mac agy, Co-Scientist, AutoResearchClaw, external patches, and ssh3 RoboMME
python3 -m autoresearch_vla.loop_controller doctor

# 3. Rebuild compact SQLite memory index and search top-K prior VLA attempts
python3 -m autoresearch_vla.memory_index build
python3 -m autoresearch_vla.memory_index search "episodic keyframe gating occluded VLA" --top-k 5

# 4. Single-command closed-loop outer rounds (Co-Scientist ideate -> untested selection -> ssh3 eval -> writeback)
python3 -m autoresearch_vla.loop_controller cycle --rounds 2 --n 2 --evals-per-round 1 --max-iterations 2 --epochs 10 --model gemini-4-neon-high --verify-with-codex

# 5. Individual ideation or single-brief evaluation subcommands
python3 -m autoresearch_vla.loop_controller ideate --n 3 --max-wall-min 12
python3 -m autoresearch_vla.loop_controller evaluate --max-iterations 2 --epochs 10 --model gemini-4-neon-high --verify-with-codex

# 6. Run AutoResearchClaw multi-stage pipeline (stops at Stage 15 RESEARCH_DECISION, skipping LaTeX stages 16-23)
external/autoresearchclaw/.venv/bin/researchclaw run --config autoresearch_vla/configs/researchclaw.ssh3.robomme.yaml --output tmp/rc_runs/latest --auto-approve
```
