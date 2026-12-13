"""OpenAI 兼容模型接口；只负责生成补丁提案，不拥有工具执行权限。"""

from __future__ import annotations

import json
import re

import httpx


class OpenAICompatibleModelCaller:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_seconds: float = 60.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.client = client or httpx.Client(timeout=timeout_seconds, trust_env=False)
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    @staticmethod
    def _parse_json(content: str) -> dict:
        stripped = content.strip()
        if stripped.startswith("```"):
            stripped = re.sub(r"^```(?:json)?\s*|\s*```$", "", stripped)
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise ValueError("模型必须返回JSON对象")
        return parsed

    def __call__(self, prompt: str) -> dict:
        if self.base_url == "http://127.0.0.1:11434/v1":
            return self._local_action(prompt)
        response = self.client.post(
            f"{self.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "model": self.model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        response.raise_for_status()
        payload = response.json()
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as error:
            raise ValueError("模型响应缺少choices[0].message.content") from error
        return self._parse_json(content)

    def _local_action(self, prompt: str) -> dict:
        # Use the same validated action types as the planner. No API key, redirects or fallback.
        fields = ("action","relative_path","old_text","new_text","query","explanation")
        schema = {"type":"object", "properties":{k:{"type":"string"} for k in fields},
                  "required":list(fields), "additionalProperties":False}
        schema["properties"]["action"]["enum"] = ["patch","read","search","stop"]
        system = ("你是 Java 调试助手。只返回一个 JSON 动作，未使用的字段写空字符串。"
                  "如果已提供失败测试和源码，请根据测试断言直接生成 patch。"
                  "old_text 必须是被替换的生产源码原文，new_text 是对应的新文本，"
                  "relative_path 只填写相对路径，explanation 解释故障原因。"
                  "信息不足时读缺失文件或 stop，不要重复已成功的读取。")
        response = self.client.post(
            "http://127.0.0.1:11434/api/chat",
            json={"model":self.model, "think":False, "stream":False, "format":schema,
                  "options":{"temperature":0, "num_ctx":8192, "num_predict":3072},
                  "messages":[{"role":"system","content":system},{"role":"user","content":prompt}]},
            follow_redirects=False)
        response.raise_for_status()
        data = response.json()
        if (not isinstance(data, dict) or data.get("done") is not True
                or data.get("done_reason") == "length" or not isinstance(data.get("message"),dict)
                or not isinstance(data["message"].get("content"),str)):
            raise ValueError("本机模型未返回完整动作")
        value = self._parse_json(data["message"]["content"])
        action = value.get("action")
        if action == "stop":
            return {"action":"stop", "reason":value.get("explanation")}
        used = {"patch":("relative_path","old_text","new_text","explanation"),
                "read":("relative_path",), "search":("query",)}
        if not isinstance(action,str) or action not in used:
            raise ValueError("未知的本地模型动作")
        return {"action":action, **{name:value.get(name) for name in used[action]}}
