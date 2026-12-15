"""What a caller is told when a request is not authenticated."""

import pytest
from fastapi import FastAPI
from starlette.requests import Request

from tom_controller.api.auth import do_auth
from tom_controller.config import Settings
from tom_controller.exceptions import MissingCredentialsException, TomAuthException


@pytest.fixture(autouse=True)
def no_config_file(monkeypatch):
    monkeypatch.setenv("TOM_CONFIG_FILE", "/nonexistent/config.yaml")


def request(auth_mode: str, headers: dict[str, str], **settings) -> Request:
    app = FastAPI()
    app.state.settings = Settings(  # type: ignore[call-arg]
        auth_mode=auth_mode,
        api_keys=["good-key:automation"],
        **settings,
    )
    app.state.jwt_providers = []
    return Request(
        {
            "type": "http",
            "app": app,
            "scheme": "https",
            "server": ("tom.example.com", 443),
            "path": "/api/inventory",
            "headers": [
                (name.lower().encode(), value.encode())
                for name, value in headers.items()
            ],
        }
    )


async def rejection(auth_mode: str, headers: dict[str, str], **settings) -> TomAuthException:
    with pytest.raises(TomAuthException) as failure:
        await do_auth(request(auth_mode, headers, **settings))
    return failure.value


class TestApiKeyMode:
    async def test_accepted_key_identifies_its_user(self):
        result = await do_auth(request("api_key", {"X-API-Key": "good-key"}))

        assert result["method"] == "api_key"
        assert result["user"] == "automation"

    async def test_no_key_says_none_was_provided(self):
        error = await rejection("api_key", {})

        assert isinstance(error, MissingCredentialsException)
        assert str(error) == "No API key provided. Send one in a header: 'X-API-Key'"

    async def test_rejected_key_says_it_was_not_accepted(self):
        error = await rejection("api_key", {"X-API-Key": "wrong-key"})

        assert not isinstance(error, MissingCredentialsException)
        assert str(error) == "API key not accepted. Sent in header: 'X-API-Key'"

    async def test_rejected_key_is_not_repeated_in_the_error(self):
        error = await rejection("api_key", {"X-API-Key": "wrong-key"})

        assert "wrong-key" not in str(error)

    async def test_key_in_an_unrecognized_header_counts_as_not_provided(self):
        error = await rejection("api_key", {"X-Token": "good-key"})

        assert str(error) == "No API key provided. Send one in a header: 'X-API-Key'"

    async def test_error_names_the_configured_headers(self):
        error = await rejection(
            "api_key", {"X-Tom-Key": "wrong-key"}, api_key_headers=["X-API-Key", "X-Tom-Key"]
        )
        assert str(error) == "API key not accepted. Sent in header: 'X-Tom-Key'"

        error = await rejection(
            "api_key", {}, api_key_headers=["X-API-Key", "X-Tom-Key"]
        )
        assert str(error) == (
            "No API key provided. Send one in a header: 'X-API-Key', 'X-Tom-Key'"
        )


class TestJwtMode:
    async def test_no_authorization_header_says_no_token_was_provided(self):
        error = await rejection("jwt", {})

        assert isinstance(error, MissingCredentialsException)
        assert str(error) == (
            "No Bearer token provided. Send one in the 'Authorization' header."
        )

    async def test_other_authorization_scheme_is_named_as_the_problem(self):
        error = await rejection("jwt", {"Authorization": "Basic dXNlcjpwYXNz"})

        assert str(error) == "The 'Authorization' header does not hold a Bearer token"


class TestHybridMode:
    async def test_accepted_key_needs_no_token(self):
        result = await do_auth(request("hybrid", {"X-API-Key": "good-key"}))

        assert result["user"] == "automation"

    async def test_no_credentials_names_both_ways_to_authenticate(self):
        error = await rejection("hybrid", {})

        assert str(error) == (
            "No credentials provided. Send an API key in a header: 'X-API-Key', "
            "or a Bearer token in the 'Authorization' header."
        )

    async def test_rejected_key_without_a_token_reports_the_key(self):
        error = await rejection("hybrid", {"X-API-Key": "wrong-key"})

        assert str(error) == "API key not accepted. Sent in header: 'X-API-Key'"

    async def test_rejected_key_with_a_token_reports_the_token_result(self):
        error = await rejection(
            "hybrid", {"X-API-Key": "wrong-key", "Authorization": "Bearer not-a-jwt"}
        )

        assert str(error) == "Invalid JWT token - could not extract issuer"
