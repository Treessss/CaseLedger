"""In-process background jobs for the large 4PX category PDF.

The PDF fetch can take minutes (hundreds of labels).  A normal HTTP request then
looks like a frozen page or is aborted by the browser.  The job keeps the request
short, exposes real progress, and serves the finished bytes through a separate
download URL.
"""

from datetime import datetime
import threading
import time
import uuid

from flask import current_app

_JOBS = {}
_LOCK = threading.Lock()
_TTL_SECONDS = 15 * 60


def _cleanup(now=None):
    now = now or time.time()
    expired = [key for key, job in _JOBS.items()
               if now - job.get("created_ts", now) > _TTL_SECONDS]
    for key in expired:
        _JOBS.pop(key, None)


def _update(job_id, **changes):
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            job.update(changes)


def _run(app, job_id, shop_id, day, start_time, variant_key=None, bundle_all=False):
    with app.app_context():
        try:
            from app.services.shipping_batch_pdf_service import (
                build_categories_bundle_zip, build_categories_pdf,
            )

            def progress(phase, done, total):
                percent = 5
                if total:
                    percent = min(95, 10 + int(done / total * 80))
                _update(job_id, phase=phase, done=done, total=total, progress=percent)

            if bundle_all:
                content, filename = build_categories_bundle_zip(
                    shop_id, day, start_time=start_time, progress=progress,
                )
            else:
                content, filename = build_categories_pdf(
                    shop_id, day, start_time=start_time, variant_key=variant_key, progress=progress,
                )
            _update(job_id, status="done", phase="生成完成", progress=100,
                    content=content, filename=filename,
                    finished_at=datetime.utcnow().isoformat())
        except Exception as exc:  # noqa: BLE001 - report the failure to the polling UI
            _update(job_id, status="failed", phase="生成失败", error=str(exc)[:500],
                    finished_at=datetime.utcnow().isoformat())


def start(shop_id, day, start_time="07:00", variant_key=None, bundle_all=False):
    _cleanup()
    job_id = uuid.uuid4().hex
    app = current_app._get_current_object()
    with _LOCK:
        _JOBS[job_id] = {
            "id": job_id, "status": "running", "progress": 0, "phase": "排队中",
            "done": 0, "total": 0, "error": None, "filename": None,
            "content": None, "created_ts": time.time(),
            "finished_at": None, "download_token": uuid.uuid4().hex,
        }
    threading.Thread(target=_run, args=(app, job_id, shop_id, day, start_time, variant_key, bundle_all), daemon=True).start()
    return job_id


def get(job_id):
    _cleanup()
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return None
        result = {key: value for key, value in job.items() if key != "content"}
        result["download_url"] = (
            f"/api/shipping/label-download/{job_id}/{job['download_token']}"
            if job.get("status") == "done" else None
        )
        return result


def take_content(job_id, token=None):
    with _LOCK:
        job = _JOBS.get(job_id)
        if (job is None or job.get("status") != "done" or job.get("content") is None
                or (token is not None and token != job.get("download_token"))):
            return None
        content = job["content"]
        filename = job.get("filename") or "4px-labels.pdf"
        _JOBS.pop(job_id, None)
        return content, filename
