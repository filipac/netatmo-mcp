"""Timed actions: stored in a JSON file, run by a background loop.

A job is {id, run_at (unix), action, args, note, status, attempts, created_at, result}.
Status: pending -> done | failed | cancelled. A job that is overdue (the server was
down at its time) still runs when the server is back: for heating, late beats never.
"""
import asyncio
import json
import secrets
import time
from pathlib import Path

RETRY_EVERY_SEC = 300
MAX_ATTEMPTS = 12          # one hour of retries, then the job is marked failed
KEEP_FINISHED_SEC = 60 * 86400


class JobStore:
    def __init__(self, path):
        self.path = Path(path)
        self.jobs = json.loads(self.path.read_text()) if self.path.exists() else []

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.jobs, indent=1))
        tmp.replace(self.path)

    def add(self, run_at, action, args, note=""):
        job = {"id": secrets.token_hex(4), "run_at": int(run_at), "action": action, "args": args, "note": note,
               "status": "pending", "attempts": 0, "created_at": int(time.time()), "result": None}
        self.jobs.append(job)
        self._save()
        return job

    def get(self, job_id):
        return next((j for j in self.jobs if j["id"] == job_id), None)

    def cancel(self, job_id):
        job = self.get(job_id)
        if job and job["status"] == "pending":
            job.update(status="cancelled", result="cancelled before it ran", finished_at=int(time.time()))
            self._save()
        return job

    def due(self, now=None):
        now = now or time.time()
        return [j for j in self.jobs if j["status"] == "pending" and j.get("next_try", j["run_at"]) <= now]

    def finish(self, job, ok, result):
        job["attempts"] += 1
        if ok:
            job.update(status="done", result=result, finished_at=int(time.time()))
        elif job["attempts"] >= MAX_ATTEMPTS:
            job.update(status="failed", result=result, finished_at=int(time.time()))
        else:
            job.update(result=f"attempt {job['attempts']} failed: {result}", next_try=int(time.time()) + RETRY_EVERY_SEC)
        cutoff = time.time() - KEEP_FINISHED_SEC
        self.jobs = [j for j in self.jobs if j["status"] == "pending" or j.get("finished_at", cutoff + 1) > cutoff]
        self._save()


async def run_forever(store, execute, notify, every=20):
    """execute(job) -> result text, raising on failure. notify(title, text) is best effort."""
    while True:
        for job in store.due():
            late = time.time() - job["run_at"]
            try:
                result = await execute(job)
                if late > 600:
                    result += f" (ran {int(late // 60)} min late: the server was not running at the planned time)"
                store.finish(job, True, result)
            except Exception as e:  # a failed action must never stop the loop
                store.finish(job, False, str(e))
            if job["status"] in ("done", "failed"):
                await notify(f"Heating: timed action {'done' if job['status'] == 'done' else 'FAILED'}",
                             f"{job.get('note') or job['action']}: {job['result']}")
        await asyncio.sleep(every)
