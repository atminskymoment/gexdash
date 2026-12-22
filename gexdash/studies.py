"""User studies: thinkScript scripts saved for the Chart view.

Each study is a name, its script, any input values the reader changed, and
whether it is on. They are kept in Postgres when ``GEXDASH_DATABASE_URL`` is
set (``db.py``), else in ``$GEXDASH_HOME/studies.json`` (``~/.gexdash`` by
default), resolved per call and created on the first save, so importing
this module touches nothing. A script is parsed before it is saved: one that
cannot run is refused with its line and column rather than stored broken.

``evaluate_for_chart`` runs the studies over the Chart view's bars, warm-up
history included, and trims each plot to the bars on screen, the same way
``technicals.compute`` trims its own series.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path

import numpy as np

from . import db, thinkscript
from .thinkscript import ThinkScriptError

MAX_STUDIES = 50
MAX_NAME = 60

_lock = threading.Lock()


def studies_path() -> Path:
    """Resolved per call, so GEXDASH_HOME is honoured after import."""
    return Path(os.environ.get("GEXDASH_HOME", Path.home() / ".gexdash")) / "studies.json"


class StudyNotFound(KeyError):
    pass


def _load() -> list[dict]:
    pg = db.pg_store()
    if pg is not None:
        return [s for s in pg.load_studies() if isinstance(s, dict) and "id" in s and "script" in s]
    path = studies_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    items = data.get("studies") if isinstance(data, dict) else None
    return [s for s in items or [] if isinstance(s, dict) and "id" in s and "script" in s]


def _save(items: list[dict]) -> None:
    pg = db.pg_store()
    if pg is not None:
        pg.save_studies(items)
        return
    path = studies_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"studies": items}, indent=2))
    os.replace(tmp, path)


def _clean_name(name, script: str) -> str:
    name = " ".join(str(name or "").split())[:MAX_NAME]
    if name:
        return name
    # Untitled: the first comment line, as a thinkorswim export usually has one.
    for line in script.splitlines():
        text = line.strip().lstrip("#").strip()
        if text:
            return text[:MAX_NAME]
    return "Study"


def _clean_inputs(script: thinkscript.Script, inputs) -> dict:
    """Keep the overrides the script has, each checked against its type."""
    if not inputs:
        return {}
    if not isinstance(inputs, dict):
        raise ThinkScriptError("inputs must be an object of name: value")
    out = {}
    for name, value in inputs.items():
        spec = script.inputs.get(str(name).lower())
        if spec is None:
            continue
        v = thinkscript._coerce_input(spec, value)
        if spec.kind == "number":
            v = int(v) if float(v) == int(v) else float(v)
        elif spec.kind in ("price", "averagetype"):
            v = next(o for o in spec.options if o.lower() == str(v).lower())
        out[spec.name] = v
    return out


def describe(item: dict) -> dict:
    """A stored study with what its script declares, or why it cannot run."""
    out = {k: item.get(k) for k in ("id", "name", "script", "inputs", "enabled", "updated")}
    out["inputs"] = out["inputs"] or {}
    out["enabled"] = bool(out["enabled"])
    try:
        out["summary"] = _parse(item["script"]).summary()
        out["error"] = None
    except ThinkScriptError as exc:
        out["summary"] = None
        out["error"] = exc.to_dict()
    return out


def list_studies() -> list[dict]:
    with _lock:
        return [describe(s) for s in _load()]


def _parse(script: str) -> thinkscript.Script:
    """thinkscript.parse, with any unexpected failure reported as a script error."""
    try:
        return thinkscript.parse(script)
    except ThinkScriptError:
        raise
    except Exception as exc:
        raise ThinkScriptError(f"the script could not be read ({type(exc).__name__})") from None


def check(script: str) -> dict:
    """Parse only: the editor's live check."""
    try:
        return {"ok": True, "summary": _parse(str(script)).summary()}
    except ThinkScriptError as exc:
        return {"ok": False, "error": exc.to_dict()}


def create(payload: dict) -> dict:
    script_text = str(payload.get("script") or "")
    if not script_text.strip():
        raise ThinkScriptError("the script is empty")
    script = _parse(script_text)
    inputs = _clean_inputs(script, payload.get("inputs"))
    with _lock:
        items = _load()
        if len(items) >= MAX_STUDIES:
            raise ThinkScriptError(f"at most {MAX_STUDIES} studies can be saved")
        item = {
            "id": secrets.token_hex(5),
            "name": _clean_name(payload.get("name"), script_text),
            "script": script_text,
            "inputs": inputs,
            "enabled": bool(payload.get("enabled", True)),
            "updated": int(time.time()),
        }
        items.append(item)
        _save(items)
    return describe(item)


def update(study_id: str, payload: dict) -> dict:
    with _lock:
        items = _load()
        item = next((s for s in items if s["id"] == study_id), None)
        if item is None:
            raise StudyNotFound(study_id)
        script_text = str(payload["script"]) if "script" in payload else item["script"]
        script = _parse(script_text)
        if "script" in payload:
            if not script_text.strip():
                raise ThinkScriptError("the script is empty")
            item["script"] = script_text
        if "name" in payload:
            item["name"] = _clean_name(payload["name"], script_text)
        # New inputs replace the old; a changed script drops overrides it no longer has.
        item["inputs"] = _clean_inputs(script, payload["inputs"] if "inputs" in payload else item.get("inputs"))
        if "enabled" in payload:
            item["enabled"] = bool(payload["enabled"])
        item["updated"] = int(time.time())
        _save(items)
    return describe(item)


def delete(study_id: str) -> None:
    with _lock:
        items = _load()
        kept = [s for s in items if s["id"] != study_id]
        if len(kept) == len(items):
            raise StudyNotFound(study_id)
        _save(kept)


def _clean(values: np.ndarray) -> list:
    """NaN and infinities to null; ten significant figures, so a study on a
    tiny scale (a return per share of volume) keeps its shape."""
    return [None if not np.isfinite(v) else float(f"{v:.10g}") for v in values]


def evaluate_for_chart(ids: list[str], bars, *, first: int, aggregation_ms: int) -> list[dict]:
    """Each requested study over the chart's bars, trimmed to the window.

    ``bars`` is the full fetched series (warm-up included, contract changes
    already adjusted), ``first`` the index of the first bar drawn. A study that
    cannot run comes back with ``error`` set; the chart draws without it.
    """
    stored = {s["id"]: s for s in _load()}
    out = []
    for sid in ids:
        item = stored.get(sid)
        if item is None:
            out.append({"id": sid, "name": sid, "error": {"message": "no such study", "text": "no such study"}})
            continue
        block = {"id": sid, "name": item.get("name", sid), "lower": True, "plots": [], "labels": [],
                 "notes": [], "error": None}
        try:
            script = _parse(item["script"])
            block["lower"] = script.lower
            result = thinkscript.evaluate(
                script,
                thinkscript.Bars(bars.open, bars.high, bars.low, bars.close, bars.volume,
                                 aggregation_ms=aggregation_ms, window_start=first),
                item.get("inputs") or {},
            )
        except ThinkScriptError as exc:
            block["error"] = exc.to_dict()
            out.append(block)
            continue
        except Exception as exc:     # never let one study take the chart down
            msg = f"the study could not run ({type(exc).__name__})"
            block["error"] = {"message": msg, "line": None, "col": None, "text": msg}
            out.append(block)
            continue
        block["plots"] = [{**{k: p[k] for k in ("name", "color", "weight", "style", "hidden")},
                           "values": _clean(p["values"][first:])} for p in result.plots]
        block["labels"] = result.labels
        block["notes"] = result.notes
        out.append(block)
    return out
