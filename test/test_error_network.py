import asyncio
import logging
import os
import socket
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote_plus, urlencode

import aiohttp
import pytest
import requests
import responses

from opencage.geocoder import (
    ForbiddenError, NetworkError, NetworkTimeoutError, NotAuthorizedError,
    OpenCageGeocode, RateLimitExceededError, SSLError, UnknownError)

os.environ['BACKOFF_MAX_TIME'] = '1'

KEY = 'oc_gc_0123456789abcdef0123456789abcdef'


def assert_key_not_exposed(exc, key=KEY):
    formatted = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    for text in (str(exc), repr(exc), formatted):
        assert key not in text
        assert quote_plus(key) not in text


def closed_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class FakeAioHttpResponse:
    def __init__(self, results=None, status=200):
        self.status = status
        self._payload = {'results': results} if results is not None else {'spam': 'eggs'}

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class HtmlErrorPageHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(502)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        self.wfile.write(b'<html><body><h1>502 Bad Gateway</h1></body></html>')

    def log_message(self, *args):
        pass


@pytest.fixture(scope='module')
def html_server_port():
    server = HTTPServer(('127.0.0.1', 0), HtmlErrorPageHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def test_connection_refused():
    geocoder = OpenCageGeocode(KEY, protocol='http', domain=f'localhost:{closed_port()}')

    with pytest.raises(NetworkError) as excinfo:
        geocoder.geocode('whatever')

    assert not isinstance(excinfo.value, NetworkTimeoutError)
    assert str(excinfo.value).startswith('ConnectionError: ')
    assert 'key=[REDACTED]' in str(excinfo.value)
    assert_key_not_exposed(excinfo.value)


def test_connection_refused_url_encoded_key():
    key = 'not a valid key+&'
    geocoder = OpenCageGeocode(key, protocol='http', domain=f'localhost:{closed_port()}')

    with pytest.raises(NetworkError) as excinfo:
        geocoder.geocode('whatever')

    assert 'key=[REDACTED]' in str(excinfo.value)
    assert_key_not_exposed(excinfo.value, key)


def test_tls_failure(html_server_port):
    geocoder = OpenCageGeocode(KEY, protocol='https', domain=f'localhost:{html_server_port}')

    with pytest.raises(NetworkError) as excinfo:
        geocoder.geocode('whatever')

    assert str(excinfo.value).startswith('SSLError: ')
    assert_key_not_exposed(excinfo.value)


@responses.activate
def test_timeout():
    geocoder = OpenCageGeocode(KEY)
    responses.add(
        responses.GET,
        geocoder.url,
        body=requests.exceptions.ConnectTimeout(
            "HTTPSConnectionPool(host='api.opencagedata.com', port=443): Max retries exceeded "
            f"with url: /geocode/v1/json?q=whatever&key={KEY} (Caused by ConnectTimeoutError())"
        ),
    )

    with pytest.raises(NetworkTimeoutError) as excinfo:
        geocoder.geocode('whatever')

    assert isinstance(excinfo.value, asyncio.TimeoutError)
    assert_key_not_exposed(excinfo.value)


@pytest.mark.asyncio
async def test_async_html_error_page(html_server_port):
    async with OpenCageGeocode(KEY, protocol='http', domain=f'localhost:{html_server_port}') as geocoder:
        with pytest.raises(UnknownError) as excinfo:
            await geocoder.geocode_async('whatever')

    assert str(excinfo.value) == 'Non-JSON result from server'
    assert_key_not_exposed(excinfo.value)


@pytest.mark.asyncio
async def test_async_connection_refused():
    async with OpenCageGeocode(KEY, protocol='http', domain=f'localhost:{closed_port()}') as geocoder:
        with pytest.raises(NetworkError) as excinfo:
            await geocoder.geocode_async('whatever')

    assert not isinstance(excinfo.value, NetworkTimeoutError)
    assert_key_not_exposed(excinfo.value)


@pytest.mark.asyncio
async def test_async_retries_after_client_error(monkeypatch):
    calls = []

    def get_fails_once(self, url, params=None, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise aiohttp.ClientConnectionError("connection lost")
        return FakeAioHttpResponse([])

    monkeypatch.setattr(aiohttp.ClientSession, 'get', get_fails_once)
    monkeypatch.setenv('BACKOFF_MAX_TIME', '10')

    async with OpenCageGeocode(KEY) as geocoder:
        results = await geocoder.geocode_async('whatever')

    assert len(calls) == 2
    assert results == []


@pytest.mark.asyncio
async def test_async_retries_after_unknown_error(monkeypatch):
    calls = []

    def get_bad_then_good(self, url, params=None, **kwargs):
        calls.append(1)
        return FakeAioHttpResponse(None if len(calls) == 1 else [])

    monkeypatch.setattr(aiohttp.ClientSession, 'get', get_bad_then_good)
    monkeypatch.setenv('BACKOFF_MAX_TIME', '10')

    async with OpenCageGeocode(KEY) as geocoder:
        results = await geocoder.geocode_async('whatever')

    assert len(calls) == 2
    assert results == []


@pytest.mark.asyncio
async def test_async_retries_after_timeout(monkeypatch):
    calls = []

    def get_times_out_once(self, url, params=None, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise asyncio.TimeoutError()
        return FakeAioHttpResponse([])

    monkeypatch.setattr(aiohttp.ClientSession, 'get', get_times_out_once)
    monkeypatch.setenv('BACKOFF_MAX_TIME', '10')

    async with OpenCageGeocode(KEY) as geocoder:
        results = await geocoder.geocode_async('whatever')

    assert len(calls) == 2
    assert results == []


def test_sync_retry_does_not_log_key(monkeypatch, caplog):
    caplog.set_level(logging.INFO)

    def get_fails(url, params=None, **kwargs):
        raise requests.exceptions.ConnectionError(f"connection lost {url}?{urlencode(params)}")

    monkeypatch.setattr(requests, 'get', get_fails)
    monkeypatch.setenv('BACKOFF_MAX_TIME', '1')

    with pytest.raises(NetworkError):
        OpenCageGeocode(KEY).geocode('whatever')

    assert KEY not in caplog.text


@pytest.mark.asyncio
async def test_async_retry_does_not_log_key(monkeypatch, caplog):
    caplog.set_level(logging.INFO)

    def get_fails(self, url, params=None, **kwargs):
        raise aiohttp.ClientConnectionError(f"connection lost {url}?{urlencode(params)}")

    monkeypatch.setattr(aiohttp.ClientSession, 'get', get_fails)
    monkeypatch.setenv('BACKOFF_MAX_TIME', '1')

    async with OpenCageGeocode(KEY) as geocoder:
        with pytest.raises(NetworkError):
            await geocoder.geocode_async('whatever')

    assert KEY not in caplog.text


@pytest.mark.parametrize(('status', 'error'), [
    (401, NotAuthorizedError),
    (403, ForbiddenError),
    (402, RateLimitExceededError),
    (429, RateLimitExceededError),
])
@pytest.mark.asyncio
async def test_async_terminal_status_not_retried(monkeypatch, status, error):
    calls = []

    def get_(self, url, params=None, **kwargs):
        calls.append(1)
        return FakeAioHttpResponse([], status=status)

    monkeypatch.setattr(aiohttp.ClientSession, 'get', get_)
    monkeypatch.setenv('BACKOFF_MAX_TIME', '10')

    async with OpenCageGeocode(KEY) as geocoder:
        with pytest.raises(error):
            await geocoder.geocode_async('whatever')

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_async_ssl_error_not_retried(monkeypatch):
    calls = []

    def get_(self, url, params=None, **kwargs):
        calls.append(1)
        raise aiohttp.ClientSSLError(None, OSError("certificate verify failed"))

    monkeypatch.setattr(aiohttp.ClientSession, 'get', get_)
    monkeypatch.setenv('BACKOFF_MAX_TIME', '10')

    async with OpenCageGeocode(KEY) as geocoder:
        with pytest.raises(SSLError):
            await geocoder.geocode_async('whatever')

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_async_connection_timeout(monkeypatch):
    def get_that_times_out(self, url, params=None, **kwargs):
        raise aiohttp.ServerTimeoutError(f"Connection timeout to host {url}?{urlencode(params)}")

    monkeypatch.setattr(aiohttp.ClientSession, 'get', get_that_times_out)

    async with OpenCageGeocode(KEY) as geocoder:
        with pytest.raises(NetworkTimeoutError) as excinfo:
            await geocoder.geocode_async('whatever')

    assert isinstance(excinfo.value, asyncio.TimeoutError)
    assert 'key=[REDACTED]' in str(excinfo.value)
    assert_key_not_exposed(excinfo.value)
