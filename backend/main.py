import shutil
import tempfile
import threading
import uuid
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import auth
import excel_fill
import extract
import intake_store

app = FastAPI()

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
app.mount("/static", StaticFiles(directory=FRONTEND_DIR / "assets"), name="static")

# upload_id -> {"tmp_dir": Path, "files": {doc_key: Path}}
_uploads: dict[str, dict] = {}
_uploads_lock = threading.Lock()

# job_id -> {"status": "running"|"done"|"error", "progress": 0-100, "result": dict|None, "error": str|None}
# 后台线程跑提取，前端轮询这个job状态，进度是真实的分步进度（每份文件OCR完+最后
# 归纳推理完各算一步），不是假动画。
_extract_jobs: dict[str, dict] = {}
_extract_jobs_lock = threading.Lock()


def _run_extract_job(job_id: str, kind: str, upload_id: str, files: dict[str, Path], role: str | None) -> None:
    def progress_cb(pct: int) -> None:
        with _extract_jobs_lock:
            if job_id in _extract_jobs:
                _extract_jobs[job_id]["progress"] = pct

    try:
        if kind == "company":
            fields = extract.extract_company_docs(files, progress_cb=progress_cb)
        else:
            fields = extract.extract_person_docs(files, role, progress_cb=progress_cb)
        fields["upload_id"] = upload_id
        with _extract_jobs_lock:
            if job_id in _extract_jobs:
                _extract_jobs[job_id]["status"] = "done"
                _extract_jobs[job_id]["progress"] = 100
                _extract_jobs[job_id]["result"] = fields
    except Exception as e:
        with _extract_jobs_lock:
            if job_id in _extract_jobs:
                _extract_jobs[job_id]["status"] = "error"
                _extract_jobs[job_id]["error"] = str(e)


def _stage_files(prefix: str, files: dict[str, UploadFile | None]) -> tuple[str, dict[str, Path]]:
    upload_id = f"{prefix}_{uuid.uuid4().hex[:12]}"
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"intake_{upload_id}_"))
    saved: dict[str, Path] = {}
    for doc_key, upload in files.items():
        if upload is None or not upload.filename:
            saved[doc_key] = None
            continue
        dest = tmp_dir / f"{doc_key}{Path(upload.filename).suffix}"
        with dest.open("wb") as out:
            shutil.copyfileobj(upload.file, out)
        saved[doc_key] = dest
    with _uploads_lock:
        _uploads[upload_id] = {"tmp_dir": tmp_dir, "files": saved}
    return upload_id, saved


def _get_staged_files(upload_id: str | None) -> dict[str, Path]:
    if not upload_id:
        return {}
    with _uploads_lock:
        entry = _uploads.get(upload_id)
    return entry["files"] if entry else {}


# ---------------------------------------------------------------------------
# 公开路由：客户填报页
# ---------------------------------------------------------------------------


@app.get("/", response_class=HTMLResponse)
async def index():
    return (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")


@app.post("/api/extract/company")
async def api_extract_company(
    aoa: UploadFile | None = File(None),
    ci: UploadFile | None = File(None),
    br: UploadFile | None = File(None),
    nnc1: UploadFile | None = File(None),
):
    upload_id, saved = _stage_files("company", {"aoa": aoa, "ci": ci, "br": br, "nnc1": nnc1})
    job_id = uuid.uuid4().hex
    with _extract_jobs_lock:
        _extract_jobs[job_id] = {"status": "running", "progress": 0, "result": None, "error": None}
    threading.Thread(
        target=_run_extract_job, args=(job_id, "company", upload_id, saved, None), daemon=True
    ).start()
    return JSONResponse({"job_id": job_id})


@app.post("/api/extract/person")
async def api_extract_person(
    role: str = Form(...),
    id_front: UploadFile | None = File(None),
    id_back: UploadFile | None = File(None),
    passport: UploadFile | None = File(None),
    cpf_certificate: UploadFile | None = File(None),
    proof_of_address: UploadFile | None = File(None),
):
    if role not in ("ubo", "administrador"):
        raise HTTPException(status_code=400, detail="role必须是ubo或administrador")
    upload_id, saved = _stage_files(
        role,
        {
            "id_front": id_front,
            "id_back": id_back,
            "passport": passport,
            "cpf_certificate": cpf_certificate,
            "proof_of_address": proof_of_address,
        },
    )
    job_id = uuid.uuid4().hex
    with _extract_jobs_lock:
        _extract_jobs[job_id] = {"status": "running", "progress": 0, "result": None, "error": None}
    threading.Thread(
        target=_run_extract_job, args=(job_id, "person", upload_id, saved, role), daemon=True
    ).start()
    return JSONResponse({"job_id": job_id})


@app.get("/api/extract/jobs/{job_id}")
async def api_extract_job_status(job_id: str):
    with _extract_jobs_lock:
        job = _extract_jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="未找到该识别任务")
        resp = {"status": job["status"], "progress": job["progress"]}
        if job["status"] == "done":
            resp["result"] = job["result"]
        elif job["status"] == "error":
            resp["error"] = job["error"]
    return JSONResponse(resp)


@app.post("/api/submit")
async def api_submit(request: Request):
    body = await request.json()

    client_data = {
        "company": body.get("company", {}),
        "holding": body.get("holding", {}),
        "ubo": body.get("ubo", {}),
    }

    administrador_same_as_ubo = bool(body.get("administrador_same_as_ubo"))
    if administrador_same_as_ubo:
        client_data["administrador"] = excel_fill.build_administrador_from_ubo(client_data["ubo"])
    else:
        client_data["administrador"] = body.get("administrador", {})

    original_client_data = {k: dict(v) for k, v in client_data.items()}
    client_data = extract.translate_client_data_to_english(client_data)
    translated = client_data != original_client_data

    uploaded_files: dict[str, Path] = {}
    for prefix, upload_id_key in (
        ("holding", "holding_upload_id"),
        ("ubo", "ubo_upload_id"),
        ("admin", "administrador_upload_id"),
    ):
        if prefix == "admin" and administrador_same_as_ubo:
            continue
        staged = _get_staged_files(body.get(upload_id_key))
        for doc_key, path in staged.items():
            if path is not None:
                uploaded_files[f"{prefix}_{doc_key}"] = path

    submission_id = intake_store.new_submission_id()
    intake_store.save_submission(
        submission_id,
        client_data,
        uploaded_files,
        original_data=original_client_data if translated else None,
    )

    for upload_id_key in ("holding_upload_id", "ubo_upload_id", "administrador_upload_id"):
        upload_id = body.get(upload_id_key)
        if upload_id:
            with _uploads_lock:
                entry = _uploads.pop(upload_id, None)
            if entry:
                shutil.rmtree(entry["tmp_dir"], ignore_errors=True)

    return JSONResponse({"ok": True, "submission_id": submission_id})


# ---------------------------------------------------------------------------
# 内部路由：/admin 后台，需要登录
# ---------------------------------------------------------------------------


@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    return (FRONTEND_DIR / "admin.html").read_text(encoding="utf-8")


@app.post("/api/admin/login")
async def api_admin_login(request: Request):
    body = await request.json()
    if not auth.check_password(body.get("password", "")):
        raise HTTPException(status_code=401, detail="密码错误")
    token = auth.make_session_token()
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        auth.SESSION_COOKIE_NAME,
        token,
        max_age=auth.SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=auth.cookie_secure(),
    )
    return resp


@app.post("/api/admin/logout")
async def api_admin_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.SESSION_COOKIE_NAME)
    return resp


@app.get("/api/admin/submissions")
async def api_admin_submissions(request: Request):
    auth.require_admin(request)
    return JSONResponse(intake_store.list_submissions())


@app.get("/api/admin/submissions/{submission_id}")
async def api_admin_submission_detail(submission_id: str, request: Request):
    auth.require_admin(request)
    data = intake_store.get_submission(submission_id)
    if data is None:
        raise HTTPException(status_code=404, detail="未找到该客户提交记录")
    return JSONResponse(data)


@app.get("/api/admin/submissions/{submission_id}/excel")
async def api_admin_submission_excel(submission_id: str, request: Request):
    auth.require_admin(request)
    path = intake_store.get_excel_path(submission_id)
    if path is None:
        raise HTTPException(status_code=404, detail="未找到生成的Excel文件")
    return FileResponse(path, filename=path.name)


@app.get("/api/admin/submissions/{submission_id}/files/{doc_key}")
async def api_admin_submission_file(submission_id: str, doc_key: str, request: Request):
    auth.require_admin(request)
    path = intake_store.get_upload_path(submission_id, doc_key)
    if path is None:
        raise HTTPException(status_code=404, detail="未找到该文件")
    return FileResponse(path, filename=path.name)


@app.delete("/api/admin/submissions/{submission_id}")
async def api_admin_delete_submission(submission_id: str, request: Request):
    auth.require_admin(request)
    ok = intake_store.delete_submission(submission_id)
    if not ok:
        raise HTTPException(status_code=404, detail="未找到该客户提交记录")
    return JSONResponse({"ok": True})


@app.get("/api/admin/submissions/{submission_id}/export-hague")
async def api_admin_export_hague(submission_id: str, request: Request, background_tasks: BackgroundTasks):
    auth.require_admin(request)
    try:
        zip_path, filename = intake_store.build_hague_apostille_zip(submission_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    background_tasks.add_task(shutil.rmtree, zip_path.parent, ignore_errors=True)
    return FileResponse(zip_path, filename=filename, media_type="application/zip")


@app.get("/api/admin/submissions/{submission_id}/export-poa")
async def api_admin_export_poa(submission_id: str, request: Request, background_tasks: BackgroundTasks):
    auth.require_admin(request)
    try:
        zip_path, filename = intake_store.build_poa_zip(submission_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    background_tasks.add_task(shutil.rmtree, zip_path.parent, ignore_errors=True)
    return FileResponse(zip_path, filename=filename, media_type="application/zip")
