from pathlib import Path
import sys

from trading_mcp import release


def test_package_match(tmp_path, monkeypatch):
    profile = tmp_path / "system"
    profile.touch()
    monkeypatch.setattr(Path, "readlink", lambda self: Path("system-1-link"))
    unit = tmp_path / "system-1-link/etc/systemd/system/trading-mcp.service"
    unit.parent.mkdir(parents=True)
    wrapper = tmp_path / "bin/trading-mcp"
    wrapper.parent.mkdir()
    wrapper.write_text(f'export PYTHONPATH="source:deps"\nexec {sys.executable} -m trading_mcp.server')
    unit.write_text(f"ExecStart={wrapper.as_posix()} --config conf")
    assert release.activation(profile, "source", "deps").endswith("+00:00")
    assert release.activation(profile, "other", "deps") is None
    assert release.activation(profile, "source", "other") is None
