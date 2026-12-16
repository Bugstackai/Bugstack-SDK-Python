"""The startup hello: one canary on init so setup sees the app before any error."""

from unittest import mock

from bugstack.client import BugStackClient
from bugstack.hello import CANARY_FLAG, CANARY_NAME, hello_payload, hello_service
from bugstack.types import BugStackConfig


def _queued(client: BugStackClient) -> list:
    return list(client._transport._queue) if client._transport else []


class TestHelloPayload:
    def test_is_a_canary_ingest_recognises(self):
        error = hello_payload("bs_test_key")["error"]
        # Ingest reads error.name and error.metadata (packages/ingestion-sdk canary.ts).
        assert error["name"] == CANARY_NAME == "BugstackCanary"
        assert error["metadata"][CANARY_FLAG] is True
        assert CANARY_FLAG == "bugstackCanary"
        # The fields the JS-shaped schema requires.
        for field in ("id", "message", "route", "method", "timestamp"):
            assert error[field]

    def test_service_is_per_key_and_never_the_key(self):
        a, b = hello_service("bs_key_a"), hello_service("bs_key_b")
        assert a != b
        assert a.startswith("hello-") and len(a) == 22
        assert "bs_key_a" not in a
        assert hello_payload("bs_key_a")["error"]["metadata"]["service"] == a


class TestHelloOnInit:
    def _client(self, **over):
        with mock.patch("bugstack.client.Transport") as transport:
            transport.return_value._queue = []
            transport.return_value.enqueue.side_effect = transport.return_value._queue.append
            config = {"api_key": "bs_test_key", "capture_logging": False, **over}
            client = BugStackClient(BugStackConfig(**config))
        return client

    def test_sends_one_hello_at_startup(self):
        queued = _queued(self._client())
        assert len(queued) == 1
        assert queued[0]["error"]["name"] == "BugstackCanary"

    def test_no_hello_without_a_key(self):
        assert _queued(self._client(api_key="")) == []
        assert _queued(self._client(api_key="None")) == []

    def test_can_be_turned_off(self):
        assert _queued(self._client(send_hello=False)) == []

    def test_no_hello_in_dry_run_or_disabled(self):
        assert self._client(dry_run=True)._transport is None
        assert self._client(enabled=False)._transport is None
