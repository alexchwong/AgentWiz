"""Workspace-local, structured diagnostics for one admitted CEO run."""
from __future__ import annotations

from . import history, runs, workspace
from .errors import report_internal


def usage_status(usage, sent):
    if sent is False:
        return "not_applicable"
    if usage is None or len(usage["partial"]) == 3:
        return "unreported"
    return "partial" if usage["partial"] else "reported"


class Archive:
    def __init__(self, root, run_id, credentials, **metadata):
        started = runs.utc_now()
        name = f"{started.replace(':', '-')}__{run_id}"
        self.path = root / "ceo_runs" / "standalone" / name
        self.relative = self.path.relative_to(root).as_posix()
        self.credentials = credentials
        self.error = None
        self.ready = False
        self.sequence = 0
        self.manifest = {"format_version": 1, "kind": "standalone", "run_id": run_id,
                         "started_at": started, "state": "running", **metadata}
        try:
            for directory in (self.path.parent.parent, self.path.parent, self.path, self.path / "model"):
                if directory.is_symlink():
                    raise OSError("unsafe CEO archive directory")
                directory.mkdir(mode=0o700, exist_ok=directory in self.path.parents)
            self.ready = True
            self.write(self.path, "run.json", self.manifest)
        except OSError as exc:
            self.failed(exc)

    def failed(self, exc):
        if self.error is None:
            self.error = "archive_write_failed"
            report_internal("CEO archive", exc)

    def write(self, folder, filename, row):
        if self.ready:
            try:
                payload, _ = history.redact(row, self.credentials())
                workspace.write_atomic(folder, filename, payload)
            except (OSError, ValueError) as exc:
                self.failed(exc)

    def start(self, kind, *, stage, operation, requested, repair=False, parent_operation=None):
        self.sequence += 1
        filename = f"{self.sequence:04d}__{kind}.json"
        row = {"sequence": self.sequence, "kind": kind, "stage": stage, "operation": operation,
               "parent_operation": parent_operation, "repair": repair, "requested": requested,
               "started_at": runs.utc_now(),
               "state": "running", "outcome": "unknown", "usage_status": "unknown"}
        self.write(self.path / "model", filename, row)
        return filename, row

    def update(self, entry, **fields):
        if entry is not None:
            filename, row = entry
            row.update(fields)
            self.write(self.path / "model", filename, row)

    def finish(self, entry, *, usage=None, usage_status="not_applicable", **fields):
        self.update(entry, state="finished", ended_at=runs.utc_now(), usage=usage,
                    usage_status=usage_status, **fields)

    def close(self, **fields):
        self.manifest.update(state="finished", ended_at=runs.utc_now(), model_records=self.sequence,
                             archive_error=self.error, **fields)
        self.write(self.path, "run.json", self.manifest)