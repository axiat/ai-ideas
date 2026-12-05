# Backends

Hunt and AwR use a single portable runtime. Internal stages use registered
provider IDs and portable mirrors. Omitted reasoning preserves the
selected CLI's current configuration. Omitted models preserve the Codex, Kimi,
Grok, and Claude defaults; OpenCode requires a safe host probe and is launched
with the resolved model pinned; agy requires an explicit model. OpenCode and
agy models must be exact members of their current bounded local CLI catalogs.

## Hunt

Generation, history comparison, and review accept `codex`, `kimi`, `grok`,
`agy`, or `claude`. The default is Codex with its current configured model and
reasoning effort:

```bash
./hunt.sh
```

The explicit Codex example uses `gpt-6-astra`, the model named in OpenAI's
[current model guide](https://developers.openai.com/api/docs/guides/latest-model),
with `high` reasoning. OpenAI recommends `high` for complex workflows and
long-horizon research; it is the starting point for these examples. See the
[reasoning effort guidance](https://developers.openai.com/api/docs/guides/reasoning#reasoning-effort).

```bash
HUNT_PROVIDER=codex \
HUNT_MODEL=gpt-6-astra \
HUNT_REASONING_EFFORT=high \
AGENT_CMD='codex -m gpt-6-astra -c model_reasoning_effort=high --search -c approval_policy=never -c sandbox_workspace_write.network_access=true exec -s workspace-write' \
./hunt.sh
```

`HUNT_MODEL` and `HUNT_REASONING_EFFORT` configure the internal stages;
`AGENT_CMD` sets the same model and effort for selection, prescreening,
external prior-work research, and reporting. `FRONT_CMD`, `BACK_CMD`, and
numbered reviewer overrides take precedence when set. Project mode uses the
same configuration: add `HUNT_PROJECT=mytopic` before `./hunt.sh`.

Generation requests an 8192-token output budget for its batch of complete
candidate experiments. History comparison and review use the policy's
2048-token budget. Each budget is bound to its own provider request profile;
Codex currently records the native output cap as unsupported, so these values
are not guaranteed hard limits for Codex output or reasoning.

Other provider override examples:

```bash
HUNT_PROVIDER=kimi \
HUNT_MODEL=kimi-code/k3 \
./hunt.sh

HUNT_PROVIDER=grok \
HUNT_MODEL=grok-4.7 \
HUNT_REASONING_EFFORT=high \
./hunt.sh

HUNT_PROVIDER=agy \
HUNT_MODEL=gemini-4-neon-high \
HUNT_REASONING_EFFORT=high \
./hunt.sh

HUNT_PROVIDER=claude \
HUNT_MODEL=sonnet \
HUNT_REASONING_EFFORT=high \
./hunt.sh
```

These spellings are adapter inputs only. The checks did not query Codex, Kimi,
Grok, or Claude for model availability, account entitlement, or capacity; agy
checks local `agy models` membership without establishing account entitlement
or capacity.

The accepted explicit reasoning values are a conservative verified subset:
Codex `high|xhigh`, Grok `high`, agy `low|medium|high|xhigh|max`, Claude
`low|medium|high|xhigh|max`, and no value for Kimi. Other explicit values fail
before executable lookup. Omission continues to use the CLI default.

Kimi CLI `0.31.1` has no reasoning flag; setting
`HUNT_REASONING_EFFORT` with `HUNT_PROVIDER=kimi` fails preflight. Per-seat
overrides use `HUNT_REVIEW_PROVIDER_<N>`, `HUNT_REVIEW_MODEL_<N>`, and
`HUNT_REVIEW_REASONING_EFFORT_<N>`:

```bash
HUNT_PROVIDER=kimi \
HUNT_REVIEW_PROVIDER_1=grok \
HUNT_REVIEW_MODEL_1=grok-4.7 \
HUNT_REVIEW_REASONING_EFFORT_1=high \
./hunt.sh
```

Selector, prescreen, external prior-work research, and report assembly retain
the existing `AGENT_CMD` / `FRONT_CMD` / `BACK_CMD` process interface. These
variables never enter internal stages. With `HUNT_PROVIDER=agy` and unset
`AGENT_CMD`, Hunt defaults `AGENT_CMD` to `./agy-worker.sh` and forwards
`AGY_MODEL` and `AGY_EFFORT` from `HUNT_MODEL` and `HUNT_REASONING_EFFORT`;
with `HUNT_PROVIDER=kimi` and no Codex executable on `PATH`, Hunt defaults
`AGENT_CMD` to the kimi CLI; otherwise `AGENT_CMD` defaults to Codex. A host
without Codex must set `AGENT_CMD` or both `FRONT_CMD` and `BACK_CMD` to a
prompt-taking command that satisfies the external stage's file contract. A Kimi
command shape is:

```bash
HUNT_PROVIDER=kimi \
AGENT_CMD='kimi --output-format text -p' \
./hunt.sh
```

kimi CLI 0.40+ rejects `--auto` in prompt mode and decorates text stdout
(message bullets, continuation indentation, an extra trailing LF); the
portable argv omits `--auto` and the kimi stdout parser tolerates the
renderer decoration, a single whole-message Markdown fence, narration
blocks before the final JSON message, and schema-forbidden extra keys.
Required content, the closed response schema, and the request attestation
remain strictly validated.

`grok-worker.sh` supplies the external file contract and disables all six
Grok compatibility sources for Claude skills, rules, agents, MCPs, hooks, and
sessions. With no model or reasoning override, both the portable Grok stages
and external Grok stages preserve the CLI's current defaults:

```bash
HUNT_PROVIDER=grok \
AGENT_CMD='./grok-worker.sh' \
./hunt.sh
```

The internal `HUNT_*` settings and external-wrapper `GROK_*` settings are
independent. Pin both paths explicitly when the complete Hunt run must use one
model and reasoning effort:

```bash
HUNT_PROVIDER=grok \
HUNT_MODEL=grok-4.7 \
HUNT_REASONING_EFFORT=high \
AGENT_CMD='./grok-worker.sh' \
GROK_MODEL=grok-4.7 \
GROK_REASONING_EFFORT=high \
./hunt.sh
```

The wrapper accepts only explicit `GROK_REASONING_EFFORT=high`; omission uses
the Grok CLI default, and every other value fails before Grok starts.

`claude-worker.sh` supplies the external file contract for Claude. Portable
internal Claude stages use grammar `claude-portable-v2` directly. With no model
or effort override, both paths preserve the Claude CLI's current defaults:

```bash
HUNT_PROVIDER=claude \
AGENT_CMD='./claude-worker.sh' \
./hunt.sh
```

Pin both paths when a fixed run configuration is required:

```bash
HUNT_PROVIDER=claude \
HUNT_MODEL=sonnet \
HUNT_REASONING_EFFORT=high \
AGENT_CMD='./claude-worker.sh' \
CLAUDE_MODEL=sonnet \
CLAUDE_REASONING_EFFORT=high \
./hunt.sh
```

The wrapper accepts explicit `CLAUDE_REASONING_EFFORT` values
`low|medium|high|xhigh|max`; omission uses the Claude CLI default, and every
other value fails before Claude starts.

`agy-worker.sh` supplies the external file contract for Agy. Portable internal
Agy stages use grammar `agy-portable-v2` and require an explicit catalog
`HUNT_MODEL`. External stages default `AGY_MODEL` to `gemini-4-neon-high` when
both `AGY_MODEL` and `AGY_EFFORT` are omitted, map `AGY_EFFORT` values
`low|medium|high|xhigh` to `gemini-4-neon-<effort>` when `AGY_MODEL` is
omitted, and require an explicit `AGY_MODEL` when `AGY_EFFORT=max`.

## AwR Sidecar

AwR adds `opencode` alongside `codex`, `kimi`, `grok`, `agy`, and `claude`.
Codex with its current CLI configuration remains the default:

```bash
SIDE_POLL_SEC=0 ./awr-side.sh
```

Explicit OpenCode and agy grammar examples:

```bash
AWR_PROVIDER=opencode \
AWR_MODEL=openai/gpt-6-astra \
AWR_REASONING_EFFORT=high \
SIDE_POLL_SEC=0 \
./awr-side.sh

AWR_PROVIDER=agy \
AWR_MODEL=gemini-4-neon-high \
AWR_REASONING_EFFORT=high \
SIDE_POLL_SEC=0 \
./awr-side.sh

AWR_PROVIDER=claude \
AWR_MODEL=sonnet \
AWR_REASONING_EFFORT=high \
SIDE_POLL_SEC=0 \
./awr-side.sh
```

The host checks OpenCode models against `opencode models --pure` and agy models
against `agy models`. Catalog membership does not establish account
entitlement, capacity, or price. Claude does not use a model catalog probe;
omitted Claude models preserve the CLI default, and explicit `--model` values
are passed through.

OpenCode accepts an omitted model only when the host-owned
`opencode --pure debug config` probe returns a backend-qualified model outside
the multi-backend Anthropic-alias and dynamic routes. The effective model must
also appear exactly in `opencode models --pure`. The effective model, catalog
probe revision, and canonical catalog SHA enter the profile. Configuration and
catalog are re-probed immediately before launch, and the model is passed to
`opencode run` with explicit `-m`. Probe failure or drift fails before model
workload execution.
Agy has no trusted default-identity probe, so every agy role requires
`AWR_MODEL` or its role-specific `AWR_*_MODEL`; the value must appear exactly
in `agy models`. The canonical Claude execution path is provider id `claude`,
not an OpenCode or agy Anthropic-family model string.

## Agy Structured JSON Transport

Agy Hunt and AwR stages require Agy 1.1.8+ and an explicit catalog model. The host probes
`agy --version` during preflight and immediately before launch; an unavailable
CLI, malformed version, or version below 1.1.8 at either check prevents
workload execution.

The portable command uses `--output-format json` and an inline
`--json-schema`. The schema is the exact frozen compact canonical response
schema already covered by the request binding, with only its terminal LF
removed for argv. The launch command and provider object therefore use the
same schema identity.

A controlled Agy 1.1.10 qualification observed its Gemini
function-declaration conversion rejecting the numeric enum `[1]` for
`schema_version` before model generation. Every portable stage therefore pins
that field with `type=integer` and `minimum=maximum=1`. The host accepts only
the built-in integer `1`; missing, unequal, Boolean, floating-point, or non-one
bounds invalidate the response schema. The legacy history-stage schemas retain
their original representation and are normalized only in the portable stage
copy.

If Agy rejects the inline schema before prompt or model work, the host retains
the preflight receipt, removes the disposable attempt, and creates no import,
projected output, or completion receipt.

The outer provider JSON must have `status=SUCCESS`, an object-valued
`structured_output`, and a `json_schema` canonical byte match to the frozen
schema. The host validates the selected inner object with the closed response
schema and exact request attestation, then imports its canonical UTF-8 JSON
bytes. `response`, usage, duration, and other outer metadata cannot supply an
artifact. Malformed outer JSON, a non-success status, missing or mismatched
schema, invalid inner value, or attestation mismatch produces no import,
projection, or completion receipt. Agy has no text fallback and does not
recover JSON from `response`, fences, mirror artifacts, or brain state.

The final-revision qualification at commit
`5ddb26ea700cd2cd89d47b5272c458c0f77cb38b` ran one bounded `awr-judge`
workload with `gemini-3.6-flash-high` and effort `high`; it exited zero.
The receipt remains `authority=shadow-only` with
`provider_validation=unverified`; the result qualifies this transport path,
not hard-complete authority.
Completion ID was
`100474d9a5195c2fc2480144c2d88c8623ef34e3bcaf21a1a602a3718de36ac8`,
model-envelope SHA-256 was
`9328a29525d36e3c57cf99c2054a3131c535b65a811472a4113d4e1f6ddcd0e2`,
preflight SHA-256 was
`8697237ad67b0546d15253ccf47989084815524aba7a33237ab65dd1b81658d4`,
and projected `judge.md` SHA-256 was
`b331bd6a7a32b069dc4f5e2373385525498e668f76b960db8c9e2dac8cc0aaff`.
The canonical completion and import, exact request attestation, projected
artifact bytes, and output descriptor all matched. No attempt directory
remained. The workload log selected Gemini 3.6 Flash (High), registered the
fixed-bound schema, and contained no OpenCode Anthropic-alias execution
marker; catalog probes created no print-mode conversation or generation request.

`auto`, `default`, `current`, and `configured` route markers are rejected even
when a CLI catalog lists them. The v1 provider registry is an exact tracked
byte ABI; changed registry revision, grammar, reasoning set, key duplication,
or reformatting is rejected.

## Claude Structured JSON Transport

Claude Hunt and AwR roles use grammar `claude-portable-v2`. The portable
command is bare non-interactive print with JSON output, an inline
`--json-schema`, disposable `--add-dir` mirror, and unattended
permission bypass:

```text
claude --bare --dangerously-skip-permissions
  --output-format json --add-dir <mirror>
  [--model <model>] [--effort <low|medium|high|xhigh|max>]
  --json-schema <canonical-schema-without-terminal-LF>
  -p <prompt>

Environment: CLAUDE_CODE_MAX_OUTPUT_TOKENS=<exact reasoning-and-visible cap>
```

The adapter accepts exact Claude caps from 1 through 128000 tokens. Larger
values are rejected before command-intent or provider-capability issuance, so
they cannot reach portable preflight or launch.

The outer provider JSON must have `is_error=false`, `subtype=success`, and an
object-valued `structured_output`. The host validates that object with the
closed response schema and exact request attestation, then imports its
canonical UTF-8 JSON bytes. Claude does not echo the schema. String `result`,
usage, cost, session ids, and `stop_reason` cannot supply an artifact. Claude
has no text fallback and does not recover JSON from fences, mirror artifacts,
or session state.

```bash
HUNT_PROVIDER=claude \
HUNT_MODEL=sonnet \
HUNT_REASONING_EFFORT=high \
./hunt.sh
```

The accepted AwR-specific reasoning values are OpenCode `high`, agy
`low|medium|high|xhigh|max`, and Claude `low|medium|high|xhigh|max`. OpenCode
`max|minimal` may appear in CLI examples but are not verified by this adapter
revision. Omitted reasoning uses the CLI default.

Role-specific controls are `AWR_RESEARCH_*`, `AWR_PRIORWORK_*`, and
`AWR_JUDGE_*`. For example:

```bash
AWR_PROVIDER=codex \
AWR_PRIORWORK_PROVIDER=opencode \
AWR_MODEL=gpt-6-astra \
AWR_REASONING_EFFORT=high \
AWR_PRIORWORK_MODEL=openai/gpt-6-astra \
AWR_PRIORWORK_REASONING_EFFORT=high \
AWR_JUDGE_PROVIDER=agy \
AWR_JUDGE_MODEL=gemini-4-neon-high \
SIDE_POLL_SEC=0 \
./awr-side.sh
```

`SIDE_CMD`, `SIDE_RESEARCH_CMD`, `SIDE_PRIORWORK_CMD`, and
`SIDE_JUDGE_CMD` were removed with the v1 runtime; setting any of them fails
preflight.

## Portable Boundary

Each portable attempt runs directly on the host in a disposable bounded mirror.
The mirror contains one role plus declared inputs; it omits the full ledger,
SQLite database, Git metadata, unrelated round state, and `.claude`. The host
sets a fixed request-byte ceiling, accepts one closed JSON envelope through the
provider-specific structured transport, validates it, and publishes outputs
atomically. Production Codex uses `exec --output-schema` plus
`--output-last-message`; the host parses that final-message file and
canonicalizes the JSON before validation. Codex stdout is diagnostic only and
is never an output fallback.

The host injects a base-request binding over the stage, seat, prompt, role SHA,
declared-input names and SHAs, and response schema, plus a separate prompt SHA.
From those two values the host derives a single framed `response_echo_sha256`;
the response must echo that one value exactly. Missing or wrong attestation
fails before any artifact is projected or completion is published.

Portable Grok stages use the `grok-portable-v3` command grammar and request
`--output-format json`. The rendered command environment forces all six
`GROK_CLAUDE_*_ENABLED` compatibility cells to `false`, and the command record
and preflight bind those values. Provider stdout and the model response envelope
have no byte-size cap; stage timeouts and individual artifact limits still apply.
After the host validates that transport and its terminal `text`, it accepts complete bare
inner JSON or one unique terminal Markdown fence after an optional accumulated
prefix. Grok's CLI reducer concatenates assistant chunks without inserting a
separator, so the exact opener bytes `b"```json\n"` may begin at any byte of
`text`; line-start placement is not required. Fenced text must contain exactly
two triple-backtick sequences, exactly one opener, and no CR byte. The closing
delimiter must be preceded by LF and its final byte must end `text`. The host
discards only the accumulated prefix and the two fence markers. Narration plus
bare JSON still fails strict parsing. An additional delimiter, a different
label or case, a missing close, or any trailing byte also rejects the response.
No trimming, JSON-suffix search, normalization, or repair occurs.

Every portable request carries binding-covered `transport_instructions`
and the full stage contract inline: `role_text`, `declared_input_texts`,
`host_output_contract`, and `response_schema`. Disk copies of `role.md` and
`input/*` remain byte-identical audit material; providers must not depend on
file tools to learn the contract. Grok receives a provider-specific stdout
instruction: the final assistant response itself must be one exact
lowercase-`json` LF fence containing the canonical UTF-8/NFC response-schema
object, whose single trailing LF immediately precedes the terminal close. No
byte may sit outside that fence, and no triple-backtick sequence may occur in
an earlier assistant response. Kimi and OpenCode retain the raw
canonical-stdout instruction with no fence or narration. Codex returns a JSON
object through its host-configured final-message path; valid non-canonical JSON
serialization is parsed and canonicalized by the host. Agy and Claude require
structured `structured_output` as specified above. All instructions forbid
model-authored mirror writes and require exact request attestation. After the
provider command finishes, the host terminates its process group and waits for
the provider process before validating any mirror or response bytes.
Every declared entry must remain a regular single-link file with its exact
original `st_mode`; a stable read must preserve its exact byte count and
SHA-256. Added or removed files, entry-type, link-count, or mode changes, and
content drift reject the attempt before import. The non-scratch mirror uses
descriptor-relative, no-follow traversal with final child and root namespace
identity checks. Traversal failures or a raced namespace replacement reject;
stable empty directories remain ignored.

Stdout portable attempts reserve `.tmp` as bounded ignored provider scratch.
It must remain a real directory. Descriptor-relative, no-follow traversal
permits only real nested directories and regular single-link files, with at
most 32 files, 64 total entries, and 1 MiB of stable-read file bytes. Scratch
is never imported. A missing or replaced `.tmp`, a symlink, hardlink, special
file, unreadable or unstable entry, traversal race, or exceeded limit rejects
the attempt. The host also validates the selected transport, the closed schema, and
attestation. It does not recover output from an agy brain directory or a
role-named mirror artifact.

The disposable attempt is removed before any durable import. Cleanup first
repairs directory permissions, removes the attempt tree, and verifies its
absence. Failure returns `attempt_cleanup_failed`; no import, projection, or
completion is published. Legacy file-output attempts with
`forbid_extra_files=true` enumerate the complete mirror through directory
descriptors without following links. Only regular single-link files may occupy
expected paths; unreadable directories, traversal failures, special files,
symlinks, and raced child or root directory replacement fail closed instead of
being skipped. This legacy check closes path, type, and link identity; it does
not add content or mode immutability for ordinary declared inputs.

Completion hashes, including `model_envelope_sha256`, identify the canonical
inner model envelope, not a discarded provider transport.

This post-exit fail-closed check is not an OS-enforced read-only mount or a
container sandbox. A host-privileged CLI can still access absolute host paths
outside the mirror.
Provider authentication and current CLI defaults remain available through the
provider's normal host configuration.

## Removed Controls

The removed contained-runtime controls `CONTAINED_AGENT_CMD_JSON` and
`CONTAINED_REV_CMD_<N>_JSON`, along with AwR's legacy command controls
`SIDE_CMD`, `SIDE_RESEARCH_CMD`, `SIDE_PRIORWORK_CMD`, and `SIDE_JUDGE_CMD`,
fail preflight before state mutation. Hunt continues to allow
`AGENT_CMD` / `FRONT_CMD` / `BACK_CMD` only for its four external stages.

Operational AwR defaults remain `SIDE_POLL_SEC=9000`, `SIDE_MAX_BAD=3`,
`SIDE_MAX_ROUNDS=3`, and `SIDE_COOLDOWN_SEC=3600`. Backend launch
throttling is opt-in: `SIDE_GAP_MIN_SEC` and `SIDE_GAP_MAX_SEC`
default to `0`.

A failed final bounded Hunt round exits without `FAIL_SLEEP_MIN`; failed rounds
with another bounded attempt remaining retain the configured cooldown. Contract
failures, including a successful Codex process that omits or produces an unsafe
final-message artifact, use `CONTRACT_FAIL_SLEEP_MIN` (default 1 minute);
provider/runtime failures use `FAIL_SLEEP_MIN` (default 25 minutes).

Hunt external stages receive a shared disposable-mirror preamble and must run to
completion without requesting confirmation. The parent process must create the
declared artifact before exit, including when retrieval is delegated to
subagents. Hunt pins `GROK_REPO`, `CLAUDE_REPO`, and `AGY_REPO` to the mirror.
Research retries keep `research.tryN.log`,
`research.tryN.input-manifest.json`, and bounded
`priorwork.tryN.diagnostic.md` evidence; rejected responses never become the
canonical `priorwork.md`, and the mirror is still removed.

## Literature Monitor

The default assignment in `litwatch.sh` is:

```bash
LITWATCH_CMD=${LITWATCH_CMD:-codex -c approval_policy=never exec -s workspace-write --skip-git-repo-check --ephemeral}
```

`LITWATCH_CMD` controls optional annotation. `LITWATCH_AGY_CMD` is a compatibility override consulted only when `LITWATCH_CMD` was unset; an explicitly set neutral variable always wins. `LITWATCH_NO_AGY=1` skips annotation while deterministic ingest still runs.

```bash
LITWATCH_CMD='./agy-worker.sh' ./litwatch.sh
LITWATCH_NO_AGY=1 ./litwatch.sh
```

OAI harvesting defaults to the last `LITWATCH_OAI_DAYS=4` days and at most `LITWATCH_OAI_MAXPAGES=8` pages. The default source is OAI; arXiv and Semantic Scholar are explicit `LITWATCH_SOURCES` selections.

## Calibration

Frozen panels and the all-case runner share this retrieval-disabled default:

```bash
PANEL_CMD=${PANEL_CMD:-codex -c approval_policy=never exec -s workspace-write --skip-git-repo-check --ephemeral}
```

End-to-end retrieval calibration uses:

```bash
E2E_CMD=${E2E_CMD:-codex --search -c approval_policy=never -c sandbox_workspace_write.network_access=true exec -s workspace-write --skip-git-repo-check --ephemeral}
```

```bash
PANEL_CMD='./grok-worker.sh' ./calib/run_panel.sh calib/cases/pos-axiom-torque
E2E_CMD='./grok-worker.sh' ./calib/run_e2e.sh calib/cases/neg-replai
```

Frozen reviewers must not retrieve because published source papers can invalidate reconstructed positive controls. `run_e2e.sh` intentionally enables retrieval and additionally requires neighbor-link and structured API-query density. Neither runner proves that an arbitrary custom backend actually used or avoided the network; conclusions inherit the configured backend's behavior.
