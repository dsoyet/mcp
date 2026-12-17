"""Release identity of the loaded MCP archive and its selected Nix package."""
from datetime import datetime, timezone
from pathlib import Path
import re
import sys

REVISION = "$Format:%H$"


def activation(profile, source, deps):
    link = profile.readlink()
    match = re.fullmatch(r"system-([0-9]+)-link", link.name)
    if not match:
        return None
    unit = Path("etc/systemd/system/trading-mcp.service")
    text = (profile.parent / link.name / unit).read_text()
    command = next((line for line in text.splitlines() if line.startswith("ExecStart=")), "")
    wrapper = command.partition("=")[2].partition(" ")[0]
    if not wrapper.endswith("/bin/trading-mcp"):
        return None
    script = Path(wrapper).read_text()
    if (f'export PYTHONPATH="{source}:{deps}"' not in script
            or f"exec {sys.executable} " not in script):
        return None
    stamp = profile.lstat().st_mtime
    for n in range(int(match[1]) - 1, 0, -1):
        previous = profile.parent / f"system-{n}-link"
        if not previous.is_symlink() or not previous.exists():
            return None
        if not (previous / unit).exists() or (previous / unit).read_text() != text:
            break
        stamp = previous.lstat().st_mtime
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def runtime_release():
    commit = REVISION if re.fullmatch("[0-9a-f]{40}", REVISION) else None
    environment = deployed = None
    try:
        source = Path(__file__).resolve().parents[1]
        deps = next((Path(p) for p in sys.path if p.startswith("/nix/store/")
                     and "-locked-dependencies/" in p and p.endswith("/site-packages")), None)
        if source.parent == Path("/nix/store") and deps:
            environment = f"python-{sys.version.split()[0]}/{deps.parts[3]}"
            deployed = activation(Path("/nix/var/nix/profiles/system"), source, deps)
    except (OSError, ValueError, OverflowError):
        pass
    return {"mcp_source_commit": commit, "mcp_environment_version": environment,
            "mcp_deployed_at": deployed}
