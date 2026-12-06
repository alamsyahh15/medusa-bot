import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional


@dataclass
class _ChannelBuffer:
    messages: list[str] = field(default_factory=list)
    first_ts: float = 0.0
    latest_context: Any = None
    timer_task: Optional[asyncio.Task] = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ChannelMessageDebouncer:
    """
    Coalesces fragmented rapid-fire customer messages per Discord ticket channel
    into a single consolidated prompt after a short quiet window (debounce_seconds),
    bounded by max_wait_seconds so long typing streaks still get timely responses.
    """

    def __init__(
        self,
        on_flush: Callable[[int, str, Any], Awaitable[None]],
        get_timing: Callable[[], tuple[float, float]],
    ):
        self._on_flush = on_flush
        self._get_timing = get_timing
        self._buffers: dict[int, _ChannelBuffer] = {}

    def _get_or_create(self, channel_id: int) -> _ChannelBuffer:
        buf = self._buffers.get(channel_id)
        if buf is None:
            buf = _ChannelBuffer()
            self._buffers[channel_id] = buf
        return buf

    def enqueue(self, channel_id: int, text: str, context: Any = None) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return

        buf = self._get_or_create(channel_id)
        now = time.monotonic()
        if not buf.messages:
            buf.first_ts = now
        buf.messages.append(cleaned)
        if context is not None:
            buf.latest_context = context

        debounce_sec, max_wait_sec = self._get_timing()
        debounce_sec = max(1.0, float(debounce_sec))
        max_wait_sec = max(debounce_sec + 1.0, float(max_wait_sec))

        elapsed = now - buf.first_ts
        remaining_max = max(0.2, max_wait_sec - elapsed)
        delay = min(debounce_sec, remaining_max)

        if buf.timer_task and not buf.timer_task.done():
            buf.timer_task.cancel()

        buf.timer_task = asyncio.create_task(self._delayed_flush(channel_id, delay))

    def extend_on_typing(self, channel_id: int, extra_seconds: float = 4.0) -> None:
        """
        Extends an active debounce timer while the customer is still typing,
        bounded by max_wait_seconds so fragmented multi-bubble messages coalesce cleanly.
        """
        buf = self._buffers.get(channel_id)
        if not buf or not buf.messages or not buf.timer_task or buf.timer_task.done():
            return

        debounce_sec, max_wait_sec = self._get_timing()
        max_wait_sec = max(float(debounce_sec) + 2.0, float(max_wait_sec))
        elapsed = time.monotonic() - buf.first_ts
        remaining_max = max_wait_sec - elapsed
        if remaining_max <= 0.5:
            return

        delay = min(max(2.0, float(extra_seconds)), remaining_max)
        buf.timer_task.cancel()
        buf.timer_task = asyncio.create_task(self._delayed_flush(channel_id, delay))

    def cancel_channel(self, channel_id: int) -> None:
        buf = self._buffers.get(channel_id)
        if not buf:
            return
        if buf.timer_task and not buf.timer_task.done():
            buf.timer_task.cancel()
        buf.timer_task = None
        buf.messages.clear()
        buf.first_ts = 0.0

    async def _delayed_flush(self, channel_id: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

        buf = self._buffers.get(channel_id)
        if not buf:
            return

        async with buf.lock:
            if not buf.messages:
                return
            combined = "\n".join(buf.messages)
            latest_ctx = buf.latest_context
            buf.messages.clear()
            buf.first_ts = 0.0
            buf.timer_task = None

            try:
                await self._on_flush(channel_id, combined, latest_ctx)
            except Exception as e:
                print(f"⚠️ [TicketDebounce] Flush error ch={channel_id}: {e}")
