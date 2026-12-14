#!/usr/bin/python3
"""The three thinksmart-configure-* commands read a single credential from stdin."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = Path("/etc/thinksmart-voice")
DROPIN = Path("/etc/systemd/system/thinksmart-voice.service.d")
SERVICE = "thinksmart-voice.service"


def atomic_write(path, content, mode=0o600):
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as target:
        try:
            os.fchown(target.fileno(), 0, 0)
            os.fchmod(target.fileno(), mode)
            target.write(content.encode("utf-8"))
            target.flush()
            os.fsync(target.fileno())
            os.replace(target.name, path)
        finally:
            Path(target.name).unlink(missing_ok=True)


def verify(key, url, action, timeout):
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(request, timeout=timeout):
            pass
    except urllib.error.HTTPError as error:
        raise ValueError(f"{action} failed (HTTP {error.code}); credential not changed") from None
    except OSError as error:
        raise ValueError(f"{action} request failed ({type(error).__name__}); credential not changed") from None


def credentials(kind, payload):
    key = str(payload.get("api_key", "")).strip()
    if any(c.isspace() for c in key):
        raise ValueError("invalid API key")
    if kind == "voice":
        workspace = str(payload.get("workspace_id", "")).strip()
        region = str(payload.get("region", "cn-beijing")).strip()
        if not 16 <= len(key) <= 512:
            raise ValueError("invalid API key")
        if not re.fullmatch(r"[A-Za-z0-9-]{3,128}", workspace):
            raise ValueError("invalid Workspace ID")
        if region != "cn-beijing":
            raise ValueError("only cn-beijing is supported by this configuration")
        return {"api_key": key, "workspace_id": workspace, "region": region}
    if kind == "chat":
        if not key.startswith("sk-or-"):
            raise ValueError("invalid OpenRouter API key")
        model = str(payload.get("model") or "google/gemini-3.8-flash").strip()
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", model):
            raise ValueError("invalid model name")
        base = "https://openrouter.ai/api/v1"
        verify(key, base + "/key", "OpenRouter authentication", 20)
        return {
            "provider": "openrouter", "provider_order": ["google-vertex/global"],
            "base_url": base, "model": model, "api_key": key,
            "max_tokens": 4096, "context_window": 1048576,
        }
    if kind == "expert":
        if not key.startswith("sk-"):
            raise ValueError("invalid OpenAI API key")
        model = "gpt-6.3-astra"
        base = "https://api.openai.com/v1"
        verify(key, base + "/models/" + model, "OpenAI model access", 30)
        return {
            "provider": "openai", "api": "openai-responses", "base_url": base, "model": model,
            "api_key": key, "reasoning_effort": "high", "max_tokens": 16384, "context_window": 1050000,
        }
    raise ValueError("expected voice, chat or expert")


def main(kind):
    if os.geteuid() != 0:
        raise ValueError("must run as root")
    raw = sys.stdin.buffer.read(16385)
    try:
        payload = json.loads(raw.decode("utf-8")) if len(raw) <= 16384 else None
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise ValueError("invalid credential payload")
    config = credentials(kind, payload)
    name = "aliyun" if kind == "voice" else kind
    path = ROOT / f"{name}.json"
    atomic_write(path, json.dumps(config, ensure_ascii=False, separators=(",", ":")))
    if kind != "voice":
        atomic_write(DROPIN / f"{kind}.conf",
                     "[Unit]\nWants=mihomo.service\nAfter=mihomo.service\n\n"
                     f"[Service]\nLoadCredential={path.name}:{path}\n", 0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    if kind == "voice":
        subprocess.run(["systemctl", "enable", SERVICE], check=True)
        subprocess.run(["systemctl", "restart", SERVICE], check=True)
        subprocess.run(["timeout", "20", "sh", "-c",
                        "until [ -S /run/thinksmart-voice/control.sock ]; do sleep 1; done"], check=True)
        subprocess.run(["systemctl", "is-active", "--quiet", SERVICE], check=True)
        print(f"阿里云百炼已配置：{config['region']} / {config['workspace_id']}")
    elif kind == "chat":
        print("Chat credential stored for " + config["model"])
    else:
        print("Difficult-task credential stored for " + config["model"] + " (high)")


if __name__ == "__main__":
    command = Path(sys.argv[0]).name.removeprefix("thinksmart-configure-")
    if command == "configure.py" and len(sys.argv) == 2:
        command = sys.argv[1]
    try:
        main(command)
    except ValueError as error:
        print(error, file=sys.stderr)
        sys.exit(2 if command == "voice" else 1)
