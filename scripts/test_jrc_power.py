"""Portable entry-point checks; the live launchd cycle is a separate proof."""

from pathlib import Path
import os
import subprocess

import pytest

SCRIPT = Path(__file__).with_name("jrc-power")


def test_power_help_and_bash_syntax() -> None:
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    result = subprocess.run([str(SCRIPT), "--help"], check=True, capture_output=True, text=True)
    assert "status | off" in result.stdout
    assert "--mac-only" in result.stdout


@pytest.mark.parametrize("raw,state", [("true", "disabled"), ("disabled", "disabled"),
                                       ("false", "enabled"), ("enabled", "enabled")])
def test_launchd_status_formats(tmp_path: Path, raw: str, state: str) -> None:
    launchctl = tmp_path / "launchctl"
    launchctl.write_text(
        '#!/bin/bash\nif [[ $1 == print-disabled ]]; then\n'
        f'  echo \'"com.jobradarcoach.power-test" => {raw}\'\n'
        'else exit 1; fi\n'
    )
    launchctl.chmod(0o755)
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/bash\nexit 1\n")
    gh.chmod(0o755)
    result = subprocess.run(
        [str(SCRIPT), "status"], capture_output=True, text=True, check=False,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
             "JRC_POWER_LABEL": "com.jobradarcoach.power-test"},
    )
    assert f": {state}; not loaded" in result.stdout
    assert result.returncode == 1  # Unauthenticated GitHub must remain visible.
