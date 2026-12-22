import asyncio
from threading import Lock


class EventBroadcaster:
    def __init__(self):
        self._lock = Lock()
        self._listeners = {}

    def publish(self, updates):
        if not updates:
            return
        with self._lock:
            listeners = tuple(self._listeners.items())
        for queue, (loop, pending, awb) in listeners:
            kinds = {kind for kind, target in updates if awb is None or awb == target}
            if kinds:
                try:
                    loop.call_soon_threadsafe(self._enqueue, queue, pending, kinds)
                except RuntimeError:
                    # The subscriber's event loop shut down during publication.
                    continue

    @staticmethod
    def _enqueue(queue, pending, kinds):
        for kind in sorted(kinds - pending):
            queue.put_nowait(kind)
            pending.add(kind)

    async def stream(self, awb=None, *, keepalive=25):
        queue = asyncio.Queue(maxsize=2)
        pending = set()
        with self._lock:
            self._listeners[queue] = (asyncio.get_running_loop(), pending, awb)
        try:
            yield ": connected\n\n"
            while True:
                try:
                    kind = await asyncio.wait_for(queue.get(), timeout=keepalive)
                except TimeoutError:
                    yield ": keepalive\n\n"
                else:
                    pending.discard(kind)
                    yield f"event: {kind}\ndata: {{}}\n\n"
        finally:
            with self._lock:
                self._listeners.pop(queue, None)


events = EventBroadcaster()
