"""Supervise one loopback llama.cpp service for planning, generation and repairs."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

from model_flow import ROOT, OutputLimitError


def checkpoint_path():
    name = "qwen2.5-coder-7b-instruct-q4_k_m.gguf"
    if os.getenv("QWEN_GGUF"):
        return Path(os.environ["QWEN_GGUF"])
    for root in [Path(os.getenv("LOCALAPPDATA", ".")), Path.home() / "AppData/Local"]:
        path = root / "TKLLS/models" / name
        if path.is_file():
            return path
    return None


@contextmanager
def serve(checkpoint, layers, folder, adapter=None):
    exe = server_path()
    if not Path(exe).is_file() or not checkpoint or not checkpoint.is_file():
        raise ValueError("Cần llama-server (LLAMA_SERVER) và checkpoint Qwen GGUF (QWEN_GGUF).")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    client = build_opener(ProxyHandler({}))
    args = [str(exe), "-m", str(checkpoint), "--host", "127.0.0.1", "--port", str(port),
            "-ngl", str(layers), "-c", "8192", "-np", "1", "--no-webui", "--no-warmup",
            "--alias", "tklls-qwen"]
    adapter = adapter or os.getenv("TKLLS_RTL_LORA")
    if adapter:
        if not Path(adapter).is_file():
            raise ValueError(f"Không tìm thấy adapter: {adapter}")
        args += ["--lora", str(adapter), "--lora-init-without-apply"]
    with (folder / "llama-server.log").open("wb") as log:
        proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError("llama-server đã thoát. Xem llama-server.log.")
                try:
                    with client.open(base + "/health", timeout=2) as reply:
                        if json.load(reply).get("status") == "ok":
                            break
                except OSError:
                    pass
                time.sleep(.5)
            else:
                raise RuntimeError("Qwen chưa sẵn sàng sau 180 giây. Xem llama-server.log.")

            def generate(prompt, instructions, json_output=False, adapter_scale=1.0, temperature=0.0):
                payload = {"model": "tklls-qwen", "messages": [
                    {"role": "system", "content": instructions}, {"role": "user", "content": prompt}],
                    "temperature": float(temperature), "max_tokens": 1400 if json_output else 3072}
                if temperature > 0:
                    payload["repeat_penalty"] = 1.08
                if json_output:
                    payload["response_format"] = {"type": "json_object"}
                if adapter:
                    payload["lora"] = [{"id": 0, "scale": 0.0 if json_output else adapter_scale}]
                req = Request(base + "/v1/chat/completions", json.dumps(payload).encode(),
                              {"Content-Type": "application/json"})
                try:
                    with client.open(req, timeout=420) as reply:
                        data = json.load(reply)
                except HTTPError as e:
                    raise ValueError(f"Qwen HTTP {e.code}: {e.read(800).decode(errors='replace')}") from e
                choice = data["choices"][0]
                if choice.get("finish_reason") == "length":
                    raise OutputLimitError("Qwen đã đạt giới hạn token. Hãy chia nhỏ đặc tả.")
                return choice["message"]["content"], data.get("usage", {})
            yield generate
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def server_path():
    return Path(os.getenv("LLAMA_SERVER") or shutil.which("llama-server") or
                ROOT.parent / ".eda-tools/llama/llama-server.exe")
