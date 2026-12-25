"""Module B: Structured Run History, Anomaly Clustering, Baseline Diff, and Interactive Single-File HTML Reports."""

from __future__ import annotations

from datetime import datetime
import html as _html
import json
import os
import re
import threading
from typing import Any, Iterable, Optional
import uuid

from stressterm import __version__
from stressterm.engine import LogEntry, WatchRule, format_duration

_PREFIX_PROGRESS_RE = re.compile(r"^\s*[\[\(]\s*\d+\s*/\s*\d+(?:\s*\|[^\]\)]*)?[\]\)]\s*")
_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b|\b\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\b")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_NUM_RE = re.compile(r"(?<![A-Za-z0-9_])-?\d+(?:\.\d+)?")
_WS_RE = re.compile(r"\s+")


def normalize_anomaly_signature(text: str, rule: str = "") -> str:
    """Normalize dynamic tokens (timestamps, numbers, hex, UUIDs) into a stable cluster signature."""
    s = str(text or "").strip()
    s = _PREFIX_PROGRESS_RE.sub("", s)
    s = _UUID_RE.sub("<UUID>", s)
    s = _TS_RE.sub("<TS>", s)
    s = _IP_RE.sub("<IP>", s)
    s = _HEX_RE.sub("<HEX>", s)
    s = _NUM_RE.sub("<N>", s)
    s = _WS_RE.sub(" ", s).strip()
    if len(s) > 140:
        s = s[:137] + "..."
    prefix = str(rule or "ANOMALY").strip().upper()
    return f"{prefix} | {s}" if s else prefix


def cluster_anomalies(entries: Iterable[tuple[str, LogEntry]]) -> list[dict[str, Any]]:
    """Group anomaly LogEntries by normalized signature + channel + rule."""
    buckets: dict[str, dict[str, Any]] = {}
    for channel, entry in entries:
        ch = str(channel or "script")
        rule = str(entry.anomaly_rule or "ERROR")
        sig = normalize_anomaly_signature(entry.text, rule)
        key = f"{ch}|{rule}|{sig}"
        bucket = buckets.get(key)
        if bucket is None:
            buckets[key] = {
                "cluster_key": key,
                "channel": ch,
                "rule": rule,
                "signature": sig,
                "count": 1,
                "first_line_no": entry.line_no,
                "last_line_no": entry.line_no,
                "first_ts": entry.timestamp,
                "last_ts": entry.timestamp,
                "sample_text": entry.text,
            }
        else:
            bucket["count"] += 1
            bucket["last_line_no"] = entry.line_no
            bucket["last_ts"] = entry.timestamp

    result = list(buckets.values())
    result.sort(key=lambda item: (-item["count"], item["first_line_no"]))
    return result


def summarize_watch_rules(rules: Iterable[WatchRule], channel: str = "script") -> list[dict[str, Any]]:
    """Extract structured P50/P95/P99/mean/min/max statistics for each watch rule."""
    out: list[dict[str, Any]] = []
    for w in rules:
        pcts = w.percentiles()
        out.append(
            {
                "channel": channel,
                "name": w.name,
                "pattern": w.pattern,
                "is_regex": w.is_regex,
                "threshold": w.threshold,
                "hits": int(w.hits),
                "num_count": int(w.num_count),
                "latest": w.latest_raw,
                "min": round(w.min_val, 4) if w.min_val is not None else None,
                "mean": pcts["mean"],
                "p50": pcts["p50"],
                "p95": pcts["p95"],
                "p99": pcts["p99"],
                "max": round(w.max_val, 4) if w.max_val is not None else None,
                "alert_active": bool(w.alert_active),
                "history": [round(float(x), 4) for x in list(w.history)[-120:]],
            }
        )
    return out


def build_run_summary(
    *,
    mode: str,
    version_tag: str = "",
    profile_name: str = "",
    command: str = "",
    cwd: str = "",
    serial_port: str = "",
    serial_baud: int = 115200,
    repeat_total: int = 1,
    runs_completed: int = 0,
    runs_passed: int = 0,
    stopped: bool = False,
    returncode: int = 0,
    duration_sec: float = 0.0,
    total_logs: int = 0,
    anomalies_with_channel: Iterable[tuple[str, LogEntry]] = (),
    watch_metrics: Optional[list[dict[str, Any]]] = None,
    expect_summary: Optional[dict[str, Any]] = None,
    notes: str = "",
    sample_logs: Optional[list[dict[str, Any]]] = None,
    run_id: str = "",
) -> dict[str, Any]:
    """Build a complete structured run summary dictionary ready for disk persistence."""
    now = datetime.now()
    rid = run_id.strip() if run_id else f"{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    anom_list = list(anomalies_with_channel)
    clusters = cluster_anomalies(anom_list)
    total_anomalies = len(anom_list)

    exp = expect_summary or {}
    exp_resolved = int(exp.get("passed", 0)) + int(exp.get("failed", 0))

    if runs_completed > 0:
        pass_rate = round((max(0, min(runs_passed, runs_completed)) / runs_completed) * 100.0, 2)
    elif exp_resolved > 0:
        pass_rate = round((int(exp.get("passed", 0)) / exp_resolved) * 100.0, 2)
    else:
        if total_anomalies == 0 and returncode == 0 and not stopped:
            pass_rate = 100.0
        elif returncode not in (0, None):
            pass_rate = 0.0
        else:
            denom = max(1, total_logs)
            pass_rate = round(max(0.0, 100.0 * (1.0 - total_anomalies / denom)), 2)

    sample_anoms = [
        {
            "channel": ch,
            "line_no": e.line_no,
            "timestamp": e.timestamp,
            "ts_ms": e.ts_ms,
            "rule": e.anomaly_rule or "ERROR",
            "text": e.text,
        }
        for ch, e in anom_list[-120:]
    ]

    dur = max(0.0, float(duration_sec or 0.0))
    return {
        "schema_version": 1,
        "app_version": __version__,
        "run_id": rid,
        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "created_ts_ms": int(now.timestamp() * 1000),
        "mode": str(mode or "script"),
        "version_tag": str(version_tag or "").strip() or "untagged",
        "profile_name": str(profile_name or "").strip(),
        "command": str(command or ""),
        "cwd": str(cwd or ""),
        "serial_port": str(serial_port or ""),
        "serial_baud": int(serial_baud or 115200),
        "repeat_total": max(1, int(repeat_total or 1)),
        "runs_completed": max(0, int(runs_completed or 0)),
        "runs_passed": max(0, int(runs_passed or 0)),
        "pass_rate": pass_rate,
        "stopped": bool(stopped),
        "returncode": int(returncode) if returncode is not None else 0,
        "duration_sec": round(dur, 3),
        "duration_str": format_duration(dur),
        "total_logs": max(0, int(total_logs or 0)),
        "total_anomalies": total_anomalies,
        "anomaly_clusters": clusters,
        "watch_metrics": list(watch_metrics or []),
        "expect_summary": exp,
        "notes": str(notes or ""),
        "sample_anomalies": sample_anoms,
        "sample_logs": list(sample_logs or [])[-200:],
    }


def _higher_is_better(threshold: str, name: str) -> bool:
    """Infer whether metric increases are desirable (e.g., QPS/FPS or '<' alert thresholds)."""
    th = str(threshold or "").strip()
    if th.startswith("<"):
        return True
    if th.startswith(">"):
        return False
    low = str(name or "").lower()
    if any(k in low for k in ("qps", "fps", "throughput", "rate", "bandwidth", "rssi", "score", "pass")):
        return True
    return False


def _metric_delta(base_val: Optional[float], curr_val: Optional[float]) -> dict[str, Any]:
    if base_val is None or curr_val is None:
        return {"baseline": base_val, "current": curr_val, "delta": None, "pct": None}
    b = float(base_val)
    c = float(curr_val)
    d = round(c - b, 4)
    pct = round(((c - b) / abs(b)) * 100.0, 2) if abs(b) > 1e-12 else (0.0 if abs(c) <= 1e-12 else None)
    return {"baseline": round(b, 4), "current": round(c, 4), "delta": d, "pct": pct}


def diff_runs(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Compare a current run summary against a historical baseline run summary."""
    b_pass = float(baseline.get("pass_rate", 0.0))
    c_pass = float(current.get("pass_rate", 0.0))
    pass_delta = round(c_pass - b_pass, 2)

    b_anom = int(baseline.get("total_anomalies", 0))
    c_anom = int(current.get("total_anomalies", 0))
    anom_delta = c_anom - b_anom

    b_dur = float(baseline.get("duration_sec", 0.0))
    c_dur = float(current.get("duration_sec", 0.0))
    dur_delta = round(c_dur - b_dur, 3)

    # 1. Watch metrics diff (keyed by channel + name)
    def _mkey(m: dict[str, Any]) -> str:
        ch = str(m.get("channel", "script"))
        return f"{ch}:{m.get('name', '')}"

    base_metrics = {_mkey(m): m for m in baseline.get("watch_metrics", []) if isinstance(m, dict)}
    curr_metrics = {_mkey(m): m for m in current.get("watch_metrics", []) if isinstance(m, dict)}
    ordered_keys = list(curr_metrics.keys()) + [k for k in base_metrics.keys() if k not in curr_metrics]

    metrics_diff: list[dict[str, Any]] = []
    metric_regressions = 0
    metric_improvements = 0

    for key in ordered_keys:
        bm = base_metrics.get(key)
        cm = curr_metrics.get(key)
        ref = cm or bm or {}
        hib = _higher_is_better(str(ref.get("threshold", "")), str(ref.get("name", "")))
        status = "both" if (bm and cm) else ("added" if cm else "removed")
        mean_d = _metric_delta(bm.get("mean") if bm else None, cm.get("mean") if cm else None)
        p50_d = _metric_delta(bm.get("p50") if bm else None, cm.get("p50") if cm else None)
        p95_d = _metric_delta(bm.get("p95") if bm else None, cm.get("p95") if cm else None)
        p99_d = _metric_delta(bm.get("p99") if bm else None, cm.get("p99") if cm else None)
        max_d = _metric_delta(bm.get("max") if bm else None, cm.get("max") if cm else None)

        # Judge primary metric trend via P95 (fallback mean)
        judge = p95_d if p95_d["delta"] is not None else mean_d
        trend = "unchanged"
        if judge["delta"] is not None:
            pct = judge["pct"]
            significant = abs(judge["delta"]) > 1e-6 and (pct is None or abs(pct) >= 1.0)
            if significant:
                if (judge["delta"] > 0 and not hib) or (judge["delta"] < 0 and hib):
                    trend = "regressed"
                    metric_regressions += 1
                else:
                    trend = "improved"
                    metric_improvements += 1

        metrics_diff.append(
            {
                "key": key,
                "channel": ref.get("channel", "script"),
                "name": ref.get("name", key),
                "threshold": ref.get("threshold", ""),
                "higher_is_better": hib,
                "status": status,
                "trend": trend,
                "hits_baseline": int(bm.get("hits", 0)) if bm else 0,
                "hits_current": int(cm.get("hits", 0)) if cm else 0,
                "mean": mean_d,
                "p50": p50_d,
                "p95": p95_d,
                "p99": p99_d,
                "max": max_d,
            }
        )

    # 2. Anomaly clusters diff
    base_clusters = {
        str(c.get("cluster_key", c.get("signature", ""))): c
        for c in baseline.get("anomaly_clusters", [])
        if isinstance(c, dict)
    }
    curr_clusters = {
        str(c.get("cluster_key", c.get("signature", ""))): c
        for c in current.get("anomaly_clusters", [])
        if isinstance(c, dict)
    }

    new_clusters: list[dict[str, Any]] = []
    resolved_clusters: list[dict[str, Any]] = []
    changed_clusters: list[dict[str, Any]] = []

    for key, cc in curr_clusters.items():
        if key not in base_clusters:
            new_clusters.append(
                {**cc, "baseline_count": 0, "current_count": int(cc.get("count", 0)), "delta": int(cc.get("count", 0))}
            )
        else:
            bc = base_clusters[key]
            b_cnt = int(bc.get("count", 0))
            c_cnt = int(cc.get("count", 0))
            changed_clusters.append(
                {
                    **cc,
                    "baseline_count": b_cnt,
                    "current_count": c_cnt,
                    "delta": c_cnt - b_cnt,
                }
            )
    for key, bc in base_clusters.items():
        if key not in curr_clusters:
            b_cnt = int(bc.get("count", 0))
            resolved_clusters.append({**bc, "baseline_count": b_cnt, "current_count": 0, "delta": -b_cnt})

    new_clusters.sort(key=lambda x: -x["current_count"])
    resolved_clusters.sort(key=lambda x: -x["baseline_count"])
    changed_clusters.sort(key=lambda x: (-abs(x["delta"]), -x["current_count"]))

    # 3. Expect diff
    b_exp = baseline.get("expect_summary") or {}
    c_exp = current.get("expect_summary") or {}
    expect_diff = {
        "baseline_pass_rate": b_exp.get("pass_rate"),
        "current_pass_rate": c_exp.get("pass_rate"),
        "baseline_failed": int(b_exp.get("failed", 0)),
        "current_failed": int(c_exp.get("failed", 0)),
        "failed_delta": int(c_exp.get("failed", 0)) - int(b_exp.get("failed", 0)),
    }

    # Overall verdict
    has_reg = (
        pass_delta < -0.01
        or anom_delta > 0
        or len(new_clusters) > 0
        or metric_regressions > 0
        or expect_diff["failed_delta"] > 0
    )
    has_imp = (
        pass_delta > 0.01
        or anom_delta < 0
        or len(resolved_clusters) > 0
        or metric_improvements > 0
        or expect_diff["failed_delta"] < 0
    )
    if has_reg and not has_imp:
        verdict = "regressed"
    elif has_imp and not has_reg:
        verdict = "improved"
    elif has_reg and has_imp:
        verdict = "mixed"
    else:
        verdict = "unchanged"

    return {
        "baseline_id": baseline.get("run_id", ""),
        "baseline_tag": baseline.get("version_tag", ""),
        "baseline_created_at": baseline.get("created_at", ""),
        "current_id": current.get("run_id", ""),
        "current_tag": current.get("version_tag", ""),
        "current_created_at": current.get("created_at", ""),
        "verdict": verdict,
        "pass_rate": {"baseline": b_pass, "current": c_pass, "delta": pass_delta},
        "anomalies": {
            "baseline": b_anom,
            "current": c_anom,
            "delta": anom_delta,
            "new_count": len(new_clusters),
            "resolved_count": len(resolved_clusters),
            "increased_count": sum(1 for c in changed_clusters if c["delta"] > 0),
            "decreased_count": sum(1 for c in changed_clusters if c["delta"] < 0),
            "new": new_clusters,
            "resolved": resolved_clusters,
            "changed": changed_clusters,
        },
        "duration_sec": _metric_delta(b_dur, c_dur),
        "duration_delta_sec": dur_delta,
        "metrics_diff": metrics_diff,
        "metric_regressions": metric_regressions,
        "metric_improvements": metric_improvements,
        "expect_diff": expect_diff,
    }


class RunHistoryStore:
    """Disk-backed structured Run History repository with atomic JSON persistence."""

    MAX_RUNS = 200
    _SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")

    def __init__(self, history_dir: str, max_runs: int = MAX_RUNS) -> None:
        self.history_dir = os.path.abspath(history_dir)
        self.max_runs = max(10, int(max_runs or self.MAX_RUNS))
        self._lock = threading.RLock()

    def _run_path(self, run_id: str) -> str:
        rid = str(run_id or "").strip()
        if not self._SAFE_ID_RE.match(rid):
            raise ValueError(f"非法的 run_id: {run_id}")
        return os.path.join(self.history_dir, f"run_{rid}.json")

    def save_run(self, summary: dict[str, Any]) -> dict[str, Any]:
        rid = str(summary.get("run_id", "")).strip()
        if not rid:
            rid = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
            summary = {**summary, "run_id": rid}
        path = self._run_path(rid)
        tmp_path = f"{path}.{os.getpid()}.tmp"
        with self._lock:
            os.makedirs(self.history_dir, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(summary, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
            self._enforce_retention_locked()
        return summary

    def _enforce_retention_locked(self) -> None:
        if not os.path.isdir(self.history_dir):
            return
        files: list[tuple[float, str]] = []
        for fn in os.listdir(self.history_dir):
            if fn.startswith("run_") and fn.endswith(".json"):
                fp = os.path.join(self.history_dir, fn)
                try:
                    files.append((os.path.getmtime(fp), fp))
                except OSError:
                    continue
        if len(files) <= self.max_runs:
            return
        files.sort(key=lambda x: x[0])
        for _, fp in files[: len(files) - self.max_runs]:
            try:
                os.remove(fp)
            except OSError:
                pass

    def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        try:
            path = self._run_path(run_id)
        except ValueError:
            return None
        with self._lock:
            if not os.path.exists(path):
                return None
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return data if isinstance(data, dict) else None
            except Exception:
                return None

    def list_runs(self, limit: int = 100, mode: str = "", tag_query: str = "") -> list[dict[str, Any]]:
        with self._lock:
            if not os.path.isdir(self.history_dir):
                return []
            items: list[dict[str, Any]] = []
            for fn in os.listdir(self.history_dir):
                if not (fn.startswith("run_") and fn.endswith(".json")):
                    continue
                fp = os.path.join(self.history_dir, fn)
                try:
                    with open(fp, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    if not isinstance(d, dict):
                        continue
                except Exception:
                    continue
                if mode and str(d.get("mode", "")) != mode:
                    continue
                if tag_query:
                    q = tag_query.lower()
                    hay = (
                        f"{d.get('version_tag', '')} {d.get('profile_name', '')} "
                        f"{d.get('command', '')} {d.get('notes', '')}"
                    ).lower()
                    if q not in hay:
                        continue
                items.append(self._compact_item(d))
            items.sort(key=lambda x: (-int(x.get("created_ts_ms", 0)), str(x.get("run_id", ""))))
            return items[: max(1, int(limit or 100))]

    @staticmethod
    def _compact_item(d: dict[str, Any]) -> dict[str, Any]:
        return {
            "run_id": d.get("run_id", ""),
            "created_at": d.get("created_at", ""),
            "created_ts_ms": int(d.get("created_ts_ms", 0)),
            "mode": d.get("mode", "script"),
            "version_tag": d.get("version_tag", "untagged"),
            "profile_name": d.get("profile_name", ""),
            "command": d.get("command", ""),
            "serial_port": d.get("serial_port", ""),
            "pass_rate": float(d.get("pass_rate", 0.0)),
            "runs_completed": int(d.get("runs_completed", 0)),
            "runs_passed": int(d.get("runs_passed", 0)),
            "repeat_total": int(d.get("repeat_total", 1)),
            "duration_sec": float(d.get("duration_sec", 0.0)),
            "duration_str": d.get("duration_str", "00:00:00.0"),
            "total_logs": int(d.get("total_logs", 0)),
            "total_anomalies": int(d.get("total_anomalies", 0)),
            "cluster_count": len(d.get("anomaly_clusters", [])),
            "watch_count": len(d.get("watch_metrics", [])),
            "stopped": bool(d.get("stopped", False)),
            "notes": d.get("notes", ""),
        }

    def update_run_meta(
        self,
        run_id: str,
        version_tag: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            run = self.get_run(run_id)
            if run is None:
                return None
            if version_tag is not None:
                run["version_tag"] = str(version_tag).strip() or "untagged"
            if notes is not None:
                run["notes"] = str(notes)
            return self.save_run(run)

    def delete_run(self, run_id: str) -> bool:
        try:
            path = self._run_path(run_id)
        except ValueError:
            return False
        with self._lock:
            if not os.path.exists(path):
                return False
            try:
                os.remove(path)
                return True
            except OSError:
                return False


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safely for inline <script> blocks without breaking out of tags."""
    raw = json.dumps(obj, ensure_ascii=False)
    return raw.replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def render_interactive_html_report(
    run: dict[str, Any],
    baseline: Optional[dict[str, Any]] = None,
    diff: Optional[dict[str, Any]] = None,
) -> str:
    """Generate a self-contained single-file interactive HTML report (zero external CDN dependencies)."""
    computed_diff = diff
    if computed_diff is None and baseline is not None:
        computed_diff = diff_runs(baseline, run)

    title_tag = _html.escape(str(run.get("version_tag", "untagged")))
    title_id = _html.escape(str(run.get("run_id", "")))
    payload = _safe_json_for_script({"run": run, "baseline": baseline, "diff": computed_diff})

    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>StressTerm 报告 · {title_tag} ({title_id})</title>
<style>
  :root {{
    --bg: #f1f4f9; --card: #ffffff; --soft: #f6f8fb; --border: rgba(15,23,42,.09);
    --text: #0f172a; --text2: #475569; --text3: #64748b;
    --accent: #0071e3; --accent-soft: rgba(0,113,227,.10);
    --green: #15803d; --green-soft: rgba(21,128,61,.12);
    --red: #dc2626; --red-soft: rgba(220,38,38,.12);
    --amber: #b45309; --amber-soft: rgba(180,83,9,.12);
    --code-bg: #0d1117; --code-fg: #e6edf3;
  }}
  :root[data-theme="dark"] {{
    --bg: #0b0e14; --card: #141923; --soft: #1b2230; --border: rgba(255,255,255,.09);
    --text: #f1f5f9; --text2: #b8c2d4; --text3: #8391a7;
    --accent: #38bdf8; --accent-soft: rgba(56,189,248,.14);
    --green: #34d399; --green-soft: rgba(52,211,153,.14);
    --red: #fb7185; --red-soft: rgba(251,113,133,.14);
    --amber: #fbbf24; --amber-soft: rgba(251,191,36,.14);
    --code-bg: #070a0f; --code-fg: #eef2f6;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", "Microsoft YaHei UI", sans-serif;
    background: var(--bg); color: var(--text); font-size: 13px; line-height: 1.5; padding: 20px;
  }}
  .mono {{ font-family: "Cascadia Mono", "JetBrains Mono", Consolas, monospace; font-variant-numeric: tabular-nums; }}
  .wrap {{ max-width: 1220px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 16px 18px; }}
  .hdr {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }}
  .title {{ font-size: 19px; font-weight: 700; display: flex; align-items: center; gap: 10px; }}
  .pill {{ display: inline-flex; align-items: center; padding: 2px 9px; border-radius: 999px; font-size: 11.5px; font-weight: 700; background: var(--soft); color: var(--text2); }}
  .pill.accent {{ background: var(--accent-soft); color: var(--accent); }}
  .pill.good {{ background: var(--green-soft); color: var(--green); }}
  .pill.bad {{ background: var(--red-soft); color: var(--red); }}
  .pill.warn {{ background: var(--amber-soft); color: var(--amber); }}
  .btn {{ border: 1px solid var(--border); background: var(--soft); color: var(--text); padding: 6px 12px; border-radius: 8px; font-size: 12px; font-weight: 600; cursor: pointer; }}
  .btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  .btn.active {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; margin-top: 12px; }}
  .kpi {{ background: var(--soft); border: 1px solid var(--border); border-radius: 11px; padding: 11px 13px; }}
  .kpi-k {{ font-size: 11px; font-weight: 600; color: var(--text3); text-transform: uppercase; }}
  .kpi-v {{ font-size: 22px; font-weight: 700; margin-top: 3px; }}
  .kpi-sub {{ font-size: 11.5px; color: var(--text2); margin-top: 2px; }}
  .sec-hdr {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }}
  .sec-title {{ font-size: 14.5px; font-weight: 700; display: flex; align-items: center; gap: 8px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }}
  th {{ background: var(--soft); color: var(--text3); font-size: 11px; font-weight: 700; }}
  tr:last-child td {{ border-bottom: none; }}
  .tabs {{ display: inline-flex; gap: 6px; flex-wrap: wrap; }}
  .input {{ background: var(--soft); border: 1px solid var(--border); color: var(--text); border-radius: 8px; padding: 6px 10px; font-size: 12px; outline: none; min-width: 220px; }}
  .input:focus {{ border-color: var(--accent); }}
  .chart-box {{ background: var(--soft); border: 1px solid var(--border); border-radius: 12px; padding: 12px; margin-top: 12px; }}
  .cluster-item {{ background: var(--soft); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; margin-bottom: 8px; }}
  .cluster-head {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 4px; }}
  .log-box {{ background: var(--code-bg); color: var(--code-fg); border-radius: 10px; padding: 12px; max-height: 360px; overflow: auto; font-size: 12px; line-height: 1.55; }}
  .log-row {{ display: flex; gap: 10px; padding: 2px 4px; border-radius: 4px; }}
  .log-row.anom {{ background: rgba(251,113,133,.16); color: #fda4af; }}
  .muted {{ color: var(--text3); }}
  .hidden {{ display: none !important; }}
</style>
</head>
<body>
<div class="wrap">
  <section class="card">
    <div class="hdr">
      <div>
        <div class="title">
          <span>StressTerm 压测分析报告</span>
          <span class="pill accent mono" id="rTag"></span>
          <span class="pill mono" id="rMode"></span>
          <span class="pill hidden" id="rVerdict"></span>
        </div>
        <div class="muted mono" style="margin-top:4px;font-size:12px;" id="rMeta"></div>
      </div>
      <button class="btn" id="btnThemeToggle">切换深色 / 浅色</button>
    </div>
    <div class="kpi-grid" id="kpiGrid"></div>
  </section>

  <section class="card hidden" id="diffSection">
    <div class="sec-hdr">
      <div class="sec-title"><span>基线对比（Baseline Diff）</span><span class="pill mono" id="diffPair"></span></div>
      <div class="tabs" id="diffAnomTabs">
        <button class="btn active" data-dtab="new">新增异常</button>
        <button class="btn" data-dtab="resolved">已消除异常</button>
        <button class="btn" data-dtab="changed">频次变化</button>
      </div>
    </div>
    <div style="overflow-x:auto;">
      <table>
        <thead>
          <tr><th>监控词条</th><th>均值 (Δ)</th><th>P50 (Δ)</th><th>P95 (Δ)</th><th>P99 (Δ)</th><th>最大值 (Δ)</th><th>趋势</th></tr>
        </thead>
        <tbody id="diffMetricsBody"></tbody>
      </table>
    </div>
    <div style="margin-top:14px;" id="diffAnomList"></div>
  </section>

  <section class="card">
    <div class="sec-hdr">
      <div class="sec-title"><span>监控词条统计（P50 / P95 / P99 &amp; 均值）</span></div>
      <div class="tabs" id="chartMetricTabs"></div>
    </div>
    <div style="overflow-x:auto;">
      <table>
        <thead>
          <tr><th>通道</th><th>词条</th><th>命中</th><th>最小</th><th>均值</th><th>P50</th><th>P95</th><th>P99</th><th>最大</th><th>阈值</th></tr>
        </thead>
        <tbody id="watchTableBody"></tbody>
      </table>
    </div>
    <div class="chart-box" id="chartBox">
      <div id="chartSvgWrap"></div>
      <div class="muted mono" style="margin-top:6px;font-size:11.5px;display:flex;justify-content:space-between;">
        <span id="chartHover">悬停采样点查看精确数值</span>
        <span id="chartInfo"></span>
      </div>
    </div>
  </section>

  <section class="card hidden" id="expectSection">
    <div class="sec-hdr">
      <div class="sec-title"><span>跨通道 Expect 断言汇总</span><span class="pill mono" id="expectBadge"></span></div>
    </div>
    <div style="overflow-x:auto;">
      <table>
        <thead>
          <tr><th>规则名称</th><th>触发 → 期望</th><th>超时</th><th>触发</th><th>通过</th><th>失败</th><th>最新耗时</th><th>状态</th></tr>
        </thead>
        <tbody id="expectBody"></tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <div class="sec-hdr">
      <div class="sec-title"><span>异常聚类分析</span><span class="pill mono" id="clusterTotal"></span></div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <div class="tabs" id="ruleFilterTabs"></div>
        <input id="clusterSearch" class="input mono" placeholder="搜索异常签名或样本..." />
      </div>
    </div>
    <div id="clusterList"></div>
  </section>

  <section class="card">
    <div class="sec-hdr">
      <div class="sec-title"><span>关键日志样本</span></div>
      <input id="logSearch" class="input mono" placeholder="实时过滤日志..." />
    </div>
    <div class="log-box mono" id="logBox"></div>
  </section>
</div>
<script>
const DATA = {payload};
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}}[c]));
const fmtNum = (v) => (v === null || v === undefined) ? "—" : Number(v).toFixed(2).replace(/\\.00$/, "");

$("btnThemeToggle").addEventListener("click", () => {{
  const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", cur);
}});

function fmtDelta(dObj, higherBetter) {{
  if (!dObj || dObj.current === null || dObj.current === undefined) return "—";
  const cur = fmtNum(dObj.current);
  if (dObj.delta === null || dObj.delta === undefined) return cur;
  const sign = dObj.delta > 0 ? "+" : "";
  const pct = (dObj.pct !== null && dObj.pct !== undefined) ? ` (${{sign}}${{dObj.pct}}%)` : "";
  let cls = "";
  if (Math.abs(dObj.delta) > 1e-6) {{
    const good = (dObj.delta > 0 && higherBetter) || (dObj.delta < 0 && !higherBetter);
    cls = good ? "good" : "bad";
  }}
  return `${{cur}} <span class="pill ${{cls}}" style="margin-left:4px;">${{sign}}${{fmtNum(dObj.delta)}}${{pct}}</span>`;
}}

function renderHeader() {{
  const r = DATA.run || {{}};
  const diff = DATA.diff;
  $("rTag").textContent = r.version_tag || "untagged";
  $("rMode").textContent = String(r.mode || "script").toUpperCase();
  $("rMeta").textContent = `Run ID: ${{r.run_id || "-"}} · 时间: ${{r.created_at || "-"}} · 命令/端口: ${{r.command || r.serial_port || "-"}}`;
  if (diff) {{
    const vmap = {{ improved: ["较基线改善", "good"], regressed: ["较基线退化", "bad"], mixed: ["涨跌互现", "warn"], unchanged: ["与基线持平", ""] }};
    const [lbl, cls] = vmap[diff.verdict] || ["已对比", ""];
    $("rVerdict").textContent = lbl;
    $("rVerdict").className = `pill ${{cls}}`;
  }}
  const passCls = (r.pass_rate >= 99.9) ? "good" : (r.pass_rate >= 80 ? "warn" : "bad");
  const kpis = [
    ["通过率", `${{fmtNum(r.pass_rate)}}%`, diff ? `基线 ${{fmtNum(diff.pass_rate.baseline)}}% (${{diff.pass_rate.delta >= 0 ? "+" : ""}}${{fmtNum(diff.pass_rate.delta)}}%)` : `${{r.runs_passed || 0}}/${{r.runs_completed || 0}} 轮通过`, passCls],
    ["总异常数", String(r.total_anomalies || 0), diff ? `较基线 ${{diff.anomalies.delta >= 0 ? "+" : ""}}${{diff.anomalies.delta}} (新增 ${{diff.anomalies.new_count}} 类)` : `${{(r.anomaly_clusters || []).length}} 个异常聚类`, (r.total_anomalies || 0) > 0 ? "bad" : "good"],
    ["执行耗时", r.duration_str || "00:00:00.0", diff && diff.duration_delta_sec !== undefined ? `Δ ${{diff.duration_delta_sec >= 0 ? "+" : ""}}${{fmtNum(diff.duration_delta_sec)}}s` : `${{fmtNum(r.duration_sec)}}s`, ""],
    ["捕获日志", String(r.total_logs || 0), r.profile_name ? `预设: ${{r.profile_name}}` : `StressTerm v${{r.app_version || "3.0.0"}}`, ""],
  ];
  $("kpiGrid").innerHTML = kpis.map(([k, v, sub, cls]) => `
    <div class="kpi">
      <div class="kpi-k">${{esc(k)}}</div>
      <div class="kpi-v mono" style="${{cls ? `color:var(--${{cls === "good" ? "green" : cls === "bad" ? "red" : "amber"}})` : ""}}">${{esc(v)}}</div>
      <div class="kpi-sub mono">${{esc(sub)}}</div>
    </div>
  `).join("");
}}

let activeDiffTab = "new";
function renderDiff() {{
  const diff = DATA.diff;
  if (!diff) return;
  $("diffSection").classList.remove("hidden");
  $("diffPair").textContent = `基线 ${{diff.baseline_tag}} (${{diff.baseline_id}}) → 当前 ${{diff.current_tag}} (${{diff.current_id}})`;
  const mRows = (diff.metrics_diff || []).map(m => {{
    const tmap = {{ improved: ["改善", "good"], regressed: ["退化", "bad"], unchanged: ["持平", ""] }};
    const [tlbl, tcls] = tmap[m.trend] || ["持平", ""];
    return `<tr class="mono">
      <td style="font-weight:700;">${{esc(m.name)}}</td>
      <td>${{fmtDelta(m.mean, m.higher_is_better)}}</td>
      <td>${{fmtDelta(m.p50, m.higher_is_better)}}</td>
      <td>${{fmtDelta(m.p95, m.higher_is_better)}}</td>
      <td>${{fmtDelta(m.p99, m.higher_is_better)}}</td>
      <td>${{fmtDelta(m.max, m.higher_is_better)}}</td>
      <td><span class="pill ${{tcls}}">${{tlbl}}</span></td>
    </tr>`;
  }}).join("");
  $("diffMetricsBody").innerHTML = mRows || '<tr><td colspan="7" class="muted">暂无可对比的监控词条</td></tr>';

  const renderAnomTab = () => {{
    const list = (diff.anomalies && diff.anomalies[activeDiffTab]) || [];
    if (!list.length) {{
      $("diffAnomList").innerHTML = '<div class="muted" style="padding:8px 0;">此分类下无异常差异</div>';
      return;
    }}
    $("diffAnomList").innerHTML = list.map(c => {{
      const d = c.delta;
      const cls = d > 0 ? "bad" : (d < 0 ? "good" : "");
      return `<div class="cluster-item">
        <div class="cluster-head mono">
          <span class="pill ${{cls}}">${{d > 0 ? "+" + d : d}} (基线 ${{c.baseline_count}} → 当前 ${{c.current_count}})</span>
          <span class="pill accent">${{esc(String(c.channel || "script").toUpperCase())}}</span>
          <span class="pill">${{esc(c.rule)}}</span>
        </div>
        <div class="mono" style="font-size:12px;word-break:break-all;">${{esc(c.signature)}}</div>
      </div>`;
    }}).join("");
  }};
  document.querySelectorAll("#diffAnomTabs button").forEach(btn => {{
    btn.addEventListener("click", () => {{
      activeDiffTab = btn.dataset.dtab;
      document.querySelectorAll("#diffAnomTabs button").forEach(b => b.classList.toggle("active", b === btn));
      renderAnomTab();
    }});
  }});
  renderAnomTab();
}}

function renderChart(metric) {{
  const hist = (metric && metric.history) || [];
  $("chartInfo").textContent = metric ? `${{metric.name}} · 采样 ${{hist.length}} 点 · 均值 ${{fmtNum(metric.mean)}} · P95 ${{fmtNum(metric.p95)}} · P99 ${{fmtNum(metric.p99)}}` : "";
  if (hist.length < 2) {{
    $("chartSvgWrap").innerHTML = '<div class="muted" style="padding:24px;text-align:center;">该词条有效数值采样不足 2 点，无法绘制折线图</div>';
    return;
  }}
  const W = 900, H = 210, padL = 54, padR = 16, padT = 16, padB = 24;
  const pw = W - padL - padR, ph = H - padT - padB;
  const lo0 = Math.min(...hist), hi0 = Math.max(...hist);
  const span = (hi0 - lo0) || Math.abs(hi0) || 1;
  const lo = lo0 - span * 0.08, hi = hi0 + span * 0.08;
  const mx = (i) => padL + (i / (hist.length - 1)) * pw;
  const my = (v) => padT + ph - ((v - lo) / (hi - lo)) * ph;
  const grid = [0, 0.5, 1].map(t => {{
    const val = lo + (hi - lo) * t;
    const y = my(val);
    return `<line x1="${{padL}}" y1="${{y.toFixed(1)}}" x2="${{W-padR}}" y2="${{y.toFixed(1)}}" stroke="var(--border)" stroke-dasharray="3 3"/>
            <text x="${{padL-6}}" y="${{(y+3.5).toFixed(1)}}" text-anchor="end" fill="var(--text3)" font-size="11">${{val.toFixed(1)}}</text>`;
  }}).join("");
  const pts = hist.map((v, i) => `${{mx(i).toFixed(1)}},${{my(v).toFixed(1)}}`).join(" ");
  const col = metric.alert_active ? "var(--red)" : "var(--accent)";
  const dots = hist.map((v, i) => `<circle cx="${{mx(i).toFixed(1)}}" cy="${{my(v).toFixed(1)}}" r="3" fill="${{col}}" data-idx="${{i}}" data-val="${{v}}" style="cursor:pointer;"/>`).join("");
  $("chartSvgWrap").innerHTML = `<svg viewBox="0 0 ${{W}} ${{H}}" style="width:100%;height:auto;display:block;" class="mono">
    ${{grid}}
    <polyline fill="none" stroke="${{col}}" stroke-width="2" points="${{pts}}" />
    ${{dots}}
  </svg>`;
  $("chartSvgWrap").querySelectorAll("circle[data-idx]").forEach(c => {{
    c.addEventListener("mouseenter", () => {{
      $("chartHover").textContent = `${{metric.name}} · 采样 #${{Number(c.dataset.idx) + 1}} / ${{hist.length}} = ${{c.dataset.val}}`;
    }});
  }});
}}

function renderWatches() {{
  const list = (DATA.run && DATA.run.watch_metrics) || [];
  $("watchTableBody").innerHTML = list.map(m => `<tr class="mono">
    <td><span class="pill">${{esc(String(m.channel || "script").toUpperCase())}}</span></td>
    <td style="font-weight:700;">${{esc(m.name)}}</td>
    <td>${{m.hits || 0}}</td>
    <td>${{fmtNum(m.min)}}</td>
    <td>${{fmtNum(m.mean)}}</td>
    <td>${{fmtNum(m.p50)}}</td>
    <td>${{fmtNum(m.p95)}}</td>
    <td>${{fmtNum(m.p99)}}</td>
    <td>${{fmtNum(m.max)}}</td>
    <td>${{m.threshold ? `<span class="pill ${{m.alert_active ? "bad" : ""}}">${{esc(m.threshold)}}</span>` : "—"}}</td>
  </tr>`).join("") || '<tr><td colspan="10" class="muted">无监控词条数据</td></tr>';

  const tabs = $("chartMetricTabs");
  if (!list.length) {{ $("chartBox").classList.add("hidden"); return; }}
  tabs.innerHTML = list.map((m, i) => `<button class="btn ${{i === 0 ? "active" : ""}}" data-mi="${{i}}">${{esc(m.name)}}</button>`).join("");
  tabs.querySelectorAll("button").forEach(b => {{
    b.addEventListener("click", () => {{
      tabs.querySelectorAll("button").forEach(x => x.classList.toggle("active", x === b));
      renderChart(list[Number(b.dataset.mi)]);
    }});
  }});
  renderChart(list[0]);
}}

function renderExpect() {{
  const exp = (DATA.run && DATA.run.expect_summary) || {{}};
  const rules = exp.rules || [];
  if (!rules.length) return;
  $("expectSection").classList.remove("hidden");
  $("expectBadge").textContent = `通过 ${{exp.passed || 0}} / 失败 ${{exp.failed || 0}} (${{fmtNum(exp.pass_rate)}}%)`;
  $("expectBody").innerHTML = rules.map(r => `<tr class="mono">
    <td style="font-weight:700;">${{esc(r.name)}}</td>
    <td>${{esc(r.trigger_channel)}}:${{esc(r.trigger_pattern)}} → ${{esc(r.expect_channel)}}:${{esc(r.expect_pattern)}}</td>
    <td>${{r.timeout_ms}}ms</td>
    <td>${{r.triggered_count || 0}}</td>
    <td style="color:var(--green);">${{r.passed_count || 0}}</td>
    <td style="color:var(--red);">${{r.failed_count || 0}}</td>
    <td>${{r.last_latency_ms !== null && r.last_latency_ms !== undefined ? r.last_latency_ms + "ms" : "—"}}</td>
    <td><span class="pill ${{r.last_status === "pass" ? "good" : (r.last_status === "fail" ? "bad" : "")}}">${{esc(r.last_status || "idle")}}</span></td>
  </tr>`).join("");
}}

let activeRuleFilter = "ALL";
function renderClusters() {{
  const clusters = (DATA.run && DATA.run.anomaly_clusters) || [];
  $("clusterTotal").textContent = `${{clusters.length}} 类 / ${{DATA.run.total_anomalies || 0}} 次`;
  const rules = ["ALL", ...Array.from(new Set(clusters.map(c => c.rule)))];
  $("ruleFilterTabs").innerHTML = rules.map(r => `<button class="btn ${{r === activeRuleFilter ? "active" : ""}}" data-rf="${{esc(r)}}">${{esc(r)}}</button>`).join("");
  $("ruleFilterTabs").querySelectorAll("button").forEach(b => {{
    b.addEventListener("click", () => {{
      activeRuleFilter = b.dataset.rf;
      renderClusters();
    }});
  }});
  const q = $("clusterSearch").value.trim().toLowerCase();
  const filtered = clusters.filter(c => {{
    if (activeRuleFilter !== "ALL" && c.rule !== activeRuleFilter) return false;
    if (q && !(String(c.signature || "").toLowerCase().includes(q) || String(c.sample_text || "").toLowerCase().includes(q))) return false;
    return true;
  }});
  $("clusterList").innerHTML = filtered.map(c => `<div class="cluster-item">
    <div class="cluster-head mono">
      <span class="pill bad">${{c.count}} 次</span>
      <span class="pill accent">${{esc(String(c.channel || "script").toUpperCase())}}</span>
      <span class="pill">${{esc(c.rule)}}</span>
      <span class="muted">首现 #${{c.first_line_no}} (${{esc(c.first_ts)}}) · 末现 #${{c.last_line_no}}</span>
    </div>
    <div class="mono" style="font-weight:600;word-break:break-all;">${{esc(c.signature)}}</div>
    <div class="mono muted" style="font-size:11.5px;margin-top:4px;word-break:break-all;">样本: ${{esc(c.sample_text)}}</div>
  </div>`).join("") || '<div class="muted" style="padding:12px 0;">无匹配异常聚类</div>';
}}
$("clusterSearch").addEventListener("input", renderClusters);

function renderLogs() {{
  const logs = (DATA.run && DATA.run.sample_logs) || [];
  const q = $("logSearch").value.trim().toLowerCase();
  const filtered = q ? logs.filter(l => String(l.text || "").toLowerCase().includes(q)) : logs;
  $("logBox").innerHTML = filtered.map(l => `<div class="log-row ${{l.is_anomaly ? "anom" : ""}}">
    <span class="muted">[${{esc(l.timestamp || "")}}]</span>
    <span class="muted">${{esc(String(l.channel || "script").toUpperCase())}} #${{l.line_no}}</span>
    <span style="word-break:break-all;">${{esc(l.text || "")}}</span>
  </div>`).join("") || '<div class="muted">无日志样本</div>';
}}
$("logSearch").addEventListener("input", renderLogs);

renderHeader();
renderDiff();
renderWatches();
renderExpect();
renderClusters();
renderLogs();
</script>
</body>
</html>"""


def export_interactive_html_report(
    out_path: str,
    run: dict[str, Any],
    baseline: Optional[dict[str, Any]] = None,
    diff: Optional[dict[str, Any]] = None,
) -> str:
    """Write a self-contained single-file interactive HTML report to disk."""
    html_doc = render_interactive_html_report(run, baseline=baseline, diff=diff)
    parent = os.path.dirname(os.path.abspath(out_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html_doc)
    return os.path.abspath(out_path)
