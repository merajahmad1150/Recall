"""import_jobs.py -- one small framework for long imports (website, Google Drive, folder): a background thread,
a time-stamped log the web page can poll, counters, cancel, and a record on disk so a restart never loses the
history. Every line is also written to the main log file."""
import os
import json
import time
import uuid
import threading
import logging
from typing import Callable, Dict, List, Optional

from utils import paths

log = logging.getLogger("recall")
IMPORTS_DIR = os.path.join(paths.DATA, "imports")
JOBS: Dict[str, "Job"] = {}
_lock = threading.Lock()


class Cancelled(Exception):
    pass


class Job:
    def __init__(self, kind: str, title: str, params: dict):
        self.id = uuid.uuid4().hex[:10]
        self.kind, self.title, self.params = kind, title, params
        self.state = "queued"                      # queued | running | done | cancelled | error | interrupted
        self.counters: Dict[str, int] = {}
        self.lines: List[str] = []
        self.started = time.time()
        self.finished = 0.0
        self.summary = ""
        self.cancel_flag = threading.Event()
        self.extra: dict = {}

    def say(self, msg: str, level: str = "info") -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self.lines.append(line)
        if len(self.lines) > 600:
            del self.lines[:100]
        getattr(log, level, log.info)(f"IMPORT[{self.kind} {self.id}] {msg}")

    def count(self, key: str, n: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + n

    def check_cancel(self) -> None:
        if self.cancel_flag.is_set():
            raise Cancelled()

    def to_dict(self, tail: int = 80) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title, "state": self.state,
                "counters": self.counters, "log": self.lines[-tail:], "summary": self.summary,
                "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.started)),
                "seconds": round((self.finished or time.time()) - self.started), "extra": self.extra}

    def save(self) -> None:
        try:
            os.makedirs(IMPORTS_DIR, exist_ok=True)
            d = self.to_dict(tail=300)
            d["params"] = {k: v for k, v in self.params.items() if k != "password"}
            with open(os.path.join(IMPORTS_DIR, self.id + ".json"), "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
        except Exception as e:
            log.warning(f"IMPORT could not save job record: {e}")


def start(kind: str, title: str, params: dict, runner: Callable[[Job], None]) -> Job:
    job = Job(kind, title, params)
    with _lock:
        JOBS[job.id] = job

    def run():
        job.state = "running"
        job.say(f"started: {title}")
        try:
            runner(job)
            job.state = "cancelled" if job.cancel_flag.is_set() else "done"
        except Cancelled:
            job.state = "cancelled"
            job.say("cancelled by the user")
        except Exception as e:
            job.state = "error"
            job.summary = f"{type(e).__name__}: {e}"
            job.say(f"FAILED: {type(e).__name__}: {e}", "error")
            log.error("IMPORT crashed", exc_info=True)
        finally:
            job.finished = time.time()
            job.say(f"finished ({job.state}) in {round(job.finished - job.started)}s; {job.counters}")
            job.save()

    threading.Thread(target=run, name=f"import-{job.id}", daemon=True).start()
    return job


def get(job_id: str) -> Optional[Job]:
    return JOBS.get(job_id)


def list_jobs(limit: int = 15) -> List[dict]:
    live = [j.to_dict(tail=0) for j in JOBS.values()]
    seen = {d["id"] for d in live}
    old = []
    if os.path.isdir(IMPORTS_DIR):
        for fn in sorted(os.listdir(IMPORTS_DIR), reverse=True)[:limit]:
            try:
                with open(os.path.join(IMPORTS_DIR, fn), "r", encoding="utf-8") as f:
                    d = json.load(f)
                if d["id"] not in seen:
                    d["log"] = []
                    old.append(d)
            except Exception:
                continue
    allj = live + old
    allj.sort(key=lambda d: d.get("started", ""), reverse=True)
    return allj[:limit]


def cancel(job_id: str) -> bool:
    j = JOBS.get(job_id)
    if j and j.state == "running":
        j.cancel_flag.set()
        return True
    return False
