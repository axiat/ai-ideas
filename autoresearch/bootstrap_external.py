#!/usr/bin/env python3
"""Export, apply, and verify reproducible patches and overlays for `external/` repos.

Because `external/` is gitignored in `ai-ideas`, customizations to `Kaimen-Inc/Co-Scientist`
and `aiming-lab/AutoResearchClaw` are tracked under `autoresearch/external_patches/`
as unified git patches against pinned upstream commits plus verbatim overlay files and
SHA-256 integrity digests.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import shutil
import subprocess
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
PATCH_ROOT = ROOT / "autoresearch" / "external_patches"
MANIFEST_PATH = PATCH_ROOT / "manifest.json"

EXTERNAL_SPECS: dict[str, dict[str, Any]] = {
    "co-scientist": {
        "rel_path": "external/co-scientist",
        "upstream_url": "https://github.com/Kaimen-Inc/Co-Scientist.git",
        "overlay_allow_prefixes": (
            "co_scientist/",
        ),
    },
    "autoresearchclaw": {
        "rel_path": "external/autoresearchclaw",
        "upstream_url": "https://github.com/aiming-lab/AutoResearchClaw.git",
        "overlay_allow_prefixes": (
            "researchclaw/",
            "tests/",
        ),
    },
}


def _git_list_paths(repo_dir: pathlib.Path, args: list[str]) -> list[str]:
    out = _run_git(repo_dir, ["-c", "core.quotepath=false", *args]).stdout
    return [entry for entry in out.split("\0") if entry]


def _discover_untracked_overlays(
    repo_dir: pathlib.Path,
    prefixes: tuple[str, ...],
) -> list[str]:
    untracked_raw = _git_list_paths(
        repo_dir, ["ls-files", "-z", "--others", "--exclude-standard"]
    )
    found: list[str] = []
    for rel in sorted(untracked_raw):
        if not rel.startswith(prefixes):
            continue
        if "__pycache__" in rel or rel.endswith((".pyc", ".pyo")):
            continue
        if (repo_dir / rel).is_file():
            found.append(rel)
    return found


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: pathlib.Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _run_git(repo_dir: pathlib.Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def export_external_patches(
    *,
    source_root: pathlib.Path = ROOT,
    patch_root: pathlib.Path = PATCH_ROOT,
) -> dict[str, Any]:
    """Export unified diffs, untracked overlays, and SHA-256 manifest from `external/`."""
    # Validate all source repositories exist and have clean git indexes before touching tracked patches or overlays.
    for name, spec in EXTERNAL_SPECS.items():
        repo_dir = source_root / spec["rel_path"]
        if not (repo_dir / ".git").exists():
            raise FileNotFoundError(f"Missing git repository: {repo_dir}")
        staged = _git_list_paths(repo_dir, ["diff", "--cached", "--name-only", "-z"])
        if staged:
            raise RuntimeError(
                f"{name}: dirty git index detected ({staged}); unstage with "
                f"`git -C {repo_dir} reset` before exporting patches."
            )

    patch_root.mkdir(parents=True, exist_ok=True)
    overlays_base = patch_root / "overlays"
    overlays_stage = patch_root / ".overlays_staging"
    if overlays_stage.exists():
        shutil.rmtree(overlays_stage)
    overlays_stage.mkdir(parents=True, exist_ok=True)

    staged_patches: dict[str, str] = {}
    repos_manifest: dict[str, Any] = {}
    try:
        for name, spec in EXTERNAL_SPECS.items():
            repo_dir = source_root / spec["rel_path"]
            base_commit = _run_git(repo_dir, ["rev-parse", "HEAD"]).stdout.strip()
            diff_proc = _run_git(repo_dir, ["diff", "--binary", base_commit, "--"])
            patch_text = diff_proc.stdout
            patch_filename = f"{name}.patch"
            staged_patches[patch_filename] = patch_text

            mod_names = _git_list_paths(
                repo_dir, ["diff", "--name-only", "-z", base_commit, "--"]
            )
            patched_files = {
                rel: _sha256_file(repo_dir / rel)
                for rel in sorted(mod_names)
            }

            prefixes: tuple[str, ...] = spec["overlay_allow_prefixes"]
            overlay_files: dict[str, str] = {}
            repo_overlay_dir = overlays_stage / name
            for rel in _discover_untracked_overlays(repo_dir, prefixes):
                src_fp = repo_dir / rel
                dst_fp = repo_overlay_dir / rel
                dst_fp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_fp, dst_fp)
                overlay_files[rel] = _sha256_file(src_fp)

            repos_manifest[name] = {
                "rel_path": spec["rel_path"],
                "upstream_url": spec["upstream_url"],
                "base_commit": base_commit,
                "patch_file": patch_filename,
                "patch_sha256": _sha256_bytes(patch_text.encode("utf-8")),
                "overlay_dir": f"overlays/{name}",
                "patched_files": patched_files,
                "overlay_files": overlay_files,
            }

        for patch_filename, patch_text in staged_patches.items():
            (patch_root / patch_filename).write_text(patch_text, encoding="utf-8")
        if overlays_base.exists():
            shutil.rmtree(overlays_base)
        overlays_stage.rename(overlays_base)
    except Exception:
        if overlays_stage.exists():
            shutil.rmtree(overlays_stage, ignore_errors=True)
        raise

    manifest = {
        "schema_version": "autoresearch-external-v1",
        "repos": repos_manifest,
    }
    manifest_file = patch_root / "manifest.json"
    manifest_file.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def verify_external_tree(
    *,
    target_root: pathlib.Path = ROOT,
    patch_root: pathlib.Path = PATCH_ROOT,
) -> dict[str, Any]:
    """Verify `external/` matches the pinned commits, patched digests, and overlay digests."""
    manifest_file = patch_root / "manifest.json"
    if not manifest_file.is_file():
        return {"all_ok": False, "error": f"Missing manifest: {manifest_file}"}
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    report: dict[str, Any] = {"all_ok": True, "repos": {}}

    for name, rspec in manifest.get("repos", {}).items():
        repo_dir = target_root / rspec["rel_path"]
        repo_status: dict[str, Any] = {"ok": True, "mismatches": []}
        if not (repo_dir / ".git").exists():
            repo_status["ok"] = False
            repo_status["mismatches"].append(f"missing git checkout at {repo_dir}")
            report["all_ok"] = False
            report["repos"][name] = repo_status
            continue

        head = _run_git(repo_dir, ["rev-parse", "HEAD"]).stdout.strip()
        if head != rspec["base_commit"]:
            repo_status["ok"] = False
            repo_status["mismatches"].append(
                f"HEAD={head} != base_commit={rspec['base_commit']}"
            )

        patch_file = patch_root / rspec["patch_file"]
        if not patch_file.is_file() or _sha256_file(patch_file) != rspec["patch_sha256"]:
            repo_status["ok"] = False
            repo_status["mismatches"].append(f"patch digest mismatch for {patch_file}")

        staged_files = _git_list_paths(repo_dir, ["diff", "--cached", "--name-only", "-z"])
        for staged_rel in sorted(staged_files):
            repo_status["ok"] = False
            repo_status["mismatches"].append(f"dirty git index: {staged_rel}")

        actual_mod_names = set(
            _git_list_paths(
                repo_dir, ["diff", "--name-only", "-z", rspec["base_commit"], "--"]
            )
        )
        expected_mod_names = set(rspec.get("patched_files", {}))
        for unexported_mod in sorted(actual_mod_names - expected_mod_names):
            repo_status["ok"] = False
            repo_status["mismatches"].append(f"unexported modified file: {unexported_mod}")

        for rel, expected_sha in rspec.get("patched_files", {}).items():
            fp = repo_dir / rel
            if not fp.is_file() or _sha256_file(fp) != expected_sha:
                repo_status["ok"] = False
                repo_status["mismatches"].append(f"patched file drift: {rel}")

        spec_prefixes: tuple[str, ...] = EXTERNAL_SPECS.get(name, {}).get(
            "overlay_allow_prefixes", ()
        )
        if spec_prefixes:
            actual_overlays = set(_discover_untracked_overlays(repo_dir, spec_prefixes))
            expected_overlays = set(rspec.get("overlay_files", {}))
            for unexported_ov in sorted(actual_overlays - expected_overlays):
                repo_status["ok"] = False
                repo_status["mismatches"].append(f"unexported overlay file: {unexported_ov}")

        for rel, expected_sha in rspec.get("overlay_files", {}).items():
            fp = repo_dir / rel
            overlay_src = patch_root / rspec["overlay_dir"] / rel
            if not overlay_src.is_file() or _sha256_file(overlay_src) != expected_sha:
                repo_status["ok"] = False
                repo_status["mismatches"].append(f"tracked overlay missing/corrupt: {rel}")
            if not fp.is_file() or _sha256_file(fp) != expected_sha:
                repo_status["ok"] = False
                repo_status["mismatches"].append(f"working overlay drift: {rel}")

        if not repo_status["ok"]:
            report["all_ok"] = False
        report["repos"][name] = repo_status

    return report


def apply_external_patches(
    *,
    target_root: pathlib.Path = ROOT,
    patch_root: pathlib.Path = PATCH_ROOT,
    clone_missing: bool = False,
    reset_modified: bool = False,
) -> dict[str, Any]:
    """Idempotently apply tracked patches and overlay files to `external/`."""
    manifest_file = patch_root / "manifest.json"
    if not manifest_file.is_file():
        raise FileNotFoundError(f"Missing external patch manifest: {manifest_file}")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    results: dict[str, Any] = {}

    # Verify all tracked patch/overlay SHA-256 digests and existing repo preconditions
    # BEFORE mutating any external repository.
    for name, rspec in manifest.get("repos", {}).items():
        patch_file = (patch_root / rspec["patch_file"]).resolve()
        if not patch_file.is_file() or _sha256_file(patch_file) != rspec["patch_sha256"]:
            raise RuntimeError(
                f"{name}: tracked patch digest mismatch before apply ({patch_file})"
            )
        for rel, expected_sha in rspec.get("overlay_files", {}).items():
            src_fp = patch_root / rspec["overlay_dir"] / rel
            if not src_fp.is_file() or _sha256_file(src_fp) != expected_sha:
                raise RuntimeError(
                    f"{name}: tracked overlay missing/corrupt before apply ({src_fp})"
                )
        repo_dir = target_root / rspec["rel_path"]
        if not (repo_dir / ".git").exists():
            if not clone_missing:
                raise FileNotFoundError(
                    f"Missing {repo_dir}; re-run with --clone-missing to clone {rspec['upstream_url']}."
                )
            if repo_dir.exists() or repo_dir.is_symlink():
                if not repo_dir.is_dir() or repo_dir.is_symlink():
                    raise RuntimeError(
                        f"{name}: clone target exists and is not an empty directory: {repo_dir}"
                    )
                if any(repo_dir.iterdir()):
                    raise RuntimeError(
                        f"{name}: clone target is a non-empty directory without .git: {repo_dir}"
                    )
            continue
        head = _run_git(repo_dir, ["rev-parse", "HEAD"]).stdout.strip()
        if head != rspec["base_commit"]:
            raise RuntimeError(
                f"{name}: HEAD {head} does not match pinned base_commit {rspec['base_commit']}"
            )
        if not reset_modified:
            staged = _git_list_paths(repo_dir, ["diff", "--cached", "--name-only", "-z"])
            if staged:
                raise RuntimeError(
                    f"{name}: dirty git index detected ({staged}); unstage or re-run with --reset-modified."
                )
            patched_files_pre: dict[str, str] = rspec.get("patched_files", {})
            dirty_tracked = set(_git_list_paths(repo_dir, ["diff", "--name-only", "-z"]))
            dirty_unrelated = sorted(dirty_tracked - set(patched_files_pre))
            if dirty_unrelated:
                raise RuntimeError(
                    f"{name}: unrelated modified tracked file(s) detected ({dirty_unrelated}); "
                    "revert or re-run with --reset-modified."
                )
            spec_prefixes_pre: tuple[str, ...] = EXTERNAL_SPECS.get(name, {}).get(
                "overlay_allow_prefixes", ()
            )
            if spec_prefixes_pre:
                stray_pre = sorted(
                    set(_discover_untracked_overlays(repo_dir, spec_prefixes_pre))
                    - set(rspec.get("overlay_files", {}))
                )
                if stray_pre:
                    raise RuntimeError(
                        f"{name}: unexported overlay file(s) detected ({stray_pre}); "
                        "remove or re-run with --reset-modified."
                    )
            already_patched_pre = (
                bool(patched_files_pre)
                and all(
                    (repo_dir / rel).is_file() and _sha256_file(repo_dir / rel) == sha
                    for rel, sha in patched_files_pre.items()
                )
            )
            if not already_patched_pre and patch_file.stat().st_size > 0:
                check_cp = _run_git(repo_dir, ["apply", "--check", str(patch_file)], check=False)
                if check_cp.returncode != 0:
                    raise RuntimeError(
                        f"{name}: git apply --check failed: {check_cp.stderr.strip()}"
                    )
            if not already_patched_pre and dirty_tracked:
                raise RuntimeError(
                    f"{name}: modified tracked file(s) detected ({sorted(dirty_tracked)}); "
                    "revert or re-run with --reset-modified."
                )

    for name, rspec in manifest.get("repos", {}).items():
        repo_dir = target_root / rspec["rel_path"]
        if not (repo_dir / ".git").exists():
            if not clone_missing:
                raise FileNotFoundError(
                    f"Missing {repo_dir}; re-run with --clone-missing to clone {rspec['upstream_url']}."
                )
            repo_dir.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["git", "clone", rspec["upstream_url"], str(repo_dir)],
                check=True,
                capture_output=True,
                text=True,
            )
            _run_git(repo_dir, ["checkout", rspec["base_commit"]])

        head = _run_git(repo_dir, ["rev-parse", "HEAD"]).stdout.strip()
        if head != rspec["base_commit"]:
            raise RuntimeError(
                f"{name}: HEAD {head} does not match pinned base_commit {rspec['base_commit']}"
            )

        spec_prefixes: tuple[str, ...] = EXTERNAL_SPECS.get(name, {}).get(
            "overlay_allow_prefixes", ()
        )
        expected_overlays = set(rspec.get("overlay_files", {}))
        if reset_modified:
            # Hard-reset tracked files AND git index to pinned base_commit, and remove
            # any stray unexported overlay files under allowed overlay prefixes.
            _run_git(repo_dir, ["reset", "--hard", rspec["base_commit"]])
            if spec_prefixes:
                for stray in _discover_untracked_overlays(repo_dir, spec_prefixes):
                    if stray not in expected_overlays:
                        stray_fp = repo_dir / stray
                        if stray_fp.is_file() or stray_fp.is_symlink():
                            stray_fp.unlink()
        else:
            staged = _git_list_paths(repo_dir, ["diff", "--cached", "--name-only", "-z"])
            if staged:
                raise RuntimeError(
                    f"{name}: dirty git index detected ({staged}); unstage or re-run with --reset-modified."
                )

        patched_files: dict[str, str] = rspec.get("patched_files", {})
        already_patched = bool(patched_files) and all(
            (repo_dir / rel).is_file() and _sha256_file(repo_dir / rel) == sha
            for rel, sha in patched_files.items()
        )
        patch_file = (patch_root / rspec["patch_file"]).resolve()
        patch_action = "already_applied"
        if not already_patched and patch_file.stat().st_size > 0:
            check_cp = _run_git(repo_dir, ["apply", "--check", str(patch_file)], check=False)
            if check_cp.returncode != 0:
                raise RuntimeError(
                    f"{name}: git apply --check failed: {check_cp.stderr.strip()}"
                )
            _run_git(repo_dir, ["apply", str(patch_file)])
            patch_action = "applied"

        copied_overlays = 0
        for rel, expected_sha in rspec.get("overlay_files", {}).items():
            src_fp = patch_root / rspec["overlay_dir"] / rel
            dst_fp = repo_dir / rel
            if not dst_fp.is_file() or _sha256_file(dst_fp) != expected_sha:
                dst_fp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_fp, dst_fp)
                copied_overlays += 1

        results[name] = {
            "patch_action": patch_action,
            "overlays_updated": copied_overlays,
        }

    verification = verify_external_tree(target_root=target_root, patch_root=patch_root)
    if not verification["all_ok"]:
        raise RuntimeError(f"Post-apply verification failed: {json.dumps(verification)}")
    return {"ok": True, "repos": results, "verification": verification}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export, apply, or verify reproducible patches for external/ repos."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_exp = sub.add_parser("export", help="Export patches + overlays from external/ into external_patches/.")
    p_exp.add_argument("--root", type=pathlib.Path, default=ROOT)
    p_exp.add_argument("--patch-root", type=pathlib.Path, default=PATCH_ROOT)

    p_app = sub.add_parser("apply", help="Idempotently apply tracked patches + overlays to external/.")
    p_app.add_argument("--root", type=pathlib.Path, default=ROOT)
    p_app.add_argument("--patch-root", type=pathlib.Path, default=PATCH_ROOT)
    p_app.add_argument("--clone-missing", action="store_true")
    p_app.add_argument("--reset-modified", action="store_true")

    p_ver = sub.add_parser("verify", help="Verify external/ matches tracked patches + overlays.")
    p_ver.add_argument("--root", type=pathlib.Path, default=ROOT)
    p_ver.add_argument("--patch-root", type=pathlib.Path, default=PATCH_ROOT)

    args = parser.parse_args(argv)
    if args.cmd == "export":
        out = export_external_patches(source_root=args.root, patch_root=args.patch_root)
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "apply":
        out = apply_external_patches(
            target_root=args.root,
            patch_root=args.patch_root,
            clone_missing=args.clone_missing,
            reset_modified=args.reset_modified,
        )
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "verify":
        out = verify_external_tree(target_root=args.root, patch_root=args.patch_root)
        print(json.dumps(out, indent=2))
        return 0 if out["all_ok"] else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
