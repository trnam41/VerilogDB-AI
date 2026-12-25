"""FastAPI Web App + Dual-Mode BPMN Orchestrator (Camunda 8 Zeebe or Embedded BPMN) for Spec2RTL 14B."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import io
import os
import socket
import sys
from typing import Any, Optional, Set
import uuid
import zipfile

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

try:
    from pyzeebe import ZeebeClient, create_insecure_channel

    HAS_PYZEEBE = True
except ImportError:
    ZeebeClient = None  # type: ignore
    create_insecure_channel = None  # type: ignore
    HAS_PYZEEBE = False

CAMUNDA_WEB_DIR = os.path.dirname(os.path.abspath(__file__))
if CAMUNDA_WEB_DIR not in sys.path:
    sys.path.insert(0, CAMUNDA_WEB_DIR)

from eda_env import setup_eda_path
from job_store import create_job, get_job, list_jobs, update_job
from worker import (
    CLOUD_PROVIDERS,
    DEFAULT_REMOTE_URL,
    build_worker,
    get_cloud_api_status,
    get_local_gguf_status,
    _is_serverless_remote_url,
    probe_remote_vllm,
    run_embedded_workflow,
    set_transient_job_config,
    shutdown_local_llama,
)

MAX_PROMPT_CHARS = 15000


def _max_concurrent_jobs() -> int:
    try:
        return max(1, int(os.environ.get("MAX_CONCURRENT_JOBS", "4").strip()))
    except ValueError:
        return 4

ZEEBE_ADDRESS = os.environ.get("ZEEBE_ADDRESS", "localhost:26500")
OPERATE_URL = os.environ.get("OPERATE_URL", "http://localhost:8080")
BPMN_PATH = os.path.join(CAMUNDA_WEB_DIR, "spec2rtl_process.bpmn")
STATIC_DIR = os.path.join(CAMUNDA_WEB_DIR, "static")

_zeebe_client: Optional[Any] = None
_worker_task: Optional[asyncio.Task] = None
_bpmn_deployed: bool = False
_embedded_tasks: Set[asyncio.Task] = set()


def _configured_engine_mode() -> str:
    return os.environ.get("CAMUNDA_ENGINE_MODE", "auto").strip().lower()


def _parse_host_port(address: str) -> tuple[str, int]:
    raw = (address or "localhost:26500").strip()
    if ":" in raw:
        host, port_str = raw.rsplit(":", 1)
        try:
            return host.strip() or "localhost", int(port_str.strip())
        except ValueError:
            pass
    return raw, 26500


def _is_zeebe_reachable(address: str, timeout: float = 0.45) -> bool:
    host, port = _parse_host_port(address)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


async def _ensure_camunda_ready() -> bool:
    global _zeebe_client, _worker_task, _bpmn_deployed
    if not HAS_PYZEEBE or _configured_engine_mode() == "embedded":
        return False

    reachable = await asyncio.to_thread(_is_zeebe_reachable, ZEEBE_ADDRESS, 0.45)
    if not reachable:
        _bpmn_deployed = False
        return False

    if _zeebe_client is None:
        channel = create_insecure_channel(grpc_address=ZEEBE_ADDRESS)
        _zeebe_client = ZeebeClient(channel)

    if not _bpmn_deployed:
        try:
            await _zeebe_client.deploy_resource(BPMN_PATH)
            _bpmn_deployed = True
            print(f"[Camunda] Deployed BPMN: {BPMN_PATH}")
        except Exception as exc:
            print(f"[Camunda] Deploy BPMN unavailable ({exc})")
            _bpmn_deployed = False
            return False

    if _worker_task is None or _worker_task.done():
        worker = build_worker(ZEEBE_ADDRESS)
        _worker_task = asyncio.create_task(worker.work())

    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_eda_path()
    ready = await _ensure_camunda_ready()
    mode_label = "Camunda 8 Zeebe + Operate" if ready else "Embedded BPMN Engine (Portable)"
    print(f"[Spec2RTL Web] Active orchestrator: {mode_label}")

    yield

    for t in list(_embedded_tasks):
        if not t.done():
            t.cancel()
    if _worker_task and not _worker_task.done():
        _worker_task.cancel()
        try:
            await _worker_task
        except asyncio.CancelledError:
            pass
    shutdown_local_llama()


app = FastAPI(title="Spec2RTL 14B x Camunda 8 Web App", lifespan=lifespan)
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class GenerateRequest(BaseModel):
    prompt: str
    backend_mode: str = "auto"
    remote_url: str = ""
    api_key: str = ""
    api_model: str = ""
    api_provider: str = ""
    api_base_url: str = ""
    remote_api_key: str = ""
    custom_tb: str = ""
    tb_top: str = ""
    engine_mode: str = "auto"
    use_distilled: bool = True
    review: bool = False  # stop after planning and wait for approval
    job_id: str = ""  # approve the plan of this waiting job and build it


@app.get("/", response_class=HTMLResponse)
async def index():
    index_path = os.path.join(STATIC_DIR, "index.html")
    with open(index_path, "r", encoding="utf-8") as f:
        return HTMLResponse(f.read(), headers={"Cache-Control": "no-store"})


@app.get("/api/health")
async def health(remote_url: str = ""):
    tools = setup_eda_path()
    camunda_ready = await _ensure_camunda_ready()
    eff_remote = (remote_url or os.getenv("TKLLS_REMOTE_URL", "") or DEFAULT_REMOTE_URL).strip()
    if _is_serverless_remote_url(eff_remote):
        # The page polls every 10 s; probing would wake the GPU and keep it billed around the clock.
        remote_status = {"ok": False, "url": eff_remote, "models": [], "serverless": True}
    else:
        remote_status = await asyncio.to_thread(probe_remote_vllm, eff_remote, 0.4)
    local_status = await asyncio.to_thread(get_local_gguf_status)
    cloud_status = get_cloud_api_status()
    return {
        "engine_mode": "camunda_zeebe" if camunda_ready else "embedded_bpmn",
        "configured_engine_mode": _configured_engine_mode(),
        "zeebe_address": ZEEBE_ADDRESS,
        "operate_url": OPERATE_URL,
        "bpmn_deployed": camunda_ready,
        "pyzeebe_installed": HAS_PYZEEBE,
        "remote_vllm": remote_status,
        "local_gguf": local_status,
        "cloud_api": cloud_status,
        "cloud_providers": list(CLOUD_PROVIDERS.keys()),
        "openai_configured": bool(cloud_status.get("configured")),
        "tools": {k: bool(v) for k, v in tools.items()},
    }


@app.get("/api/jobs")
async def get_recent_jobs(limit: int = 20):
    return {"jobs": list_jobs(limit=limit)}


@app.post("/api/upload-spec")
async def upload_spec_file(file: UploadFile = File(...)):
    filename = file.filename or "spec.txt"
    ext = os.path.splitext(filename)[1].lower()
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="File rỗng, không có nội dung.")
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File quá lớn (tối đa 10 MB).")

    text = ""
    try:
        if ext == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            pages = [(page.extract_text() or "").strip() for page in reader.pages]
            text = "\n\n".join(p for p in pages if p)
        elif ext == ".docx":
            from docx import Document

            doc = Document(io.BytesIO(data))
            parts = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
            text = "\n".join(parts)
        else:
            if b"\x00" in data[:4096]:
                raise HTTPException(
                    status_code=400, detail=f"Định dạng '{ext or 'binary'}' không phải file văn bản."
                )
            text = data.decode("utf-8", errors="replace").strip()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Không đọc được file '{filename}': {exc}")

    if not text.strip():
        raise HTTPException(status_code=400, detail=f"Không trích xuất được chữ từ file '{filename}'.")

    return {"filename": filename, "text": text}


@app.post("/api/generate")
async def start_generation(req: GenerateRequest):
    approved = get_job(req.job_id) if req.job_id else None
    if req.job_id and approved is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    prompt = (approved["prompt"] if approved else req.prompt).strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="Đặc tả mạch (prompt) không được để trống.")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Đặc tả mạch quá dài ({len(prompt)} ký tự, tối đa {MAX_PROMPT_CHARS} ký tự).",
        )

    req_engine = (req.engine_mode or _configured_engine_mode() or "auto").strip().lower()
    use_camunda = False
    if req_engine != "embedded":
        use_camunda = await _ensure_camunda_ready()
    if req_engine == "camunda" and not use_camunda:
        raise HTTPException(
            status_code=503,
            detail="Camunda Zeebe chưa sẵn sàng trên localhost:26500. Hãy bật Docker hoặc chuyển sang Embedded BPMN.",
        )

    # Planning for review runs here; the BPMN process starts once the plan is approved.
    use_camunda = use_camunda and not req.review

    if not use_camunda:
        active_embedded = len([t for t in _embedded_tasks if not t.done()])
        if active_embedded >= _max_concurrent_jobs():
            raise HTTPException(
                status_code=429,
                detail="Hệ thống đang xử lý tối đa lượt thiết kế đồng thời, vui lòng thử lại sau vài giây.",
            )

    eff_remote = (req.remote_url or os.getenv("TKLLS_REMOTE_URL", "") or DEFAULT_REMOTE_URL).strip()
    active_engine = "camunda_zeebe" if use_camunda else "embedded_bpmn"

    if approved:
        job_id = approved["job_id"]
        # No await between this check and the update, so a double click cannot start the job twice.
        if (get_job(job_id) or {}).get("status") != "awaiting_review":
            raise HTTPException(status_code=409, detail="Đặc tả này đã được duyệt hoặc chưa lập xong.")
        update_job(job_id, status="running", engine_mode=active_engine, backend_mode=req.backend_mode, remote_url=eff_remote)
    else:
        job_id = uuid.uuid4().hex[:10]
        create_job(
            job_id,
            prompt,
            use_distilled=req.use_distilled,
            engine_mode=active_engine,
            backend_mode=req.backend_mode,
            remote_url=eff_remote,
        )

    if use_camunda and _zeebe_client is not None:
        set_transient_job_config(
            job_id,
            backend_mode=req.backend_mode,
            remote_url=eff_remote,
            api_key=req.api_key,
            api_model=req.api_model,
            api_provider=req.api_provider,
            api_base_url=req.api_base_url,
            remote_api_key=req.remote_api_key,
            custom_tb=req.custom_tb,
            tb_top=req.tb_top,
        )
        try:
            res = await _zeebe_client.run_process(
                bpmn_process_id="spec2rtl_process",
                variables={
                    "job_id": job_id,
                    "prompt": prompt,
                    "rejected": False,
                    "passed": False,
                    "retry_count": 0,
                },
            )
            process_key = str(getattr(res, "process_instance_key", "") or res)
            update_job(job_id, process_instance_key=process_key, status="running")
        except Exception as exc:
            update_job(job_id, status="error", step_label=f"Camunda error: {exc}")
            raise HTTPException(status_code=500, detail=f"Không khởi chạy được Camunda BPMN: {exc}")
    else:
        process_key = f"emb-{job_id}"
        update_job(job_id, process_instance_key=process_key, status="running")
        task = asyncio.create_task(
            asyncio.to_thread(
                run_embedded_workflow,
                job_id,
                prompt,
                req.backend_mode,
                eff_remote,
                req.api_key,
                req.api_model,
                req.custom_tb,
                req.tb_top,
                None,
                req.api_provider,
                req.api_base_url,
                req.remote_api_key,
                req.review and not approved,
            )
        )
        _embedded_tasks.add(task)
        task.add_done_callback(_embedded_tasks.discard)

    return {
        "job_id": job_id,
        "process_instance_key": process_key,
        "engine_mode": active_engine,
        "operate_url": OPERATE_URL,
    }


@app.get("/api/status/{job_id}")
async def get_status(job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    job["operate_url"] = OPERATE_URL
    return job


@app.get("/api/download/{job_id}/{kind}")
async def download_artifact(job_id: str, kind: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")

    module_name = job.get("module_name") or "circuit"
    if kind == "verilog":
        code = job.get("verilog_code", "")
        return Response(
            content=code,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{module_name}.v"'},
        )
    if kind == "testbench":
        code = job.get("testbench_code", "")
        return Response(
            content=code,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="tb_{module_name}.v"'},
        )
    if kind == "svg":
        svg = job.get("logic_svg", "")
        return Response(
            content=svg,
            media_type="image/svg+xml",
            headers={"Content-Disposition": f'attachment; filename="{module_name}.svg"'},
        )
    if kind == "bdf":
        bdf_path = job.get("bdf_path", "")
        if not bdf_path or not os.path.exists(bdf_path):
            raise HTTPException(status_code=404, detail="BDF file not available.")
        return FileResponse(bdf_path, filename=os.path.basename(bdf_path))
    if kind == "vcd":
        vcd_path = job.get("vcd_path", "")
        if not vcd_path or not os.path.exists(vcd_path):
            raise HTTPException(status_code=404, detail="VCD file not available.")
        return FileResponse(vcd_path, filename=os.path.basename(vcd_path))
    if kind == "all":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            if job.get("verilog_code"):
                zf.writestr(f"src/{module_name}.v", job["verilog_code"])
            if job.get("testbench_code"):
                zf.writestr(f"sim/tb_{module_name}.v", job["testbench_code"])
            if job.get("logic_svg"):
                zf.writestr(f"diagram/{module_name}.svg", job["logic_svg"])
            vcd_path = job.get("vcd_path", "")
            if vcd_path and os.path.exists(vcd_path):
                zf.write(vcd_path, f"sim/{os.path.basename(vcd_path)}")
            run_dir = job.get("run_dir", "")
            if run_dir:
                contract_file = os.path.join(run_dir, "contract.json")
                if os.path.isfile(contract_file):
                    zf.write(contract_file, "contract.json")
            quartus_dir = job.get("quartus_dir", "")
            if not quartus_dir or not os.path.isdir(quartus_dir):
                bdf_path = job.get("bdf_path", "")
                if bdf_path and os.path.exists(bdf_path):
                    quartus_dir = os.path.dirname(bdf_path)
            if quartus_dir and os.path.isdir(quartus_dir):
                for root, _, files in os.walk(quartus_dir):
                    for fname in files:
                        fpath = os.path.join(root, fname)
                        rel = os.path.relpath(fpath, quartus_dir)
                        zf.write(fpath, f"quartus/{module_name}/{rel}")
        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{module_name}_bundle.zip"'},
        )

    raise HTTPException(status_code=400, detail="Invalid artifact kind.")
