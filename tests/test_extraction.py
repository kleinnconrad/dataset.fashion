"""Tests for the extraction with Claude in src/extraction.py, with a fake client."""
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import anthropic
import httpx2
import pytest

from extraction import (
    MIN_CALL_INTERVAL_S,
    CallBudgetExceededError,
    ClaudeExtractor,
    FatalRequestError,
    ImageInput,
    PostContext,
    QuotaExhaustedError,
    TransientExtractionError,
    UnusableResponseError,
    build_content,
    extraction_hash,
    rate_limit_wait_s,
)
from settings import Settings

FIXTURE = Path(__file__).parent / "fixtures" / "post_extraction.json"

POST = PostContext(
    title="Fall outfit",
    published_date="2026-10-08",
    tags=("Outfits", "Fall"),
    text="My new coat is from Everlane.",
    link_texts=("Shop the coat",),
)
IMAGES = [ImageInput(jpeg=f"jpeg-{n}".encode(), alt=f"Photo {n}") for n in range(1, 5)]


def fixture_payload() -> dict[str, Any]:
    """Returns a fresh copy of the fixture response."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def make_response(
    payload: Optional[dict[str, Any]] = None,
    *,
    text: Optional[str] = None,
    stop_reason: str = "end_turn",
) -> SimpleNamespace:
    """Builds an object with the attributes of a Message; without payload and text it has no text block."""
    if payload is not None:
        text = json.dumps(payload)
    content = [SimpleNamespace(type="thinking", thinking="")]
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=600, cache_creation_input_tokens=0, cache_read_input_tokens=400,
                              output_tokens=250, output_tokens_details=SimpleNamespace(thinking_tokens=50)),
    )


def api_error(kind: type[anthropic.APIStatusError], status: int, headers: Optional[dict[str, str]] = None,
              error_code: Optional[str] = None) -> anthropic.APIStatusError:
    """Builds an error as raised by the SDK."""
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "error", "message": "message", "details": {"error_code": error_code}}}
    return kind("message", response=httpx2.Response(status, headers=headers or {}, request=request), body=body)


class FakeClient:
    """Test double for the client of the Claude API: returns prepared responses or raises prepared errors, in order."""

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **request: Any) -> Any:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_extractor(outcomes: list[Any], max_calls: int = 10) -> tuple[ClaudeExtractor, FakeClient, list[float]]:
    """Creates an extractor with a fake client, a fixed clock and recorded sleeps."""
    client = FakeClient(outcomes)
    sleeps: list[float] = []
    settings = Settings(claude_model="test-model", max_images_per_post=8, max_claude_calls_per_run=max_calls)
    extractor = ClaudeExtractor(settings, client=client, sleep=sleeps.append, clock=lambda: 100.0)
    return extractor, client, sleeps


def test_content_alternates_labels_and_images_and_ends_with_the_prompt() -> None:
    content = build_content(POST, IMAGES[:2])
    assert content[0] == {"type": "text", "text": 'Image 1 (alt text: "Photo 1"):'}
    assert content[1]["source"] == {"type": "base64", "media_type": "image/jpeg",
                                    "data": base64.b64encode(b"jpeg-1").decode("ascii")}
    assert content[2]["text"] == 'Image 2 (alt text: "Photo 2"):'
    prompt = content[-1]["text"]
    assert len(content) == 5
    assert "The 2 images above" in prompt
    assert "Tags: Outfits, Fall" in prompt
    assert "My new coat is from Everlane." in prompt


def test_response_is_cleaned() -> None:
    extractor, client, _ = make_extractor([make_response(fixture_payload())])
    result = extractor.extract(POST, IMAGES)
    first, second = result.extraction.outfits
    assert first.image_indexes == [1, 2]
    assert first.style_detail == "Relaxed autumn minimalism"
    assert first.aesthetic_other is None
    assert first.aesthetic_tags == ["Quiet luxury/Old money"]
    assert first.garments[0].design_details == ["Buttons", "Pockets"]
    assert first.brand_mentions == ["Everlane"]
    assert second.focal_garment_index is None
    assert [item.index for item in result.extraction.rejected_images] == [3]
    assert result.unassigned_indexes == []
    assert not result.split
    assert extractor.usage.calls == 1
    assert extractor.usage.total_tokens == 1250


def test_generic_words_are_not_brands() -> None:
    payload = fixture_payload()
    payload["outfits"][0]["brand_mentions"] = ["JEANS", "Sweater", "Everlane", "Camel"]
    post = PostContext(title="Fall outfit", published_date=None, text="JEANS: Everlane. Sweater in camel.")
    extractor, _, _ = make_extractor([make_response(payload)])
    assert extractor.extract(post, IMAGES).extraction.outfits[0].brand_mentions == ["Everlane"]


def test_images_without_outfit_or_rejection_are_unassigned() -> None:
    payload = fixture_payload()
    payload["outfits"].pop()
    extractor, _, _ = make_extractor([make_response(payload)])
    result = extractor.extract(POST, IMAGES)
    assert result.unassigned_indexes == [4]


def half_payloads() -> tuple[dict[str, Any], dict[str, Any]]:
    """Returns responses for images 1-2 and 3-4 of a split request, numbered per half."""
    first_half = fixture_payload()
    first_half["outfits"] = first_half["outfits"][:1]
    first_half["outfits"][0]["image_indexes"] = [1, 2]
    first_half["rejected_images"] = []
    second_half = fixture_payload()
    second_half["outfits"] = second_half["outfits"][1:]
    second_half["outfits"][0]["image_indexes"] = [2]
    second_half["rejected_images"] = [{"index": 1, "reason": "Product/flat lay"}]
    return first_half, second_half


def test_refused_response_is_retried_with_the_images_split() -> None:
    first_half, second_half = half_payloads()
    extractor, client, _ = make_extractor([
        make_response(stop_reason="refusal"),
        make_response(first_half),
        make_response(second_half),
    ])
    result = extractor.extract(POST, IMAGES)
    assert result.split
    assert [outfit.image_indexes for outfit in result.extraction.outfits] == [[1, 2], [4]]
    assert [item.index for item in result.extraction.rejected_images] == [3]
    assert [len(request["messages"][0]["content"]) for request in client.requests] == [9, 5, 5]


def test_failed_half_is_reported_as_unusable() -> None:
    first_half, _ = half_payloads()
    extractor, _, _ = make_extractor([
        make_response(text="not json"),
        make_response(first_half),
        make_response(fixture_payload(), stop_reason="max_tokens"),
    ])
    result = extractor.extract(POST, IMAGES)
    assert result.unusable_indexes == [3, 4]
    assert result.unassigned_indexes == []
    assert len(result.extraction.outfits) == 1


def test_both_halves_unusable_raises() -> None:
    extractor, _, _ = make_extractor([make_response(stop_reason="refusal")] * 3)
    with pytest.raises(UnusableResponseError):
        extractor.extract(POST, IMAGES)


def test_single_image_is_not_split() -> None:
    extractor, _, _ = make_extractor([make_response()])
    with pytest.raises(UnusableResponseError):
        extractor.extract(POST, IMAGES[:1])
    assert extractor.usage.calls == 1


@pytest.mark.parametrize("error", [
    api_error(anthropic.RateLimitError, 429, error_code="enforced_spend_limit_reached"),
    api_error(anthropic.PaymentRequiredError, 402),
])
def test_exhausted_credit_stops_the_run(error: Exception) -> None:
    extractor, _, _ = make_extractor([error])
    with pytest.raises(QuotaExhaustedError):
        extractor.extract(POST, IMAGES)
    assert extractor.usage.calls == 1


def test_rate_limit_waits_and_retries() -> None:
    extractor, _, sleeps = make_extractor([api_error(anthropic.RateLimitError, 429, {"retry-after": "7"}),
                                           make_response(fixture_payload())])
    result = extractor.extract(POST, IMAGES)
    assert len(result.extraction.outfits) == 2
    assert 7.0 in sleeps
    assert extractor.usage.calls == 2


def test_rate_limit_gives_up_after_three_waits() -> None:
    extractor, _, _ = make_extractor([api_error(anthropic.RateLimitError, 429)] * 4)
    with pytest.raises(QuotaExhaustedError):
        extractor.extract(POST, IMAGES)
    assert extractor.usage.calls == 4


def test_call_budget_stops_the_run() -> None:
    extractor, _, _ = make_extractor([make_response(stop_reason="refusal")], max_calls=1)
    with pytest.raises(CallBudgetExceededError):
        extractor.extract(POST, IMAGES)


def test_rejected_request_is_fatal() -> None:
    extractor, _, _ = make_extractor([api_error(anthropic.BadRequestError, 400)])
    with pytest.raises(FatalRequestError):
        extractor.extract(POST, IMAGES)


@pytest.mark.parametrize("error", [
    api_error(anthropic.OverloadedError, 529),
    anthropic.APITimeoutError(request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages")),
])
def test_server_and_network_errors_are_transient(error: Exception) -> None:
    extractor, _, _ = make_extractor([error])
    with pytest.raises(TransientExtractionError):
        extractor.extract(POST, IMAGES)


def test_calls_keep_the_minimum_interval() -> None:
    extractor, _, sleeps = make_extractor([make_response(fixture_payload()), make_response(fixture_payload())])
    extractor.extract(POST, IMAGES)
    extractor.extract(POST, IMAGES)
    # The fake clock does not advance, so the second call waits the full interval
    assert sleeps == [MIN_CALL_INTERVAL_S]


def test_too_many_images_are_rejected() -> None:
    extractor, _, _ = make_extractor([])
    with pytest.raises(ValueError):
        extractor.extract(POST, IMAGES * 3)


def test_rate_limit_wait_is_bounded_and_none_at_the_spend_limit() -> None:
    assert rate_limit_wait_s(api_error(anthropic.RateLimitError, 429, {"retry-after": "1.5"})) == 1.5
    assert rate_limit_wait_s(api_error(anthropic.RateLimitError, 429, {"retry-after": "9000"})) == 120.0
    assert rate_limit_wait_s(api_error(anthropic.RateLimitError, 429, error_code="enforced_spend_limit_reached")) is None


def test_requests_set_the_effort_the_schema_and_no_sampling_values() -> None:
    extractor, client, _ = make_extractor([make_response(fixture_payload())])
    extractor.extract(POST, IMAGES)

    request = client.requests[0]
    assert request["model"] == "test-model"
    assert request["output_config"]["effort"] == "low"
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert request["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert not {"temperature", "top_p", "top_k", "thinking"} & request.keys()


def test_extraction_hash_depends_on_the_model() -> None:
    first = extraction_hash(Settings(claude_model="model-a"))
    assert first == extraction_hash(Settings(claude_model="model-a"))
    assert first != extraction_hash(Settings(claude_model="model-b"))
