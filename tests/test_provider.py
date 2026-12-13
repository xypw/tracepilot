from __future__ import annotations

import httpx
import pytest

from patch_assistant.providers import OpenAICompatibleModelCaller


def test_provider_parses_structured_response_without_real_network() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-key"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"relative_path":"A.java","old_text":"a","new_text":"b","explanation":"fix"}'
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    caller = OpenAICompatibleModelCaller(
        base_url="https://example.test/v1",
        api_key="test-key",
        model="test-model",
        client=client,
    )
    assert caller("prompt")["relative_path"] == "A.java"
    client.close()


def test_provider_rejects_non_object_json() -> None:
    with pytest.raises(ValueError, match="JSON对象"):
        OpenAICompatibleModelCaller._parse_json("[]")


def test_local_model_uses_structured_actions_without_cloud_credentials():
    import json

    def handle(request):
        assert request.url == "http://127.0.0.1:11434/api/chat"
        assert "authorization" not in request.headers
        payload = json.loads(request.content)
        assert payload["format"]["properties"]["action"]["enum"] == ["patch","read","search","stop"]
        return httpx.Response(200, json={"done":True, "message":{"content":json.dumps({
            "action":"read","query":"","relative_path":"src/main/java/A.java",
            "old_text":"","new_text":"","explanation":""})}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        caller = OpenAICompatibleModelCaller(base_url="http://127.0.0.1:11434/v1",
                    api_key="unused",model="fixture",client=client)
        assert caller("diagnose") == {"action":"read","relative_path":"src/main/java/A.java"}
