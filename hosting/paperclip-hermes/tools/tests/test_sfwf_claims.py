"""OIDC request against a local fake endpoint never prints token bytes."""

import base64
import contextlib
import io
import json
import os
from unittest import mock

from test_sfwf_config import FakeAPITestCase
from sfwf import claims


class ClaimsTests(FakeAPITestCase):
    def test_token_and_public_claims(self):
        public = {"iss": "https://token.actions.githubusercontent.com", "aud": claims.AUDIENCE, "sub": "example", "job_workflow_ref": "example-org/example-instance/.github/workflows/ph-plan.yml@" + "a" * 40}
        token = "header." + base64.urlsafe_b64encode(json.dumps(public).encode()).decode().rstrip("=") + ".signature"
        self.respond = lambda *args: (200, {"value": token})
        with mock.patch.dict(os.environ, ACTIONS_ID_TOKEN_REQUEST_URL=self.base + "/token?nonce=fixture", ACTIONS_ID_TOKEN_REQUEST_TOKEN="fixture-placeholder"):
            self.assertEqual(claims.request_token(), token)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                claims.print_claims()
        self.assertTrue(output.getvalue().startswith("SF_OIDC_CLAIMS="))
        self.assertNotIn(token, output.getvalue())
        self.assertIn("audience=", self.calls[0][1])
        for value in ("", "a.b", "a.@@@@.c"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                claims.decode(value)

    def test_request_failure_hides_diagnostics(self):
        self.respond = lambda *args: (403, {"value": "sensitive"})
        with mock.patch.dict(os.environ, ACTIONS_ID_TOKEN_REQUEST_URL=self.base + "/token", ACTIONS_ID_TOKEN_REQUEST_TOKEN="fixture-placeholder"), self.assertRaisesRegex(ValueError, "diagnostics suppressed"):
            claims.request_token()

    def test_request_token_audience_keyword(self):
        # Issue 83 P-U: the Tailscale token exchange asks for its own audience; the default is unchanged.
        token = "header." + base64.urlsafe_b64encode(b"{}").decode().rstrip("=") + ".signature"
        self.respond = lambda *args: (200, {"value": token})
        with mock.patch.dict(os.environ, ACTIONS_ID_TOKEN_REQUEST_URL=self.base + "/token", ACTIONS_ID_TOKEN_REQUEST_TOKEN="fixture-placeholder"):
            self.assertEqual(claims.request_token(audience="api://example-audience"), token)
            self.assertEqual(claims.request_token(), token)
        self.assertEqual([call[1] for call in self.calls],
                         ["/token?audience=api%3A%2F%2Fexample-audience", "/token?audience=api%3A%2F%2FAzureADTokenExchange"])
