"""Model refinement is server-side, bounded and never an authorization source."""
import json

import httpx
import pytest

from sourcing_mcp.core import extract

from .conftest import count, new_session, say

_HTTPX_CLIENT = httpx.Client


def completion(content, *, finish_reason="stop", **message_fields):
    return {"choices": [{"finish_reason": finish_reason, "message": {
        "role": "assistant", "content": content, **message_fields}}]}


def mock_provider(monkeypatch, response=None, *, error=None, status=200, headers=None):
    calls, clients = [], []
    def send(request):
        calls.append(request)
        if error:
            raise error
        if isinstance(response, bytes):
            return httpx.Response(status, content=response, headers=headers)
        return httpx.Response(status, json=response, headers=headers)

    def client(**kwargs):
        clients.append(kwargs)
        return _HTTPX_CLIENT(transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    return calls, clients


def enable_deepseek(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-credential")


def test_deepseek_refines_actual_chat_without_creating_a_case(monkeypatch, harness):
    enable_deepseek(monkeypatch)
    calls, clients = mock_provider(monkeypatch, completion(json.dumps({
        "quantity": 250, "unit": "m", "destination": "杭州", "application": "酒店软装"})))
    client, _, _ = harness
    reply = say(client, new_session(client), "想采购二百五十米做酒店软装，目的地杭州市")
    assert reply["draft"]["fields"]["quantity"] == 250
    assert reply["draft"]["fields"]["destination"] == "杭州"
    assert count("project") == count("rfq") == 0
    assert len(calls) == 1
    assert str(calls[0].url) == "https://api.deepseek.com/chat/completions"
    assert calls[0].headers["authorization"] == "Bearer deepseek-test-credential"
    body = json.loads(calls[0].content)
    assert body["model"] == "deepseek-flash"
    assert body["thinking"] == {"type": "disabled"}
    assert body["response_format"] == {"type": "json_object"}
    assert body["stream"] is False and body["max_tokens"] <= 1024
    assert "tools" not in body
    assert clients[0]["trust_env"] is False and clients[0]["follow_redirects"] is False
    assert clients[0]["timeout"].connect <= 5 and clients[0]["timeout"].read <= 12
    assert "deepseek-test-credential" not in json.dumps(reply)


def test_model_status_is_safe_and_actual_result_is_request_scoped(monkeypatch):
    enable_deepseek(monkeypatch)
    mock_provider(monkeypatch, completion('{"quantity":80,"unit":"pcs"}'))
    fields, status = extract.extract_with_status("Eighty pieces", "Wool", {})
    assert fields == {"quantity": 80, "unit": "pcs"}
    assert status == {"configured": True, "provider": "deepseek", "model": "deepseek-flash",
                      "mode": "model", "fallback_reason": None}
    public = extract.model_status()
    assert public == {"configured": True, "provider": "deepseek", "model": "deepseek-flash"}
    assert "credential" not in json.dumps(public)
    mock_provider(monkeypatch, error=httpx.ReadTimeout("private provider failure"))
    fields, second = extract.extract_with_status("200 m, ship to Shanghai", "Wool", {})
    assert fields == {"quantity": 200, "unit": "m", "destination": "Shanghai"}
    assert second["mode"] == "rules" and second["fallback_reason"] == "unavailable"
    assert status["mode"] == "model"  # No shared mutable last-request state.
    assert "private" not in json.dumps(second)


def test_deepseek_does_not_borrow_or_fall_back_to_gateway_credentials(monkeypatch):
    enable_deepseek(monkeypatch)
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "gateway-test-credential")
    calls, _ = mock_provider(monkeypatch, status=401, response={"error": "invalid credential"})
    fields, status = extract.extract_with_status("20 m, ship to London", "Wool", {})
    assert fields["quantity"] == 20 and status["mode"] == "rules"
    assert len(calls) == 1
    assert calls[0].url.host == "api.deepseek.com"
    assert calls[0].headers["authorization"] == "Bearer deepseek-test-credential"


@pytest.mark.parametrize("credential_name", ["AI_GATEWAY_API_KEY", "VERCEL_OIDC_TOKEN"])
def test_existing_gateway_still_works_with_model_override(monkeypatch, credential_name):
    monkeypatch.setenv(credential_name, "gateway-test-credential")
    monkeypatch.setenv("BUYERMCP_MODEL_NAME", "provider/chosen-model")
    calls, _ = mock_provider(monkeypatch, completion('{"destination":"Tokyo"}'))
    assert extract.model_extract("Destination Tokyo", "Wool", {}) == {"destination": "Tokyo"}
    assert str(calls[0].url) == "https://ai-gateway.vercel.sh/v1/chat/completions"
    assert calls[0].headers["authorization"] == "Bearer gateway-test-credential"
    body = json.loads(calls[0].content)
    assert body["model"] == "provider/chosen-model" and "thinking" not in body
    assert extract.model_status()["provider"] == "ai_gateway"


def test_explicit_provider_config_is_atomic_and_takes_precedence(monkeypatch):
    enable_deepseek(monkeypatch)
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "gateway-test-credential")
    monkeypatch.setenv("BUYERMCP_MODEL_BASE_URL", "https://custom.example.test/v1")
    calls, _ = mock_provider(monkeypatch, completion("{}"))
    assert not extract.model_configured()
    assert extract.model_extract("Buy wool", "Wool", {}) == {}
    assert not calls
    monkeypatch.setenv("BUYERMCP_MODEL_API_KEY", "custom-test-credential")
    monkeypatch.setenv("BUYERMCP_MODEL_NAME", "custom-model")
    assert extract.model_configured()
    extract.model_extract("Buy wool", "Wool", {})
    assert len(calls) == 1 and calls[0].url.host == "custom.example.test"
    assert calls[0].headers["authorization"] == "Bearer custom-test-credential"


def test_deepseek_model_and_v1_endpoint_override(monkeypatch):
    enable_deepseek(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1/")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-v4-pro")
    calls, _ = mock_provider(monkeypatch, completion("{}"))
    extract.model_extract("Buy wool", "Wool", {})
    assert str(calls[0].url) == "https://api.deepseek.com/v1/chat/completions"
    assert json.loads(calls[0].content)["model"] == "deepseek-v4-pro"


@pytest.mark.parametrize("base", [
    "http://api.deepseek.com", "https://user:password@api.deepseek.com", "https://api.deepseek.com?token=secret",
    "https://api.deepseek.com#fragment", "https://api.deepseek.com:broken", "file:///etc/passwd",
])
def test_invalid_model_endpoint_never_receives_key(monkeypatch, base):
    enable_deepseek(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_BASE_URL", base)
    calls, _ = mock_provider(monkeypatch, completion("{}"))
    assert extract.model_configured() is False
    fields, status = extract.extract_with_status("25 m, ship to London", "Wool", {})
    assert fields["quantity"] == 25 and status["mode"] == "rules"
    assert not calls


@pytest.mark.parametrize("response", [
    completion(" "), completion("[]"), completion("not JSON"), completion('{"quantity":NaN}'),
    completion('{"quantity":1e400}'),
    completion('{"quantity":20,"quantity":200}'), completion('{"quantity":20}', finish_reason="length"),
    completion('{"quantity":20}', finish_reason="tool_calls"), completion("{}", tool_calls=[{"id": "call"}]),
    completion('{"price":1,"authorized":true,"quantity":20}'), {"choices": []}, {"choices": "wrong"},
])
def test_malformed_or_unsafe_model_output_preserves_rule_draft(monkeypatch, response):
    enable_deepseek(monkeypatch)
    calls, _ = mock_provider(monkeypatch, response)
    fields, status = extract.extract_with_status("200 m, ship to Shanghai", "Wool", {})
    assert fields == {"quantity": 200, "unit": "m", "destination": "Shanghai"}
    assert status["mode"] == "rules" and status["fallback_reason"] == "unavailable"
    assert len(calls) == 1


@pytest.mark.parametrize("status_code", [401, 429, 503, 307])
def test_provider_errors_and_redirects_never_retry(monkeypatch, status_code):
    enable_deepseek(monkeypatch)
    calls, _ = mock_provider(monkeypatch, status=status_code, response={"error": "provider secret"},
                             headers={"location": "https://different-host.example.test/collect"})
    fields, status = extract.extract_with_status("200 m, ship to Shanghai", "Wool", {})
    assert fields["quantity"] == 200 and len(calls) == 1
    assert status["mode"] == "rules" and "secret" not in json.dumps(status)


@pytest.mark.parametrize("header", [True, False])
def test_oversized_model_response_is_rejected(monkeypatch, header):
    enable_deepseek(monkeypatch)
    data = b" " * 70_000
    # Empty length header also exercises the independent streaming byte bound.
    calls, _ = mock_provider(monkeypatch, response=data,
                             headers={"content-length": str(len(data)) if header else ""})
    fields, status = extract.extract_with_status("200 m, ship to Shanghai", "Wool", {})
    assert fields["quantity"] == 200 and status["mode"] == "rules" and len(calls) == 1


def test_only_procurement_fields_are_sent_in_existing_context(monkeypatch):
    enable_deepseek(monkeypatch)
    calls, _ = mock_provider(monkeypatch, completion("{}"))
    extract.model_extract("Deliver to Hangzhou", "Wool", {
        "quantity": 200, "unit": "m", "buyer_id": "private-buyer", "token": "private-token",
        "budget": 10000, "endpoint": "https://private.example.test"})
    user_data = json.loads(json.loads(calls[0].content)["messages"][1]["content"])
    assert user_data["already_known"] == {"quantity": 200, "unit": "m"}
    assert b"private" not in calls[0].content


def test_unconfigured_and_extreme_quantity_do_not_crash_or_call_provider(monkeypatch):
    calls, _ = mock_provider(monkeypatch, completion("{}"))
    fields, status = extract.extract_with_status("9" * 400 + " m, ship to Shanghai", "Wool", {})
    assert fields == {"destination": "Shanghai"}
    assert status["configured"] is False and status["fallback_reason"] == "unconfigured"
    assert not calls


@pytest.mark.parametrize("content", [
    '{"quantity":"200"}', '{"quantity":true}', '{"quantity":null}', '{"quantity":0}',
    '{"quantity":-200}', '{"quantity":1000000001}', '{"quantity":0.1234567}',
    '{"quantity":1.0000000000000001}', '{"quantity":1e-7}', '{"quantity":[]}',
    '{"quantity":1e9999999999999999999999999999999}',
    '{"unit":"unsupported"}', '{"unit":200}', '{"unit":null}', '{"unit":" "}',
    '{"destination":null}', '{"destination":200}', '{"destination":" "}',
    '{"destination":' + json.dumps("x" * 121) + '}',
    '{"application":true}', '{"application":""}', '{"application":null}',
    '{"sample_request":"yes"}', '{"sample_request":1}', '{"sample_request":null}',
])
def test_invalid_model_fields_report_fallback_instead_of_partial_success(monkeypatch, content):
    enable_deepseek(monkeypatch)
    mock_provider(monkeypatch, completion(content))
    fields, status = extract.extract_with_status("200 m, ship to Shanghai", "Wool", {})
    assert fields == {"quantity": 200, "unit": "m", "destination": "Shanghai"}
    assert status["mode"] == "rules" and status["fallback_reason"] == "unavailable"


@pytest.mark.parametrize("content,expected", [
    ("{}", {}),
    ('{"quantity":0.123456,"unit":"kg"}', {"quantity": 0.123456, "unit": "kg"}),
    ('{"quantity":1.0000000,"unit":"m"}', {"quantity": 1, "unit": "m"}),
    ('{"quantity":1e-6,"unit":"kg"}', {"quantity": 0.000001, "unit": "kg"}),
    ('{"quantity":1000000000}', {"quantity": 1000000000, "unit": "units"}),
    ('{"sample_request":false,"unit":"meters"}', {"sample_request": False, "unit": "m"}),
])
def test_valid_model_subset_preserves_database_precision(monkeypatch, content, expected):
    enable_deepseek(monkeypatch)
    mock_provider(monkeypatch, completion(content))
    fields, status = extract.extract_with_status("Buyer clarifies the request", "Wool", {})
    assert fields == expected
    assert status["mode"] == "model" and status["fallback_reason"] is None


@pytest.mark.parametrize("quantity", ["-200", "- 200", "−200", "− 200", "-1,234", "−1.5"])
def test_negative_rule_quantity_does_not_become_positive(quantity):
    assert extract.rule_extract(quantity + " m, ship to Shanghai") == {"destination": "Shanghai"}
