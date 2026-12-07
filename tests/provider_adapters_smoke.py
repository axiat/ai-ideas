#!/usr/bin/env python3
import copy
import dataclasses
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

try:
    from lib import portable_agent, provider_adapters
except ModuleNotFoundError:  # pragma: no cover - direct `python3 tests/provider_adapters_smoke.py`
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from lib import portable_agent, provider_adapters

ROOT = pathlib.Path(__file__).resolve().parents[1]


REGISTRY = ROOT / "history/provider-adapters-v1.json"
FAKE = ROOT / "tests/fake_portable_agent.py"
FORBIDDEN_PROVIDER = "cl" + "aude"
GROK_COMPATIBILITY_DISABLED = {
    "GROK_CLAUDE_SKILLS_ENABLED": "false",
    "GROK_CLAUDE_RULES_ENABLED": "false",
    "GROK_CLAUDE_MCPS_ENABLED": "false",
    "GROK_CLAUDE_HOOKS_ENABLED": "false",
    "GROK_CLAUDE_SESSIONS_ENABLED": "false",
}


def catalog(provider, *models):
    models = sorted(models)
    return {
        "schema_version": "provider-model-catalog-v1",
        "provider": provider,
        "models": models,
        "probe_revision": "fixture-model-catalog-v1",
        "catalog_sha256": provider_adapters._model_catalog_sha256(
            provider, models
        ),
    }


def probe(
    provider,
    executable_path,
    model,
    reasoning,
    *,
    cli_revision="fake-cli-v1",
    effective_model=None,
    effective_reasoning=None,
    immutable_capacity_identity=None,
):
    return {
        "cli_revision": cli_revision,
        "serializer_revision": "portable-agent-command-v1",
        "effective_model": model if effective_model is None and model else effective_model,
        "effective_reasoning": (
            reasoning if effective_reasoning is None and reasoning else effective_reasoning
        ),
        "model_override_applied": model is None or effective_model in (None, model),
        "reasoning_override_applied": (
            reasoning is None or effective_reasoning in (None, reasoning)
        ),
        "immutable_capacity_identity": immutable_capacity_identity,
    }


class ProviderAdaptersSmoke(unittest.TestCase):
    def _api(self, module, name):
        value = getattr(module, name, None)
        self.assertTrue(callable(value), f"missing behavior: {module.__name__}.{name}")
        return value

    def _registry(self):
        return self._api(provider_adapters, "load_registry")(REGISTRY)

    def _error(self):
        value = getattr(provider_adapters, "ProviderResolutionError", None)
        self.assertTrue(
            isinstance(value, type) and issubclass(value, Exception),
            "missing behavior: provider_adapters.ProviderResolutionError",
        )
        return value

    def _resolve(self, surface, provider, model=None, reasoning=None, probe_fn=probe):
        return self._api(provider_adapters, "_resolve_provider_for_test")(
            self._registry(),
            surface,
            provider,
            model=model,
            reasoning=reasoning,
            executable_lookup=lambda _: str(FAKE),
            version_probe=probe_fn,
        )

    def test_hunt_accepts_exactly_codex_kimi_grok_agy_claude(self):
        accepted = []
        for name in ("codex", "kimi", "grok", "agy", "claude"):
            accepted.append(self._resolve("hunt", name).provider)
        self.assertEqual(accepted, ["codex", "kimi", "grok", "agy", "claude"])
        for name in ("opencode", "unknown"):
            with self.assertRaises(self._error()):
                self._resolve("hunt", name)

    def test_agy_hunt_supports_xhigh_and_max_reasoning(self):
        render = self._api(provider_adapters, "render_command")
        for effort in ("low", "medium", "high", "xhigh", "max"):
            model_id = "gemini-4-neon" if effort == "max" else f"gemini-4-neon-{effort}"
            intent = provider_adapters._resolve_command_intent_for_test(
                self._registry(),
                "hunt",
                "agy",
                model=model_id,
                reasoning=effort,
                executable_lookup=lambda _: str(FAKE),
                model_catalog_probe=lambda *_, mid=model_id: catalog("agy", mid),
                version_probe=lambda *_: b"1.5.24\n",
            )
            argv, _ = render(
                intent,
                pathlib.Path("/mirror"),
                "PROMPT",
                response_schema={"type": "object"},
            )
            self.assertEqual(argv[argv.index("--effort") + 1], effort)
        with self.assertRaises(self._error()):
            provider_adapters._resolve_command_intent_for_test(
                self._registry(),
                "hunt",
                "agy",
                model="gemini-4-neon-high",
                reasoning="xhigh",
                executable_lookup=lambda _: str(FAKE),
                model_catalog_probe=lambda *_: catalog("agy", "gemini-4-neon-high"),
                version_probe=lambda *_: b"1.5.24\n",
            )
        with self.assertRaises(self._error()):
            provider_adapters._resolve_command_intent_for_test(
                self._registry(),
                "hunt",
                "agy",
                model="gemini-pro-orchestrator",
                reasoning="high",
                executable_lookup=lambda _: str(FAKE),
                model_catalog_probe=lambda *_: catalog("agy", "gemini-pro-orchestrator"),
                version_probe=lambda *_: b"1.5.24\n",
            )

    def test_awr_adds_opencode_agy_and_claude(self):
        providers = ["codex", "kimi", "grok", "opencode", "agy", "claude"]
        self.assertEqual(
            [self._resolve("awr", name).provider for name in providers], providers
        )

    def test_omitted_model_and_reasoning_emit_no_override_flags(self):
        render = self._api(provider_adapters, "render_command")
        for name in ("codex", "kimi", "grok"):
            capability = self._resolve("hunt", name)
            argv, environment = render(
                capability, pathlib.Path("/tmp/disposable-mirror"), "PROMPT"
            )
            self.assertNotIn("MODEL", argv)
            self.assertFalse(any("reasoning" in item or "variant" in item or "effort" in item for item in argv))
            self.assertEqual(
                environment,
                GROK_COMPATIBILITY_DISABLED if name == "grok" else {},
            )
        claude = self._resolve("hunt", "claude")
        argv, environment = render(
            claude,
            pathlib.Path("/tmp/disposable-mirror"),
            "PROMPT",
            response_schema={"type": "object"},
        )
        self.assertNotIn("--model", argv)
        self.assertNotIn("--effort", argv)
        self.assertEqual(environment, {})
        for name in ("opencode", "agy"):
            with self.subTest(provider=name), self.assertRaises(self._error()):
                render(
                    self._resolve("awr", name),
                    pathlib.Path("/tmp/disposable-mirror"),
                    "PROMPT",
                )

    def test_default_marker_is_shadow_only_without_effective_capacity_identity(self):
        capability = self._resolve("hunt", "codex")
        self.assertEqual(capability.model_identity, "provider-default")
        self.assertEqual(capability.reasoning_identity, "provider-default")
        self.assertFalse(capability.hard_complete_eligible)
        self.assertEqual(capability.authority, "shadow-only")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            capability.provider = "grok"

    def test_command_intent_is_distinct_from_probed_shadow_capability(self):
        strict = self._resolve(
            "hunt",
            "codex",
            probe_fn=lambda *args: probe(
                *args,
                effective_model="observed-model",
                effective_reasoning="high",
                immutable_capacity_identity="observed-capacity",
            ),
        )
        self.assertIsInstance(strict, provider_adapters.ProviderCapability)
        self.assertFalse(strict.hard_complete_eligible)
        self.assertEqual(strict.authority, "shadow-only")
        self.assertEqual(strict.model_identity, "observed-model")
        self.assertEqual(strict.reasoning_identity, "high")

        resolve_intent = self._api(
            provider_adapters, "_resolve_command_intent_for_test"
        )
        intent = resolve_intent(
            self._registry(),
            "hunt",
            "codex",
            model="requested-model",
            reasoning="high",
            executable_lookup=lambda _: str(FAKE),
        )
        intent_type = getattr(
            provider_adapters, "ProviderCommandIntent", None
        )
        self.assertIs(type(intent), intent_type)
        self.assertNotIsInstance(intent, provider_adapters.ProviderCapability)
        self.assertEqual(intent.requested_model, "requested-model")
        self.assertEqual(intent.requested_reasoning, "high")
        self.assertIsNone(intent.effective_model)
        self.assertIsNone(intent.effective_reasoning)
        self.assertIsNone(intent.model_override_applied)
        self.assertIsNone(intent.reasoning_override_applied)
        self.assertEqual(intent.provider_validation, "unverified")
        self.assertFalse(intent.hard_complete_eligible)

    def test_default_model_reasoning_or_cli_drift_stales_capability(self):
        resolve = self._api(provider_adapters, "_resolve_provider_for_test")
        current = self._resolve(
            "hunt",
            "codex",
            probe_fn=lambda *args: probe(
                *args,
                effective_model="effective-a",
                effective_reasoning="high",
                immutable_capacity_identity="capacity-a",
            ),
        )
        drifts = (
            dict(effective_model="effective-b", effective_reasoning="high", immutable_capacity_identity="capacity-a"),
            dict(effective_model="effective-a", effective_reasoning="low", immutable_capacity_identity="capacity-a"),
            dict(effective_model="effective-a", effective_reasoning="high", immutable_capacity_identity="capacity-b"),
            dict(effective_model="effective-a", effective_reasoning="high", immutable_capacity_identity="capacity-a", cli_revision="fake-cli-v2"),
        )
        for change in drifts:
            replacement = resolve(
                self._registry(), "hunt", "codex",
                executable_lookup=lambda _: str(FAKE),
                version_probe=lambda *args, change=change: probe(*args, **change),
            )
            self.assertNotEqual(current.profile_hash, replacement.profile_hash)
            self.assertFalse(
                self._api(provider_adapters, "capability_is_current")(
                    current, replacement
                )
            )

    def test_ignored_override_fails_before_launch(self):
        def ignored(provider, executable_path, model, reasoning):
            result = probe(provider, executable_path, model, reasoning)
            result["effective_model"] = "different-model"
            result["model_override_applied"] = False
            return result

        with self.assertRaises(self._error()):
            self._resolve("hunt", "codex", model="MODEL", probe_fn=ignored)

    def test_each_explicit_override_uses_verified_cli_spelling(self):
        cases = {
            "codex": ["-m", "MODEL", "-c", "model_reasoning_effort=high"],
            "kimi": ["-m", "MODEL"],
            "grok": ["-m", "MODEL", "--reasoning-effort", "high"],
            "opencode": ["-m", "safe/MODEL", "--variant", "high"],
            "agy": ["--model", "MODEL", "--effort", "high"],
            "claude": ["--model", "MODEL", "--effort", "high"],
        }
        render = self._api(provider_adapters, "render_command")
        for name, spelling in cases.items():
            surface = (
                "hunt"
                if name in ("codex", "kimi", "grok", "claude")
                else "awr"
            )
            reasoning = None if name == "kimi" else "high"
            model = "safe/MODEL" if name == "opencode" else "MODEL"
            if name in ("opencode", "agy"):
                capability = provider_adapters._resolve_command_intent_for_test(
                    self._registry(),
                    surface,
                    name,
                    model=model,
                    reasoning=reasoning,
                    executable_lookup=lambda _: str(FAKE),
                    model_catalog_probe=lambda *_: catalog(name, model),
                    version_probe=lambda *_: b"1.1.10\n",
                )
            else:
                capability = self._resolve(surface, name, model, reasoning)
            if name in ("agy", "claude"):
                argv, _ = render(
                    capability,
                    pathlib.Path("/mirror"),
                    "PROMPT",
                    response_schema={"type": "object"},
                )
            else:
                argv, _ = render(
                    capability, pathlib.Path("/mirror"), "PROMPT"
                )
            joined = "\0".join(argv)
            self.assertIn("\0".join(spelling), joined)

    def test_codex_structured_output_uses_schema_and_final_paths(self):
        response_schema = {
            "additionalProperties": False,
            "properties": {"answer": {"type": "string"}},
            "type": "object",
        }
        with tempfile.TemporaryDirectory() as directory:
            mirror = pathlib.Path(directory).resolve()
            temporary = mirror / ".tmp"
            temporary.mkdir()
            schema = temporary / "response-schema.json"
            final = temporary / "model-final.json"
            schema.write_text("{}\n", encoding="utf-8")
            intent = self._resolve("hunt", "codex", "MODEL", "high")
            argv, environment = self._api(
                provider_adapters, "render_command"
            )(
                intent,
                mirror,
                "PROMPT",
                schema,
                response_schema=response_schema,
                output_last_message_path=final,
            )
            self.assertEqual(argv.count("--output-schema"), 1)
            self.assertEqual(argv.count("--output-last-message"), 1)
            self.assertEqual(argv[argv.index("--output-schema") + 1], str(schema))
            self.assertEqual(
                argv[argv.index("--output-last-message") + 1], str(final)
            )
            self.assertEqual(argv[-1], "PROMPT")
            self.assertEqual(environment, {})

    def test_explicit_overrides_render_byte_exact_argv(self):
        response_schema = {
            "additionalProperties": False,
            "properties": {"answer": {"type": "string"}},
            "type": "object",
        }
        cases = {
            "codex": [
                str(FAKE), "-m", "MODEL", "-c",
                "model_reasoning_effort=high", "-c", "approval_policy=never",
                "exec", "-s", "workspace-write", "--skip-git-repo-check",
                "--ephemeral", "PROMPT",
            ],
            "kimi": [
                str(FAKE), "--output-format", "text", "-m",
                "MODEL", "-p", "PROMPT",
            ],
            "grok": [
                str(FAKE), "--always-approve", "--no-memory",
                "--output-format", "json", "--cwd",
                "/mirror", "-m", "MODEL", "--reasoning-effort", "high",
                "-p", "PROMPT",
            ],
            "opencode": [
                str(FAKE), "run", "--pure", "--auto", "--dir", "/mirror",
                "-m", "safe/MODEL", "--variant", "high", "PROMPT",
            ],
            "agy": [
                str(FAKE), "--dangerously-skip-permissions",
                "--disable-slash-commands", "--output-format", "json",
                "--add-dir", "/mirror", "--model", "MODEL", "--effort",
                "high", "--json-schema",
                '{"additionalProperties":false,"properties":{"answer":'
                '{"type":"string"}},"type":"object"}',
                "--print", "PROMPT",
            ],
            "claude": [
                str(FAKE), "--bare", "--dangerously-skip-permissions",
                "--output-format", "json", "--add-dir",
                "/mirror", "--model", "MODEL", "--effort", "high",
                "--json-schema",
                '{"additionalProperties":false,"properties":{"answer":'
                '{"type":"string"}},"type":"object"}',
                "-p", "PROMPT",
            ],
        }
        render = self._api(provider_adapters, "render_command")
        for provider, expected in cases.items():
            with self.subTest(provider=provider):
                surface = (
                    "hunt"
                    if provider in {"codex", "kimi", "grok", "claude"}
                    else "awr"
                )
                model = "safe/MODEL" if provider == "opencode" else "MODEL"
                reasoning = None if provider == "kimi" else "high"
                if provider in {"opencode", "agy"}:
                    intent = provider_adapters._resolve_command_intent_for_test(
                        self._registry(),
                        surface,
                        provider,
                        model=model,
                        reasoning=reasoning,
                        executable_lookup=lambda _: str(FAKE),
                        model_catalog_probe=lambda *_: catalog(provider, model),
                        version_probe=lambda *_: b"1.1.10\n",
                    )
                else:
                    intent = self._resolve(surface, provider, model, reasoning)
                if provider in {"agy", "claude"}:
                    argv, environment = render(
                        intent,
                        pathlib.Path("/mirror"),
                        "PROMPT",
                        response_schema=response_schema,
                    )
                else:
                    argv, environment = render(
                        intent, pathlib.Path("/mirror"), "PROMPT"
                    )
                self.assertEqual(argv, expected)
                self.assertEqual(
                    environment,
                    (
                        GROK_COMPATIBILITY_DISABLED
                        if provider == "grok"
                        else {}
                    ),
                )

    def test_agy_runtime_render_requires_and_canonicalizes_inline_schema(self):
        schema = {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "additionalProperties": False,
        }
        intent = provider_adapters._resolve_command_intent_for_test(
            self._registry(),
            "awr",
            "agy",
            model="MODEL",
            reasoning="high",
            executable_lookup=lambda _: str(FAKE),
            model_catalog_probe=lambda *_: catalog("agy", "MODEL"),
            version_probe=lambda *_: b"1.1.10\n",
        )
        with self.assertRaises(self._error()):
            provider_adapters.render_command(
                intent, pathlib.Path("/mirror"), "PROMPT"
            )
        argv, _ = provider_adapters.render_command(
            intent,
            pathlib.Path("/mirror"),
            "PROMPT",
            response_schema=schema,
        )
        argument = argv[argv.index("--json-schema") + 1]
        self.assertEqual(
            argument,
            '{"additionalProperties":false,"properties":{"answer":'
            '{"type":"string"}},"type":"object"}',
        )
        self.assertFalse(argument.endswith("\n"))
        with self.assertRaises(self._error()):
            provider_adapters.render_command(
                intent,
                pathlib.Path("/mirror"),
                "PROMPT",
                "/legacy/schema.json",
                response_schema=schema,
            )

    def test_claude_runtime_render_requires_and_canonicalizes_inline_schema(self):
        schema = {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "additionalProperties": False,
        }
        intent = self._resolve("hunt", "claude", "MODEL", "high")
        with self.assertRaises(self._error()):
            provider_adapters.render_command(
                intent, pathlib.Path("/mirror"), "PROMPT"
            )
        argv, _ = provider_adapters.render_command(
            intent,
            pathlib.Path("/mirror"),
            "PROMPT",
            response_schema=schema,
        )
        argument = argv[argv.index("--json-schema") + 1]
        self.assertEqual(
            argument,
            '{"additionalProperties":false,"properties":{"answer":'
            '{"type":"string"}},"type":"object"}',
        )
        self.assertFalse(argument.endswith("\n"))
        self.assertIn("--bare", argv)
        self.assertNotIn("--tools", argv)

    def test_kimi_reasoning_and_unknown_provider_fail_before_launch(self):
        calls = []
        def no_launch_probe(*args):
            calls.append(args)
            return probe(*args)
        with self.assertRaises(self._error()):
            self._resolve("hunt", "kimi", reasoning="high", probe_fn=no_launch_probe)
        with self.assertRaises(self._error()):
            self._resolve("awr", "unknown", probe_fn=no_launch_probe)
        self.assertEqual(calls, [])

    def test_unsupported_reasoning_fails_before_executable_lookup(self):
        for surface, provider in (
            ("hunt", "codex"),
            ("hunt", "grok"),
            ("hunt", "claude"),
            ("awr", "opencode"),
            ("awr", "agy"),
            ("awr", "claude"),
        ):
            calls = []

            def lookup(executable):
                calls.append(executable)
                return str(FAKE)

            with self.subTest(provider=provider):
                with self.assertRaises(self._error()):
                    provider_adapters._resolve_command_intent_for_test(
                        self._registry(),
                        surface,
                        provider,
                        reasoning="definitely-invalid",
                        executable_lookup=lookup,
                    )
                self.assertEqual(calls, [])

    def test_safe_default_identity_changes_execution_profile(self):
        registry = self._registry()

        def resolve(effective_model):
            return provider_adapters._resolve_command_intent_for_test(
                registry,
                "awr",
                "opencode",
                executable_lookup=lambda _: str(FAKE),
                default_identity_probe=lambda *_: {
                    "schema_version": "provider-default-identity-v1",
                    "provider": "opencode",
                    "effective_model": effective_model,
                    "probe_revision": "fixture-default-probe-v1",
                },
                model_catalog_probe=lambda *_: catalog(
                    "opencode", effective_model
                ),
            )

        first = resolve("openai/model-a")
        second = resolve("openai/model-b")
        self.assertEqual(first.effective_model, "openai/model-a")
        argv, _ = provider_adapters.render_command(
            first, pathlib.Path("/mirror"), "PROMPT"
        )
        self.assertIn("\0-m\0openai/model-a\0", "\0" + "\0".join(argv) + "\0")
        self.assertIn(
            "\0-m\0openai/model-a\0",
            "\0"
            + "\0".join(provider_adapters.command_intent_record(first)["argv"])
            + "\0",
        )
        self.assertNotEqual(
            first.execution_request_profile_hash,
            second.execution_request_profile_hash,
        )

    def test_omitted_multibackend_default_requires_host_owned_probe(self):
        with mock.patch.object(
            provider_adapters,
            "_host_executable_lookup",
            return_value=str(FAKE),
        ), mock.patch.object(
            provider_adapters,
            "_host_default_identity_probe",
            return_value=None,
            create=True,
        ):
            for provider in ("opencode", "agy"):
                with self.subTest(provider=provider):
                    with self.assertRaises(self._error()):
                        provider_adapters.resolve_command_intent(
                            self._registry(),
                            "awr",
                            provider,
                        )

    def test_agy_omitted_model_rejects_injected_and_persisted_default_evidence(self):
        evidence = {
            "schema_version": "provider-default-identity-v1",
            "provider": "agy",
            "effective_model": "gemini/fixture-default",
            "probe_revision": "untrusted-agy-probe-v1",
        }
        with self.assertRaises(self._error()):
            provider_adapters._resolve_command_intent_for_test(
                self._registry(),
                "awr",
                "agy",
                executable_lookup=lambda _: str(FAKE),
                default_identity_probe=lambda *_: evidence,
                version_probe=lambda *_: b"1.1.10\n",
            )

        descriptor = {
            "surface": "awr",
            "provider": "agy",
            "requested_model": None,
            "requested_reasoning": None,
            "effective_model": evidence["effective_model"],
            "effective_reasoning": None,
            "default_probe_revision": evidence["probe_revision"],
            "execution_request_profile_hash": provider_adapters._command_profile_hash(
                self._registry(),
                "awr",
                "agy",
                None,
                None,
                evidence["effective_model"],
                None,
                evidence["probe_revision"],
            ),
        }
        with self.assertRaises(self._error()):
            provider_adapters.validate_command_profile_descriptor(
                self._registry(), descriptor
            )

    def test_default_identity_probe_kills_on_output_overflow(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            marker = root / "continued-after-overflow"
            executable = root / "opencode"
            executable.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys, time\n"
                "sys.stdout.write('x' * 65536)\n"
                "sys.stdout.flush()\n"
                "time.sleep(0.2)\n"
                f"pathlib.Path({str(marker)!r}).write_text('unsafe')\n",
                encoding="utf-8",
            )
            executable.chmod(0o755)
            self.assertIsNone(
                provider_adapters._host_default_identity_probe(
                    "opencode", str(executable)
                )
            )
            self.assertFalse(marker.exists())

    def test_default_identity_probe_is_pure_config_introspection_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            audit = root / "probe.json"
            workload = root / "provider-workload"
            executable = root / "opencode"
            executable.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys\n"
                f"audit = pathlib.Path({str(audit)!r})\n"
                f"workload = pathlib.Path({str(workload)!r})\n"
                "if sys.argv[1:] != ['--pure', 'debug', 'config']:\n"
                "    workload.write_text('unsafe')\n"
                "    raise SystemExit(91)\n"
                "audit.write_text(json.dumps({\n"
                "    'argv': sys.argv[1:],\n"
                "    'cwd': os.getcwd(),\n"
                "    'provider_launch_log': os.environ.get('PROVIDER_LAUNCH_LOG'),\n"
                "}, sort_keys=True))\n"
                "print(json.dumps({'model': 'openai/fixture-default'}))\n",
                encoding="utf-8",
            )
            executable.chmod(0o755)
            with mock.patch.dict(
                os.environ,
                {"PROVIDER_LAUNCH_LOG": str(workload)},
                clear=False,
            ):
                evidence = provider_adapters._host_default_identity_probe(
                    "opencode", str(executable)
                )
            self.assertEqual(
                evidence,
                {
                    "schema_version": "provider-default-identity-v1",
                    "provider": "opencode",
                    "effective_model": "openai/fixture-default",
                    "probe_revision": "opencode-pure-debug-config-v1",
                },
            )
            observed = json.loads(audit.read_text(encoding="utf-8"))
            self.assertEqual(observed["argv"], ["--pure", "debug", "config"])
            self.assertTrue(
                pathlib.Path(observed["cwd"]).name.startswith(
                    "provider-default-probe-"
                )
            )
            self.assertIsNone(observed["provider_launch_log"])
            self.assertFalse(workload.exists())

    def test_default_identity_probe_rejects_duplicate_model_key(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = pathlib.Path(directory) / "opencode"
            executable.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' "
                "'{\"model\":\"anthropic/claude\","
                "\"model\":\"openai/apparently-safe\"}'\n",
                encoding="utf-8",
            )
            executable.chmod(0o755)
            self.assertIsNone(
                provider_adapters._host_default_identity_probe(
                    "opencode", str(executable)
                )
            )

    def test_registry_includes_claude_and_keeps_other_providers_clean(self):
        registry = self._registry()
        providers = list(registry["providers"])
        self.assertEqual(
            providers,
            ["codex", "kimi", "grok", "opencode", "agy", "claude"],
        )
        self.assertEqual(
            list(registry["surfaces"]["hunt"]),
            ["codex", "kimi", "grok", "agy", "claude"],
        )
        render = self._api(provider_adapters, "render_command")
        for name in ("codex", "kimi", "grok", "opencode", "agy", "claude"):
            surface = (
                "hunt"
                if name in ("codex", "kimi", "grok", "agy", "claude")
                else "awr"
            )
            model = None if name not in ("opencode", "agy") else "safe-provider/model"
            if name in ("opencode", "agy"):
                resolved = provider_adapters._resolve_command_intent_for_test(
                    registry,
                    surface,
                    name,
                    model=model,
                    executable_lookup=lambda _: str(FAKE),
                    model_catalog_probe=lambda *_, name=name, model=model: catalog(
                        name, model
                    ),
                    version_probe=lambda *_: b"1.1.10\n",
                )
            else:
                resolved = self._resolve(surface, name, model=model)
            argv, _ = render(
                resolved,
                pathlib.Path("/mirror"),
                "P",
                response_schema=(
                    {"type": "object"} if name in ("agy", "claude") else None
                ),
            )
            if name == "claude":
                self.assertIn("--output-format", argv)
                self.assertIn("json", argv)
                self.assertIn("--json-schema", argv)
                self.assertIn("--bare", argv)
            else:
                # Ignore argv[0]; disposable paths may contain unrelated substrings.
                self.assertNotIn(
                    FORBIDDEN_PROVIDER,
                    "\0".join(argv[1:]).lower(),
                )

    def test_pool_failover_cannot_escape_declared_order(self):
        resolve_pool = self._api(provider_adapters, "_resolve_pool_for_test")
        provider_for_attempt = self._api(provider_adapters, "provider_for_attempt")
        pool = resolve_pool(
            self._registry(), "hunt", ["grok", "codex"],
            executable_lookup=lambda _: str(FAKE), version_probe=probe,
        )
        self.assertEqual([item.provider for item in pool], ["grok", "codex"])
        self.assertEqual(provider_for_attempt(pool, 0).provider, "grok")
        self.assertEqual(provider_for_attempt(pool, 1).provider, "codex")
        with self.assertRaises(self._error()):
            provider_for_attempt(pool, 2)

    def test_direct_resolution_rejects_unvalidated_registry_before_lookup(self):
        forged = json.loads(REGISTRY.read_text())
        forged["providers"]["codex"]["executable"] = "portable-wrapper"
        calls = []

        def lookup(executable):
            calls.append(("lookup", executable))
            return str(FAKE)

        def version_probe(*args):
            calls.append(("probe", args))
            return probe(*args)

        with self.assertRaises(self._error()):
            provider_adapters._resolve_provider_for_test(
                forged, "hunt", "codex",
                executable_lookup=lookup, version_probe=version_probe,
            )
        exact_copy = copy.deepcopy(json.loads(REGISTRY.read_text()))
        with self.assertRaises(self._error()):
            provider_adapters._resolve_provider_for_test(
                exact_copy, "hunt", "codex",
                executable_lookup=lookup, version_probe=version_probe,
            )
        self.assertEqual(calls, [])


class PortableAgentSmoke(unittest.TestCase):
    def _api(self, name):
        value = getattr(portable_agent, name, None)
        self.assertTrue(callable(value), f"missing behavior: portable_agent.{name}")
        return value

    def _capability(self):
        load_registry = getattr(provider_adapters, "load_registry", None)
        resolve_provider = getattr(
            provider_adapters, "_resolve_provider_for_test", None
        )
        self.assertTrue(callable(load_registry), "missing behavior: provider_adapters.load_registry")
        self.assertTrue(
            callable(resolve_provider),
            "missing behavior: provider_adapters._resolve_provider_for_test",
        )
        registry = load_registry(REGISTRY)
        return resolve_provider(
            registry, "hunt", "claude", model="MODEL", reasoning="high",
            max_output_tokens=3072,
            executable_lookup=lambda _: str(FAKE), version_probe=probe,
        )

    def _error(self):
        value = getattr(portable_agent, "PortableAgentError", None)
        self.assertTrue(
            isinstance(value, type) and issubclass(value, Exception),
            "missing behavior: portable_agent.PortableAgentError",
        )
        return value

    @staticmethod
    def _contract():
        raw = b'{"request_id":"request-1","status":"ok"}\n'
        return {
            "path": "output/result.json",
            "max_bytes": 256,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "allowed_fields": ["request_id", "status"],
            "required_fields": ["request_id", "status"],
            "field_types": {"request_id": "string", "status": "string"},
            "forbid_extra_files": True,
        }

    def _run(self, root, mode, *, inputs=(), timeout=2, prompt_extra=None):
        request = {"mode": mode, "request_id": "request-1"}
        request.update(prompt_extra or {})
        return self._api("run_portable_attempt")(
            self._capability(), inputs=list(inputs), output_contract=self._contract(),
            prompt=json.dumps(request),
            state_root=root, timeout_seconds=timeout,
            max_output_tokens=3072,
        )

    def test_manifest_only_mirror_and_validated_single_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            source = root / "declared.txt"
            source.write_text("declared\n")
            manifest = [{
                "source_root": str(root), "source_path": "declared.txt",
                "provenance": "declared-input-v1",
                "path": "input/deep/declared.txt",
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "max_bytes": 64,
            }]
            result = self._run(root / "state", "undeclared-read", inputs=manifest)
            self.assertEqual(result["output_sha256"], self._contract()["sha256"])
            self.assertEqual(result["value"]["status"], "ok")
            state_mode = (root / "state").stat().st_mode & 0o777
            self.assertEqual(state_mode, 0o700)
            self.assertEqual(pathlib.Path(result["output_path"]).stat().st_mode & 0o777, 0o600)

    def test_owner_only_state_rejects_preexisting_import_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            state = root / "state"
            state.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (state / "imports").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(self._error()):
                self._run(state, "success")
            self.assertEqual(list(outside.iterdir()), [])

    def test_input_symlink_hardlink_and_reserved_paths_fail_before_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            real = root / "real.txt"
            real.write_text("x")
            symlink = root / "symlink.txt"
            symlink.symlink_to(real)
            hardlink = root / "hardlink.txt"
            os.link(real, hardlink)
            for source, target in (
                (symlink, "input/a.txt"),
                (hardlink, "input/b.txt"),
                (real, "ledger.tsv"),
                (real, ".git/config"),
                (real, ".claude/settings.json"),
                (real, "history.sqlite3"),
            ):
                with self.assertRaises(self._error()):
                    self._run(root / "state", "success", inputs=[{
                        "source_root": str(root), "source_path": source.name,
                        "provenance": "declared-input-v1", "path": target,
                        "sha256": hashlib.sha256(real.read_bytes()).hexdigest(),
                        "max_bytes": 64,
                    }])

    def test_reserved_source_cannot_hide_behind_benign_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            reserved_sources = (
                root / "ledger.tsv",
                root / "history.sqlite3",
                root / ".git" / "config",
                root / ".claude" / "settings.json",
                root / ".ai-ideas" / "durable-state.json",
            )
            for source in reserved_sources:
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text("durable\n")
                with self.subTest(source=source):
                    with self.assertRaises(self._error()):
                        self._run(root / "state", "success", inputs=[{
                            "source_root": str(root),
                            "source_path": source.relative_to(root).as_posix(),
                            "provenance": "declared-input-v1",
                            "path": "input/renamed-records.json",
                            "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                            "max_bytes": 64,
                        }])

    def test_declared_regular_source_within_explicit_boundary_is_allowed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            source_root = root / "declared"
            source_root.mkdir()
            source = source_root / "records.json"
            source.write_text("declared\n")
            try:
                result = self._run(root / "state", "success", inputs=[{
                    "source_root": str(source_root),
                    "source_path": "records.json",
                    "provenance": "declared-input-v1",
                    "path": "input/records.json",
                    "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    "max_bytes": 64,
                }])
            except self._error() as exc:
                self.fail(f"declared regular source was rejected: {exc.code}")
            self.assertEqual(result["value"]["status"], "ok")

            outside = root / "outside.json"
            outside.write_text("outside\n")
            with self.assertRaises(self._error()):
                self._run(root / "outside-state", "success", inputs=[{
                    "source_root": str(source_root),
                    "source_path": "../outside.json",
                    "provenance": "declared-input-v1",
                    "path": "input/records.json",
                    "sha256": hashlib.sha256(outside.read_bytes()).hexdigest(),
                    "max_bytes": 64,
                }])

    def test_source_path_rejects_symlink_ancestor_and_allows_normal_nested_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            source_root = root / "declared"
            nested = source_root / "real" / "nested"
            nested.mkdir(parents=True)
            source = nested / "records.json"
            source.write_text("declared\n")
            common = {
                "source_root": str(source_root),
                "provenance": "declared-input-v1",
                "path": "input/records.json",
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "max_bytes": 64,
            }

            allowed = dict(common, source_path="real/nested/records.json")
            result = self._run(root / "normal-state", "success", inputs=[allowed])
            self.assertEqual(result["value"]["status"], "ok")

            (source_root / "link").symlink_to(source_root / "real", target_is_directory=True)
            bypass = dict(common, source_path="link/nested/records.json")
            with self.assertRaises(self._error()):
                self._run(root / "symlink-state", "success", inputs=[bypass])

    def test_invalid_outputs_are_never_imported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            for mode in (
                "extra-file", "symlink", "hardlink", "oversize",
                "malformed-json", "nonzero",
            ):
                with self.subTest(mode=mode):
                    with self.assertRaises(self._error()):
                        self._run(root / mode, mode)

    def test_timeout_kills_the_entire_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            delayed = root / "child-survived.txt"
            with self.assertRaises(self._error()) as caught:
                self._run(
                    root / "state", "timeout", timeout=0.2,
                    prompt_extra={"delayed_path": str(delayed)},
                )
            self.assertEqual(caught.exception.code, "timeout")
            time.sleep(1.0)
            self.assertFalse(delayed.exists())

    def test_agy_worker_and_hunt_effort_forwarding_and_max_rejection(self):
        import shlex

        hunt_txt = (ROOT / "hunt.sh").read_text(encoding="utf-8")
        # Hunt only forwards HUNT_MODEL / HUNT_REASONING_EFFORT into AGY_MODEL / AGY_EFFORT
        # when HUNT_PROVIDER=agy, so mixed backends (e.g. HUNT_PROVIDER=codex + AGENT_CMD=./agy-worker.sh)
        # never leak Codex models like gpt-6-astra into agy-worker.sh.
        self.assertIn('if [ "${HUNT_PROVIDER:-codex}" = agy ]; then', hunt_txt)
        self.assertIn('agy_model_eff=${HUNT_MODEL:-}', hunt_txt)
        self.assertIn('agy_effort_eff=${HUNT_REASONING_EFFORT:-}', hunt_txt)
        self.assertIn('AGY_MODEL="$agy_model_eff"', hunt_txt)
        self.assertIn('AGY_EFFORT="$agy_effort_eff"', hunt_txt)
        self.assertNotIn('AGY_MODEL="${AGY_MODEL:-${HUNT_MODEL:-}}"', hunt_txt)

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            fake_bin_dir = root / "bin"
            fake_bin_dir.mkdir()
            fake_agy = fake_bin_dir / "agy"
            fake_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "print(json.dumps(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            mirror = root / "mirror"
            mirror.mkdir()

            base_env = os.environ.copy()
            base_env["PATH"] = f"{fake_bin_dir}{os.pathsep}{base_env.get('PATH', '')}"
            base_env["AGY_REPO"] = str(mirror)
            base_env["AGY_LAUNCH_ROOT"] = str(mirror)
            base_env.pop("AGY_MODEL", None)
            base_env.pop("AGY_EFFORT", None)

            # 1. `AGY_MODEL=""` + `AGY_EFFORT=low|medium|xhigh` (as passed by hunt.sh) maps to gemini-4-neon-<tier>
            for tier in ("low", "medium", "xhigh"):
                env = dict(base_env, AGY_MODEL="", AGY_EFFORT=tier)
                cp = subprocess.run(
                    [str(ROOT / "agy-worker.sh"), "hello"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(cp.returncode, 0, cp.stderr)
                argv = json.loads(cp.stdout.strip())
                self.assertEqual(argv[argv.index("--model") + 1], f"gemini-4-neon-{tier}")
                self.assertEqual(argv[argv.index("--effort") + 1], tier)

            # 2. `AGY_EFFORT=max` without `AGY_MODEL` must fail with exit 2 instead of mapping to nonexistent `gemini-4-neon`
            cp_max = subprocess.run(
                [str(ROOT / "agy-worker.sh"), "hello"],
                env=dict(base_env, AGY_MODEL="", AGY_EFFORT="max"),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cp_max.returncode, 2)
            self.assertIn("AGY_EFFORT=max requires an explicit AGY_MODEL", cp_max.stderr)

            # 3. Real bash execution of hunt.sh's forwarding snippet with agy-worker.sh:
            #    (a) HUNT_PROVIDER=codex + HUNT_MODEL=gpt-6-astra + HUNT_REASONING_EFFORT=high
            #        MUST NOT leak gpt-6-astra or effort into agy-worker.sh;
            #    (b) HUNT_PROVIDER=agy + explicit AGY_MODEL=gemini-4-carbon-high + HUNT_REASONING_EFFORT=medium
            #        MUST NOT forward conflicting HUNT_REASONING_EFFORT=medium into AGY_EFFORT.
            hunt_forward_script = (
                "set -u\n"
                "agy_model_eff=${AGY_MODEL:-}\n"
                "agy_effort_eff=${AGY_EFFORT:-}\n"
                "if [ \"${HUNT_PROVIDER:-codex}\" = agy ]; then\n"
                "  [ -n \"$agy_model_eff\" ] || agy_model_eff=${HUNT_MODEL:-}\n"
                "  if [ -z \"${AGY_MODEL:-}\" ]; then\n"
                "    [ -n \"$agy_effort_eff\" ] || agy_effort_eff=${HUNT_REASONING_EFFORT:-}\n"
                "  fi\n"
                "fi\n"
                f"AGY_MODEL=\"$agy_model_eff\" AGY_EFFORT=\"$agy_effort_eff\" {shlex.quote(str(ROOT / 'agy-worker.sh'))} hello\n"
            )
            # Confirm the exact block exists verbatim in hunt.sh
            self.assertIn('if [ -z "${AGY_MODEL:-}" ]; then', hunt_txt)

            cp_mixed = subprocess.run(
                ["bash", "-c", hunt_forward_script],
                env=dict(
                    base_env,
                    HUNT_PROVIDER="codex",
                    HUNT_MODEL="gpt-6-astra",
                    HUNT_REASONING_EFFORT="high",
                ),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cp_mixed.returncode, 0, cp_mixed.stderr)
            argv_mixed = json.loads(cp_mixed.stdout.strip())
            self.assertEqual(argv_mixed[argv_mixed.index("--model") + 1], "gemini-4-neon-high")
            self.assertNotIn("--effort", argv_mixed)

            cp_override = subprocess.run(
                ["bash", "-c", hunt_forward_script],
                env=dict(
                    base_env,
                    HUNT_PROVIDER="agy",
                    HUNT_MODEL="gemini-4-neon-medium",
                    HUNT_REASONING_EFFORT="medium",
                    AGY_MODEL="gemini-4-carbon-high",
                ),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cp_override.returncode, 0, cp_override.stderr)
            argv_override = json.loads(cp_override.stdout.strip())
            self.assertEqual(argv_override[argv_override.index("--model") + 1], "gemini-4-carbon-high")
            self.assertNotIn("--effort", argv_override)

    def test_agy_worker_isolates_home_scrubs_api_keys_and_cleans_temp_home(self):
        import stat as stat_mod

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            fake_host_home = root / "host_home"
            (fake_host_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
            (fake_host_home / ".gemini" / "config").mkdir(parents=True)
            (fake_host_home / ".gemini" / "plugins" / "bad_plugin").mkdir(parents=True)
            (fake_host_home / ".gemini" / "oauth_creds.json").write_text(
                '{"token":"ok"}\n', encoding="utf-8"
            )
            (
                fake_host_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
            ).write_text("oauth-secret\n", encoding="utf-8")
            (fake_host_home / ".gemini" / "GEMINI.md").write_text(
                "host instructions must not leak\n", encoding="utf-8"
            )
            (fake_host_home / ".gemini" / "config" / "hooks.json").write_text(
                "{}\n", encoding="utf-8"
            )

            fake_bin_dir = root / "bin"
            fake_bin_dir.mkdir()
            fake_agy = fake_bin_dir / "agy"
            fake_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, stat, sys\n"
                "home = pathlib.Path(os.environ['HOME'])\n"
                "out = {\n"
                "  'home': str(home),\n"
                "  'home_mode': stat.S_IMODE(home.stat().st_mode),\n"
                "  'oauth_link': (home / '.gemini' / 'oauth_creds.json').is_symlink(),\n"
                "  'app_token_link': (home / '.gemini' / 'antigravity-cli' / 'antigravity-oauth-token').is_symlink(),\n"
                "  'has_gemini_md': (home / '.gemini' / 'GEMINI.md').exists(),\n"
                "  'has_plugins': (home / '.gemini' / 'plugins').exists(),\n"
                "  'has_hooks': (home / '.gemini' / 'config' / 'hooks.json').exists(),\n"
                "  'leaked_keys': {k: os.environ.get(k) for k in (\n"
                "    'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'OPENAI_API_KEY',\n"
                "    'ANTHROPIC_API_KEY', 'CODEX_API_KEY', 'OPENALEX_API_KEY',\n"
                "  ) if k in os.environ},\n"
                "}\n"
                "print(json.dumps(out))\n"
                "sys.exit(int(os.environ.get('FAKE_AGY_RC', '0')))\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            mirror = root / "mirror"
            mirror.mkdir()

            base_env = os.environ.copy()
            base_env.update(
                {
                    "PATH": f"{fake_bin_dir}{os.pathsep}{base_env.get('PATH', '')}",
                    "HOME": str(fake_host_home),
                    "AGY_REPO": str(mirror),
                    "AGY_LAUNCH_ROOT": str(mirror),
                    "AGY_LAUNCH_GAP_SEC": "1",
                    "GEMINI_API_KEY": "secret-gem",
                    "GOOGLE_API_KEY": "secret-goog",
                    "OPENAI_API_KEY": "secret-oai",
                    "ANTHROPIC_API_KEY": "secret-ant",
                    "CODEX_API_KEY": "secret-cdx",
                    "OPENALEX_API_KEY": "secret-oa",
                }
            )
            base_env.pop("AGY_MODEL", None)
            base_env.pop("AGY_EFFORT", None)

            cp_ok = subprocess.run(
                [str(ROOT / "agy-worker.sh"), "hello"],
                env=dict(base_env, FAKE_AGY_RC="0"),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cp_ok.returncode, 0, cp_ok.stderr)
            info = json.loads(cp_ok.stdout.strip())
            self.assertNotEqual(info["home"], str(fake_host_home))
            self.assertEqual(info["home_mode"], stat_mod.S_IRWXU)
            self.assertTrue(info["oauth_link"])
            self.assertTrue(info["app_token_link"])
            self.assertFalse(info["has_gemini_md"])
            self.assertFalse(info["has_plugins"])
            self.assertFalse(info["has_hooks"])
            self.assertEqual(info["leaked_keys"], {})
            self.assertFalse(
                pathlib.Path(info["home"]).exists(),
                "Isolated temp HOME must be cleaned up on exit (no exec trap bypass)",
            )
            self.assertFalse((mirror / "tmp" / "agy.launch.lock").exists())

            # Non-zero exit code is preserved AND temp HOME is still cleaned up
            cp_err = subprocess.run(
                [str(ROOT / "agy-worker.sh"), "hello"],
                env=dict(base_env, AGY_LAUNCH_GAP_SEC="0", FAKE_AGY_RC="7"),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cp_err.returncode, 7)
            info_err = json.loads(cp_err.stdout.strip())
            self.assertFalse(pathlib.Path(info_err["home"]).exists())

            # Direct SIGTERM to agy-worker.sh PID must immediately forward signal,
            # terminate child agy, clean up iso_home, and exit 143 (no deferred trap leak)
            import signal as sig_mod
            import time as time_mod

            sig_iso_marker = root / "sig_iso_home.txt"
            sig_pid_marker = root / "sig_child_pid.txt"
            slow_bin_dir = root / "slow_bin"
            slow_bin_dir.mkdir()
            slow_agy = slow_bin_dir / "agy"
            slow_agy.write_text(
                f"#!{sys.executable}\n"
                "import os, pathlib, time\n"
                f"pathlib.Path({str(sig_pid_marker)!r}).write_text(str(os.getpid()))\n"
                f"pathlib.Path({str(sig_iso_marker)!r}).write_text(os.environ['HOME'])\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            slow_agy.chmod(0o755)
            sig_env = dict(
                base_env,
                PATH=f"{slow_bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                AGY_LAUNCH_GAP_SEC="0",
            )
            with subprocess.Popen(
                [str(ROOT / "agy-worker.sh"), "hello"],
                env=sig_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as sig_proc:
                try:
                    for _ in range(100):
                        if sig_iso_marker.is_file() and sig_pid_marker.is_file():
                            break
                        time_mod.sleep(0.05)
                    self.assertTrue(sig_iso_marker.is_file())
                    sig_iso_home = pathlib.Path(sig_iso_marker.read_text(encoding="utf-8").strip())
                    sig_child_pid = int(sig_pid_marker.read_text(encoding="utf-8").strip())
                    sig_proc.send_signal(sig_mod.SIGTERM)
                    sig_rc = sig_proc.wait(timeout=5)
                    self.assertEqual(sig_rc, 143)
                    self.assertFalse(
                        sig_iso_home.exists(),
                        "Isolated temp HOME leaked on direct SIGTERM to agy-worker.sh",
                    )
                    child_dead = False
                    for _ in range(30):
                        try:
                            os.kill(sig_child_pid, 0)
                            time_mod.sleep(0.05)
                        except ProcessLookupError:
                            child_dead = True
                            break
                    self.assertTrue(child_dead, f"Child agy PID {sig_child_pid} orphaned after SIGTERM")
                finally:
                    if sig_proc.poll() is None:
                        sig_proc.kill()
                        sig_proc.wait()

    def test_portable_agent_agy_scrubs_vendor_api_keys_and_handles_unset_home(self):
        vendor_keys = {
            "GEMINI_API_KEY": "k1",
            "GOOGLE_API_KEY": "k2",
            "OPENAI_API_KEY": "k3",
            "ANTHROPIC_API_KEY": "k4",
            "CODEX_API_KEY": "k5",
            "OPENALEX_API_KEY": "k6",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            fake_home = root / "home"
            (fake_home / ".gemini").mkdir(parents=True)
            (fake_home / ".gemini" / "oauth_creds.json").write_text("{}", encoding="utf-8")
            mirror = root / "attempt" / "mirror"
            mirror.mkdir(parents=True)

            # Sealed SCRUBBED_ENVIRONMENT contract must remain unmodified
            for key in vendor_keys:
                self.assertNotIn(key, portable_agent.SCRUBBED_ENVIRONMENT)

            with mock.patch.dict(os.environ, {**vendor_keys, "HOME": str(fake_home)}, clear=False):
                agy_env = portable_agent._provider_environment(mirror, {}, provider="agy")
                for key in vendor_keys:
                    self.assertNotIn(key, agy_env)
                self.assertNotEqual(agy_env["HOME"], str(fake_home))
                self.assertTrue(
                    (pathlib.Path(agy_env["HOME"]) / ".gemini" / "oauth_creds.json").is_symlink()
                )

                codex_env = portable_agent._provider_environment(mirror, {}, provider="codex")
                self.assertEqual(codex_env.get("OPENAI_API_KEY"), "k3")

            # Fallback to pathlib.Path.home() when HOME is unset in os.environ
            mirror2 = root / "attempt2" / "mirror"
            mirror2.mkdir(parents=True)
            env_without_home = {k: v for k, v in os.environ.items() if k != "HOME"}
            env_without_home.update(vendor_keys)
            with (
                mock.patch.dict(os.environ, env_without_home, clear=True),
                mock.patch.object(pathlib.Path, "home", return_value=fake_home),
            ):
                agy_env2 = portable_agent._provider_environment(mirror2, {}, provider="agy")
                self.assertTrue(
                    (pathlib.Path(agy_env2["HOME"]) / ".gemini" / "oauth_creds.json").is_symlink()
                )
                for key in vendor_keys:
                    self.assertNotIn(key, agy_env2)

            # Empty HOME="" must fall back to pwd user home (not "/")
            import pwd as pwd_mod

            mirror3 = root / "attempt3" / "mirror"
            mirror3.mkdir(parents=True)
            fake_pw = mock.Mock(pw_dir=str(fake_home))
            with (
                mock.patch.dict(os.environ, {**vendor_keys, "HOME": ""}, clear=False),
                mock.patch.object(pwd_mod, "getpwuid", return_value=fake_pw),
            ):
                agy_env3 = portable_agent._provider_environment(mirror3, {}, provider="agy")
                self.assertTrue(
                    (pathlib.Path(agy_env3["HOME"]) / ".gemini" / "oauth_creds.json").is_symlink()
                )
                for key in vendor_keys:
                    self.assertNotIn(key, agy_env3)

    def test_agy_worker_sh_relative_tmpdir_hup_int_child_pgid_and_launch_gap_signal(self):
        import signal as sig_mod
        import time as time_mod

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            mirror = root / "mirror"
            mirror.mkdir()
            launch_root = root / "launch"
            launch_root.mkdir()
            fake_home = root / "host_home"
            (fake_home / ".gemini").mkdir(parents=True)
            (fake_home / ".gemini" / "oauth_creds.json").write_text("{}", encoding="utf-8")

            # 1. Relative TMPDIR=./rel_tmp must canonicalize iso_home before cd "$repo" and clean up
            caller_cwd = root / "caller_cwd"
            rel_tmp = caller_cwd / "rel_tmp"
            rel_tmp.mkdir(parents=True)
            bin_dir = root / "bin_rel"
            bin_dir.mkdir()
            fake_agy = bin_dir / "agy"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, os, pathlib\n"
                "home = os.environ['HOME']\n"
                "print(json.dumps({'home': home, 'is_abs': os.path.isabs(home), 'oauth': (pathlib.Path(home) / '.gemini' / 'oauth_creds.json').is_symlink()}))\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            rel_env = dict(
                os.environ,
                HOME=str(fake_home),
                TMPDIR="./rel_tmp",
                PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                AGY_REPO=str(mirror),
                AGY_LAUNCH_ROOT=str(launch_root),
                AGY_LAUNCH_GAP_SEC="0",
            )
            cp_rel = subprocess.run(
                [str(ROOT / "agy-worker.sh"), "hello"],
                cwd=str(caller_cwd),
                env=rel_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cp_rel.returncode, 0, cp_rel.stderr)
            rel_info = json.loads(cp_rel.stdout.strip())
            self.assertTrue(rel_info["is_abs"], rel_info)
            self.assertTrue(rel_info["oauth"], rel_info)
            self.assertFalse(pathlib.Path(rel_info["home"]).exists())
            self.assertEqual(list(rel_tmp.iterdir()), [])

            # 2. HUP (129), INT (130), TERM (143) must reap BOTH agy AND grandchild tools + clean iso_home
            for sig_val, expected_rc in (
                (sig_mod.SIGHUP, 129),
                (sig_mod.SIGINT, 130),
                (sig_mod.SIGTERM, 143),
            ):
                tag = f"sig_{expected_rc}"
                iso_m = root / f"{tag}_iso.txt"
                pid_m = root / f"{tag}_pids.json"
                sb_dir = root / f"bin_{tag}"
                sb_dir.mkdir()
                sb_agy = sb_dir / "agy"
                sb_agy.write_text(
                    f"#!{sys.executable}\n"
                    "import json, os, pathlib, subprocess, sys, time\n"
                    "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                    f"pathlib.Path({str(iso_m)!r}).write_text(os.environ['HOME'], encoding='utf-8')\n"
                    f"pathlib.Path({str(pid_m)!r}).write_text(json.dumps({{'child': os.getpid(), 'grandchild': gc.pid}}), encoding='utf-8')\n"
                    "time.sleep(60)\n",
                    encoding="utf-8",
                )
                sb_agy.chmod(0o755)
                s_env = dict(
                    os.environ,
                    HOME=str(fake_home),
                    PATH=f"{sb_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                    AGY_REPO=str(mirror),
                    AGY_LAUNCH_ROOT=str(launch_root),
                    AGY_LAUNCH_GAP_SEC="0",
                )
                with subprocess.Popen(
                    [str(ROOT / "agy-worker.sh"), "hello"],
                    env=s_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ) as proc:
                    try:
                        for _ in range(100):
                            if iso_m.is_file() and pid_m.is_file():
                                break
                            time_mod.sleep(0.05)
                        self.assertTrue(pid_m.is_file(), f"child did not start for {tag}")
                        pids = json.loads(pid_m.read_text(encoding="utf-8"))
                        iso_path = pathlib.Path(iso_m.read_text(encoding="utf-8").strip())
                        proc.send_signal(sig_val)
                        rc_out = proc.wait(timeout=8.0)
                        self.assertEqual(rc_out, expected_rc, f"wrong exit code for {tag}")
                        self.assertFalse(iso_path.exists(), f"iso_home leaked for {tag}")
                        for role, p_num in pids.items():
                            dead = False
                            for _ in range(40):
                                try:
                                    os.kill(p_num, 0)
                                    time_mod.sleep(0.05)
                                except ProcessLookupError:
                                    dead = True
                                    break
                            self.assertTrue(dead, f"{role} PID {p_num} orphaned on {tag}")
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait()

            # 3. SIGTERM during long launch-gap sleep aborts immediately and clears launch lock
            gap_root = root / "gap_launch"
            (gap_root / "tmp").mkdir(parents=True)
            (gap_root / "tmp" / "agy.last-launch").write_text(
                f"{int(time_mod.time())}\n", encoding="utf-8"
            )
            gap_env = dict(
                os.environ,
                HOME=str(fake_home),
                PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                AGY_REPO=str(mirror),
                AGY_LAUNCH_ROOT=str(gap_root),
                AGY_LAUNCH_GAP_SEC="60",
            )
            t0 = time_mod.monotonic()
            with subprocess.Popen(
                [str(ROOT / "agy-worker.sh"), "hello"],
                env=gap_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as gap_proc:
                try:
                    lock_dir = gap_root / "tmp" / "agy.launch.lock"
                    for _ in range(100):
                        if lock_dir.is_dir():
                            break
                        time_mod.sleep(0.05)
                    self.assertTrue(lock_dir.is_dir(), "launch lock never acquired")
                    time_mod.sleep(0.15)
                    gap_proc.send_signal(sig_mod.SIGTERM)
                    gap_rc = gap_proc.wait(timeout=5.0)
                    elapsed = time_mod.monotonic() - t0
                    self.assertEqual(gap_rc, 143)
                    self.assertLess(elapsed, 4.0, f"launch-gap sleep stalled teardown ({elapsed:.2f}s)")
                    self.assertFalse(lock_dir.exists(), "launch lock leaked on SIGTERM during launch-gap sleep")
                finally:
                    if gap_proc.poll() is None:
                        gap_proc.kill()
                        gap_proc.wait()

            # 4. Normal / --print-timeout exit (e.g. rc=124) while a grandchild tool is still
            #    alive MUST reap the process group and close inherited stdout/stderr pipes cleanly.
            gc_exit_bin = root / "bin_gc_exit"
            gc_exit_bin.mkdir()
            gc_pid_marker = root / "gc_exit.pid"
            gc_exit_agy = gc_exit_bin / "agy"
            gc_exit_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, subprocess, sys\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                f"pathlib.Path({str(gc_pid_marker)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
                "sys.exit(124)\n",
                encoding="utf-8",
            )
            gc_exit_agy.chmod(0o755)
            gc_exit_env = dict(
                os.environ,
                HOME=str(fake_home),
                PATH=f"{gc_exit_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                AGY_REPO=str(mirror),
                AGY_LAUNCH_ROOT=str(launch_root),
                AGY_LAUNCH_GAP_SEC="0",
            )
            t_gc0 = time_mod.monotonic()
            gc_cp = subprocess.run(
                [str(ROOT / "agy-worker.sh"), "hello"],
                env=gc_exit_env,
                capture_output=True,
                text=True,
                timeout=6.0,
                check=False,
            )
            self.assertEqual(gc_cp.returncode, 124)
            self.assertLess(time_mod.monotonic() - t_gc0, 5.0)
            self.assertTrue(gc_pid_marker.is_file())
            gc_pid_val = int(gc_pid_marker.read_text(encoding="utf-8").strip())
            gc_dead = False
            for _ in range(40):
                try:
                    os.kill(gc_pid_val, 0)
                    time_mod.sleep(0.05)
                except ProcessLookupError:
                    gc_dead = True
                    break
            self.assertTrue(gc_dead, f"Grandchild PID {gc_pid_val} leaked after agy exit 124")


if __name__ == "__main__":
    unittest.main()
