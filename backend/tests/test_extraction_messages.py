"""Offline extraction contract: a synthetic invoice and an in-memory Messages endpoint."""

import base64
import json
import os

import httpx
import pytest
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test.db")

from app.config import Settings
from app.schemas.invoice import ExtractedFields
from app.services import extraction


@pytest.mark.parametrize(
    "pin,expected",
    [
        (None, "claude-sonnet-5-5"),
        ("claude-sonnet-4-5", "claude-sonnet-5-5"),
        ("claude-sonnet-4-5-20250929", "claude-sonnet-5-5"),
        ("claude-sonnet-4-6", "claude-sonnet-4-6"),
    ],
)
async def test_extraction_messages_contract(monkeypatch, pin, expected):
    if pin is None:
        monkeypatch.delenv("EXTRACTION_MODEL", raising=False)
    else:
        monkeypatch.setenv("EXTRACTION_MODEL", pin)
    settings = Settings(
        _env_file=None, database_url="sqlite+aiosqlite:///:memory:", anthropic_api_key="offline"
    )
    monkeypatch.setattr(extraction, "get_settings", lambda: settings)
    invoice = {
        "line_items": [
            {
                "description": "Synthetic bolts",
                "quantity": 2,
                "unit_price_cents": 125,
                "amount_cents": 250,
            },
            {"description": "Synthetic nut", "amount_cents": 50},
        ],
        "subtotal_cents": 300,
        "tax_cents": 15,
        "total_cents": 315,
    }
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aRXkAAAAASUVORK5CYII="
    )

    # Use the same transport types as the installed Anthropic SDK.
    transport_api = httpx
    if not issubclass(DefaultAsyncHttpxClient, httpx.AsyncClient):
        import httpx2

        transport_api = httpx2

    def respond(request):
        assert request.url.path == "/v1/messages"
        body = json.loads(request.content)
        assert body["model"] == expected
        assert body["max_tokens"] == extraction.MAX_TOKENS
        assert not {"temperature", "top_p", "top_k"} & body.keys()
        if expected == "claude-sonnet-5-5":
            assert body["thinking"] == {"type": "between_tools"}
            assert body["output_config"] == {"effort": "high"}
        else:
            assert "thinking" not in body
            assert "output_config" not in body
        (message,) = body["messages"]
        assert message["role"] == "user"
        image, page, prompt = message["content"]
        assert image == {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": base64.b64encode(png).decode(),
            },
        }
        assert page["text"] == "Page 1 of 1"
        assert prompt["text"] == extraction.EXTRACTION_PROMPT
        return transport_api.Response(
            200,
            json={
                "id": "msg_synthetic",
                "type": "message",
                "role": "assistant",
                "model": expected,
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 20},
                "content": [
                    {"type": "thinking", "thinking": "", "signature": "synthetic"},
                    {"type": "text", "text": json.dumps(invoice)},
                ],
            },
        )

    async with DefaultAsyncHttpxClient(transport=transport_api.MockTransport(respond)) as http:
        client = AsyncAnthropic(
            api_key="offline", base_url="https://synthetic.invalid", http_client=http, max_retries=0
        )
        monkeypatch.setattr(extraction, "AsyncAnthropic", lambda **kwargs: client)
        fields = ExtractedFields.model_validate(await extraction._call_claude([(1, 1, png)]))
    assert [(i.description, i.amount_cents) for i in fields.line_items] == [
        ("Synthetic bolts", 250),
        ("Synthetic nut", 50),
    ]
    assert (fields.subtotal_cents, fields.tax_cents, fields.total_cents) == (300, 15, 315)
