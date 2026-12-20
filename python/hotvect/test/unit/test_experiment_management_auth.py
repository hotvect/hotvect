from __future__ import annotations

from types import SimpleNamespace

import pytest

from hotvect.experiment_management.auth import CommandTokenProvider, SecretsManagerAuth, TokenProviderAuth


def test_token_provider_auth_sets_bearer_header():
    auth = TokenProviderAuth(lambda: "abc123")
    request = SimpleNamespace(headers={})
    auth(request)
    assert request.headers["Authorization"] == "Bearer abc123"


def test_token_provider_auth_keeps_existing_bearer_prefix():
    auth = TokenProviderAuth(lambda: "Bearer abc123")
    request = SimpleNamespace(headers={})
    auth(request)
    assert request.headers["Authorization"] == "Bearer abc123"


def test_command_token_provider_caches(monkeypatch):
    calls: list[list[str]] = []

    def fake_check_output(args, *, text, stderr):
        calls.append(list(args))
        return "tok\n"

    monkeypatch.setattr("hotvect.experiment_management.auth.subprocess.check_output", fake_check_output)

    provider = CommandTokenProvider(command="echo tok", ttl_seconds=60)
    assert provider() == "tok"
    assert provider() == "tok"
    assert len(calls) == 1


@pytest.mark.parametrize("region", [None, "us-west-2"])
def test_secrets_manager_auth_uses_aws_region_selection(monkeypatch, region):
    def client(service, *, region_name):
        assert service == "secretsmanager"
        assert region_name == region
        return SimpleNamespace(get_secret_value=lambda **_: {"SecretString": "token"})

    monkeypatch.setattr("hotvect.experiment_management.auth.boto3.client", client)
    auth = SecretsManagerAuth("ems-token") if region is None else SecretsManagerAuth("ems-token", region_name=region)
    request = SimpleNamespace(headers={})
    auth(request)
    assert request.headers["Authorization"] == "Bearer token"
