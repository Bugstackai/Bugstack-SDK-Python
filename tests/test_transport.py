"""Tests for bugstack.transport module."""

import time

import httpx
import pytest
import respx

from bugstack.transport import Transport
from bugstack.types import SDK_VERSION


class TestTransport:
    def test_enqueue_sends_payload(self):
        with respx.mock:
            route = respx.post("https://api.test.dev/capture").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )

            transport = Transport(
                endpoint="https://api.test.dev/capture",
                api_key="bs_test_key",
                timeout=2.0,
                max_retries=1,
                debug=False,
            )

            transport.enqueue({"apiKey": "bs_test_key", "error": {"message": "test"}})

            # Wait for background worker to process
            time.sleep(1.5)
            transport.shutdown()

            assert route.called

    def test_sends_correct_headers(self):
        captured_headers = {}

        def capture_request(request):
            captured_headers.update(dict(request.headers))
            return httpx.Response(200)

        with respx.mock:
            respx.post("https://api.test.dev/capture").mock(side_effect=capture_request)

            transport = Transport(
                endpoint="https://api.test.dev/capture",
                api_key="bs_test_key",
            )

            transport.enqueue({"test": True})
            time.sleep(1.5)
            transport.shutdown()

            assert captured_headers.get("x-bugstack-api-key") == "bs_test_key"
            assert captured_headers.get("x-bugstack-sdk-version") == SDK_VERSION
            assert captured_headers.get("content-type") == "application/json"

    def test_retry_on_failure(self):
        call_count = 0

        def fail_then_succeed(request):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return httpx.Response(500, text="Internal Server Error")
            return httpx.Response(200)

        with respx.mock:
            respx.post("https://api.test.dev/capture").mock(side_effect=fail_then_succeed)

            transport = Transport(
                endpoint="https://api.test.dev/capture",
                api_key="bs_test_key",
                max_retries=3,
            )

            transport.enqueue({"test": True})
            time.sleep(5)  # Allow time for retry with backoff
            transport.shutdown()

            assert call_count >= 2

    def test_queue_bounded(self):
        transport = Transport(
            endpoint="https://api.test.dev/capture",
            api_key="bs_test_key",
        )

        # Enqueue more than 100 items
        for i in range(150):
            transport.enqueue({"index": i})

        with transport._queue_lock:
            assert len(transport._queue) <= 100

        transport.shutdown()

    def test_shutdown_stops_worker(self):
        transport = Transport(
            endpoint="https://api.test.dev/capture",
            api_key="bs_test_key",
        )
        transport.shutdown()
        assert not transport._worker_thread.is_alive()


class TestTransportAsync:
    @pytest.mark.asyncio
    async def test_send_async(self):
        with respx.mock:
            route = respx.post("https://api.test.dev/capture").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )

            transport = Transport(
                endpoint="https://api.test.dev/capture",
                api_key="bs_test_key",
                max_retries=1,
            )

            result = await transport.send_async(
                {"apiKey": "key", "error": {"message": "async test"}}
            )
            transport.shutdown()

            assert result is True
            assert route.called

    @pytest.mark.asyncio
    async def test_send_async_retry(self):
        call_count = 0

        def fail_then_succeed(request):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return httpx.Response(500)
            return httpx.Response(200)

        with respx.mock:
            respx.post("https://api.test.dev/capture").mock(side_effect=fail_then_succeed)

            transport = Transport(
                endpoint="https://api.test.dev/capture",
                api_key="bs_test_key",
                max_retries=3,
            )

            result = await transport.send_async({"test": True})
            transport.shutdown()

            assert result is True
            assert call_count >= 2


class TestFirstRunSignals:
    """A new install must say why nothing arrives, and must not lose the error
    a short-lived process raised just before it exits."""

    def test_shutdown_sends_what_is_still_queued(self):
        with respx.mock() as router:
            route = router.post("https://api.test.dev/first-run").mock(return_value=httpx.Response(200))
            transport = Transport(endpoint="https://api.test.dev/first-run", api_key="bs_test_key")
            transport.enqueue({"test": True})
            transport.shutdown()  # no sleep: a script that errors and exits
            assert route.call_count == 1

    def test_missing_key_warns_without_debug(self, caplog):
        with respx.mock() as router:
            with caplog.at_level("WARNING", logger="bugstack"):
                transport = Transport(endpoint="https://api.test.dev/first-run", api_key="")
                transport.shutdown()
        assert "No API key" in caplog.text

    def test_rejected_key_warns_once_and_is_not_retried(self, caplog):
        with respx.mock() as router:
            route = router.post("https://api.test.dev/first-run").mock(return_value=httpx.Response(401))
            with caplog.at_level("WARNING", logger="bugstack"):
                transport = Transport(
                    endpoint="https://api.test.dev/first-run", api_key="wrong", max_retries=3
                )
                transport.enqueue({"a": 1})
                transport.enqueue({"b": 2})
                transport.shutdown()
        assert route.call_count == 2
        assert caplog.text.count("rejected the API key") == 1
