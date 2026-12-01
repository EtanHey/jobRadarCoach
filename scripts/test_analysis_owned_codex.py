"""Real-file regressions for a pin outside the standalone updater's custody."""
import shutil
import sys

import pytest

from scripts import install_analysis_service as installer


def release(tmp_path, version="0.172.0"):
    root = tmp_path / "standalone/releases/0.172.0-aarch64-apple-darwin"
    (root / "bin").mkdir(parents=True)
    binary = root / "bin/codex"
    binary.write_text(f'#!{sys.executable}\nprint("codex-cli {version}")\n')
    binary.chmod(0o755)
    (root / "bin/codex-exec-server").write_text("synthetic companion")
    return binary


def test_owned_release_survives_updater_pruning_and_reuses_copy(tmp_path):
    source = release(tmp_path)
    state = tmp_path / "state"
    owned = installer._owned_codex(source, state)
    assert owned == state / "codex/0.172.0/bin/codex"
    assert not owned.is_symlink()
    assert (owned.parent / "codex-exec-server").read_text() == "synthetic companion"
    inode = owned.stat().st_ino
    shutil.rmtree(source.parents[1])
    assert installer._owned_codex(source, state) == owned
    assert owned.stat().st_ino == inode


def test_wrong_release_never_publishes_owned_pin(tmp_path):
    source = release(tmp_path, "0.171.0")
    with pytest.raises(RuntimeError, match="does not match"):
        installer._owned_codex(source, tmp_path / "state")
    assert not (tmp_path / "state/codex/0.172.0").exists()


def test_invalid_existing_owned_copy_is_not_replaced(tmp_path):
    source = release(tmp_path)
    owned = installer._owned_codex(source, tmp_path / "state")
    owned.write_text("broken reviewed artifact")
    with pytest.raises(RuntimeError):
        installer._owned_codex(source, tmp_path / "state")
    assert owned.read_text() == "broken reviewed artifact"


def test_first_install_cannot_follow_owned_directory_symlink(tmp_path):
    source = release(tmp_path)
    state = tmp_path / 'state'
    state.mkdir()
    updater = tmp_path / 'updater-managed'
    updater.mkdir()
    (state / 'codex').symlink_to(updater, target_is_directory=True)
    with pytest.raises(RuntimeError, match='must not use symlinks'):
        installer._owned_codex(source, state)
    assert list(updater.iterdir()) == []
