"""Module A: Dual-stream millisecond causal correlation and cross-channel Expect assertions."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import re
import threading
import time
from typing import Any, Iterable, Optional
import uuid

from stressterm.engine import LogEntry, now_timestamp_ms

VALID_CHANNELS = ("script", "serial")


def _new_rule_id() -> str:
    return uuid.uuid4().hex[:8]


@dataclass
class CrossChannelExpectRule:
    """Assertion rule: when trigger_channel matches trigger_pattern, expect_channel must (or must not) match within timeout_ms."""

    name: str
    trigger_channel: str
    trigger_pattern: str
    expect_channel: str
    expect_pattern: str
    timeout_ms: int = 2000
    is_regex: bool = False
    ignore_case: bool = True
    negate: bool = False
    enabled: bool = True
    id: str = field(default_factory=_new_rule_id)

    # Runtime stats
    triggered_count: int = 0
    passed_count: int = 0
    failed_count: int = 0
    pending_count: int = 0
    last_status: str = "idle"  # idle | pending | pass | fail
    last_latency_ms: Optional[int] = None
    last_detail: str = ""

    _trig_re: Optional[re.Pattern[str]] = field(default=None, init=False, repr=False)
    _exp_re: Optional[re.Pattern[str]] = field(default=None, init=False, repr=False)

    def compile(self) -> None:
        if self.trigger_channel not in VALID_CHANNELS:
            raise ValueError(f"无效触发通道: {self.trigger_channel}")
        if self.expect_channel not in VALID_CHANNELS:
            raise ValueError(f"无效期望通道: {self.expect_channel}")
        tpat = str(self.trigger_pattern or "").strip()
        epat = str(self.expect_pattern or "").strip()
        if not tpat:
            raise ValueError("触发词条不能为空")
        if not epat:
            raise ValueError("期望词条不能为空")
        self.trigger_pattern = tpat
        self.expect_pattern = epat
        self.timeout_ms = max(50, min(300000, int(self.timeout_ms or 2000)))
        flags = re.IGNORECASE if self.ignore_case else 0
        try:
            self._trig_re = re.compile(tpat if self.is_regex else re.escape(tpat), flags)
        except re.error as exc:
            raise ValueError(f"触发正则语法错误: {exc}") from exc
        try:
            self._exp_re = re.compile(epat if self.is_regex else re.escape(epat), flags)
        except re.error as exc:
            raise ValueError(f"期望正则语法错误: {exc}") from exc

    def matches_trigger(self, text: str) -> bool:
        if not self.enabled:
            return False
        if self._trig_re is None:
            self.compile()
        return bool(self._trig_re and self._trig_re.search(text))

    def matches_expect(self, text: str) -> bool:
        if self._exp_re is None:
            self.compile()
        return bool(self._exp_re and self._exp_re.search(text))

    def reset_stats(self) -> None:
        self.triggered_count = 0
        self.passed_count = 0
        self.failed_count = 0
        self.pending_count = 0
        self.last_status = "idle"
        self.last_latency_ms = None
        self.last_detail = ""

    def to_config_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "trigger_channel": self.trigger_channel,
            "trigger_pattern": self.trigger_pattern,
            "expect_channel": self.expect_channel,
            "expect_pattern": self.expect_pattern,
            "timeout_ms": self.timeout_ms,
            "is_regex": self.is_regex,
            "ignore_case": self.ignore_case,
            "negate": self.negate,
            "enabled": self.enabled,
        }

    def to_state_dict(self) -> dict[str, Any]:
        return {
            **self.to_config_dict(),
            "triggered_count": self.triggered_count,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "pending_count": self.pending_count,
            "last_status": self.last_status,
            "last_latency_ms": self.last_latency_ms,
            "last_detail": self.last_detail,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CrossChannelExpectRule":
        trig_ch = str(data.get("trigger_channel", "script")).lower()
        exp_ch = str(data.get("expect_channel", "serial")).lower()
        if trig_ch not in VALID_CHANNELS:
            trig_ch = "script"
        if exp_ch not in VALID_CHANNELS:
            exp_ch = "serial"
        tpat = str(data.get("trigger_pattern", "")).strip()
        epat = str(data.get("expect_pattern", "")).strip()
        name = str(data.get("name", "")).strip() or f"{trig_ch.upper()}->{exp_ch.upper()}: {epat[:24]}"
        rule = cls(
            id=str(data.get("id", "")).strip() or _new_rule_id(),
            name=name,
            trigger_channel=trig_ch,
            trigger_pattern=tpat,
            expect_channel=exp_ch,
            expect_pattern=epat,
            timeout_ms=max(50, min(300000, int(data.get("timeout_ms", 2000) or 2000))),
            is_regex=bool(data.get("is_regex", False)),
            ignore_case=bool(data.get("ignore_case", True)),
            negate=bool(data.get("negate", False)),
            enabled=bool(data.get("enabled", True)),
        )
        rule.compile()
        return rule


@dataclass
class _PendingExpect:
    rule_id: str
    rule_name: str
    trigger_channel: str
    trigger_line_no: int
    trigger_ts_ms: int
    trigger_ts: str
    trigger_text: str
    expect_channel: str
    timeout_ms: int
    deadline_ms: int
    negate: bool


@dataclass
class ExpectResult:
    """Resolved cross-channel Expect assertion outcome."""

    rule_id: str
    rule_name: str
    passed: bool
    reason: str  # matched | timeout | forbidden_matched | forbidden_clear
    trigger_channel: str
    trigger_line_no: int
    trigger_ts_ms: int
    trigger_ts: str
    trigger_text: str
    expect_channel: str
    expect_line_no: int
    expect_ts_ms: int
    expect_ts: str
    expect_text: str
    latency_ms: int
    timeout_ms: int
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_name": self.rule_name,
            "passed": self.passed,
            "reason": self.reason,
            "trigger_channel": self.trigger_channel,
            "trigger_line_no": self.trigger_line_no,
            "trigger_ts_ms": self.trigger_ts_ms,
            "trigger_ts": self.trigger_ts,
            "trigger_text": self.trigger_text,
            "expect_channel": self.expect_channel,
            "expect_line_no": self.expect_line_no,
            "expect_ts_ms": self.expect_ts_ms,
            "expect_ts": self.expect_ts,
            "expect_text": self.expect_text,
            "latency_ms": self.latency_ms,
            "timeout_ms": self.timeout_ms,
            "detail": self.detail,
        }


def _serialize_timeline_entry(channel: str, entry: LogEntry, delta_ms: Optional[int] = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "channel": channel,
        "line_no": entry.line_no,
        "timestamp": entry.timestamp,
        "ts_ms": entry.ts_ms,
        "stream": entry.stream,
        "text": entry.text,
        "is_anomaly": entry.is_anomaly,
        "anomaly_rule": entry.anomaly_rule,
        "matched_watches": list(entry.matched_watches),
    }
    if delta_ms is not None:
        out["delta_ms"] = delta_ms
    return out


class DualStreamCoordinator:
    """Coordinates dual-stream millisecond causal correlation and cross-channel Expect assertions."""

    DEFAULT_WINDOW_MS = 500
    MAX_PENDING_PER_RULE = 50
    MAX_RESULTS = 500

    def __init__(self, window_ms: int = DEFAULT_WINDOW_MS) -> None:
        self._lock = threading.RLock()
        self.window_ms: int = self._clamp_window_ms(window_ms)
        self.rules: list[CrossChannelExpectRule] = []
        self._pending: list[_PendingExpect] = []
        self.results: deque[ExpectResult] = deque(maxlen=self.MAX_RESULTS)
        self.rev: int = 0

    @staticmethod
    def _clamp_window_ms(val: Any) -> int:
        try:
            v = int(val)
        except (TypeError, ValueError):
            v = DualStreamCoordinator.DEFAULT_WINDOW_MS
        return max(10, min(60000, v))

    def set_window_ms(self, window_ms: int) -> int:
        with self._lock:
            self.window_ms = self._clamp_window_ms(window_ms)
            self.rev += 1
            return self.window_ms

    def _find_rule_locked(self, rule_id: str) -> Optional[CrossChannelExpectRule]:
        for r in self.rules:
            if r.id == rule_id:
                return r
        return None

    def add_rule(
        self,
        name: str,
        trigger_channel: str,
        trigger_pattern: str,
        expect_channel: str,
        expect_pattern: str,
        timeout_ms: int = 2000,
        is_regex: bool = False,
        ignore_case: bool = True,
        negate: bool = False,
        enabled: bool = True,
    ) -> CrossChannelExpectRule:
        t_ch = str(trigger_channel or "script").lower()
        e_ch = str(expect_channel or "serial").lower()
        rname = str(name or "").strip() or f"{t_ch.upper()}→{e_ch.upper()}: {str(expect_pattern or '').strip()[:24]}"
        rule = CrossChannelExpectRule(
            name=rname,
            trigger_channel=t_ch,
            trigger_pattern=str(trigger_pattern or "").strip(),
            expect_channel=e_ch,
            expect_pattern=str(expect_pattern or "").strip(),
            timeout_ms=timeout_ms,
            is_regex=bool(is_regex),
            ignore_case=bool(ignore_case),
            negate=bool(negate),
            enabled=bool(enabled),
        )
        rule.compile()
        with self._lock:
            self.rules.append(rule)
            self.rev += 1
        return rule

    def toggle_rule(self, rule_id: str, enabled: bool) -> bool:
        with self._lock:
            r = self._find_rule_locked(rule_id)
            if r is None:
                return False
            r.enabled = bool(enabled)
            if not r.enabled:
                self._pending = [p for p in self._pending if p.rule_id != rule_id]
                r.pending_count = 0
                if r.last_status == "pending":
                    r.last_status = "idle"
            self.rev += 1
            return True

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            before = len(self.rules)
            self.rules = [r for r in self.rules if r.id != rule_id]
            self._pending = [p for p in self._pending if p.rule_id != rule_id]
            if len(self.rules) != before:
                self.rev += 1
                return True
            return False

    def reset_stats(self) -> None:
        with self._lock:
            self._pending.clear()
            self.results.clear()
            for r in self.rules:
                r.reset_stats()
            self.rev += 1

    def _record_result_locked(self, rule: Optional[CrossChannelExpectRule], res: ExpectResult) -> None:
        self.results.append(res)
        if rule is not None:
            rule.pending_count = max(0, rule.pending_count - 1)
            if res.passed:
                rule.passed_count += 1
                rule.last_status = "pass"
            else:
                rule.failed_count += 1
                rule.last_status = "fail"
            rule.last_latency_ms = res.latency_ms
            rule.last_detail = res.detail
        self.rev += 1

    def on_log(self, channel: str, entry: LogEntry) -> list[ExpectResult]:
        """Feed a log line from 'script' or 'serial' into the cross-channel Expect engine."""
        if channel not in VALID_CHANNELS:
            return []
        ts_ms = entry.ts_ms if entry.ts_ms > 0 else int(time.time() * 1000)
        resolved: list[ExpectResult] = []
        with self._lock:
            # 1. Resolve any pending expectations waiting on this channel (or already expired)
            remaining: list[_PendingExpect] = []
            for p in self._pending:
                rule = self._find_rule_locked(p.rule_id)
                if rule is None or not rule.enabled:
                    continue
                # Check timeout first if this channel's clock passed deadline
                if ts_ms > p.deadline_ms and p.expect_channel == channel:
                    passed = bool(p.negate)
                    reason = "forbidden_clear" if passed else "timeout"
                    detail = (
                        f"窗口内未出现禁止模式 ({p.timeout_ms}ms 通过)"
                        if passed
                        else f"超时 {p.timeout_ms}ms 未在 {p.expect_channel.upper()} 收到「{rule.expect_pattern}」"
                    )
                    res = ExpectResult(
                        rule_id=p.rule_id,
                        rule_name=p.rule_name,
                        passed=passed,
                        reason=reason,
                        trigger_channel=p.trigger_channel,
                        trigger_line_no=p.trigger_line_no,
                        trigger_ts_ms=p.trigger_ts_ms,
                        trigger_ts=p.trigger_ts,
                        trigger_text=p.trigger_text,
                        expect_channel=p.expect_channel,
                        expect_line_no=0,
                        expect_ts_ms=ts_ms,
                        expect_ts=entry.timestamp,
                        expect_text="",
                        latency_ms=p.timeout_ms,
                        timeout_ms=p.timeout_ms,
                        detail=detail,
                    )
                    self._record_result_locked(rule, res)
                    resolved.append(res)
                    continue

                if p.expect_channel == channel and entry.stream != "system" and ts_ms >= p.trigger_ts_ms:
                    if rule.matches_expect(entry.text):
                        latency = max(0, ts_ms - p.trigger_ts_ms)
                        passed = not p.negate
                        reason = "matched" if passed else "forbidden_matched"
                        detail = (
                            f"+{latency}ms 命中 {channel.upper()} #{entry.line_no}"
                            if passed
                            else f"+{latency}ms 命中禁止模式 {channel.upper()} #{entry.line_no}"
                        )
                        res = ExpectResult(
                            rule_id=p.rule_id,
                            rule_name=p.rule_name,
                            passed=passed,
                            reason=reason,
                            trigger_channel=p.trigger_channel,
                            trigger_line_no=p.trigger_line_no,
                            trigger_ts_ms=p.trigger_ts_ms,
                            trigger_ts=p.trigger_ts,
                            trigger_text=p.trigger_text,
                            expect_channel=channel,
                            expect_line_no=entry.line_no,
                            expect_ts_ms=ts_ms,
                            expect_ts=entry.timestamp,
                            expect_text=entry.text,
                            latency_ms=latency,
                            timeout_ms=p.timeout_ms,
                            detail=detail,
                        )
                        self._record_result_locked(rule, res)
                        resolved.append(res)
                        continue
                remaining.append(p)
            self._pending = remaining

            # 2. Check new triggers (skip system lines to avoid self-trigger loops)
            if entry.stream != "system":
                for rule in self.rules:
                    if not rule.enabled or rule.trigger_channel != channel:
                        continue
                    if not rule.matches_trigger(entry.text):
                        continue
                    # Cap pending entries per rule to prevent unbounded growth on noisy logs
                    rule_pending = sum(1 for p in self._pending if p.rule_id == rule.id)
                    if rule_pending >= self.MAX_PENDING_PER_RULE:
                        continue
                    self._pending.append(
                        _PendingExpect(
                            rule_id=rule.id,
                            rule_name=rule.name,
                            trigger_channel=channel,
                            trigger_line_no=entry.line_no,
                            trigger_ts_ms=ts_ms,
                            trigger_ts=entry.timestamp,
                            trigger_text=entry.text,
                            expect_channel=rule.expect_channel,
                            timeout_ms=rule.timeout_ms,
                            deadline_ms=ts_ms + rule.timeout_ms,
                            negate=rule.negate,
                        )
                    )
                    rule.triggered_count += 1
                    rule.pending_count += 1
                    rule.last_status = "pending"
                    rule.last_detail = f"等待 {rule.expect_channel.upper()} 响应 (≤{rule.timeout_ms}ms)"
                    self.rev += 1

        return resolved

    def check_timeouts(self, now_ms: Optional[int] = None) -> list[ExpectResult]:
        """Resolve any pending expectations whose deadline has elapsed."""
        ts_str, cur_ms = now_timestamp_ms()
        if now_ms is not None:
            cur_ms = int(now_ms)
        resolved: list[ExpectResult] = []
        with self._lock:
            if not self._pending:
                return resolved
            remaining: list[_PendingExpect] = []
            for p in self._pending:
                rule = self._find_rule_locked(p.rule_id)
                if rule is None or not rule.enabled:
                    continue
                if cur_ms > p.deadline_ms:
                    passed = bool(p.negate)
                    reason = "forbidden_clear" if passed else "timeout"
                    detail = (
                        f"窗口内未出现禁止模式 ({p.timeout_ms}ms 通过)"
                        if passed
                        else f"超时 {p.timeout_ms}ms 未在 {p.expect_channel.upper()} 收到「{rule.expect_pattern}」"
                    )
                    res = ExpectResult(
                        rule_id=p.rule_id,
                        rule_name=p.rule_name,
                        passed=passed,
                        reason=reason,
                        trigger_channel=p.trigger_channel,
                        trigger_line_no=p.trigger_line_no,
                        trigger_ts_ms=p.trigger_ts_ms,
                        trigger_ts=p.trigger_ts,
                        trigger_text=p.trigger_text,
                        expect_channel=p.expect_channel,
                        expect_line_no=0,
                        expect_ts_ms=cur_ms,
                        expect_ts=ts_str,
                        expect_text="",
                        latency_ms=p.timeout_ms,
                        timeout_ms=p.timeout_ms,
                        detail=detail,
                    )
                    self._record_result_locked(rule, res)
                    resolved.append(res)
                else:
                    remaining.append(p)
            self._pending = remaining
        return resolved

    def correlate_window(
        self,
        anchor_channel: str,
        anchor_line_no: int,
        script_entries: Iterable[LogEntry],
        serial_entries: Iterable[LogEntry],
        window_ms: Optional[int] = None,
    ) -> dict[str, Any]:
        """Find all entries on the opposite channel within +-window_ms of (anchor_channel, anchor_line_no)."""
        if anchor_channel not in VALID_CHANNELS:
            return {"ok": False, "error": f"无效通道: {anchor_channel}"}
        win = self._clamp_window_ms(self.window_ms if window_ms is None else window_ms)
        src_list = list(script_entries if anchor_channel == "script" else serial_entries)
        target_channel = "serial" if anchor_channel == "script" else "script"
        dst_list = list(serial_entries if anchor_channel == "script" else script_entries)

        anchor: Optional[LogEntry] = None
        for e in src_list:
            if e.line_no == anchor_line_no:
                anchor = e
                break
        if anchor is None:
            return {"ok": False, "error": f"未找到 {anchor_channel.upper()} #{anchor_line_no}"}

        matches: list[dict[str, Any]] = []
        nearest: Optional[dict[str, Any]] = None
        nearest_abs = 10**18
        closest_outside: Optional[dict[str, Any]] = None
        closest_out_abs = 10**18

        for e in dst_list:
            if e.ts_ms <= 0 or anchor.ts_ms <= 0:
                continue
            delta = int(e.ts_ms - anchor.ts_ms)
            ad = abs(delta)
            if ad <= win:
                item = _serialize_timeline_entry(target_channel, e, delta_ms=delta)
                matches.append(item)
                if ad < nearest_abs:
                    nearest_abs = ad
                    nearest = item
            elif ad < closest_out_abs:
                closest_out_abs = ad
                closest_outside = _serialize_timeline_entry(target_channel, e, delta_ms=delta)

        return {
            "ok": True,
            "window_ms": win,
            "source_channel": anchor_channel,
            "target_channel": target_channel,
            "anchor": _serialize_timeline_entry(anchor_channel, anchor, delta_ms=0),
            "matches": matches,
            "match_line_nos": [m["line_no"] for m in matches],
            "nearest": nearest,
            "closest_outside": None if matches else closest_outside,
        }

    @staticmethod
    def build_unified_timeline(
        script_entries: Iterable[LogEntry],
        serial_entries: Iterable[LogEntry],
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        """Merge script and serial entries into a single chronologically ordered timeline."""
        merged: list[tuple[int, int, int, str, LogEntry]] = []
        for e in script_entries:
            merged.append((e.ts_ms, 0, e.line_no, "script", e))
        for e in serial_entries:
            merged.append((e.ts_ms, 1, e.line_no, "serial", e))
        merged.sort(key=lambda t: (t[0], t[1], t[2]))
        if limit > 0 and len(merged) > limit:
            merged = merged[-limit:]
        return [_serialize_timeline_entry(ch, entry) for _, _, _, ch, entry in merged]

    def summary(self) -> dict[str, Any]:
        with self._lock:
            triggered = sum(r.triggered_count for r in self.rules)
            passed = sum(r.passed_count for r in self.rules)
            failed = sum(r.failed_count for r in self.rules)
            pending = len(self._pending)
            resolved_total = passed + failed
            pass_rate = round((passed / resolved_total) * 100.0, 2) if resolved_total > 0 else 100.0
            return {
                "window_ms": self.window_ms,
                "rule_count": len(self.rules),
                "total_triggered": triggered,
                "passed": passed,
                "failed": failed,
                "pending": pending,
                "pass_rate": pass_rate,
                "rules": [r.to_state_dict() for r in self.rules],
                "recent_results": [res.to_dict() for res in list(self.results)[-40:]],
            }

    def to_config_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "window_ms": self.window_ms,
                "expect_rules": [r.to_config_dict() for r in self.rules],
            }

    def load_config_dict(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        with self._lock:
            if data.get("window_ms") is not None:
                self.window_ms = self._clamp_window_ms(data["window_ms"])
            raw_rules = data.get("expect_rules")
            if isinstance(raw_rules, list):
                loaded: list[CrossChannelExpectRule] = []
                for item in raw_rules:
                    if not isinstance(item, dict):
                        continue
                    try:
                        loaded.append(CrossChannelExpectRule.from_dict(item))
                    except Exception:
                        continue
                self.rules = loaded
            self.rev += 1
