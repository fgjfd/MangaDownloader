"""Thread-safe event delivery for the local web UI."""
import asyncio
import copy
import threading
import time


class EventHub:
    """Publish immutable-ish event copies to asyncio subscribers."""

    def __init__(self, loop=None):
        self._loop = loop
        self._queues = set()
        self._lock = threading.RLock()

    def subscribe(self, loop=None):
        """Create and register a queue bound to an event loop."""
        selected_loop = loop or self._loop
        if selected_loop is None:
            selected_loop = asyncio.get_event_loop()
        with self._lock:
            if self._loop is None:
                self._loop = selected_loop
            queue = asyncio.Queue()
            self._queues.add(queue)
        return queue

    def unsubscribe(self, queue):
        """Remove a subscriber queue."""
        with self._lock:
            self._queues.discard(queue)

    def publish(self, event):
        """Publish an event from any thread."""
        payload = copy.deepcopy(event)
        payload.setdefault("ts", time.time())
        with self._lock:
            loop = self._loop
            queues = tuple(self._queues)
        if loop is None or loop.is_closed():
            return
        for queue in queues:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, copy.deepcopy(payload))
            except RuntimeError:
                self.unsubscribe(queue)
