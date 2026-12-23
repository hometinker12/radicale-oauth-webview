"""scripts/init.sh creates secrets and data/ readable only by their owner."""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("sh") is None, reason="needs a POSIX shell"
)


def _setup(tmp_path, fake_chmod):
    """Copy init.sh into a scratch tree and shadow docker, sudo, chown (and chmod)."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "init.sh", tmp_path / "scripts" / "init.sh")
    for name in ("shared.env.example", "web.env.example"):
        shutil.copy(ROOT / name, tmp_path / name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "sudo.log"
    shims = {
        "docker": "exit 0",
        "chown": "exit 0",
        "sudo": f'echo "$*" >> "{log}"\nexec "$@"',
    }
    if fake_chmod:
        shims["chmod"] = "exit 0"
    for name, body in shims.items():
        shim = bin_dir / name
        shim.write_text("#!/bin/sh\n" + body + "\n")
        shim.chmod(0o755)
    return bin_dir


def _run(tmp_path, bin_dir, check=True):
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    old = os.umask(0o022)
    try:
        return subprocess.run(
            ["sh", str(tmp_path / "scripts" / "init.sh")],
            env=env, check=check, capture_output=True, text=True,
        )
    finally:
        os.umask(old)


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_files_and_data_are_private_from_creation(tmp_path):
    # chmod is disabled, so the modes come only from init.sh's umask.
    _run(tmp_path, _setup(tmp_path, fake_chmod=True))
    assert _mode(tmp_path / "shared.env") == 0o600
    assert _mode(tmp_path / "web.env") == 0o600
    for sub in ("data", "data/collections", "data/apppass"):
        assert _mode(tmp_path / sub) == 0o700


def test_existing_loose_modes_are_tightened(tmp_path):
    bin_dir = _setup(tmp_path, fake_chmod=False)
    (tmp_path / "shared.env").write_text("X=1\n")
    (tmp_path / "shared.env").chmod(0o644)
    for sub in ("data", "data/collections", "data/apppass"):
        (tmp_path / sub).mkdir(exist_ok=True)
        (tmp_path / sub).chmod(0o755)
    _run(tmp_path, bin_dir)
    assert _mode(tmp_path / "shared.env") == 0o600
    assert (tmp_path / "shared.env").read_text() == "X=1\n"
    for sub in ("data", "data/collections", "data/apppass"):
        assert _mode(tmp_path / sub) == 0o700


def test_chown_and_chmod_use_sudo_unless_root(tmp_path):
    _run(tmp_path, _setup(tmp_path, fake_chmod=False))
    log = tmp_path / "sudo.log"
    calls = log.read_text().splitlines() if log.exists() else []
    if os.getuid() == 0:
        assert calls == []
    else:
        assert any(c.startswith("chown ") for c in calls)
        assert "chmod 700 data data/collections data/apppass" in calls


@pytest.mark.parametrize("link", ["data", "data/collections", "data/apppass"])
def test_symlinked_data_is_refused(tmp_path, link):
    bin_dir = _setup(tmp_path, fake_chmod=False)
    target = tmp_path / "elsewhere"
    target.mkdir()
    target.chmod(0o755)
    path = tmp_path / link
    path.parent.mkdir(exist_ok=True)
    path.symlink_to(target)
    result = _run(tmp_path, bin_dir, check=False)
    assert result.returncode != 0
    assert f"{link} is a symlink" in result.stderr
    assert _mode(target) == 0o755


@pytest.mark.parametrize(
    "dotenv, shell, expected",
    [
        (None, None, "proxy"),
        (b"PROXY_NETWORK=edge\n", None, "edge"),
        (b"PROXY_NETWORK=edge\n", "web", "web"),
        (b"PROXY_NETWORK=edge\n", "", "proxy"),
        (b'PROXY_NETWORK="edge"\r\n', None, "edge"),
        (b"PROXY_NETWORK='edge'\n", None, "edge"),
        (b"PROXY_NETWORK=edge\r\n", None, "edge"),
        (b"PROXY_NETWORK= edge\n", None, "edge"),
        (b"  PROXY_NETWORK=edge  \n", None, "edge"),
        # Only a space starts a comment; after a tab, "#" is part of the value.
        (b"PROXY_NETWORK=edge\t# c\n", None, "edge\t# c"),
        (b"PROXY_NETWORK=edge # traefik\n", None, "edge"),
        (b'PROXY_NETWORK="edge" # traefik\n', None, "edge"),
        (b"PROXY_NETWORK=a\n#PROXY_NETWORK=c\nPROXY_NETWORK=b\n", None, "b"),
        (b"PROXY_NETWORK=a\nPROXY_NETWORK=\n", None, "proxy"),
        (b"# PROXY_NETWORK=edge\n", None, "proxy"),
        (b"PROXY_NETWORK=edge", None, "edge"),
        (b"PROXY_NETWORK=edge\nX=$(touch pwned)\n", None, "edge"),
        (b"PROXY_NETWORK=$(touch pwned)\n", None, "$(touch pwned)"),
    ],
)
def test_network_name_follows_compose(tmp_path, monkeypatch, dotenv, shell, expected):
    bin_dir = _setup(tmp_path, fake_chmod=False)
    log = tmp_path / "docker.log"
    (bin_dir / "docker").write_text(f'#!/bin/sh\necho "$*" >> "{log}"\n')
    monkeypatch.delenv("PROXY_NETWORK", raising=False)
    if shell is not None:
        monkeypatch.setenv("PROXY_NETWORK", shell)
    if dotenv is not None:
        (tmp_path / ".env").write_bytes(dotenv)
    assert _run(tmp_path, bin_dir).stderr == ""
    # Bytes: text mode would read a CR left in the name as a newline.
    assert log.read_bytes() == f"network inspect {expected}\n".encode()
    # .env is read, never run.
    assert not (tmp_path / "pwned").exists()
