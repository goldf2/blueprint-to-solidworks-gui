"""Headless, thread-safe run queue controller for AI analysis and Visual QA jobs."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

QueueKind = Literal["ai", "sw", "qa"]
RunQueueKind = Literal["ai", "qa"]
QueueState = Literal["running", "queued"]


def format_auto_tier_label(tier: str, model: str = "") -> str:
    """Format a compact UI tier label for auto-routed models (zero emojis)."""
    t_key = (tier or "").strip().lower()
    base = {
        "fast": "快速",
        "balanced": "均衡",
        "high": "高精",
    }.get(t_key, t_key)
    if not base:
        return ""
    m_low = (model or "").strip().lower()
    short_model = ""
    if "helium" in m_low:
        short_model = "helium"
    elif "neon-high" in m_low:
        short_model = "neon-high"
    elif "neon-medium" in m_low:
        short_model = "neon-med"
    elif "neon" in m_low:
        short_model = "neon"
    elif "carbon-high" in m_low:
        short_model = "carbon-high"
    elif "carbon-medium" in m_low:
        short_model = "carbon-med"
    elif "carbon" in m_low:
        short_model = "carbon"
    elif "gpt-4.1-mini" in m_low:
        short_model = "4.1-mini"
    elif "gpt-5.3-codex" in m_low:
        short_model = "5.3-codex"
    elif "gpt-5.4" in m_low:
        short_model = "5.4"
    elif "gpt-5.2" in m_low:
        short_model = "5.2"
    elif model:
        short_model = model.strip()[:16]
    return f"{base}({short_model})" if short_model else base


@dataclass(frozen=True)
class QueueEntryView:
    """Read-only snapshot row displayed in the Unified Task Queue Manager."""

    kind: QueueKind
    task_id: str
    drawing_number: str
    part_name: str
    source_group: str
    state: QueueState
    priority: int
    complexity_score: Optional[int] = None
    tier_label: str = ""
    detail: str = ""
    enqueued_at: float = 0.0


@dataclass
class _PendingSlot:
    kind: RunQueueKind
    task_id: str
    payload: Any
    priority: int = 10
    drawing_number: str = ""
    part_name: str = ""
    source_group: str = ""
    complexity_score: Optional[int] = None
    tier_label: str = ""
    detail: str = ""
    enqueued_at: float = field(default_factory=time.time)

    def to_view(self) -> QueueEntryView:
        return QueueEntryView(
            kind=self.kind,
            task_id=self.task_id,
            drawing_number=self.drawing_number,
            part_name=self.part_name,
            source_group=self.source_group,
            state="queued",
            priority=self.priority,
            complexity_score=self.complexity_score,
            tier_label=self.tier_label,
            detail=self.detail,
            enqueued_at=self.enqueued_at,
        )


@dataclass
class _ActiveSlot:
    kind: RunQueueKind
    task_id: str
    payload: Any = None
    priority: int = 10
    drawing_number: str = ""
    part_name: str = ""
    source_group: str = ""
    complexity_score: Optional[int] = None
    tier_label: str = ""
    detail: str = ""
    enqueued_at: float = 0.0

    def to_view(self) -> QueueEntryView:
        return QueueEntryView(
            kind=self.kind,
            task_id=self.task_id,
            drawing_number=self.drawing_number,
            part_name=self.part_name,
            source_group=self.source_group,
            state="running",
            priority=self.priority,
            complexity_score=self.complexity_score,
            tier_label=self.tier_label,
            detail=self.detail,
            enqueued_at=self.enqueued_at,
        )


class ManagedRunQueue:
    """Thread-safe queue controlling explicit waiting and active slots for AI and QA."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pending: List[_PendingSlot] = []
        self._active: Dict[Tuple[str, str], _ActiveSlot] = {}
        self._paused: bool = False

    def _insert_ordered_locked(self, slot: _PendingSlot, *, front: bool) -> None:
        if front:
            slot.priority = min(slot.priority, 0)
            self._pending.insert(0, slot)
            return
        insert_idx = len(self._pending)
        for i, cur in enumerate(self._pending):
            if slot.priority < cur.priority:
                insert_idx = i
                break
        self._pending.insert(insert_idx, slot)

    def enqueue(
        self,
        kind: RunQueueKind,
        task_id: str,
        payload: Any,
        *,
        priority: int = 10,
        front: bool = False,
        drawing_number: str = "",
        part_name: str = "",
        source_group: str = "",
        complexity_score: Optional[int] = None,
        tier_label: str = "",
        detail: str = "",
    ) -> bool:
        """Add or refresh a pending item.

        Returns True when newly inserted, or False when deduplicated against an
        already-active or already-pending slot (pending slots are refreshed in place
        and promoted if `front=True` or given a higher priority).
        """
        key = (kind, task_id)
        prio = int(priority)
        with self._lock:
            if key in self._active:
                return False
            for idx, existing in enumerate(self._pending):
                if existing.kind == kind and existing.task_id == task_id:
                    existing.payload = payload
                    if drawing_number:
                        existing.drawing_number = drawing_number
                    if part_name:
                        existing.part_name = part_name
                    if source_group:
                        existing.source_group = source_group
                    if complexity_score is not None:
                        existing.complexity_score = complexity_score
                    if tier_label:
                        existing.tier_label = tier_label
                    if detail:
                        existing.detail = detail
                    if front:
                        self._pending.pop(idx)
                        existing.priority = min(existing.priority, prio, 0)
                        self._pending.insert(0, existing)
                    elif prio < existing.priority:
                        self._pending.pop(idx)
                        existing.priority = prio
                        self._insert_ordered_locked(existing, front=False)
                    return False

            slot = _PendingSlot(
                kind=kind,
                task_id=task_id,
                payload=payload,
                priority=min(prio, 0) if front else prio,
                drawing_number=drawing_number,
                part_name=part_name,
                source_group=source_group,
                complexity_score=complexity_score,
                tier_label=tier_label,
                detail=detail,
                enqueued_at=time.time(),
            )
            self._insert_ordered_locked(slot, front=front)
            return True

    def pop_ready(self, max_concurrency: int) -> List[Tuple[RunQueueKind, str, Any]]:
        """Pop up to available concurrency slots when not paused."""
        with self._lock:
            if self._paused:
                return []
            avail = max(0, int(max_concurrency) - len(self._active))
            if avail <= 0 or not self._pending:
                return []
            launched: List[Tuple[RunQueueKind, str, Any]] = []
            while avail > 0 and self._pending:
                slot = self._pending.pop(0)
                key = (slot.kind, slot.task_id)
                self._active[key] = _ActiveSlot(
                    kind=slot.kind,
                    task_id=slot.task_id,
                    payload=slot.payload,
                    priority=slot.priority,
                    drawing_number=slot.drawing_number,
                    part_name=slot.part_name,
                    source_group=slot.source_group,
                    complexity_score=slot.complexity_score,
                    tier_label=slot.tier_label,
                    detail=slot.detail,
                    enqueued_at=slot.enqueued_at,
                )
                launched.append((slot.kind, slot.task_id, slot.payload))
                avail -= 1
            return launched

    def mark_finished(self, kind: str, task_id: str) -> bool:
        with self._lock:
            return self._active.pop((kind, task_id), None) is not None

    def pause(self) -> None:
        with self._lock:
            self._paused = True

    def resume(self) -> None:
        with self._lock:
            self._paused = False

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def promote(self, kind: str, task_id: str) -> bool:
        with self._lock:
            for idx, slot in enumerate(self._pending):
                if slot.kind == kind and slot.task_id == task_id:
                    self._pending.pop(idx)
                    slot.priority = min(slot.priority, 0)
                    self._pending.insert(0, slot)
                    return True
            return False

    def move(self, kind: str, task_id: str, delta: int) -> bool:
        step = int(delta)
        if step == 0:
            return False
        with self._lock:
            for idx, slot in enumerate(self._pending):
                if slot.kind == kind and slot.task_id == task_id:
                    target = max(0, min(len(self._pending) - 1, idx + step))
                    if target == idx:
                        return False
                    self._pending.pop(idx)
                    self._pending.insert(target, slot)
                    return True
            return False

    def remove_pending(self, kind: str, task_id: str) -> Optional[Any]:
        with self._lock:
            for idx, slot in enumerate(self._pending):
                if slot.kind == kind and slot.task_id == task_id:
                    self._pending.pop(idx)
                    return slot.payload
            return None

    def clear_pending(self, kind: Optional[str] = None) -> List[Tuple[RunQueueKind, str, Any]]:
        with self._lock:
            removed: List[Tuple[RunQueueKind, str, Any]] = []
            kept: List[_PendingSlot] = []
            for slot in self._pending:
                if kind is None or slot.kind == kind:
                    removed.append((slot.kind, slot.task_id, slot.payload))
                else:
                    kept.append(slot)
            self._pending = kept
            return removed

    def clear_all(self) -> List[Tuple[RunQueueKind, str, Any]]:
        with self._lock:
            removed: List[Tuple[RunQueueKind, str, Any]] = [
                (slot.kind, slot.task_id, slot.payload) for slot in self._pending
            ]
            for slot in self._active.values():
                removed.append((slot.kind, slot.task_id, slot.payload))
            self._pending.clear()
            self._active.clear()
            self._paused = False
            return removed

    def sort_pending(self, key_fn: Callable[[_PendingSlot], Any], *, reverse: bool = False) -> int:
        with self._lock:
            self._pending.sort(key=key_fn, reverse=reverse)
            return len(self._pending)

    def has_pending(self, kind: Optional[str] = None) -> bool:
        with self._lock:
            if kind is None:
                return bool(self._pending)
            return any(slot.kind == kind for slot in self._pending)

    def is_pending(self, kind: str, task_id: str) -> bool:
        with self._lock:
            return any(slot.kind == kind and slot.task_id == task_id for slot in self._pending)

    def is_active(self, kind: str, task_id: str) -> bool:
        with self._lock:
            return (kind, task_id) in self._active

    def counts(self) -> Tuple[int, int]:
        with self._lock:
            return (len(self._active), len(self._pending))

    def snapshot(self) -> List[QueueEntryView]:
        with self._lock:
            running = [slot.to_view() for slot in self._active.values()]
            waiting = [slot.to_view() for slot in self._pending]
            return running + waiting
