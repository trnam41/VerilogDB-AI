"""Dual-Mode BPMN Worker & Pipeline Engine (Camunda 8 Zeebe + Embedded BPMN) powered by 14B Spec2RTL."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

try:
    from pyzeebe import ZeebeWorker, create_insecure_channel

    HAS_PYZEEBE = True
except ImportError:
    ZeebeWorker = None  # type: ignore
    create_insecure_channel = None  # type: ignore
    HAS_PYZEEBE = False

CAMUNDA_WEB_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(CAMUNDA_WEB_DIR, ".."))
AGENT_DIR = os.path.join(PROJECT_ROOT, "agent")

for _p in (PROJECT_ROOT, AGENT_DIR, CAMUNDA_WEB_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from diagram_gen import generate_logic_svg, generate_mermaid_block, generate_mermaid_fsm
from eda_env import setup_eda_path
from job_store import get_job, update_job
from vcd_parser import find_vcd_path, parse_vcd

from design import INSTRUCTION, plan_design, write_json
from design_contract import (
    record_sync_reset,
    render_smoke_testbench,
    render_testbench,
    validate_contract,
)
from flywheel import record_verified_run
from local_api import (
    OutputLimitError,
    checkpoint_path,
    default_adapter_for,
    is_large_model,
    parallel_width,
    server_path,
)
from model_flow import (
    export_quartus,
    extract_rtl,
    make_prompt,
    race_candidates,
    race_variants,
    reflection_diagnostic,
    repair_prompt as build_repair_prompt,
    retrieve,
    simulate,
    vote_second_reference,
)
from port_auditor import PortAuditor
from python_ref_oracle import is_model_written, render_handshake_testbench, second_reference, votes_needed
from spec_analyzer import SpecAnalyzer, remove_vietnamese_accents
from synthesis_profiler import SynthesisProfiler
from verilog_linter import VerilogLinter


DEFAULT_REMOTE_URL = os.getenv("TKLLS_REMOTE_URL", "").strip() or "http://127.0.0.1:18080"
DEFAULT_USER_AGENT = "Spec2RTL-Web/1.0"

CLOUD_PROVIDERS: Dict[str, Dict[str, Any]] = {
    "gemini": {
        "label": "Google Gemini (Free Tier)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_model": "gemini-3.5-flash-lite",
        "env_keys": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    },
    "groq": {
        "label": "Groq (Free Tier)",
        "base_url": "https://api.groq.com/openai/v1",
        "default_model": "llama-3.3-70b-versatile",
        "env_keys": ("GROQ_API_KEY",),
    },
    "openrouter": {
        "label": "OpenRouter (Free / Multi-Model)",
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "qwen/qwen-2.5-coder-32b-instruct:free",
        "env_keys": ("OPENROUTER_API_KEY",),
    },
    "deepseek": {
        "label": "DeepSeek API",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "env_keys": ("DEEPSEEK_API_KEY",),
    },
    "openai": {
        "label": "OpenAI API",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "env_keys": ("OPENAI_API_KEY",),
    },
    "custom": {
        "label": "Custom OpenAI-Compatible API",
        "base_url": "",
        "default_model": "gpt-4o-mini",
        "env_keys": ("LLM_API_KEY", "OPENAI_API_KEY"),
    },
}


def _normalize_openai_endpoint(base_url: str, suffix: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    suf = "/" + (suffix or "").lstrip("/")
    if not base:
        return suf
    if suf.startswith("/v1/") and (
        base.endswith("/v1") or base.endswith("/openai") or base.endswith("/v1beta")
    ):
        suf = suf[3:]
    return base + suf


def _infer_provider_from_url(base_url: str) -> str:
    low = (base_url or "").lower()
    if "generativelanguage.googleapis.com" in low:
        return "gemini"
    if "api.groq.com" in low:
        return "groq"
    if "openrouter.ai" in low:
        return "openrouter"
    if "api.deepseek.com" in low:
        return "deepseek"
    if "api.openai.com" in low:
        return "openai"
    return "custom" if low else ""


def get_cloud_api_status() -> Dict[str, Any]:
    """Inspect server environment variables for configured cloud API providers without leaking keys."""
    for provider in ("gemini", "groq", "openrouter", "deepseek", "openai", "custom"):
        spec = CLOUD_PROVIDERS[provider]
        for env_name in spec["env_keys"]:
            if os.getenv(env_name, "").strip():
                env_base = (os.getenv("LLM_BASE_URL", "") or os.getenv("OPENAI_BASE_URL", "")).strip()
                env_model = (os.getenv("LLM_MODEL", "") or os.getenv("OPENAI_MODEL", "")).strip()
                base_url = env_base if (provider == "custom" or env_base) else spec["base_url"]
                model = env_model or spec["default_model"]
                if not base_url:
                    base_url = CLOUD_PROVIDERS["openai"]["base_url"]
                return {
                    "configured": True,
                    "provider": provider,
                    "model": model,
                    "base_url": base_url.rstrip("/"),
                }
    return {"configured": False, "provider": "", "model": "", "base_url": ""}


def _get_runs_root() -> Path:
    override = os.environ.get("CAMUNDA_RUNS_DIR", "").strip()
    root = Path(override) if override else (Path(PROJECT_ROOT) / "model_runs")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _read_text(path: str | Path) -> str:
    if path and os.path.exists(str(path)):
        with open(str(path), "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    return ""


def _read_json(path: str | Path) -> Optional[Dict[str, Any]]:
    if path and os.path.exists(str(path)):
        try:
            with open(str(path), "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None
    return None


def _is_repair_prompt(prompt: str) -> bool:
    low_p = (prompt or "").lower()
    return (
        ("SPEC2RTL_FAIL" in prompt)
        or ("Repair this RTL:" in prompt)
        or ("Previous attempt failed with:" in prompt)
        or ("sửa lỗi" in low_p)
        or ("lỗi mô phỏng" in low_p)
    )


def _remote_token(url: str, api_key: str = "") -> str:
    """Server-side tokens only go to the configured server, never to a URL a web visitor typed in."""
    if api_key.strip():
        return api_key.strip()
    configured = os.getenv("TKLLS_REMOTE_URL", "").strip().rstrip("/")
    if not configured or url != configured:
        return ""
    return (os.getenv("TKLLS_REMOTE_API_KEY", "") or os.getenv("HF_TOKEN", "")).strip()


def probe_remote_vllm(
    remote_url: str = "", timeout: float = 1.2, api_key: str = ""
) -> Dict[str, Any]:
    """Check whether a remote vLLM / Lab GPU / HF Endpoint OpenAI-compatible server is reachable."""
    url = (remote_url or os.getenv("TKLLS_REMOTE_URL", "") or DEFAULT_REMOTE_URL).strip().rstrip("/")
    if not url:
        return {"ok": False, "url": "", "models": [], "error": "Chưa cấu hình URL server GPU."}
    token = _remote_token(url, api_key)
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    opener = build_opener(ProxyHandler({}))
    models: List[str] = []
    models_url = _normalize_openai_endpoint(url, "/v1/models")
    try:
        with opener.open(Request(models_url, headers=headers), timeout=timeout) as resp:
            data = json.load(resp)
            models = [str(m.get("id")) for m in (data.get("data") or []) if m.get("id")]
            return {"ok": True, "url": url, "models": models}
    except Exception as exc_models:
        try:
            with opener.open(Request(url + "/health", headers=headers), timeout=timeout) as resp:
                if resp.status == 200:
                    return {"ok": True, "url": url, "models": models}
        except Exception:
            pass
        return {"ok": False, "url": url, "models": [], "error": str(exc_models)}


_REMOTE_RETRY_DELAYS = (3.0, 8.0)
_SERVERLESS_REMOTE_HINTS = (
    ".modal.run",
    ".runpod.ai",
    ".runpod.net",
    ".endpoints.huggingface.cloud",
    ".trycloudflare.com",
)


def _is_serverless_remote_url(url: str) -> bool:
    if os.getenv("TKLLS_REMOTE_SERVERLESS", "").strip().lower() in ("1", "true", "yes"):
        return True
    low = (url or "").strip().lower()
    return any(hint in low for hint in _SERVERLESS_REMOTE_HINTS)


def _make_remote_generator(
    remote_url: str, api_key: str = ""
) -> Callable[..., Tuple[str, Dict[str, Any]]]:
    url = (remote_url or DEFAULT_REMOTE_URL).strip().rstrip("/")
    token = _remote_token(url, api_key)
    opener = build_opener(ProxyHandler({}))

    probe_timeout = 1.5 if _is_serverless_remote_url(url) else 2.0
    probe = probe_remote_vllm(url, timeout=probe_timeout, api_key=token)
    served = set(probe.get("models") or [])
    first_served = probe["models"][0] if probe.get("models") else ""

    env_base = os.getenv("TKLLS_REMOTE_BASE_MODEL") or os.getenv("TKLLS_REMOTE_MODEL", "")
    env_rtl = os.getenv("TKLLS_REMOTE_RTL_MODEL") or os.getenv("TKLLS_REMOTE_MODEL", "")
    env_repair = os.getenv("TKLLS_REMOTE_REPAIR_MODEL") or os.getenv("TKLLS_REMOTE_MODEL", "")

    base_model = env_base or (
        "Qwen/Qwen2.5-Coder-14B-Instruct"
        if ("Qwen/Qwen2.5-Coder-14B-Instruct" in served or not first_served)
        else first_served
    )
    rtl_model = env_rtl or ("rtl" if ("rtl" in served or not first_served) else base_model)
    repair_model = env_repair or ("repair" if ("repair" in served or not first_served) else rtl_model)
    chat_url = _normalize_openai_endpoint(url, "/v1/chat/completions")

    def generate_remote(
        prompt: str,
        instructions: str = INSTRUCTION,
        json_output: bool = False,
        adapter_scale: float = 1.0,
        temperature: float = 0.0,
    ) -> Tuple[str, Dict[str, Any]]:
        if json_output or adapter_scale <= 0.0:
            chosen_model = base_model
        elif _is_repair_prompt(prompt):
            chosen_model = repair_model
        else:
            chosen_model = rtl_model

        payload: Dict[str, Any] = {
            "model": chosen_model,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": prompt},
            ],
            "temperature": float(temperature),
            "max_tokens": 1400 if json_output else 3072,
        }
        if temperature > 0:
            payload["repeat_penalty"] = 1.08
        if json_output:
            payload["response_format"] = {"type": "json_object"}
        if chosen_model == os.getenv("TKLLS_REMOTE_MODEL", "tklls-qwen"):
            payload["lora"] = [{"id": 0, "scale": 0.0 if json_output else adapter_scale}]

        headers = {
            "Content-Type": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        req = Request(chat_url, json.dumps(payload).encode("utf-8"), headers)
        data = None
        last_exc: Optional[Exception] = None
        retry_delays = _REMOTE_RETRY_DELAYS
        for attempt in range(len(retry_delays) + 1):
            try:
                with opener.open(req, timeout=420) as reply:
                    data = json.load(reply)
                    break
            except HTTPError as err:
                detail = err.read(800).decode("utf-8", errors="replace")
                last_exc = ValueError(f"Remote GPU HTTP {err.code}: {detail}")
                if err.code in (502, 503, 504) and attempt < len(retry_delays):
                    if retry_delays[attempt] > 0:
                        time.sleep(retry_delays[attempt])
                    continue
                raise last_exc from err
            except URLError as err:
                last_exc = RuntimeError(f"Không kết nối được GPU server {url}: {err.reason}")
                if attempt < len(retry_delays):
                    if retry_delays[attempt] > 0:
                        time.sleep(retry_delays[attempt])
                    continue
                raise last_exc from err
        if data is None:
            raise (last_exc if last_exc is not None else RuntimeError(f"Remote GPU ({url}) failed."))

        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise OutputLimitError("Model đã đạt giới hạn token. Hãy rút gọn đặc tả.")
        return choice["message"]["content"], data.get("usage", {})

    auth = {"Authorization": f"Bearer {token}"} if token else {}
    generate_remote.parallel = parallel_width(  # type: ignore[attr-defined]
        _normalize_openai_endpoint(url, "/v1/models"), {"User-Agent": DEFAULT_USER_AGENT, **auth}
    )
    return generate_remote


class _PersistentLocalLlamaPool:
    """Keep one offline llama-server process warm across BPMN tasks on 4 GB+ GPUs."""

    def __init__(self) -> None:
        self._proc_lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._base_url: str = ""
        self._model_path: str = ""
        self._has_adapter: bool = False
        self._opener = build_opener(ProxyHandler({}))

    def check_available(self) -> Dict[str, Any]:
        exe = server_path()
        ckpt = checkpoint_path()
        adapter = default_adapter_for(ckpt) if ckpt else None
        ok = bool(exe and Path(exe).is_file() and ckpt and Path(ckpt).is_file())
        return {
            "ok": ok,
            "model": Path(ckpt).name if ckpt else None,
            "adapter": Path(adapter).name if adapter else None,
            "server": str(exe) if exe else None,
        }

    def _ensure_started(self) -> Tuple[str, bool]:
        with self._proc_lock:
            exe = server_path()
            ckpt = checkpoint_path()
            if not Path(exe).is_file() or not ckpt or not Path(ckpt).is_file():
                raise RuntimeError(
                    "Chưa tìm thấy llama-server.exe hoặc model GGUF cục bộ (VD: D:\\verilogDB\\models\\)."
                )
            ckpt = Path(ckpt)
            if self._proc is not None and self._proc.poll() is None and self._model_path == str(ckpt):
                return self._base_url, self._has_adapter

            self.shutdown()
            large = is_large_model(ckpt)
            env_ngl = os.getenv("TKLLS_GPU_LAYERS", "").strip()
            eff_layers = int(env_ngl) if env_ngl else (10 if large and os.getenv("TKLLS_FORCE_NGL") != "1" else 18)
            ctx_size = int(os.getenv("TKLLS_CTX") or (6144 if large else 8192))
            adapter = default_adapter_for(ckpt)

            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]

            base = f"http://127.0.0.1:{port}"
            args = [
                str(exe),
                "-m",
                str(ckpt),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "-ngl",
                str(eff_layers),
                "-c",
                str(ctx_size),
                "-np",
                "1",
                "--no-webui",
                "--no-warmup",
                "--alias",
                "tklls-qwen",
            ]
            if large and os.getenv("TKLLS_KV_QUANT", "1") != "0":
                args += ["-ctk", "q8_0", "-ctv", "q8_0"]
            if adapter and Path(adapter).is_file():
                args += ["--lora", str(adapter), "--lora-init-without-apply"]
                has_adapter = True
            else:
                has_adapter = False

            log_path = _get_runs_root() / "web-llama-server.log"
            log_file = log_path.open("wb")
            try:
                proc = subprocess.Popen(
                    args,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            finally:
                log_file.close()

            deadline = time.monotonic() + 240
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"llama-server đã thoát sớm. Xem log: {log_path}")
                try:
                    with self._opener.open(base + "/health", timeout=2) as reply:
                        if json.load(reply).get("status") == "ok":
                            self._proc = proc
                            self._base_url = base
                            self._model_path = str(ckpt)
                            self._has_adapter = has_adapter
                            return base, has_adapter
                except OSError:
                    pass
                time.sleep(0.5)

            proc.terminate()
            raise RuntimeError("llama-server chưa sẵn sàng sau 240 giây.")

    def get_generator(self) -> Callable[..., Tuple[str, Dict[str, Any]]]:
        def generate_local(
            prompt: str,
            instructions: str = INSTRUCTION,
            json_output: bool = False,
            adapter_scale: float = 1.0,
            temperature: float = 0.0,
        ) -> Tuple[str, Dict[str, Any]]:
            base, has_adapter = self._ensure_started()
            payload: Dict[str, Any] = {
                "model": "tklls-qwen",
                "messages": [
                    {"role": "system", "content": instructions},
                    {"role": "user", "content": prompt},
                ],
                "temperature": float(temperature),
                "max_tokens": 1400 if json_output else 3072,
            }
            if temperature > 0:
                payload["repeat_penalty"] = 1.08
            if json_output:
                payload["response_format"] = {"type": "json_object"}
            if has_adapter:
                payload["lora"] = [{"id": 0, "scale": 0.0 if json_output else adapter_scale}]

            req = Request(
                base + "/v1/chat/completions",
                json.dumps(payload).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
            with self._infer_lock:
                try:
                    with self._opener.open(req, timeout=600) as reply:
                        data = json.load(reply)
                except HTTPError as err:
                    detail = err.read(800).decode("utf-8", errors="replace")
                    raise ValueError(f"Local Qwen HTTP {err.code}: {detail}") from err

            choice = data["choices"][0]
            if choice.get("finish_reason") == "length":
                raise OutputLimitError("Local Qwen đã đạt giới hạn token. Hãy chia nhỏ đặc tả.")
            return choice["message"]["content"], data.get("usage", {})

        return generate_local

    def shutdown(self) -> None:
        proc = self._proc
        self._proc = None
        self._base_url = ""
        self._model_path = ""
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


_LOCAL_POOL = _PersistentLocalLlamaPool()


def get_local_gguf_status() -> Dict[str, Any]:
    return _LOCAL_POOL.check_available()


def shutdown_local_llama() -> None:
    _LOCAL_POOL.shutdown()


def _resolve_cloud_config(
    api_key: str = "",
    api_model: str = "",
    api_provider: str = "",
    api_base_url: str = "",
) -> Tuple[str, str, str, str]:
    """Return (provider, base_url, model, key) for OpenAI-compatible Cloud APIs."""
    env_status = get_cloud_api_status()
    prov = (api_provider or "").strip().lower()
    if not prov and api_base_url.strip():
        prov = _infer_provider_from_url(api_base_url)
    if not prov:
        prov = env_status.get("provider") or "openai"
    if prov not in CLOUD_PROVIDERS:
        prov = "custom"

    spec = CLOUD_PROVIDERS[prov]
    env_base = (os.getenv("LLM_BASE_URL", "") or os.getenv("OPENAI_BASE_URL", "")).strip()
    env_model = (os.getenv("LLM_MODEL", "") or os.getenv("OPENAI_MODEL", "")).strip()

    eff_base = (api_base_url or "").strip() or spec["base_url"] or env_base or CLOUD_PROVIDERS["openai"]["base_url"]
    eff_model = (api_model or "").strip() or (env_model if prov == env_status.get("provider") else "") or spec["default_model"]

    eff_key = (api_key or "").strip()
    if not eff_key:
        for env_name in spec["env_keys"]:
            val = os.getenv(env_name, "").strip()
            if val:
                eff_key = val
                break
    if not eff_key:
        for env_name in ("LLM_API_KEY", "OPENAI_API_KEY"):
            val = os.getenv(env_name, "").strip()
            if val:
                eff_key = val
                break
    return prov, eff_base.rstrip("/"), eff_model, eff_key


_CLOUD_RETRY_DELAYS = (1.5, 3.5)
_TRANSIENT_HTTP_CODES = {429, 500, 502, 503, 504}
_FALLBACK_PROVIDER_ORDER = ("groq", "openrouter", "deepseek", "openai", "gemini")


def _get_fallback_cloud_configs(exclude_provider: str) -> List[Tuple[str, str, str, str]]:
    """Return configured secondary cloud providers with non-empty environment API keys."""
    fallbacks: List[Tuple[str, str, str, str]] = []
    for p_name in _FALLBACK_PROVIDER_ORDER:
        if p_name == exclude_provider:
            continue
        spec = CLOUD_PROVIDERS.get(p_name)
        if not spec:
            continue
        env_key = ""
        for ev in spec.get("env_keys", ()):
            val = os.getenv(ev, "").strip()
            if val:
                env_key = val
                break
        if env_key:
            fallbacks.append((p_name, spec["base_url"].rstrip("/"), spec["default_model"], env_key))
    return fallbacks


def _make_openai_generator(
    api_key: str = "",
    api_model: str = "",
    api_provider: str = "",
    api_base_url: str = "",
) -> Callable[..., Tuple[str, Dict[str, Any]]]:
    prov, api_base, eff_model, key = _resolve_cloud_config(
        api_key=api_key,
        api_model=api_model,
        api_provider=api_provider,
        api_base_url=api_base_url,
    )
    if not key:
        raise RuntimeError(
            "Thiếu Cloud API Key. Hãy nhập API Key trên giao diện hoặc đặt biến môi trường "
            "GEMINI_API_KEY / GROQ_API_KEY / OPENROUTER_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY."
        )
    allow_provider_failover = not (api_key or "").strip() and not (api_base_url or "").strip()

    def _call_provider(
        target_prov: str,
        target_base: str,
        target_model: str,
        target_key: str,
        prompt: str,
        instructions: str,
        json_output: bool,
        temperature: float,
        retry_delays: Tuple[float, ...],
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Exception]]:
        chat_url = _normalize_openai_endpoint(target_base, "/v1/chat/completions")
        payload: Dict[str, Any] = {
            "model": target_model,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": prompt},
            ],
            "temperature": float(temperature),
            "max_tokens": 1400 if json_output else 3072,
        }
        if json_output:
            payload["response_format"] = {"type": "json_object"}
        headers = {
            "Authorization": f"Bearer {target_key}",
            "Content-Type": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        }
        if "openrouter.ai" in target_base.lower():
            headers["HTTP-Referer"] = "https://huggingface.co/spaces"
            headers["X-Title"] = "Spec2RTL Web"

        opener = build_opener(ProxyHandler({}))
        last_exc: Optional[Exception] = None
        for attempt in range(len(retry_delays) + 1):
            req = Request(chat_url, json.dumps(payload).encode("utf-8"), headers)
            try:
                with opener.open(req, timeout=180) as reply:
                    return json.load(reply), None
            except HTTPError as err:
                detail = err.read(800).decode("utf-8", errors="replace")
                if json_output and err.code == 400 and "response_format" in payload:
                    payload.pop("response_format", None)
                    retry_req = Request(chat_url, json.dumps(payload).encode("utf-8"), headers)
                    try:
                        with opener.open(retry_req, timeout=180) as reply:
                            return json.load(reply), None
                    except HTTPError as err2:
                        detail2 = err2.read(800).decode("utf-8", errors="replace")
                        if err2.code in _TRANSIENT_HTTP_CODES and attempt < len(retry_delays):
                            last_exc = ValueError(f"Cloud API ({target_prov}) HTTP {err2.code}: {detail2}")
                            time.sleep(retry_delays[attempt])
                            continue
                        return None, ValueError(f"Cloud API ({target_prov}) HTTP {err2.code}: {detail2}")
                last_exc = ValueError(f"Cloud API ({target_prov}) HTTP {err.code}: {detail}")
                if err.code in _TRANSIENT_HTTP_CODES and attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    continue
                return None, last_exc
            except (URLError, TimeoutError, OSError) as err:
                last_exc = ValueError(f"Cloud API ({target_prov}) lỗi kết nối: {err}")
                if attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    continue
                return None, last_exc
        return None, last_exc

    def generate_api(
        prompt: str,
        instructions: str = INSTRUCTION,
        json_output: bool = False,
        adapter_scale: float = 1.0,
        temperature: float = 0.0,
    ) -> Tuple[str, Dict[str, Any]]:
        data, err = _call_provider(
            prov, api_base, eff_model, key, prompt, instructions, json_output, temperature, _CLOUD_RETRY_DELAYS
        )
        if data is None and allow_provider_failover:
            err_msg = str(err or "")
            is_transient = any(f"HTTP {code}" in err_msg for code in _TRANSIENT_HTTP_CODES) or ("lỗi kết nối" in err_msg)
            if is_transient:
                for fb_prov, fb_base, fb_model, fb_key in _get_fallback_cloud_configs(prov):
                    fb_data, _fb_err = _call_provider(
                        fb_prov, fb_base, fb_model, fb_key, prompt, instructions, json_output, temperature, ()
                    )
                    if fb_data is not None:
                        data = fb_data
                        err = None
                        break
        if data is None:
            raise (err if err is not None else RuntimeError(f"Cloud API ({prov}) failed."))

        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise OutputLimitError(f"Cloud API ({prov}) đã đạt giới hạn token.")
        return choice["message"]["content"], data.get("usage", {})

    return generate_api


def resolve_backend(
    backend_mode: str = "auto",
    remote_url: str = "",
    api_key: str = "",
    api_model: str = "",
    api_provider: str = "",
    api_base_url: str = "",
    remote_api_key: str = "",
) -> Tuple[str, Callable[..., Tuple[str, Dict[str, Any]]]]:
    """Select an active LLM backend for Spec2RTL generation."""
    mode = (backend_mode or "auto").strip().lower()
    explicit_remote = (remote_url or os.getenv("TKLLS_REMOTE_URL", "")).strip().rstrip("/")
    eff_url = explicit_remote or DEFAULT_REMOTE_URL

    if mode == "remote_vllm":
        return f"remote_vllm ({eff_url})", _make_remote_generator(eff_url, api_key=remote_api_key)
    if mode == "local_gguf":
        info = _LOCAL_POOL.check_available()
        return f"local_gguf ({info.get('model') or 'GGUF'})", _LOCAL_POOL.get_generator()
    if mode in ("cloud_api", "openai_api"):
        prov, _, eff_model, _ = _resolve_cloud_config(
            api_key=api_key, api_model=api_model, api_provider=api_provider, api_base_url=api_base_url
        )
        return f"cloud_api ({prov}:{eff_model})", _make_openai_generator(
            api_key=api_key, api_model=api_model, api_provider=api_provider, api_base_url=api_base_url
        )

    # Auto mode priority: explicit TKLLS_REMOTE_URL -> default 127.0.0.1:18080 -> Local GGUF -> Cloud API
    if explicit_remote and (
        _is_serverless_remote_url(explicit_remote)
        or probe_remote_vllm(explicit_remote, api_key=remote_api_key).get("ok")
    ):
        return f"remote_vllm ({explicit_remote})", _make_remote_generator(explicit_remote, api_key=remote_api_key)
    if (not explicit_remote) and probe_remote_vllm(DEFAULT_REMOTE_URL, timeout=0.6, api_key=remote_api_key).get("ok"):
        return f"remote_vllm ({DEFAULT_REMOTE_URL})", _make_remote_generator(DEFAULT_REMOTE_URL, api_key=remote_api_key)
    local_info = _LOCAL_POOL.check_available()
    if local_info.get("ok"):
        return f"local_gguf ({local_info.get('model')})", _LOCAL_POOL.get_generator()
    cloud_status = get_cloud_api_status()
    if (api_key or "").strip() or cloud_status.get("configured"):
        prov, _, eff_model, _ = _resolve_cloud_config(
            api_key=api_key, api_model=api_model, api_provider=api_provider, api_base_url=api_base_url
        )
        return f"cloud_api ({prov}:{eff_model})", _make_openai_generator(
            api_key=api_key, api_model=api_model, api_provider=api_provider, api_base_url=api_base_url
        )

    raise RuntimeError(
        "Không tìm thấy AI Backend khả dụng: GPU server chưa bật tại "
        + eff_url
        + ", chưa có model GGUF cục bộ, và chưa nhập Cloud API Key "
        "(GEMINI_API_KEY / GROQ_API_KEY / OPENROUTER_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY)."
    )


def _stated_cycles(request: str) -> Optional[int]:
    """The one processing time the request names ("4 chu kỳ"); None when it names none, several, or only a limit."""
    text = remove_vietnamese_accents(request).lower()
    found = {
        int(m.group(1))
        for m in re.finditer(r"(\d+)\s*(?:chu ky|(?:clock )?cycles?\b|xung (?:clock|nhip))", text)
        if not re.search(r"(?:toi da|khong qua|trong vong|at most|within|max\w*)\W*(?:\w+\W+)?$", text[: m.start()])
    } - {1}  # "done = 1 trong 1 chu kỳ" is a pulse width
    return found.pop() if len(found) == 1 else None


def _compute_verification_badge(
    testbench_mode: str, contract: Dict[str, Any]
) -> Tuple[str, str]:
    oracle_src = str(contract.get("oracle_source") or "")
    if testbench_mode == "supplied":
        return "Supplied TB", ""
    if testbench_mode == "python_handshake_tb" and oracle_src != "python_ref_vote":
        return "Python Handshake Oracle", ""
    if testbench_mode == "smoke_vectors":
        return (
            "Smoke Vectors Only",
            "CHƯA KIỂM CHỨNG CHỨC NĂNG. Mạch mới chỉ kiểm tra smoke (chống X/Z & kiểm tra reset), chưa có Oracle toán học từng chu kỳ.",
        )
    if oracle_src == "python_ref":
        return "Python Ref Oracle", ""
    if oracle_src == "python_ref_vote":
        return (
            "Python Ref (biểu quyết 2/3)",
            "Oracle đầu tiên bị bác bỏ, RTL khớp với oracle độc lập thứ hai. Nên xem lại testbench trước khi nạp FPGA.",
        )
    if contract.get("oracle_reconciled") and oracle_src != "model_expression":
        return "Deterministic Oracle", ""
    return "Model Formula Oracle", ""


def _sync_analyze_spec(
    job_id: str,
    prompt: str,
    backend_mode: str = "auto",
    remote_url: str = "",
    api_key: str = "",
    api_model: str = "",
    custom_tb: str = "",
    tb_top: str = "",
    generator_override: Optional[Callable[..., Tuple[str, Dict[str, Any]]]] = None,
    api_provider: str = "",
    api_base_url: str = "",
    remote_api_key: str = "",
) -> Dict[str, Any]:
    job = get_job(job_id) or {}
    if job.get("analysis"):  # approved on the web: build exactly the plan that was read
        update_job(
            job_id,
            status="running",
            current_step="Task_AnalyzeSpec",
            step_label="Đặc tả đã được duyệt...",
            started_monotonic=time.monotonic() - job["plan_sec"],
        )
        return job["analysis"]
    update_job(
        job_id,
        status="running",
        current_step="Task_AnalyzeSpec",
        step_label="Phân tích đặc tả, Domain Guard & lập Oracle/Testbench...",
        started_monotonic=time.monotonic(),
    )

    run_dir = _get_runs_root() / f"web-{job_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    req_path = run_dir / "request.txt"
    clean_prompt = prompt.strip()
    req_path.write_text(clean_prompt + "\n", encoding="utf-8")

    analyzer = SpecAnalyzer(str(req_path))
    category = analyzer.classify_system()
    fallback_mod = analyzer.extract_module_name()
    is_unsup, domain_cat, reject_reason = analyzer.check_unsupported_domain()

    if is_unsup:
        update_job(
            job_id,
            status="rejected",
            current_step="EndEvent_Rejected",
            step_label=f"Từ chối ({domain_cat})",
            rejected=True,
            rejected_reason=reject_reason,
            module_name=fallback_mod,
            category=domain_cat,
            run_dir=str(run_dir),
        )
        return {
            "rejected": True,
            "rejected_reason": reject_reason,
            "module_name": fallback_mod,
            "category": domain_cat,
            "run_dir": str(run_dir),
        }

    if category == "SOC_AI" or analyzer.is_30_percent_architecture():
        reason = "Kiến trúc SoC/AI phức hợp vượt ngưỡng 1 prompt đơn lẻ (30% Architectural Boundary)."
        update_job(
            job_id,
            status="rejected",
            current_step="EndEvent_Rejected",
            step_label="Từ chối (Architectural Boundary)",
            rejected=True,
            rejected_reason=reason,
            module_name=fallback_mod,
            category="SOC_AI",
            run_dir=str(run_dir),
        )
        return {
            "rejected": True,
            "rejected_reason": reason,
            "module_name": fallback_mod,
            "category": "SOC_AI",
            "run_dir": str(run_dir),
        }

    has_custom_tb = bool((custom_tb or "").strip())
    supplied_tb_path = run_dir / "supplied_tb.v"
    if has_custom_tb:
        supplied_tb_path.write_text(custom_tb.strip() + "\n", encoding="utf-8")

    if generator_override is not None:
        backend_resolved = "custom_generator"
        generate_fn = generator_override
    else:
        backend_resolved, generate_fn = resolve_backend(
            backend_mode,
            remote_url,
            api_key,
            api_model,
            api_provider=api_provider,
            api_base_url=api_base_url,
            remote_api_key=remote_api_key,
        )

    update_job(
        job_id,
        backend_resolved=backend_resolved,
        step_label=f"Đang lập đặc tả & ca kiểm thử ({backend_resolved})...",
    )

    plan_report: Dict[str, Any] = {"planning_usage": []}
    questions: Any = []
    contract, resolved_prompt = plan_design(
        clean_prompt, generate_fn, run_dir, plan_report, external_bench=has_custom_tb
    )
    if contract is None:
        q_file = run_dir / "questions.json"
        questions = _read_json(q_file) if q_file.is_file() else []
        retry_hint = (
            "\n(Non-interactive web mode: choose standard sensible defaults for any unspecified clock/reset/width details "
            "and return the complete design JSON directly without asking questions.)"
        )
        plan_report = {"planning_usage": plan_report.get("planning_usage", [])}
        contract, resolved_prompt = plan_design(
            clean_prompt + retry_hint, generate_fn, run_dir, plan_report, external_bench=has_custom_tb
        )
        if contract is None:
            q_list = questions if isinstance(questions, list) else []
            reason = "Yêu cầu còn thiếu thông tin: " + ("; ".join(q_list) if q_list else "vui lòng mô tả rõ cổng và hoạt động.")
            update_job(
                job_id,
                status="rejected",
                current_step="EndEvent_Rejected",
                step_label="Cần bổ sung đặc tả",
                rejected=True,
                rejected_reason=reason,
                clarification_questions=q_list,
                module_name=fallback_mod,
                category=category,
                run_dir=str(run_dir),
            )
            return {
                "rejected": True,
                "rejected_reason": reason,
                "module_name": fallback_mod,
                "category": category,
                "run_dir": str(run_dir),
            }

    top = contract["top"]
    req_path.write_text(resolved_prompt.strip() + "\n", encoding="utf-8")
    write_json(run_dir / "contract.json", contract)

    tb_path = run_dir / "testbench.v"
    if has_custom_tb:
        shutil.copyfile(supplied_tb_path, tb_path)
        tb_mode = "supplied"
        clean_tb = re.sub(r"//.*", "", custom_tb)
        m_tb = re.search(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_]*)", clean_tb)
        tb_mod = (tb_top or "").strip() or (m_tb.group(1) if m_tb else f"tb_{top}")
    elif contract.get("verification_mode") == "python_handshake":
        tb_path.write_text(render_handshake_testbench(contract), encoding="ascii")
        tb_mode = "python_handshake_tb"
        tb_mod = f"tb_{top}"
    elif contract.get("verification_mode") == "smoke_vectors":
        tb_path.write_text(render_smoke_testbench(contract), encoding="ascii")
        tb_mode = "smoke_vectors"
        tb_mod = f"tb_{top}"
    else:
        tb_path.write_text(render_testbench(contract), encoding="ascii")
        tb_mode = "contract_vectors"
        tb_mod = f"tb_{top}"

    clk = contract.get("clock")
    if isinstance(clk, dict) and clk.get("name"):
        ref_mhz = clk.get("mhz") or 50.0
        sdc_path = run_dir / "constraints.sdc"
        sdc_path.write_text(
            "create_clock -period %.6f [get_ports {%s}]\n" % (1000.0 / ref_mhz, clk["name"]),
            encoding="ascii",
        )

    badge, warn_msg = _compute_verification_badge(tb_mode, contract)
    conflict = plan_report.get("plan_conflict", "")
    warn_msg = f"{conflict} {warn_msg}".strip()
    oracle_src = str(contract.get("oracle_source") or ("python_handshake" if tb_mode == "python_handshake_tb" else ""))

    write_json(
        run_dir / "plan_meta.json",
        {
            "testbench_mode": tb_mode,
            "oracle_source": oracle_src,
            "verification_badge": badge,
            "backend_resolved": backend_resolved,
            "planning_usage": plan_report.get("planning_usage", []),
        },
    )

    tb_code = _read_text(tb_path)
    update_job(
        job_id,
        rejected=False,
        module_name=top,
        category=category,
        run_dir=str(run_dir),
        tb_path=str(tb_path),
        testbench_code=tb_code,
        testbench_mode=tb_mode,
        oracle_source=oracle_src,
        verification_badge=badge,
        verification_warning=warn_msg,
        plan_conflict=conflict,
        plan_review={
            **{k: contract.get(k) for k in ("top", "behavior", "inputs", "outputs", "clock", "synchronous_reset", "asynchronous_reset")},
            "samples": [
                {"in": row["in"], "out": row["out"]}
                for row in ((contract.get("handshake") or {}).get("transactions") or contract.get("cases") or [])[:6]
            ],
            "questions": questions if isinstance(questions, list) else [],
        },
        backend_resolved=backend_resolved,
    )
    return {
        "rejected": False,
        "rejected_reason": "",
        "module_name": top,
        "category": category,
        "run_dir": str(run_dir),
        "tb_path": str(tb_path),
        "tb_module": tb_mod,
        "backend_resolved": backend_resolved,
        "retry_count": 0,
    }


def _sync_generate_verilog(
    job_id: str,
    run_dir: str,
    module_name: str,
    backend_mode: str = "auto",
    remote_url: str = "",
    api_key: str = "",
    api_model: str = "",
    generator_override: Optional[Callable[..., Tuple[str, Dict[str, Any]]]] = None,
    api_provider: str = "",
    api_base_url: str = "",
    remote_api_key: str = "",
) -> Dict[str, Any]:
    update_job(
        job_id,
        current_step="Task_GenerateVerilog",
        step_label="Truy xuất RAG song ngữ & sinh mã Verilog RTL 14B...",
    )

    run_p = Path(run_dir)
    contract = _read_json(run_p / "contract.json") or {}
    prompt_text = _read_text(run_p / "request.txt").strip()
    top = contract.get("top") or module_name or "circuit"

    clk = contract.get("clock")
    interface = {
        "top": top,
        "inputs": contract.get("inputs", {}),
        "outputs": contract.get("outputs", {}),
        "behavior": contract.get("behavior", ""),
        "clock": clk,
    }
    spec = prompt_text + "\nAgreed interface and behavior:\n" + json.dumps(interface, ensure_ascii=False)
    reset = contract.get("synchronous_reset")
    async_rst = contract.get("asynchronous_reset")
    if not clk:
        spec += (
            f"\nPurely combinational module (NO clock, NO reset): declare ONLY inputs "
            f"{list(contract.get('inputs', {}))} and outputs {list(contract.get('outputs', {}))}."
        )
    elif reset:
        spec += (
            f"\nSynchronous reset {reset}: use always @({clk['edge']} {clk['name']}) "
            f"for sequential state. Sample {reset} inside that block. Preserve the specified cycle latency."
        )
    elif isinstance(async_rst, dict) and async_rst.get("name"):
        spec += (
            f"\nAsynchronous reset {async_rst['name']}: use always @({clk['edge']} {clk['name']} "
            f"or {async_rst['edge']} {async_rst['name']}) and clear state immediately when active."
        )

    rag_text = re.sub(r"\nClarification:.*?(?=\nLatest user requirement:|\Z)", "", prompt_text, flags=re.S)
    rag_text = f"{rag_text}\n{contract.get('behavior', '')}"
    examples = retrieve(
        rag_text,
        top,
        2,
        synchronous_reset=bool(reset),
        asynchronous_reset=bool(async_rst),
        sequential=bool(clk),
        exclude_top_name=False,
    )
    example_ids = [x["id"] for x in examples]
    query = make_prompt(spec, top, examples)
    (run_p / "prompt.txt").write_text(query, encoding="utf-8")

    if generator_override is not None:
        generate_fn = generator_override
    else:
        _, generate_fn = resolve_backend(
            backend_mode,
            remote_url,
            api_key,
            api_model,
            api_provider=api_provider,
            api_base_url=api_base_url,
            remote_api_key=remote_api_key,
        )

    attempt_dir = run_p / "attempt-1"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    (attempt_dir / "request.txt").write_text(query, encoding="utf-8")

    try:
        reply, _usage = generate_fn(query, INSTRUCTION, False, adapter_scale=1.0, temperature=0.0)
    except TypeError:
        reply, _usage = generate_fn(query, INSTRUCTION, False)
    (attempt_dir / "response.txt").write_text(reply, encoding="utf-8")

    extract_err = ""
    try:
        code = extract_rtl(reply, top)
    except ValueError as err:
        extract_err = str(err)
        sanitized = VerilogLinter.sanitize_verilog_code(reply, normalize_sv=True)
        code = (sanitized.strip() or reply.strip() or f"// extract_rtl error: {extract_err}") + "\n"
        (attempt_dir / "extract_error.txt").write_text(extract_err, encoding="utf-8")

    rtl_attempt = attempt_dir / f"{top}.v"
    rtl_latest = run_p / f"{top}.v"
    rtl_attempt.write_text(code, encoding="utf-8")
    rtl_latest.write_text(code, encoding="utf-8")

    update_job(
        job_id,
        module_name=top,
        rtl_path=str(rtl_latest),
        verilog_code=code,
        example_ids=example_ids,
        retry_count=0,
    )
    return {
        "rtl_path": str(rtl_latest),
        "module_name": top,
        "retry_count": 0,
    }


def _sync_verify_eda(
    job_id: str,
    run_dir: str,
    rtl_path: str,
    tb_path: str,
    tb_module: str,
    retry_count: int = 0,
) -> Dict[str, Any]:
    setup_eda_path()
    att_idx = int(retry_count) + 1
    update_job(
        job_id,
        current_step="Task_VerifyEDA",
        step_label=f"Linter & Mô phỏng Icarus Verilog (Lượt {att_idx})...",
    )

    run_p = Path(run_dir)
    attempt_dir = run_p / f"attempt-{att_idx}"
    attempt_dir.mkdir(parents=True, exist_ok=True)

    contract = _read_json(run_p / "contract.json") or {}
    top = contract.get("top") or Path(rtl_path).stem
    rtl_code = _read_text(rtl_path)

    extract_err_file = attempt_dir / "extract_error.txt"
    if extract_err_file.is_file():
        status = "invalid_rtl"
        sim_log = _read_text(extract_err_file)
        lint_res = {"valid": False, "issues": [sim_log], "warnings": []}
    else:
        lint_res = VerilogLinter.lint_check(rtl_code, contract=contract if contract else None)
        status, sim_log = simulate(attempt_dir, Path(rtl_path), Path(tb_path), tb_module)
        if status == "passed" and not lint_res.get("valid", True):
            status = "failed"
            sim_log = (
                sim_log
                + "\nStatic contract/reset lint gate failed:\n"
                + "\n".join(lint_res.get("issues", []))
            ).strip()

    (attempt_dir / "verification.log").write_text(sim_log, encoding="utf-8")

    # Copy any generated VCD to run_dir/<top>.vcd for consistent Quartus/Waveform lookup
    found_vcd = find_vcd_path(str(attempt_dir), top, tb_path=str(tb_path))
    if not found_vcd:
        any_vcd = next(attempt_dir.glob("*.vcd"), None)
        if any_vcd:
            found_vcd = str(any_vcd)

    dest_vcd = ""
    if found_vcd and os.path.exists(found_vcd):
        top_vcd = run_p / f"{top}.vcd"
        if os.path.abspath(found_vcd) != os.path.abspath(str(top_vcd)):
            shutil.copy2(found_vcd, top_vcd)
        dest_vcd = str(top_vcd)

    passed = status == "passed"
    lint_summary = json.dumps(lint_res, ensure_ascii=False)
    job_cur = get_job(job_id) or {}
    attempts_meta = list(job_cur.get("attempts_meta") or [])
    attempts_meta.append({"attempt": att_idx, "status": status})

    warning = job_cur.get("verification_warning", "")
    m_warn = re.search(r"SPEC2RTL_WARN (.*)", sim_log) if passed else None
    if m_warn:
        warning = (
            warning + " Lệch mô hình tham chiếu ở kịch bản ngẫu nhiên: " + m_warn.group(1).strip()
            + ". Kiểm tra xem đặc tả có quy định trường hợp này không."
        ).strip()

    # A clean simulation is only worth a PASS when the expected values were computed and the timing matches the request.
    verified = passed and not job_cur.get("plan_conflict") and (
        job_cur.get("testbench_mode") == "supplied"
        or bool(contract.get("oracle_reconciled")) and contract.get("verification_mode") != "smoke_vectors"
    )
    latency = ""
    m_lat = re.search(r"SPEC2RTL_LATENCY (\d+) (\d+)", sim_log) if passed else None
    if m_lat:
        lo, hi = int(m_lat.group(1)), int(m_lat.group(2))
        latency = str(lo) if lo == hi else f"{lo}-{hi}"
        stated = _stated_cycles(_read_text(run_p / "request.txt"))
        # Requests differ on whether the start edge and the done register count, hence one cycle either way.
        if stated is not None and not (stated - 1 <= lo and hi <= stated + 1):
            verified = False
            warning = f"{warning} Đề ghi {stated} chu kỳ nhưng done lên sau {latency} chu kỳ.".strip()

    update_job(
        job_id,
        verification_warning=warning,
        stress_warning=bool(m_warn),
        passed=passed,
        verified=verified,
        done_latency=latency,
        sim_log=sim_log,
        lint_report=lint_summary,
        vcd_path=dest_vcd or job_cur.get("vcd_path", ""),
        verilog_code=rtl_code,
        attempts_meta=attempts_meta,
    )
    return {
        "passed": passed,
        "sim_log": sim_log[:4000],
        "sim_stage": "sim" if status != "invalid_rtl" else "extract",
    }


def _vote_on_reference(
    job_id: str, run_p: Path, contract: Dict[str, Any], top: str, tb_module: str, generate_fn: Callable[..., Any]
) -> str:
    """Return the RTL confirmed by a second independent reference, or "" to keep repairing."""
    by_code: Dict[str, Path] = {}
    for path in sorted(run_p.glob(f"attempt-*/**/{top}.v")):
        code = _read_text(path)
        if not (path.parent / "extract_error.txt").is_file() and VerilogLinter.lint_check(code, contract=contract)["valid"]:
            by_code.setdefault(code, path)
    if len(by_code) < votes_needed(contract):
        return ""
    request = _read_text(run_p / "request.txt").strip()
    won, alt, verdict = vote_second_reference(
        contract, list(by_code.values()), run_p, top, tb_module,
        lambda: second_reference(contract, request, generate_fn),
    )
    if won is None or alt is None:
        return ""
    tb_mode = (get_job(job_id) or {}).get("testbench_mode", "contract_vectors")
    badge, warn_msg = _compute_verification_badge(tb_mode, alt)
    update_job(
        job_id,
        testbench_code=_read_text(run_p / "testbench.v"),
        oracle_source=alt["oracle_source"],
        verification_badge=badge,
        verification_warning=warn_msg,
        step_label=f"Trọng tài oracle: {verdict}",
    )
    return list(by_code)[won]


def _sync_reflection_repair(
    job_id: str,
    run_dir: str,
    rtl_path: str,
    tb_path: str,
    tb_module: str,
    sim_log: str = "",
    retry_count: int = 0,
    backend_mode: str = "auto",
    remote_url: str = "",
    api_key: str = "",
    api_model: str = "",
    generator_override: Optional[Callable[..., Tuple[str, Dict[str, Any]]]] = None,
    api_provider: str = "",
    api_base_url: str = "",
    remote_api_key: str = "",
) -> Dict[str, Any]:
    new_retry = int(retry_count) + 1
    update_job(
        job_id,
        current_step="Task_ReflectionRepair",
        step_label=f"Reflection Diagnostic & Sửa lỗi 14B (Lần {new_retry}/3)...",
        retry_count=new_retry,
    )

    run_p = Path(run_dir)
    contract = _read_json(run_p / "contract.json") or {}
    top = contract.get("top") or Path(rtl_path).stem
    base_prompt = _read_text(run_p / "prompt.txt")
    cur_rtl = _read_text(rtl_path)

    diagnosis = reflection_diagnostic(cur_rtl, sim_log, contract if contract else None)
    next_att = new_retry + 1
    attempt_dir = run_p / f"attempt-{next_att}"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    if diagnosis:
        (run_p / f"attempt-{new_retry}" / "diagnosis.txt").write_text(diagnosis, encoding="utf-8")

    is_invalid = (run_p / f"attempt-{new_retry}" / "extract_error.txt").is_file()
    rewrite = is_invalid or new_retry >= 3
    repair_prompt = build_repair_prompt(base_prompt, cur_rtl, sim_log or "", diagnosis, rewrite=rewrite)
    adapter_scale = 0.0 if rewrite else 0.5
    temp = 0.25 if new_retry == 1 and not rewrite else 0.45

    (attempt_dir / "request.txt").write_text(repair_prompt, encoding="utf-8")

    if generator_override is not None:
        generate_fn = generator_override
    else:
        _, generate_fn = resolve_backend(
            backend_mode,
            remote_url,
            api_key,
            api_model,
            api_provider=api_provider,
            api_base_url=api_base_url,
            remote_api_key=remote_api_key,
        )

    # Designs failed model-written vectors: question the vectors before spending more repairs.
    voted_rtl = ""
    if contract and (get_job(job_id) or {}).get("testbench_mode") != "supplied" and is_model_written(contract):
        voted_rtl = _vote_on_reference(job_id, run_p, contract, top, tb_module, generate_fn)

    width = getattr(generate_fn, "parallel", 1)
    if voted_rtl:
        reply = voted_rtl
    elif width > 1:
        variants = race_variants(
            (repair_prompt, temp, adapter_scale), base_prompt, cur_rtl, sim_log or "", diagnosis, width
        )
        best, _finished = race_candidates(
            lambda q, temperature, adapter_scale: generate_fn(
                q, INSTRUCTION, False, adapter_scale=adapter_scale, temperature=temperature
            ),
            variants, attempt_dir, top, Path(tb_path), tb_module, contract or None,
        )
        reply = best["reply"]
    else:
        try:
            reply, _usage = generate_fn(
                repair_prompt, INSTRUCTION, False, adapter_scale=adapter_scale, temperature=temp
            )
        except TypeError:
            reply, _usage = generate_fn(repair_prompt, INSTRUCTION, False)
    (attempt_dir / "response.txt").write_text(reply, encoding="utf-8")

    try:
        fixed_code = extract_rtl(reply, top)
    except ValueError as err:
        sanitized = VerilogLinter.sanitize_verilog_code(reply, normalize_sv=True)
        fixed_code = (sanitized.strip() or reply.strip()) + "\n"
        (attempt_dir / "extract_error.txt").write_text(str(err), encoding="utf-8")

    rtl_attempt = attempt_dir / f"{top}.v"
    rtl_latest = run_p / f"{top}.v"
    rtl_attempt.write_text(fixed_code, encoding="utf-8")
    rtl_latest.write_text(fixed_code, encoding="utf-8")

    update_job(
        job_id,
        verilog_code=fixed_code,
        rtl_path=str(rtl_latest),
        retry_count=new_retry,
    )
    return {"retry_count": new_retry, "rtl_path": str(rtl_latest)}


def _sync_generate_diagrams(
    job_id: str,
    run_dir: str,
    rtl_path: str,
    module_name: str,
    passed: bool = False,
    tb_path: str = "",
) -> Dict[str, Any]:
    setup_eda_path()
    update_job(
        job_id,
        current_step="Task_GenerateDiagrams",
        step_label="Sinh Sơ đồ Logic, Block/FSM, Waveform VCD & Quartus II Project...",
    )

    run_p = Path(run_dir)
    verilog_code = _read_text(rtl_path)
    logic_svg, svg_err = generate_logic_svg(rtl_path, top_module=module_name)
    mermaid_block = generate_mermaid_block(verilog_code, module_name)
    mermaid_fsm = generate_mermaid_fsm(verilog_code)

    vcd_path = find_vcd_path(str(run_p), module_name, tb_path=tb_path or None)
    if not vcd_path:
        cur_job = get_job(job_id) or {}
        vcd_path = cur_job.get("vcd_path", "")
    waveform_data = parse_vcd(vcd_path) if vcd_path else {"timescale": "1ns", "end_time": 0, "signals": []}

    sdc_file = run_p / "constraints.sdc"
    bdf_path = ""
    quartus_dir = ""
    ppa_info: Optional[Dict[str, Any]] = None
    port_audit_ok: Optional[bool] = None

    try:
        export_quartus(
            run_p,
            module_name,
            Path(rtl_path),
            sdc_file if sdc_file.is_file() else None,
            compile_project=False,
        )
        q_dir = run_p / "quartus"
        if q_dir.is_dir():
            quartus_dir = str(q_dir)
            bdf_candidate = q_dir / f"sch_{module_name}.bdf"
            if bdf_candidate.is_file():
                bdf_path = str(bdf_candidate)
            ppa_raw = SynthesisProfiler.profile_module(str(q_dir), module_name, str(rtl_path))
            if ppa_raw:
                ppa_info = {
                    "source": ppa_raw.get("source"),
                    "logic_elements": ppa_raw.get("logic_elements"),
                    "registers": ppa_raw.get("total_registers"),
                    "pins": ppa_raw.get("total_pins"),
                    "memory_bits": ppa_raw.get("memory_bits", 0),
                    "dsp_blocks": ppa_raw.get("dsp_blocks", 0),
                }
            contract = _read_json(run_p / "contract.json") or {}
            bsf_candidate = q_dir / f"{module_name}.bsf"
            if contract and bsf_candidate.is_file() and bdf_candidate.is_file():
                spec_ports = [
                    {"name": k, "direction": "input", "width": w}
                    for k, w in (contract.get("inputs") or {}).items()
                ] + [
                    {"name": k, "direction": "output", "width": w}
                    for k, w in (contract.get("outputs") or {}).items()
                ]
                port_audit_ok = bool(
                    PortAuditor.audit(
                        spec_ports,
                        str(rtl_path),
                        str(bsf_candidate),
                        str(bdf_candidate),
                        quiet=True,
                    )
                )
    except Exception:
        pass

    cur_job = get_job(job_id) or {}
    started_mono = cur_job.get("started_monotonic")
    elapsed = round(time.monotonic() - float(started_mono), 2) if started_mono else None

    # Flywheel logging only for real production runs under <PROJECT_ROOT>/model_runs
    is_real_runs = run_p.parent.resolve() == (Path(PROJECT_ROOT) / "model_runs").resolve()
    if passed and is_real_runs and cur_job.get("backend_resolved") != "custom_generator":
        if cur_job.get("verified"):
            try:
                contract = _read_json(run_p / "contract.json")
                fly_summary = {
                    "status": "passed",
                    "top": module_name,
                    "attempts": cur_job.get("attempts_meta") or [{"attempt": 1, "status": "passed"}],
                    "ppa": ppa_info or {},
                    "quartus": "project_only",
                }
                record_verified_run(run_p, fly_summary, contract=contract, ingest_kb=not cur_job.get("stress_warning"))
            except Exception:
                pass

    final_status = "completed" if passed else "completed_with_warnings"
    update_job(
        job_id,
        status=final_status,
        current_step="EndEvent_Completed",
        step_label=(
            "Hoàn tất (Cần xem Log mô phỏng)" if not passed
            else "Hoàn tất!" if cur_job.get("verified")
            else "Hoàn tất (Chưa kiểm chứng chức năng)"
        ),
        logic_svg=logic_svg,
        logic_svg_error=svg_err,
        mermaid_block=mermaid_block,
        mermaid_fsm=mermaid_fsm,
        waveform_data=waveform_data,
        vcd_path=vcd_path,
        bdf_path=bdf_path,
        quartus_dir=quartus_dir,
        ppa=ppa_info,
        port_audit_passed=port_audit_ok,
        verilog_code=verilog_code,
        elapsed_sec=elapsed,
    )
    return {"diagram_ready": True}


def run_embedded_workflow(
    job_id: str,
    prompt: str,
    backend_mode: str = "auto",
    remote_url: str = "",
    api_key: str = "",
    api_model: str = "",
    custom_tb: str = "",
    tb_top: str = "",
    generator_override: Optional[Callable[..., Tuple[str, Dict[str, Any]]]] = None,
    api_provider: str = "",
    api_base_url: str = "",
    remote_api_key: str = "",
    plan_only: bool = False,
) -> Dict[str, Any]:
    """Execute the exact 5-step spec2rtl_process BPMN flow locally without requiring Docker Zeebe.

    With plan_only it stops after step 1 as "awaiting_review"; running the same job again builds that plan.
    """
    started = time.monotonic()
    try:
        res1 = _sync_analyze_spec(
            job_id,
            prompt,
            backend_mode=backend_mode,
            remote_url=remote_url,
            api_key=api_key,
            api_model=api_model,
            custom_tb=custom_tb,
            tb_top=tb_top,
            generator_override=generator_override,
            api_provider=api_provider,
            api_base_url=api_base_url,
            remote_api_key=remote_api_key,
        )
        if res1.get("rejected"):
            return res1
        if plan_only:
            return update_job(
                job_id,
                status="awaiting_review",
                step_label="Chờ bạn duyệt đặc tả",
                analysis=res1,
                plan_sec=time.monotonic() - started,
            )

        run_dir = res1["run_dir"]
        module_name = res1["module_name"]
        tb_path = res1["tb_path"]
        tb_module = res1["tb_module"]

        res2 = _sync_generate_verilog(
            job_id,
            run_dir,
            module_name,
            backend_mode=backend_mode,
            remote_url=remote_url,
            api_key=api_key,
            api_model=api_model,
            generator_override=generator_override,
            api_provider=api_provider,
            api_base_url=api_base_url,
            remote_api_key=remote_api_key,
        )
        rtl_path = res2["rtl_path"]
        module_name = res2["module_name"]
        retry_count = 0
        passed = False

        while True:
            res3 = _sync_verify_eda(
                job_id,
                run_dir,
                rtl_path,
                tb_path,
                tb_module,
                retry_count=retry_count,
            )
            passed = bool(res3.get("passed"))
            if passed or retry_count >= 3:
                break
            res4 = _sync_reflection_repair(
                job_id,
                run_dir,
                rtl_path,
                tb_path,
                tb_module,
                sim_log=res3.get("sim_log", ""),
                retry_count=retry_count,
                backend_mode=backend_mode,
                remote_url=remote_url,
                api_key=api_key,
                api_model=api_model,
                generator_override=generator_override,
                api_provider=api_provider,
                api_base_url=api_base_url,
                remote_api_key=remote_api_key,
            )
            retry_count = int(res4.get("retry_count", retry_count + 1))
            rtl_path = res4.get("rtl_path", rtl_path)

        _sync_generate_diagrams(
            job_id,
            run_dir,
            rtl_path,
            module_name,
            passed=passed,
            tb_path=tb_path,
        )
        return get_job(job_id) or {"job_id": job_id, "passed": passed}
    except Exception as exc:
        update_job(
            job_id,
            status="error",
            step_label=f"Lỗi pipeline: {exc}",
        )
        return {"job_id": job_id, "status": "error", "error": str(exc)}


# In-memory transient secrets cache keyed by job_id (never written to disk/Elasticsearch)
_TRANSIENT_SECRETS: Dict[str, Dict[str, str]] = {}
_SECRETS_LOCK = threading.Lock()


def set_transient_job_config(job_id: str, **cfg: str) -> None:
    with _SECRETS_LOCK:
        _TRANSIENT_SECRETS[job_id] = {k: str(v or "") for k, v in cfg.items()}


def pop_transient_job_config(job_id: str) -> Dict[str, str]:
    with _SECRETS_LOCK:
        return _TRANSIENT_SECRETS.pop(job_id, {})


def get_transient_job_config(job_id: str) -> Dict[str, str]:
    with _SECRETS_LOCK:
        return dict(_TRANSIENT_SECRETS.get(job_id, {}))


# pyzeebe defaults to 10 s, after which Zeebe hands the same step out again; a 14B cold start takes minutes.
_ZEEBE_TASK_TIMEOUT_MS = 30 * 60 * 1000


def build_worker(grpc_address: str = "localhost:26500"):
    if not HAS_PYZEEBE:
        raise RuntimeError("pyzeebe chưa được cài đặt trong môi trường Python này.")
    channel = create_insecure_channel(grpc_address=grpc_address)
    worker = ZeebeWorker(channel)

    @worker.task(task_type="spec-analyzer", timeout_ms=_ZEEBE_TASK_TIMEOUT_MS)
    async def handle_spec_analyzer(job_id: str, prompt: str) -> Dict[str, Any]:
        job = get_job(job_id) or {}
        cfg = get_transient_job_config(job_id)
        res = await asyncio.to_thread(
            _sync_analyze_spec,
            job_id,
            prompt,
            cfg.get("backend_mode") or job.get("backend_mode", "auto"),
            cfg.get("remote_url") or job.get("remote_url", ""),
            cfg.get("api_key", ""),
            cfg.get("api_model", ""),
            cfg.get("custom_tb", ""),
            cfg.get("tb_top", ""),
            None,
            cfg.get("api_provider", ""),
            cfg.get("api_base_url", ""),
            cfg.get("remote_api_key", ""),
        )
        if res.get("rejected"):
            pop_transient_job_config(job_id)
        return res

    @worker.task(task_type="verilog-generator", timeout_ms=_ZEEBE_TASK_TIMEOUT_MS)
    async def handle_verilog_generator(
        job_id: str, run_dir: str, module_name: str
    ) -> Dict[str, Any]:
        job = get_job(job_id) or {}
        cfg = get_transient_job_config(job_id)
        return await asyncio.to_thread(
            _sync_generate_verilog,
            job_id,
            run_dir,
            module_name,
            cfg.get("backend_mode") or job.get("backend_mode", "auto"),
            cfg.get("remote_url") or job.get("remote_url", ""),
            cfg.get("api_key", ""),
            cfg.get("api_model", ""),
            None,
            cfg.get("api_provider", ""),
            cfg.get("api_base_url", ""),
            cfg.get("remote_api_key", ""),
        )

    @worker.task(task_type="eda-verifier", timeout_ms=_ZEEBE_TASK_TIMEOUT_MS)
    async def handle_eda_verifier(
        job_id: str, run_dir: str, rtl_path: str, tb_path: str, tb_module: str, retry_count: int = 0
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(
            _sync_verify_eda, job_id, run_dir, rtl_path, tb_path, tb_module, retry_count
        )

    @worker.task(task_type="reflection-repair", timeout_ms=_ZEEBE_TASK_TIMEOUT_MS)
    async def handle_reflection_repair(
        job_id: str,
        run_dir: str,
        rtl_path: str,
        tb_path: str,
        tb_module: str,
        sim_log: str = "",
        retry_count: int = 0,
    ) -> Dict[str, Any]:
        job = get_job(job_id) or {}
        cfg = get_transient_job_config(job_id)
        return await asyncio.to_thread(
            _sync_reflection_repair,
            job_id,
            run_dir,
            rtl_path,
            tb_path,
            tb_module,
            sim_log,
            retry_count,
            cfg.get("backend_mode") or job.get("backend_mode", "auto"),
            cfg.get("remote_url") or job.get("remote_url", ""),
            cfg.get("api_key", ""),
            cfg.get("api_model", ""),
            None,
            cfg.get("api_provider", ""),
            cfg.get("api_base_url", ""),
            cfg.get("remote_api_key", ""),
        )

    @worker.task(task_type="diagram-generator", timeout_ms=_ZEEBE_TASK_TIMEOUT_MS)
    async def handle_diagram_generator(
        job_id: str, run_dir: str, rtl_path: str, module_name: str, passed: bool = False, tb_path: str = ""
    ) -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(
                _sync_generate_diagrams, job_id, run_dir, rtl_path, module_name, passed, tb_path
            )
        finally:
            pop_transient_job_config(job_id)

    return worker


async def main() -> None:
    grpc_addr = os.environ.get("ZEEBE_ADDRESS", "localhost:26500")
    print(f"[Camunda Worker] Connecting to Zeebe at {grpc_addr}...")
    worker = build_worker(grpc_addr)
    await worker.work()


if __name__ == "__main__":
    asyncio.run(main())
