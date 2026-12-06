# Domain-General Automated Ideation & Experiment Harness (`autoresearch`)

Integrates `Kaimen-Inc/Co-Scientist` (multi-round tournament ideation with Elo debate, evolution, and bounded SQLite RRF prior-idea lookup) and `aiming-lab/AutoResearchClaw` (autonomous code synthesis, optional Codex static critique, remote/cloud execution, and Stage-15 `PROCEED` / `REFINE` / `PIVOT` writeback, with non-poisoning `ERROR` isolation for transient infra/dataset/timeout faults) on local Mac `agy` subscription auth, with pluggable domain harnesses (`autoresearch/harnesses/<domain>/`) and multi-backend execution across `ssh3` and **Google Colab (AI Ultra)**.

## Package Structure

- `autoresearch/loop_controller.py`: Domain-agnostic closed-loop orchestrator (`doctor`, `ideate`, `evaluate`, `cycle`, `colab`) parameterized by `--harness` and `--backend`.
- `autoresearch/memory_index.py`: Bounded SQLite FTS5 + dense cosine RRF index (`compact_memory.sqlite3`) over `ledger.tsv`, `Status: ready` AwR revisions, and empirical benchmark runs across domains and backends.
- `autoresearch/export_experiment_brief.py`: Domain-parameterized brief exporter from Co-Scientist SQLite sessions or bounded memory.
- `autoresearch/colab_bridge.py`: Google Colab (AI Ultra) preflight, compute-unit (`CCU`) balance inspection, Google Drive mount discovery, and compact dataset staging.
- `autoresearch/bootstrap_external.py` & `autoresearch/external_patches/`: Reproducible unified git patches, overlay files (`agy` backend, native stdio ACP, `ColabCliSandbox`, hardened `ColabDriveSandbox`), and SHA-256 digests against pinned upstream commits.
- `autoresearch/harnesses/`:
  - `base.py`: `HarnessPlugin` contract (`build_synthesis_prompt`, `validate_candidate_code`, `stage_iteration_project`, `score_iteration`, `decide_outcome`, `doctor_check`).
  - `robomme/`: Embodied VLA RoboMME 4-task causal episodic memory plugin (`plugin.py`, `editable_memory_module.py`, SHA-256 sealed `prepare_eval.py`, `readonly_manifest.json`). Add new research domains by creating `autoresearch/harnesses/<domain>/plugin.py` + domain config without modifying the core orchestrator.

## Execution Backends (`--backend`)

1. **`ssh3` (`SshRemoteSandbox`)**:
   - Executes on `ssh3` (`RTX 4090`) with outputs strictly confined under `/mnt/bigdata/qinning/autoresearch` (protecting the 94%-full `/` partition), `HF_ENDPOINT=https://hf-mirror.com`, `XLA_PYTHON_CLIENT_PREALLOCATE=false`, `nvidia-smi` free-VRAM guard, and zero-VRAM PyTorch `meta`-device verification.
2. **`colab` / `colab_cli` (`ColabCliSandbox` via `google-colab-cli`, Google AI Ultra)**:
   - Headless terminal execution against Google Colab VMs (`H100`, `A100`, `L4`, `G4`, `T4`, `V5E1`, `V6E1`) with `--colab-high-mem` / `--no-colab-high-mem`, automatic `--high-mem` -> standard shape fallback on `H100`/`G4`, accelerator capacity fallback (`H100 -> A100 -> L4 -> T4`), and mid-session 401/404 loss recovery.
   - Stages compact dataset archives (e.g. `robomme-proxy.tar.gz`) onto headless `/content/datasets/...` once per warm/shared VM via 12 MiB chunked uploads with `.robomme-proxy.staged` marker deduplication, runs each inner-loop iteration in a fresh child Python process (preventing `sys.modules` and GPU VRAM leaks), and runs `colab stop -s <session>` on teardown unless `--colab-keep-alive` or user-managed `--colab-session` attach is active (checking exit status, retrying failed stops on subsequent `close()`, and preserving the ephemeral state file with an actionable retry command whenever `colab stop` fails).
   - Auto-detects local Clash proxy (`127.0.0.1:7897` / `7890`) when direct TLS to `colab.research.google.com` is blocked, and enforces `stdin=DEVNULL` so unauthenticated sessions fail fast with exact sign-in instructions.
3. **`colab_drive` (`ColabDriveSandbox`)**:
   - Asynchronous file-queue execution over Google Drive for Desktop (`~/Library/CloudStorage/GoogleDrive-*/My Drive/autoresearch/colab_queue`, auto-discovered via `colab whoami` or selectable by `--colab-account-hint` / `--colab-drive-root`) paired with an AI Ultra 24h background Colab worker (`colab_worker.ipynb` / `colab_worker.py`), using atomic `_staging` -> `pending` `_READY` sentinels and `_DONE_READY` + `result.json` sync polling.

## Quick Commands

```bash
# 1. Apply or verify reproducible patches + overlays on external/ clones
python3 -m autoresearch.bootstrap_external apply --clone-missing
python3 -m autoresearch.bootstrap_external verify

# 2. Health checks (ssh3 or Google Colab AI Ultra)
python3 -m autoresearch.loop_controller doctor --harness robomme --backend ssh3
python3 -m autoresearch.loop_controller doctor --harness robomme --backend colab

# 3. One-time Google Colab (AI Ultra) sign-in & compute-unit check
HTTPS_PROXY=http://127.0.0.1:7897 colab sessions   # interactive OAuth sign-in once
python3 -m autoresearch.loop_controller colab status

# 4. Stage compact 16x-smaller pooled RoboMME proxy slice from ssh3 to Google Drive for Colab
python3 -m autoresearch.loop_controller colab export-robomme-proxy

# 5. Rebuild & query bounded SQLite memory index
python3 -m autoresearch.memory_index build
python3 -m autoresearch.memory_index search "episodic keyframe gating occluded VLA" --top-k 5

# 6. Closed-loop outer rounds on ssh3 or Google Colab (A100 / H100)
python3 -m autoresearch.loop_controller cycle --harness robomme --backend ssh3 --rounds 2 --n 2 --evals-per-round 1 --max-iterations 2 --verify-with-codex
python3 -m autoresearch.loop_controller cycle --harness robomme --backend colab --colab-gpu A100 --rounds 2 --n 2 --evals-per-round 1 --max-iterations 2 --verify-with-codex

# 7. Individual ideation or single-brief evaluation
python3 -m autoresearch.loop_controller ideate --harness robomme --n 3 --max-wall-min 12
python3 -m autoresearch.loop_controller evaluate --harness robomme --backend colab --colab-gpu A100 --max-iterations 2 --verify-with-codex
```
