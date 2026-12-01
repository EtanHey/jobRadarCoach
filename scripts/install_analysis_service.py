#!/usr/bin/env python3
"""Install the analysis wheel and prepare, but do not load, its LaunchAgent."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import parse_qsl, urlsplit
import venv
from xml.parsers.expat import ExpatError

try:
    from .analysis_codex_preflight import PINNED_CODEX_VERSION, check_pin, owned_codex_path
except ImportError:  # Direct invocation by the private operator tool.
    from analysis_codex_preflight import PINNED_CODEX_VERSION, check_pin, owned_codex_path


LABEL = "com.jobradarcoach.local-analysis"
FULL_COMMIT = re.compile(r"[0-9a-f]{40}")
WHEEL_NAME = re.compile(r"jobradarcoach_analysis-0\.1\.0-py3-none-any\.whl")


def _absolute(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("must be an absolute path")
    return path.resolve(strict=False)


def _existing_file(value: str) -> Path:
    path = _absolute(value)
    if not path.is_file():
        raise argparse.ArgumentTypeError("must name an existing file")
    return path.resolve()


def _stable_credential_helper(value: str) -> Path:
    path = Path(os.path.abspath(Path(value).expanduser()))
    if (
        path.resolve() != path
        or path.is_symlink()
        or not path.is_file()
        or not os.access(path, os.X_OK)
    ):
        raise argparse.ArgumentTypeError(
            "must name an existing, executable, non-symlink file"
        )
    if path.parent.stat().st_mode & 0o777 != 0o700:
        raise argparse.ArgumentTypeError("credential helper directory must have mode 0700")
    if path.stat().st_mode & 0o777 != 0o755:
        raise argparse.ArgumentTypeError("credential helper must have mode 0755")
    return path


def _commit(value: str) -> str:
    if not FULL_COMMIT.fullmatch(value):
        raise argparse.ArgumentTypeError("must be a full lowercase Git commit SHA")
    return value


def _origin(value: str) -> str:
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as error:
        raise argparse.ArgumentTypeError("must contain a valid HTTPS port") from error
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise argparse.ArgumentTypeError("must be an HTTPS origin without a path")
    return value.rstrip("/")


def _passwordless_database_url(path: Path) -> str:
    if path.stat().st_mode & 0o077:
        raise ValueError("database URL file must be accessible only to its owner")
    value = path.read_text(encoding="utf-8").strip()
    if not value or "\n" in value or "\r" in value:
        raise ValueError("database URL file must contain exactly one URI")
    parsed = urlsplit(value)
    query_keys = {key.casefold() for key, _ in parse_qsl(parsed.query, keep_blank_values=True)}
    if (
        parsed.scheme not in ("postgres", "postgresql")
        or not parsed.hostname
        or parsed.password is not None
        or parsed.fragment
        or query_keys & {"password", "sslpassword"}
    ):
        raise ValueError("database URL must be a passwordless PostgreSQL URI")
    return value


def _write(path: Path, content: bytes, mode: int) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(content)
        temporary.chmod(mode)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _owned_codex(source: Path, state_dir: Path) -> Path:
    """Publish a verified complete release once, outside updater-managed releases."""
    binary = owned_codex_path(state_dir)
    expected = 'codex-cli ' + PINNED_CODEX_VERSION
    inventory = Path.home() / '.codex/packages/standalone'
    if binary.resolve() != binary:
        raise RuntimeError('owned Codex must not use symlinks')
    if binary.parent.parent.exists():
        check_pin(binary, expected, inventory)
        return binary
    check_pin(source, expected, inventory)
    if source.name != 'codex' or source.parent.name != 'bin':
        raise RuntimeError('Codex source must name a reviewed release bin/codex')
    release = source.parent.parent
    if binary.is_relative_to(release):
        raise RuntimeError('owned Codex must be outside the source release')
    binary.parents[2].mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix='.codex-stage-', dir=binary.parents[2]) as scratch:
        staged = Path(scratch) / 'release'
        # Dereference internal release links: no dependency on the updater remains.
        shutil.copytree(release, staged, symlinks=False)
        check_pin(staged / 'bin/codex', expected, inventory)
        staged.rename(binary.parent.parent)
    return binary


def _job_app_program(raw: bytes, home: Path) -> bytes:
    """Optionally name this job through Golems; keep the exact render on failure."""
    helper = Path(os.environ.get("GOLEMS_ROOT", str(home / "Gits/golems"))) / "launchd/job-app-program.mjs"
    try:
        if not helper.is_file():
            raise OSError("Golems helper unavailable")
        with tempfile.TemporaryDirectory(prefix=".job-app-render-", dir=home) as scratch:
            candidate = Path(scratch) / "candidate.plist"
            candidate.touch(mode=0o600)
            candidate.write_bytes(raw)
            subprocess.run(
                [os.environ.get("NODE_BIN", "node"), str(helper), str(candidate), "--owner", "jobRadarCoach"],
                env={**os.environ, "HOME": str(home)},
                check=True, capture_output=True, timeout=120,
            )
            patched = candidate.read_bytes()
            original, result = plistlib.loads(raw), plistlib.loads(patched)
            launcher = result["ProgramArguments"][0]
            if not isinstance(launcher, str) or not launcher.endswith(".app/Contents/MacOS/JobLauncher"):
                raise ValueError("Golems did not emit an app launcher")
            expected = plistlib.loads(raw)
            expected["ProgramArguments"][0] = launcher
            expected["AssociatedBundleIdentifiers"] = list(
                dict.fromkeys([*original.get("AssociatedBundleIdentifiers", []), f"{LABEL}.app"])
            )
            if result != expected:
                raise ValueError("unexpected Golems plist patch")
            return patched
    except (OSError, ValueError, KeyError, IndexError, TypeError, ExpatError, subprocess.SubprocessError):
        print(f"WARNING: {LABEL}: job app unavailable; keeping original plist", file=sys.stderr)
        return raw


def install(args: argparse.Namespace) -> None:
    database_url = _passwordless_database_url(args.database_url_file)
    if not WHEEL_NAME.fullmatch(args.wheel.name):
        raise ValueError("wheel must be the reviewed jobradarcoach-analysis 0.1.0 artifact")
    manifest_path = args.state_dir / "service-manifest.json"
    plist_path = args.launch_agents_dir / f"{LABEL}.plist"
    python = args.venv / "bin/python"
    supervisor = args.venv / "bin/jrc-analysis-supervisor"
    worker = args.venv / "bin/jrc-analysis-worker"
    logs_dir = args.state_dir / "logs"
    helper = {
        "source_path": str(args.credential_helper_source),
        "source_sha256": _sha256(args.credential_helper_source),
        "binary_path": str(args.credential_helper),
        "binary_sha256": _sha256(args.credential_helper),
        "replacement_policy": "explicit-reprovision-required",
    }
    if manifest_path.exists():
        previous = json.loads(manifest_path.read_text(encoding="utf-8")).get(
            "credential_helper"
        )
        identity_fields = (
            "source_sha256",
            "binary_path",
            "binary_sha256",
            "replacement_policy",
        )
        if not isinstance(previous, dict) or any(
            previous.get(field) != helper[field] for field in identity_fields
        ):
            raise RuntimeError(
                "credential helper identity changed; preserve it or explicitly reprovision"
            )
    with args.plist_template.open("rb") as source:
        job = plistlib.load(source)
    if not isinstance(job, dict) or job.get("Label") != LABEL:
        raise ValueError("plist template does not describe the production service")
    job["Label"] = LABEL
    job["ProgramArguments"] = [str(supervisor)]
    job.pop("WorkingDirectory", None)
    preserved = {key: value for key, value in job.get('EnvironmentVariables', {}).items()
                 if key in ('ANALYSIS_MAX_POSTING_AGE_DAYS', 'JRC_LOCAL_ANALYSIS_HEALTH_PYTHON',
                            'JRC_LOCAL_ANALYSIS_HEALTH_ALERT_PATH')}
    job["EnvironmentVariables"] = {
        "DATABASE_URL": database_url,
        "JRC_LOCAL_ANALYSIS_STATE_DIR": str(args.state_dir),
        "JRC_LOCAL_ANALYSIS_PYTHON": str(python),
        "JRC_LOCAL_ANALYSIS_CREDENTIAL_HELPER": str(args.credential_helper),
        "JRC_LOCAL_ANALYSIS_CREDENTIAL_TIMEOUT_SECONDS": "60",
        "JRC_LOCAL_ANALYSIS_RUN_TIMEOUT_SECONDS": "1620",
        "CODEX": str(args.codex),
    }
    for key, value in preserved.items():
        if not isinstance(value, str):
            raise ValueError(f'{key} must be a plist string')
        job['EnvironmentVariables'][key] = value
    job["StandardOutPath"] = str(logs_dir / "launchd.stdout.log")
    job["StandardErrorPath"] = str(logs_dir / "launchd.stderr.log")

    manifest = json.loads(args.manifest_template.read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or manifest.get("service_id") != LABEL
        or not isinstance(manifest.get("launchd"), dict)
        or manifest.get("launchd", {}).get("label") != LABEL
        or not isinstance(manifest.get("distribution"), dict)
        or not isinstance(manifest.get("paths"), dict)
    ):
        raise ValueError("manifest template does not describe the production service")
    manifest.update(
        {
            "dashboard_origin": args.dashboard_origin,
            "owner_os_user": getpass.getuser(),
            "source_commit": args.source_commit,
        }
    )
    manifest["distribution"]["venv_path"] = str(args.venv)
    manifest["distribution"]["wheel_sha256"] = _sha256(args.wheel)
    manifest["launchd"]["plist_path"] = str(plist_path)
    manifest["paths"].update(
        {
            "state_dir": str(args.state_dir),
            "database_url_reference": str(args.database_url_file),
            "maintenance_marker": str(args.state_dir / "maintenance.json"),
        }
    )
    manifest["credential_helper"] = helper
    codex = _owned_codex(args.codex, args.state_dir)
    job['EnvironmentVariables']['CODEX'] = str(codex)
    plist_content = plistlib.dumps(job, sort_keys=False)
    manifest['codex'] = {'version': PINNED_CODEX_VERSION, 'binary_path': str(codex),
                         'binary_sha256': _sha256(codex), 'update_policy': 'reviewed-copy-only'}
    manifest_content = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode()

    args.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    args.state_dir.chmod(0o700)
    logs_dir.mkdir(exist_ok=True, mode=0o700)
    logs_dir.chmod(0o700)
    args.launch_agents_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not python.is_file():
        venv.EnvBuilder(with_pip=True).create(args.venv)
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    run_options = {"check": True, "cwd": args.state_dir, "env": environment}
    subprocess.run(
        [python, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
         "--force-reinstall", args.wheel],
        **run_options,
    )
    subprocess.run([python, "-m", "pip", "check"], **run_options)
    if not supervisor.is_file() or not os.access(supervisor, os.X_OK):
        raise RuntimeError("installed wheel did not provide jrc-analysis-supervisor")
    if not worker.is_file() or not os.access(worker, os.X_OK):
        raise RuntimeError("installed wheel did not provide jrc-analysis-worker")
    subprocess.run([worker, "--help"], stdout=subprocess.DEVNULL, **run_options)
    plist_content = _job_app_program(plist_content, Path.home())
    _write(plist_path, plist_content, 0o600)
    _write(manifest_path, manifest_content, 0o600)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True, type=_existing_file)
    parser.add_argument("--venv", required=True, type=_absolute)
    parser.add_argument("--database-url-file", required=True, type=_existing_file)
    parser.add_argument("--codex", required=True, type=_absolute)
    parser.add_argument("--credential-helper-source", required=True, type=_existing_file)
    parser.add_argument(
        "--credential-helper", required=True, type=_stable_credential_helper
    )
    parser.add_argument("--dashboard-origin", required=True, type=_origin)
    parser.add_argument("--source-commit", required=True, type=_commit)
    parser.add_argument("--plist-template", required=True, type=_existing_file)
    parser.add_argument("--manifest-template", required=True, type=_existing_file)
    parser.add_argument("--state-dir", required=True, type=_absolute)
    parser.add_argument("--launch-agents-dir", required=True, type=_absolute)
    args = parser.parse_args(argv)
    install(args)
    print(f"Prepared {LABEL}; launchd was not loaded or stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
