"""Shared test helpers. Every HTTP call is mocked: an unmocked requests.get or
requests.post fails the test instead of reaching the network."""
import io
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class FakeResponse:
    def __init__(self, json_data=None, status_code=200, content=b"", headers=None):
        self._json = json_data
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeHTTP:
    """Stands in for requests.get / requests.post: records each call and hands
    back queued responses in order. A queued exception is raised instead."""

    def __init__(self):
        self.calls = []
        self.responses = []

    def queue(self, *responses):
        self.responses.extend(responses)
        return self

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected HTTP call to {url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(url, *args, **kwargs):
        raise AssertionError(f"unmocked network call to {url}")
    monkeypatch.setattr(requests, "get", refuse)
    monkeypatch.setattr(requests, "post", refuse)


@pytest.fixture
def http_get(monkeypatch):
    fake = FakeHTTP()
    monkeypatch.setattr(requests, "get", fake)
    return fake


@pytest.fixture
def http_post(monkeypatch):
    fake = FakeHTTP()
    monkeypatch.setattr(requests, "post", fake)
    return fake


def jpeg_bytes(width=1200, height=900) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (120, 140, 160)).save(buf, format="JPEG")
    return buf.getvalue()
