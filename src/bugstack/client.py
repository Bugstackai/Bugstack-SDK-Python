"""Core BugStack client."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from .fingerprint import (
    Deduplicator,
    extract_error_location,
    format_traceback,
    generate_fingerprint,
)
from .hello import hello_payload
from .integrations import logging_capture
from .transport import Transport
from .types import BugStackConfig, EnvironmentInfo, ErrorEvent, RequestContext

logger = logging.getLogger("bugstack")


class BugStackClient:
    """Core client for capturing and reporting errors to BugStack.

    Thread-safe. Handles deduplication, filtering, and transport.
    """

    def __init__(self, config: BugStackConfig) -> None:
        self._config = config
        self._deduplicator = Deduplicator(window=config.deduplication_window)
        self._transport: Optional[Transport] = None

        if config.enabled and not config.dry_run:
            self._transport = Transport(
                endpoint=config.endpoint,
                api_key=config.api_key,
                timeout=config.timeout,
                max_retries=config.max_retries,
                debug=config.debug,
            )
            # One canary at startup: Bugstack's setup turns green on deploy
            # instead of waiting for the first real error (hello.py).
            key = (config.api_key or "").strip()
            if config.send_hello and key and key not in ("undefined", "None", "null"):
                self._transport.enqueue(hello_payload(key))

        # Caught-and-logged errors report through this client
        # (integrations/logging_capture.py).
        if config.enabled and config.capture_logging:
            logging_capture.install(self, capture_messages=config.capture_log_messages)

        if config.debug:
            logging.basicConfig(level=logging.DEBUG)
            logger.debug(
                "[BugStack] Client initialized (endpoint=%s, dry_run=%s)",
                config.endpoint,
                config.dry_run,
            )

    @property
    def config(self) -> BugStackConfig:
        return self._config

    def capture_exception(
        self,
        exc: BaseException,
        request: Optional[RequestContext] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Capture an exception and send it to BugStack.

        Returns True if the error was accepted (not filtered/deduplicated).
        Never raises — all errors are caught and logged in debug mode.
        """
        try:
            return self._do_capture(exc, request, metadata)
        except Exception as inner:
            if self._config.debug:
                logger.error("[BugStack] Error during capture: %s", inner)
            return False

    def _do_capture(
        self,
        exc: BaseException,
        request: Optional[RequestContext],
        metadata: Optional[dict[str, Any]],
    ) -> bool:
        if not self._config.enabled:
            return False

        # A log record for this same exception is not sent again.
        logging_capture.mark_reported(exc)

        # Check ignored_errors
        if self._is_ignored(exc):
            if self._config.debug:
                logger.debug("[BugStack] Error ignored: %s", type(exc).__name__)
            return False

        # Extract location info
        exc_type, file, function, line = extract_error_location(exc)
        stack_trace = format_traceback(exc)

        # Build event
        event = ErrorEvent(
            message=str(exc),
            stack_trace=stack_trace,
            file=file,
            function=function,
            exception_type=exc_type,
            fingerprint=generate_fingerprint(exc_type, file, function, line),
            request=request,
            environment=EnvironmentInfo(),
            timestamp=datetime.now(timezone.utc).isoformat(),
            metadata=metadata or {},
        )
        return self._send(event)

    def send_event(self, event: ErrorEvent, exc: Optional[BaseException] = None) -> bool:
        """Send a pre-built event (used by the logging integration).

        Applies ``ignored_errors`` (when ``exc`` is given), ``before_send``,
        deduplication and the transport, like ``capture_exception``. Never raises.
        """
        try:
            if not self._config.enabled:
                return False
            if exc is not None and self._is_ignored(exc):
                return False
            return self._send(event)
        except Exception as inner:
            if self._config.debug:
                logger.error("[BugStack] Error during capture: %s", inner)
            return False

    def _send(self, event: ErrorEvent) -> bool:
        # before_send hook
        if self._config.before_send:
            result = self._config.before_send(event)
            if result is None:
                if self._config.debug:
                    logger.debug("[BugStack] Event dropped by before_send")
                return False
            event = result

        # Deduplication
        if not self._deduplicator.should_send(event.fingerprint):
            if self._config.debug:
                logger.debug("[BugStack] Event deduplicated: %s", event.fingerprint)
            return False

        # Build payload
        payload = event.to_payload(self._config)

        # Dry run mode
        if self._config.dry_run:
            import json
            print(f"[BugStack DryRun] Would send: {json.dumps(payload, indent=2)}")
            return True

        # Enqueue for sending
        if self._transport:
            self._transport.enqueue(payload)

        if self._config.debug:
            logger.debug("[BugStack] Event queued: %s", event.fingerprint)

        return True

    def _is_ignored(self, exc: BaseException) -> bool:
        """Check if an exception matches any ignored_errors patterns."""
        for pattern in self._config.ignored_errors:
            if isinstance(pattern, type) and isinstance(exc, pattern):
                return True
            if isinstance(pattern, str) and pattern == str(exc):
                return True
        return False

    def shutdown(self) -> None:
        """Shut down the client and flush pending events."""
        logging_capture.uninstall(self)
        if self._transport:
            self._transport.shutdown()
