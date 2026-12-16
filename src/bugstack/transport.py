"""HTTP transport with async support and retry logic."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any, Optional

from .types import SDK_VERSION

logger = logging.getLogger("bugstack")

# Lazy import httpx to give a clear error if not installed
_httpx = None


def _get_httpx() -> Any:
    global _httpx
    if _httpx is None:
        try:
            import httpx
            _httpx = httpx
        except ImportError:
            raise ImportError(
                "bugstack requires httpx. Install it with: pip install httpx"
            )
    return _httpx


class Transport:
    """HTTP transport that sends error events to the BugStack API.

    Handles retry with exponential backoff and background sending.
    """

    def __init__(
        self,
        endpoint: str,
        api_key: str,
        timeout: float = 5.0,
        max_retries: int = 3,
        debug: bool = False,
    ) -> None:
        self._endpoint = endpoint
        self._api_key = api_key
        self._timeout = timeout
        self._max_retries = max_retries
        self._debug = debug
        self._worker_thread: Optional[threading.Thread] = None
        self._queue: list[dict[str, Any]] = []
        self._queue_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._rejected_warned = False
        if not api_key or api_key.strip() in ("undefined", "None", "null"):
            # Logged whatever ``debug`` says: a missing key is the most common
            # reason a new install sends nothing, and it is silent otherwise.
            logger.warning(
                "[BugStack] No API key: BUGSTACK_API_KEY is empty, so Bugstack "
                "will reject every event. Set it where your app runs and restart."
            )
        self._start_worker()

    def _start_worker(self) -> None:
        """Start background worker thread for sending events."""
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            daemon=True,
            name="bugstack-transport",
        )
        self._worker_thread.start()

    def _worker_loop(self) -> None:
        """Process queued events in the background."""
        while not self._stop_event.is_set():
            payloads: list[dict[str, Any]] = []
            with self._queue_lock:
                if self._queue:
                    payloads = self._queue[:]
                    self._queue.clear()

            for payload in payloads:
                self._send_with_retry(payload)

            self._stop_event.wait(timeout=0.5)

        # Stopping (atexit, shutdown()): send what is still queued, once each,
        # so a short-lived process (a script, a cron job, a management
        # command) does not exit with its error unsent.
        with self._queue_lock:
            remaining = self._queue[:]
            self._queue.clear()
        for payload in remaining:
            self._send_with_retry(payload, attempts=1)

    def enqueue(self, payload: dict[str, Any]) -> None:
        """Add a payload to the send queue (non-blocking)."""
        with self._queue_lock:
            # Bound the queue to prevent unbounded memory growth
            if len(self._queue) < 100:
                self._queue.append(payload)
            elif self._debug:
                logger.warning("[BugStack] Queue full, dropping event")

    def _warn_rejected(self, status: int) -> None:
        """Say once, whatever ``debug`` says, that Bugstack refused the key."""
        if self._rejected_warned:
            return
        self._rejected_warned = True
        logger.warning(
            "[BugStack] Bugstack rejected the API key (HTTP %d). Check that "
            "BUGSTACK_API_KEY matches the key on your Bugstack project page.",
            status,
        )

    def _send_with_retry(self, payload: dict[str, Any], attempts: Optional[int] = None) -> bool:
        """Send a payload with exponential backoff retry."""
        httpx = _get_httpx()

        headers = {
            "Content-Type": "application/json",
            "X-BugStack-API-Key": self._api_key,
            "X-BugStack-SDK-Version": SDK_VERSION,
        }

        tries = attempts if attempts is not None else self._max_retries
        for attempt in range(tries):
            try:
                with httpx.Client(timeout=self._timeout) as client:
                    response = client.post(
                        self._endpoint,
                        content=json.dumps(payload),
                        headers=headers,
                    )

                if response.status_code < 400:
                    if self._debug:
                        logger.debug("[BugStack] Event sent successfully")
                    return True

                if response.status_code in (401, 403):
                    # A wrong key stays wrong: retrying only delays the exit.
                    self._warn_rejected(response.status_code)
                    return False

                if self._debug:
                    logger.warning(
                        "[BugStack] HTTP %d: %s",
                        response.status_code,
                        response.text[:200],
                    )

            except Exception as exc:
                if self._debug:
                    logger.warning("[BugStack] Send failed (attempt %d): %s", attempt + 1, exc)

            # Exponential backoff: 1s, 2s, 4s
            if attempt < tries - 1:
                delay = 2 ** attempt
                time.sleep(delay)

        if self._debug:
            logger.error("[BugStack] Max retries exceeded, dropping event")
        return False

    async def send_async(self, payload: dict[str, Any]) -> bool:
        """Send a payload asynchronously (for async frameworks)."""
        httpx = _get_httpx()

        headers = {
            "Content-Type": "application/json",
            "X-BugStack-API-Key": self._api_key,
            "X-BugStack-SDK-Version": SDK_VERSION,
        }

        for attempt in range(self._max_retries):
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(
                        self._endpoint,
                        content=json.dumps(payload),
                        headers=headers,
                    )

                if response.status_code < 400:
                    if self._debug:
                        logger.debug("[BugStack] Event sent successfully (async)")
                    return True

                if response.status_code in (401, 403):
                    self._warn_rejected(response.status_code)
                    return False

            except Exception as exc:
                if self._debug:
                    logger.warning(
                        "[BugStack] Async send failed (attempt %d): %s", attempt + 1, exc
                    )

            if attempt < self._max_retries - 1:
                await asyncio.sleep(2 ** attempt)

        return False

    def shutdown(self) -> None:
        """Stop the worker thread after it sends what is still queued."""
        self._stop_event.set()
        if self._worker_thread and self._worker_thread.is_alive():
            # Room for the final drain: one request per queued event.
            self._worker_thread.join(timeout=max(2.0, self._timeout + 1.0))
