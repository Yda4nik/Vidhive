"""Deploy or tear down a Vidhive agent on a remote Linux host over SSH.

The coordinator connects with a one-time SSH key (never stored), pipes one of the
``deploy/agent-*.sh`` scripts to the host with the configuration in the
environment, and streams the output back line by line. Every configuration value
is shell-quoted before it reaches the remote shell.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import asyncssh

OnLine = Callable[[str], None]


def _deploy_dir() -> Path:
    candidates = [
        os.environ.get("VIDHIVE_DEPLOY_DIR"),
        "/srv/deploy",
        str(Path(__file__).resolve().parents[3] / "deploy"),
    ]
    for cand in candidates:
        if cand and (Path(cand) / "agent-bootstrap.sh").exists():
            return Path(cand)
    return Path(__file__).resolve().parents[3] / "deploy"


def read_script(name: str) -> str:
    return (_deploy_dir() / name).read_text(encoding="utf-8")


@dataclass
class DeployParams:
    ssh_host: str
    ssh_port: int
    ssh_user: str
    ssh_key: str = ""  # PEM private key text — used once, never stored
    ssh_password: str = ""  # SSH password (VPS case) — used once, never stored
    env: dict[str, str] = field(default_factory=dict)  # VIDHIVE_* + INSTALL_DIR/etc.
    # SSH host key check: if set, the server must present exactly this fingerprint
    # ("SHA256:…"), else nothing is run. The fingerprint actually seen is left in seen_fingerprint.
    expected_fingerprint: str = ""
    seen_fingerprint: str = ""


def _host_fingerprint(conn) -> str:
    """'SHA256:…' of the key the server presented ('' if the library cannot tell)."""
    try:
        return conn.get_server_host_key().get_fingerprint()
    except Exception:  # noqa: BLE001
        return ""


def build_env_prefix(env: dict[str, str]) -> str:
    """`KEY=quoted KEY2=quoted …` — values shell-quoted so nothing can inject."""
    return " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env.items())


async def run_script(params: DeployParams, script_text: str, on_line: OnLine) -> int:
    prefix = build_env_prefix(params.env)
    command = f"{prefix} bash -s" if prefix else "bash -s"
    connect_kwargs: dict = {
        "port": params.ssh_port,
        "username": params.ssh_user,
        "known_hosts": None,  # first contact with a fresh host (trusted lab network)
    }
    if params.ssh_password:
        connect_kwargs["password"] = params.ssh_password
    else:
        connect_kwargs["client_keys"] = [asyncssh.import_private_key(params.ssh_key)]
    async with asyncssh.connect(params.ssh_host, **connect_kwargs) as conn:
        fp = _host_fingerprint(conn)
        params.seen_fingerprint = fp
        if fp:
            on_line(f"Отпечаток SSH-ключа сервера: {fp}")
        if params.expected_fingerprint and fp != params.expected_fingerprint:
            on_line("ОШИБКА: отпечаток ключа сервера не совпадает с ожидаемым. Подключение остановлено: "
                    "возможна подмена сервера. Ничего не выполнено.")
            return 255
        proc = await conn.create_process(command, stdin=asyncssh.PIPE, stderr=asyncssh.STDOUT)
        proc.stdin.write(script_text)
        proc.stdin.write_eof()
        async for line in proc.stdout:
            on_line(line.rstrip("\n"))
        result = await proc.wait()
        return result.exit_status or 0


def playbook_path(name: str) -> Path:
    return _deploy_dir() / "ansible" / name


async def _verify_host_fingerprint(params: DeployParams, on_line: OnLine) -> bool:
    """Connect briefly to capture/verify the SSH host key fingerprint (TOFU)."""
    connect_kwargs: dict = {
        "port": params.ssh_port,
        "username": params.ssh_user,
        "known_hosts": None,
        "connect_timeout": 15,
    }
    if params.ssh_password:
        connect_kwargs["password"] = params.ssh_password
    else:
        connect_kwargs["client_keys"] = [asyncssh.import_private_key(params.ssh_key)]
    async with asyncssh.connect(params.ssh_host, **connect_kwargs) as conn:
        fp = _host_fingerprint(conn)
        params.seen_fingerprint = fp
        if fp:
            on_line(f"Отпечаток SSH-ключа сервера: {fp}")
        if params.expected_fingerprint and fp != params.expected_fingerprint:
            on_line("ОШИБКА: отпечаток ключа сервера не совпадает с ожидаемым. Подключение остановлено: "
                    "возможна подмена сервера. Ничего не выполнено.")
            return False
    return True


async def run_playbook(params: DeployParams, playbook_name: str, on_line: OnLine) -> int:
    """Run an Ansible playbook against the target host and stream its output."""
    if not await _verify_host_fingerprint(params, on_line):
        return 255

    pb = playbook_path(playbook_name)
    if not pb.exists():
        on_line(f"ОШИБКА: playbook не найден: {pb}")
        return 1

    with tempfile.TemporaryDirectory(prefix="vidhive-ans-") as tmp:
        tmp_dir = Path(tmp)
        inv_path = tmp_dir / "inventory.ini"
        vars_path = tmp_dir / "vars.json"

        host_parts = [
            "vidhive_target",
            f"ansible_host={params.ssh_host}",
            f"ansible_port={params.ssh_port}",
            f"ansible_user={params.ssh_user}",
        ]
        if params.ssh_password:
            host_parts.append(f"ansible_password={params.ssh_password}")
        else:
            key_path = tmp_dir / "id_key"
            key_text = params.ssh_key.rstrip("\n") + "\n"
            key_path.write_text(key_text, encoding="utf-8")
            os.chmod(key_path, 0o600)
            host_parts.append(f"ansible_ssh_private_key_file={key_path}")

        inv_path.write_text(" ".join(host_parts) + "\n", encoding="utf-8")
        vars_path.write_text(json.dumps({"env": params.env}), encoding="utf-8")

        env = os.environ.copy()
        env["ANSIBLE_HOST_KEY_CHECKING"] = "False"
        env["ANSIBLE_FORCE_COLOR"] = "0"
        env["PYTHONUNBUFFERED"] = "1"

        on_line(f">>> Запуск Ansible ({pb.name}) для {params.ssh_user}@{params.ssh_host}:{params.ssh_port}...")
        proc = await asyncio.create_subprocess_exec(
            "ansible-playbook",
            "-i", str(inv_path),
            str(pb),
            "-e", f"@{vars_path}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        assert proc.stdout is not None
        async for raw in proc.stdout:
            on_line(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        return await proc.wait()


async def deploy(params: DeployParams, on_line: OnLine) -> int:
    return await run_playbook(params, "agent-deploy.yml", on_line)


async def teardown(params: DeployParams, on_line: OnLine) -> int:
    return await run_playbook(params, "agent-teardown.yml", on_line)
