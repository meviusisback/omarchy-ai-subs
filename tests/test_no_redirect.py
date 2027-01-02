"""Offline tests for refusing every HTTP redirect without reading bodies."""

import contextlib
import email.message
import unittest
import urllib.error
import urllib.request
from unittest import mock

import fetch_usage as usage

REDIRECT_CODES = (301, 302, 303, 307, 308)
LOCATIONS = (
    ("same-origin", "/v1/balance"),
    ("cross-origin", "https://evil.example/landing"),
    ("missing", None),
)


class FakeResponse:
    """Minimal urllib response; reading a 3xx body fails the test at once."""

    def __init__(self, code, location=None, body=b"{}"):
        self.code = code
        self.status = code
        self.msg = "OK"
        self._headers = email.message.Message()
        if location is not None:
            self._headers["Location"] = location
        self._body = body
        self.read_calls = 0
        self.close_calls = 0

    def info(self):
        return self._headers

    def read(self, amount=-1):
        self.read_calls += 1
        if self.code in REDIRECT_CODES:
            raise AssertionError("redirect response body must never be read")
        return self._body if amount < 0 else self._body[:amount]

    def close(self):
        self.close_calls += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def make_request(url=None):
    return urllib.request.Request(
        url or usage.DEFTROUTER_BALANCE_URL,
        headers={"Authorization": "Bearer test-key", "Accept": "application/json"},
    )


@contextlib.contextmanager
def fake_https_transport(opener, responder):
    """Temporarily swap the HTTPS transport's https_open, restored in finally."""
    https_handlers = [h for h in opener.handlers
                      if isinstance(h, urllib.request.HTTPSHandler)]
    if len(https_handlers) != 1:
        raise AssertionError(f"expected one HTTPSHandler, got {https_handlers!r}")
    handler = https_handlers[0]
    had_local = "https_open" in handler.__dict__
    previous = handler.__dict__.get("https_open")
    handler.https_open = responder
    try:
        yield
    finally:
        if had_local:
            handler.https_open = previous
        else:
            del handler.https_open


class NoRedirectHandlerTests(unittest.TestCase):
    def assert_refused(self, call, response, code):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            call()
        exc = caught.exception
        self.assertEqual(exc.code, code)
        self.assertEqual(exc.msg, "redirect refused")
        self.assertIsNot(exc.fp, response)
        self.assertEqual(response.read_calls, 0, "body was read before refusal")
        self.assertEqual(response.close_calls, 1, "response was not closed once")
        exc.close()
        return exc

    def test_handler_refuses_all_redirect_codes_without_reading_body(self):
        handler = usage._NoRedirectHandler()
        handler.parent = mock.Mock()
        handler.parent.open.side_effect = AssertionError("redirect followed")
        for code in REDIRECT_CODES:
            for label, location in LOCATIONS:
                with self.subTest(code=code, location=label):
                    response = FakeResponse(code, location)
                    request = make_request()
                    method = getattr(handler, f"http_error_{code}")
                    self.assert_refused(
                        lambda method=method, request=request,
                        response=response, code=code: method(
                            request, response, code, "Found", response.info()),
                        response, code)
                    handler.parent.open.assert_not_called()

    def test_308_and_other_aliases_bind_the_refusing_handler(self):
        for name in ("http_error_301", "http_error_302", "http_error_303",
                     "http_error_307", "http_error_308"):
            with self.subTest(name=name):
                self.assertIs(
                    getattr(usage._NoRedirectHandler, name),
                    usage._NoRedirectHandler.http_error_302,
                )

    def test_308_uses_the_refusing_handler(self):
        handler = usage._NoRedirectHandler()
        handler.parent = mock.Mock()
        handler.parent.open.side_effect = AssertionError("redirect followed")
        for label, location in LOCATIONS:
            with self.subTest(location=label):
                response = FakeResponse(308, location)
                request = make_request()
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    handler.http_error_308(
                        request, response, 308, "Permanent Redirect",
                        response.info())
                self.assertEqual(caught.exception.msg, "redirect refused")
                self.assertEqual(response.read_calls, 0)
                self.assertEqual(response.close_calls, 1)
                handler.parent.open.assert_not_called()
                caught.exception.close()

    def test_redirect_request_hook_never_returns_a_follow_up_request(self):
        handler = usage._NoRedirectHandler()
        response = FakeResponse(302, "https://evil.example/landing")
        request = make_request()
        self.assertIsNone(handler.redirect_request(
            request, response, 302, "Found", response.info(),
            "https://evil.example/landing"))

    def test_close_error_still_refuses_redirect(self):
        handler = usage._NoRedirectHandler()
        response = FakeResponse(302, "/next")

        def broken_close():
            response.close_calls += 1
            raise OSError("already gone")

        response.close = broken_close
        request = make_request()
        with self.assertRaises(urllib.error.HTTPError) as caught:
            handler.http_error_302(
                request, response, 302, "Found", response.info())
        self.assertEqual(caught.exception.msg, "redirect refused")
        self.assertEqual(response.read_calls, 0)
        self.assertEqual(response.close_calls, 1)
        caught.exception.close()


class OpenerNoRedirectTests(unittest.TestCase):
    def redirect_transport(self, code, location):
        calls = []
        responses = []

        def responder(request):
            calls.append(request.full_url)
            if len(calls) > 1:
                raise AssertionError("redirect was followed")
            response = FakeResponse(code, location)
            responses.append(response)
            return response

        return responder, calls, responses

    def test_opener_refuses_all_redirect_codes_without_reading_or_following(self):
        for code in REDIRECT_CODES:
            for label, location in LOCATIONS:
                with self.subTest(code=code, location=label):
                    responder, calls, responses = self.redirect_transport(
                        code, location)
                    with fake_https_transport(usage._OPENER, responder):
                        with self.assertRaises(urllib.error.HTTPError) as caught:
                            usage._OPENER.open(make_request(), timeout=5)
                    response = responses[0]
                    exc = caught.exception
                    self.assertEqual(exc.code, code)
                    self.assertEqual(exc.msg, "redirect refused")
                    self.assertEqual(calls, [usage.DEFTROUTER_BALANCE_URL])
                    self.assertEqual(response.read_calls, 0)
                    self.assertEqual(response.close_calls, 1)
                    self.assertIsNot(exc.fp, response)
                    exc.close()

    def test_request_json_deftrouter_refuses_redirects_through_real_opener(self):
        for code in REDIRECT_CODES:
            with self.subTest(code=code):
                responder, calls, responses = self.redirect_transport(
                    code, "https://evil.example/steal")
                with fake_https_transport(usage._OPENER, responder):
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        usage._request_json(
                            usage.DEFTROUTER_BALANCE_URL, "test-key")
                response = responses[0]
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.msg, "redirect refused")
                self.assertEqual(calls, [usage.DEFTROUTER_BALANCE_URL])
                self.assertEqual(response.read_calls, 0)
                self.assertEqual(response.close_calls, 1)
                caught.exception.close()

    def test_request_json_martllm_refuses_redirects_through_real_opener(self):
        for code in REDIRECT_CODES:
            with self.subTest(code=code):
                responder, calls, responses = self.redirect_transport(
                    code, "https://evil.example/steal")
                with fake_https_transport(usage._OPENER, responder):
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        usage._request_json(
                            usage.MARTLLM_BALANCE_URL, "test-key")
                response = responses[0]
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.msg, "redirect refused")
                self.assertEqual(calls, [usage.MARTLLM_BALANCE_URL])
                self.assertEqual(response.read_calls, 0)
                self.assertEqual(response.close_calls, 1)
                caught.exception.close()

    def test_request_json_still_reads_a_normal_response(self):
        def responder(request):
            return FakeResponse(
                200, body=b'{"available_credits": 0}')

        with fake_https_transport(usage._OPENER, responder):
            body = usage._request_json(
                usage.DEFTROUTER_BALANCE_URL, "test-key")
        self.assertEqual(body, {"available_credits": 0})

    def test_callers_report_http_error_with_fp_none(self):
        for code in REDIRECT_CODES:
            with self.subTest(code=code):
                error = urllib.error.HTTPError(
                    usage.DEFTROUTER_BALANCE_URL, code, "redirect refused",
                    email.message.Message(), None)
                self.assertEqual(usage._transport_error(error), f"http-{code}")
                with mock.patch.object(
                        usage._OPENER, "open", side_effect=error):
                    self.assertEqual(
                        usage._fetch_copilot(
                            usage.SentinelToken("gho_test")),
                        {"error": f"http-{code}"})
                with mock.patch.object(
                        usage._OPENER, "open", side_effect=error):
                    self.assertEqual(
                        usage._fetch_cursor(
                            usage.SentinelToken("cur_test")),
                        {"error": f"http-{code}"})
                error.close()


if __name__ == "__main__":
    unittest.main()
