from __future__ import annotations

import pytest

from invoice_pipeline.extraction import GEMINI_API_VERSION, GeminiInvoiceExtractor


def test_client_pins_the_json_schema_capable_api_version(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_client(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("google.genai.Client", fake_client)

    GeminiInvoiceExtractor(api_key="test-key")

    assert GEMINI_API_VERSION == "v1beta"
    assert captured["http_options"].api_version == "v1beta"  # type: ignore[attr-defined]


class Overloaded(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(f"{code} UNAVAILABLE")
        self.code = code
        self.status = "UNAVAILABLE"


def test_overload_retries_then_falls_back() -> None:
    from invoice_pipeline.extraction import generate_with_retries

    calls: list[str] = []
    sleeps: list[float] = []
    answers: list[object] = [Overloaded(503), Overloaded(429), Overloaded(503), "{}"]

    def generate(model: str) -> str:
        calls.append(model)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return str(answer)

    assert generate_with_retries(generate, "main", "lite", sleeps.append) == ("{}", "lite")
    assert calls == ["main", "main", "main", "lite"]
    assert sleeps == [3.0, 8.0]


def test_overload_everywhere_and_other_errors() -> None:
    import pytest

    from invoice_pipeline.extraction import ExtractionError, generate_with_retries

    def fail(code: int):  # type: ignore[no-untyped-def]
        def generate(model: str) -> str:
            raise Overloaded(code)

        return generate

    with pytest.raises(ExtractionError, match="Gemini is overloaded right now"):
        generate_with_retries(fail(503), "main", "lite", lambda s: None)
    with pytest.raises(ExtractionError, match="Model request failed"):
        generate_with_retries(fail(400), "main", "lite", lambda s: None)
