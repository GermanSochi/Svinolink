"""Внутренняя статистика бота для дашборда."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from threading import Lock


@dataclass
class DownloadStat:
    url: str
    ok: bool
    method: str
    size: int
    elapsed_ms: int
    ts: float
    error: str = ""


@dataclass
class BotStats:
    started_at: float = field(default_factory=time.time)
    messages_processed: int = 0
    instagram_attempts: int = 0
    instagram_success: int = 0
    instagram_fail: int = 0
    instagram_bytes: int = 0
    last_download: DownloadStat | None = None
    recent_downloads: deque[DownloadStat] = field(default_factory=lambda: deque(maxlen=20))
    recent_errors: deque[str] = field(default_factory=lambda: deque(maxlen=15))
    video_deliveries: dict[str, dict[str, int]] = field(default_factory=dict)
    last_ig_ack_ms: int | None = None
    last_album: dict[str, int] | None = None
    last_ig_preview_ms: int | None = None
    _lock: Lock = field(default_factory=Lock, repr=False)

    def record_download(self, stat: DownloadStat) -> None:
        with self._lock:
            self.instagram_attempts += 1
            if stat.ok:
                self.instagram_success += 1
                self.instagram_bytes += stat.size
            else:
                self.instagram_fail += 1
            self.last_download = stat
            self.recent_downloads.append(stat)

    def record_message(self) -> None:
        with self._lock:
            self.messages_processed += 1

    def record_video_delivery(self, method: str, elapsed_ms: int, telegram_ms: int) -> None:
        with self._lock:
            count = self.video_deliveries.get(method, {}).get("count", 0)
            self.video_deliveries[method] = {
                "count": count + 1, "last_ms": elapsed_ms, "telegram_ms": telegram_ms,
            }

    def record_video_ack(self, elapsed_ms: int) -> None:
        with self._lock:
            self.last_ig_ack_ms = elapsed_ms

    def record_album_delivery(self, slides: int, elapsed_ms: int) -> None:
        with self._lock:
            self.last_album = {"slides": slides, "elapsed_ms": elapsed_ms}

    def record_instagram_preview(self, elapsed_ms: int) -> None:
        with self._lock:
            self.last_ig_preview_ms = elapsed_ms

    def record_error(self, msg: str) -> None:
        with self._lock:
            ts = time.strftime("%H:%M:%S")
            self.recent_errors.append(f"[{ts}] {msg}")

    def snapshot(self) -> dict:
        with self._lock:
            uptime = int(time.time() - self.started_at)
            hours, rem = divmod(uptime, 3600)
            mins, secs = divmod(rem, 60)
            return {
                "uptime": f"{hours}ч {mins}м {secs}с",
                "uptime_seconds": uptime,
                "messages": self.messages_processed,
                "last_ig_ack_ms": self.last_ig_ack_ms,
                "last_album": self.last_album,
                "last_ig_preview_ms": self.last_ig_preview_ms,
                "video_deliveries": self.video_deliveries.copy(),
                "ig_attempts": self.instagram_attempts,
                "ig_success": self.instagram_success,
                "ig_fail": self.instagram_fail,
                "ig_bytes": self.instagram_bytes,
                "ig_bytes_human": _human_bytes(self.instagram_bytes),
                "last_download": _dl_to_dict(self.last_download),
                "recent_downloads": [_dl_to_dict(d) for d in list(self.recent_downloads)[-10:]],
                "recent_errors": list(self.recent_errors),
            }


def _human_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _dl_to_dict(s: DownloadStat | None) -> dict | None:
    if not s:
        return None
    return {
        "url": s.url,
        "ok": s.ok,
        "method": s.method,
        "size": s.size,
        "size_human": _human_bytes(s.size),
        "elapsed_ms": s.elapsed_ms,
        "error": s.error,
        "ts": time.strftime("%H:%M:%S", time.localtime(s.ts)),
    }


bot_stats = BotStats()
