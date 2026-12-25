#!/usr/bin/env python3
"""deploy_modal_vllm.py — Deploy Qwen2.5-Coder-14B-Instruct (FP8) + Multi-LoRA on Modal Serverless.

Supports both adapter layouts inside the Modal Volume ``verilogdb-adapters``:
  - ``/adapters/kb4_orpo/adapter_config.json`` or ``/adapters/kb4_orpo/adapter/adapter_config.json``
  - ``/adapters/kb3_lora_repair/adapter_config.json`` or ``/adapters/kb3_lora_repair/adapter/adapter_config.json``

Usage:
  1) Upload adapters once from GPU Lab or Windows (the volume must exist first):
       modal volume create verilogdb-adapters
       modal volume put verilogdb-adapters ~/vlgdb/outputs/kb4_orpo/adapter /kb4_orpo
       modal volume put verilogdb-adapters ~/vlgdb/outputs/kb3_lora_repair/adapter /kb3_lora_repair

  2) Deploy serverless OpenAI-compatible vLLM endpoint (L40S 48GB, scales to $0 after 3 min idle):
       PowerShell:  $env:VERILOGDB_VLLM_API_KEY = "<random key>"; modal deploy lab_training/deploy_modal_vllm.py
       Bash:        VERILOGDB_VLLM_API_KEY="<random key>" modal deploy lab_training/deploy_modal_vllm.py

  3) Point the Camunda web app at it: TKLLS_REMOTE_URL=<printed URL>, TKLLS_REMOTE_API_KEY=<same key>
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Optional

try:
    import modal
except ImportError:  # pragma: no cover - allows importing helpers without modal installed
    modal = None  # type: ignore[assignment]

APP_NAME = "verilogdb-vllm-14b"
BASE_MODEL = "Qwen/Qwen2.5-Coder-14B-Instruct"
VLLM_PORT = 8000
MINUTES = 60


def resolve_adapter_dir(root: Path, name: str) -> Optional[str]:
    """Return adapter directory containing ``adapter_config.json`` for flat or nested layout."""
    flat = root / name
    if (flat / "adapter_config.json").is_file():
        return str(flat)
    nested = flat / "adapter"
    if (nested / "adapter_config.json").is_file():
        return str(nested)
    return None


if modal is not None:
    vllm_image = (
        modal.Image.from_registry("nvidia/cuda:12.8.0-devel-ubuntu22.04", add_python="3.12")
        .entrypoint([])
        .uv_pip_install("vllm==0.31.0")  # the version benchmarked on GPU Lab
        .env(
            {
                "VLLM_USE_FLASHINFER_SAMPLER": "0",
            }
        )
    )

    hf_cache_vol = modal.Volume.from_name("verilogdb-hf-cache", create_if_missing=True)
    vllm_cache_vol = modal.Volume.from_name("verilogdb-vllm-cache", create_if_missing=True)
    adapters_vol = modal.Volume.from_name("verilogdb-adapters", create_if_missing=True)

    _LOCAL_API_KEY = os.environ.get("VERILOGDB_VLLM_API_KEY", "").strip()
    if modal.is_local() and not _LOCAL_API_KEY:
        raise SystemExit("Set VERILOGDB_VLLM_API_KEY first: without it anyone with the URL can use your GPU.")
    _SECRETS = [modal.Secret.from_dict({"VLLM_API_KEY": _LOCAL_API_KEY})]

    app = modal.App(APP_NAME)

    @app.function(
        image=vllm_image,
        gpu="L40S",
        scaledown_window=3 * MINUTES,
        timeout=15 * MINUTES,
        max_containers=1,
        volumes={
            "/root/.cache/huggingface": hf_cache_vol,
            "/root/.cache/vllm": vllm_cache_vol,
            "/adapters": adapters_vol,
        },
        secrets=_SECRETS,
    )
    @modal.concurrent(max_inputs=16)
    @modal.web_server(port=VLLM_PORT, startup_timeout=10 * MINUTES)
    def serve() -> None:
        adapters_root = Path("/adapters")
        rtl_dir = resolve_adapter_dir(adapters_root, "kb4_orpo")
        repair_dir = resolve_adapter_dir(adapters_root, "kb3_lora_repair")

        if not rtl_dir or not repair_dir:
            raise RuntimeError(f"Missing adapter in volume verilogdb-adapters: rtl={rtl_dir}, repair={repair_dir}")
        lora_modules = [f"rtl={rtl_dir}", f"repair={repair_dir}"]

        cmd = [
            "vllm",
            "serve",
            BASE_MODEL,
            "--host",
            "0.0.0.0",
            "--port",
            str(VLLM_PORT),
            "--dtype",
            "bfloat16",
            "--quantization",
            "fp8",
            "--max-model-len",
            "6144",
            "--gpu-memory-utilization",
            "0.85",
            "--enable-prefix-caching",
            "--enforce-eager",
            "--enable-lora",
            "--max-lora-rank",
            "32",
            "--max-loras",
            "2",
            "--lora-modules",
            *lora_modules,
        ]
        # vLLM reads the key from VLLM_API_KEY itself; refuse to start an open endpoint.
        if not os.environ.get("VLLM_API_KEY", "").strip():
            raise RuntimeError("VLLM_API_KEY is missing; redeploy with VERILOGDB_VLLM_API_KEY set.")

        print(
            f"[VerilogDB Modal vLLM] base={BASE_MODEL} | "
            f"adapters={lora_modules}",
            flush=True,
        )
        subprocess.Popen(cmd)
