"""
Extracts outfit data from the images of one blog post with Claude.

One request covers all selected images of a post, so the model can group the
photos that show the same outfit. The module paces the requests, tells an
exhausted credit from a rate limit, retries a refused or invalid response once
with the images split into two requests, and cleans the validated response.
"""
import base64
import hashlib
import importlib.metadata
import json
import logging
import os
import re
import time
import typing
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Sequence

import anthropic
from pydantic import ValidationError

from schema import (
    GARMENT_CATEGORY_BY_TYPE,
    GARMENT_TYPES_BY_CATEGORY,
    VOCABULARY_OF_FIELD,
    BaseColor,
    Material,
    OutfitExtraction,
    PostExtraction,
    UnlistedValue,
    describe_models,
)
from vocabularies import VOCABULARIES
from settings import Settings

logger = logging.getLogger(__name__)

# visual_analysis already makes the model describe the images first. The thinking of Claude Sonnet 5.6 cannot be
# turned off; the effort controls it, and thinking tokens are billed as output.
EFFORT = "low"
# Thinking counts towards this limit. A post whose response exceeds it is retried with the images split.
MAX_OUTPUT_TOKENS = 24_000
REQUEST_TIMEOUT_S = 300.0
# The SDK repeats requests after connection errors, 408, 409, 429 and 5xx responses
SDK_MAX_RETRIES = 3
MIN_CALL_INTERVAL_S = 1.0
RATE_LIMIT_RETRIES = 3
DEFAULT_RATE_LIMIT_WAIT_S = 60.0
MAX_RATE_LIMIT_WAIT_S = 120.0
MAX_TEXT_CHARS = 8_000
MAX_LINK_TEXTS = 40
MAX_IMAGE_CONTEXT_CHARS = 300
# Limits of the values that the model names as missing from a list (unlisted_values)
MAX_UNLISTED_CHARS = 60
MAX_UNLISTED_VALUES = 8
# Image preprocessing; part of the extraction hash
IMAGE_MAX_SIDE_PX = 1024
IMAGE_JPEG_QUALITY = 85
# Words of the vocabularies that are never brand names, such as a "JEANS:" heading in a post
GENERIC_BRAND_TERMS = frozenset(
    part.strip().casefold()
    for value in (*GARMENT_CATEGORY_BY_TYPE, *GARMENT_TYPES_BY_CATEGORY, *typing.get_args(BaseColor),
                  *typing.get_args(Material), "Shoes", "Boots", "Bag", "Jacket", "Top", "Accessories", "Outfit")
    for part in (value, *value.split("/"))
)

SYSTEM_INSTRUCTION = """\
You extract structured fashion data from the photos of one blog post.

Rules:
1. Describe only what is visible in the images. If an attribute of the person or the photo cannot be seen, use "Not visible". For garment attributes that do not apply to the item, use "Not applicable". Use null for free-text fields you cannot fill.
2. An outfit is one person wearing one set of clothes. Put all images that show the same person in the same clothes into one outfit, even if angle or crop differ. The same person in different clothes is a separate outfit. Two people in one image are two outfits.
3. Do not create outfits for images without a person wearing the clothes, such as product photos, flat lays, collages or close-ups of single items. List these images in rejected_images.
4. List each visible garment, shoe and accessory of an outfit once, with the closest garment_type.
5. Use "Not visible" for the weather of indoor photos and whenever the sky or the conditions cannot be seen.
6. Name a brand only if it appears in the post title, text, tags, image captions or link texts. Do not infer brands from the look of an item.
7. The post text can help to identify items, but do not describe items that are not visible in the images.
8. If no listed value describes an attribute well, use the closest listed value and name the term you would use in unlisted_values. Name established fashion terms, not descriptions of the single item.
"""

IMAGE_LABEL_TEMPLATE = "Image {number}{context}:"

PROMPT_TEMPLATE = """\
The {image_count} images above are from one blog post.

Post title: {title}
Published: {published}
Tags: {tags}
Link texts in the post: {link_texts}

Post text (may be shortened):
{text}

Fill the response schema for these images. Start with visual_analysis."""


class ExtractionError(Exception):
    """Base class for extraction failures of a single post."""


class UnusableResponseError(ExtractionError):
    """The model refused the request or returned an invalid response, also after splitting the images."""


class TransientExtractionError(ExtractionError):
    """A server error or timeout persisted after the SDK retries. The post can be retried in a later run."""


class RunStopError(Exception):
    """Base class for conditions that end extraction for the whole run."""


class QuotaExhaustedError(RunStopError):
    """The credit or spend limit is used up, or the rate limit did not recover after several waits."""


class CallBudgetExceededError(RunStopError):
    """The run reached MAX_CLAUDE_CALLS_PER_RUN."""


class FatalRequestError(RunStopError):
    """The API rejected a request with a client error other than 429, which points to a problem with the key, model or schema."""


class _UnusableResponse(Exception):
    """Internal signal that a response cannot be used; triggers the split retry."""


@dataclass(frozen=True)
class ImageInput:
    """One image of a post, prepared for the model.

    Attributes:
        jpeg (bytes): The resized image as JPEG.
        alt (Optional[str]): Alt text of the image in the post.
        caption (Optional[str]): Caption of the image in the post.
    """
    jpeg: bytes
    alt: Optional[str] = None
    caption: Optional[str] = None


@dataclass(frozen=True)
class PostContext:
    """Text context of a post, sent along with its images.

    Attributes:
        title (Optional[str]): Title of the post.
        published_date (Optional[str]): Publish date (YYYY-MM-DD).
        tags (tuple[str, ...]): Categories and tags from the feed.
        text (str): Text of the post.
        link_texts (tuple[str, ...]): Texts of the external links in the post.
    """
    title: Optional[str]
    published_date: Optional[str]
    tags: tuple[str, ...] = ()
    text: str = ""
    link_texts: tuple[str, ...] = ()


@dataclass
class UsageTotals:
    """Number of calls and tokens used in a run.

    Attributes:
        calls (int): Requests sent, including retries.
        input_tokens (int): Input tokens billed at the base price, including image tokens.
        cache_write_tokens (int): Input tokens written to the prompt cache.
        cache_read_tokens (int): Input tokens read from the prompt cache.
        output_tokens (int): Output tokens, including thinking.
        thinking_tokens (int): Part of the output tokens used for thinking.
    """
    calls: int = 0
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        """All input and output tokens."""
        return self.input_tokens + self.cache_write_tokens + self.cache_read_tokens + self.output_tokens

    def add(self, usage: Any) -> None:
        """Adds the token counts of one response.

        Args:
            usage: The ``usage`` of a response.
        """
        self.input_tokens += usage.input_tokens
        self.cache_write_tokens += usage.cache_creation_input_tokens or 0
        self.cache_read_tokens += usage.cache_read_input_tokens or 0
        self.output_tokens += usage.output_tokens
        if usage.output_tokens_details is not None:
            self.thinking_tokens += usage.output_tokens_details.thinking_tokens or 0


@dataclass
class ExtractionResult:
    """The cleaned extraction of one post.

    Attributes:
        extraction (PostExtraction): Outfits and rejected images. Image numbers
            refer to the order of the images passed to ``extract``, starting at 1.
        unassigned_indexes (list[int]): Images the model neither assigned to an
            outfit nor rejected.
        unusable_indexes (list[int]): Images whose part of a split request failed.
        split (bool): Whether the images had to be split into two requests.
    """
    extraction: PostExtraction
    unassigned_indexes: list[int] = field(default_factory=list)
    unusable_indexes: list[int] = field(default_factory=list)
    split: bool = False


def create_client(api_key: Optional[str] = None, timeout_s: float = REQUEST_TIMEOUT_S) -> anthropic.Anthropic:
    """Creates the client of the Claude API with timeout and retry options.

    Args:
        api_key: API key; defaults to the ANTHROPIC_API_KEY environment variable.
        timeout_s: Timeout per request attempt in seconds.

    Returns:
        anthropic.Anthropic: The configured client.

    Raises:
        ValueError: If no API key is available.
    """
    key = api_key or os.getenv("ANTHROPIC_API_KEY")
    if not key:
        raise ValueError("ANTHROPIC_API_KEY is not set")
    return anthropic.Anthropic(api_key=key, timeout=timeout_s, max_retries=SDK_MAX_RETRIES)


def extraction_hash(settings: Settings) -> str:
    """Returns a hash of everything that influences the extraction result.

    Args:
        settings: The run settings.

    Returns:
        str: 16 hexadecimal digits.
    """
    parts = {
        "system_instruction": SYSTEM_INSTRUCTION,
        "prompt_template": PROMPT_TEMPLATE,
        "image_label_template": IMAGE_LABEL_TEMPLATE,
        "schema": describe_models(include_descriptions=True),
        "model": settings.claude_model,
        "effort": EFFORT,
        "image_max_side_px": IMAGE_MAX_SIDE_PX,
        "image_jpeg_quality": IMAGE_JPEG_QUALITY,
        "max_images_per_post": settings.max_images_per_post,
        "max_text_chars": MAX_TEXT_CHARS,
        "max_link_texts": MAX_LINK_TEXTS,
        "anthropic": importlib.metadata.version("anthropic"),
    }
    payload = json.dumps(parts, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _shorten(text: Optional[str], limit: int) -> str:
    """Collapses whitespace and cuts a text to a maximum length.

    Args:
        text: The text; None is treated as empty.
        limit: Maximum number of characters.

    Returns:
        str: The shortened text.
    """
    collapsed = " ".join((text or "").split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 3].rstrip() + "..."


def _image_label(number: int, image: ImageInput) -> str:
    """Builds the text label placed before an image.

    Args:
        number: Number of the image, starting at 1.
        image: The image with its alt text and caption.

    Returns:
        str: For example ``Image 2 (alt text: "...", caption: "..."):``.
    """
    context = []
    if image.alt and image.alt.strip():
        context.append(f"alt text: {json.dumps(_shorten(image.alt, MAX_IMAGE_CONTEXT_CHARS))}")
    if image.caption and image.caption.strip():
        context.append(f"caption: {json.dumps(_shorten(image.caption, MAX_IMAGE_CONTEXT_CHARS))}")
    suffix = f" ({', '.join(context)})" if context else ""
    return IMAGE_LABEL_TEMPLATE.format(number=number, context=suffix)


def build_prompt(post: PostContext, image_count: int) -> str:
    """Builds the text prompt that follows the images.

    Args:
        post: Text context of the post.
        image_count: Number of images in the request.

    Returns:
        str: The prompt.
    """
    link_texts = [_shorten(text, 120) for text in post.link_texts if text and text.strip()][:MAX_LINK_TEXTS]
    text = post.text.strip()
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS].rstrip() + " [...]"
    return PROMPT_TEMPLATE.format(
        image_count=image_count,
        title=post.title or "(none)",
        published=post.published_date or "(unknown)",
        tags=", ".join(post.tags) or "(none)",
        link_texts="; ".join(link_texts) or "(none)",
        text=text or "(none)",
    )


def build_content(post: PostContext, images: Sequence[ImageInput]) -> list[dict[str, Any]]:
    """Builds the content blocks of the request: a label and the image for each image, then the prompt.

    Args:
        post: Text context of the post.
        images: The images, in the order in which they are numbered.

    Returns:
        list: Text and image blocks of the user message.
    """
    content: list[dict[str, Any]] = []
    for number, image in enumerate(images, start=1):
        content.append({"type": "text", "text": _image_label(number, image)})
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": "image/jpeg", "data": base64.standard_b64encode(image.jpeg).decode("ascii"),
        }})
    content.append({"type": "text", "text": build_prompt(post, len(images))})
    return content


def rate_limit_wait_s(error: anthropic.RateLimitError) -> Optional[float]:
    """Returns how long to wait after a 429 response.

    Args:
        error: The API error.

    Returns:
        Optional[float]: Seconds to wait, at most MAX_RATE_LIMIT_WAIT_S; None if the
        monthly spend limit is reached, so that waiting does not help.
    """
    if error.error_code == "enforced_spend_limit_reached":
        return None
    try:
        wait = float(error.response.headers.get("retry-after", ""))
    except ValueError:
        wait = DEFAULT_RATE_LIMIT_WAIT_S
    return min(max(wait, 1.0), MAX_RATE_LIMIT_WAIT_S)


def parse_response(response: Any) -> PostExtraction:
    """Validates a response and returns the extraction.

    Args:
        response: The ``Message`` returned by the API.

    Returns:
        PostExtraction: The validated model output.

    Raises:
        _UnusableResponse: If the model refused the request, the output was cut off or
            did not follow the schema, or the text is missing or invalid.
    """
    if response.stop_reason != "end_turn":
        raise _UnusableResponse(f"stop reason {response.stop_reason}")
    texts = [block.text for block in response.content if block.type == "text"]
    if not texts:
        raise _UnusableResponse("empty response text")
    try:
        return PostExtraction.model_validate_json(texts[-1])
    except ValidationError as e:
        raise _UnusableResponse(f"response failed validation ({e.error_count()} errors)") from e


def _clean_text(value: Optional[str]) -> Optional[str]:
    """Collapses whitespace and turns empty text into None.

    Args:
        value: Free text from the model.

    Returns:
        Optional[str]: The cleaned text or None.
    """
    cleaned = " ".join((value or "").split())
    return cleaned or None


def _verified_brands(brands: Sequence[str], reference_text: str) -> list[str]:
    """Keeps the brands that appear as whole words in the post's own text.

    Args:
        brands: Brand names returned by the model.
        reference_text: Title, text, tags, link texts, alt texts and captions of the post.

    Returns:
        list[str]: The verified brands without case-insensitive duplicates.
    """
    verified: dict[str, str] = {}
    for brand in brands:
        name = " ".join(brand.split())
        if len(name) < 2 or name.casefold() in verified or name.casefold() in GENERIC_BRAND_TERMS:
            continue
        if re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", reference_text, flags=re.IGNORECASE):
            verified[name.casefold()] = name
        else:
            logger.debug("Dropped brand %r: not found in the post text.", name)
    return list(verified.values())


def _restrict_indexes(extraction: PostExtraction, image_count: int) -> PostExtraction:
    """Removes image numbers outside 1..image_count from outfits and rejected images.

    Args:
        extraction: The model output.
        image_count: Number of images in the request.

    Returns:
        PostExtraction: A copy with valid image numbers only.
    """
    valid = range(1, image_count + 1)
    outfits = [
        outfit.model_copy(update={"image_indexes": [i for i in outfit.image_indexes if i in valid]})
        for outfit in extraction.outfits
    ]
    rejected = [item for item in extraction.rejected_images if item.index in valid]
    return extraction.model_copy(update={"outfits": outfits, "rejected_images": rejected})


def _shift_indexes(extraction: PostExtraction, offset: int) -> PostExtraction:
    """Adds an offset to all image numbers, to map a split request back to the full post.

    Args:
        extraction: The output of a split request.
        offset: Number of images before this part.

    Returns:
        PostExtraction: A copy with shifted image numbers.
    """
    outfits = [
        outfit.model_copy(update={"image_indexes": [i + offset for i in outfit.image_indexes]})
        for outfit in extraction.outfits
    ]
    rejected = [item.model_copy(update={"index": item.index + offset}) for item in extraction.rejected_images]
    return extraction.model_copy(update={"outfits": outfits, "rejected_images": rejected})


def clean_unlisted_values(values: Sequence[UnlistedValue]) -> list[UnlistedValue]:
    """Normalizes the values that the model names as missing from a list.

    Values that are empty, longer than MAX_UNLISTED_CHARS, repeated, or already
    in the list of the attribute (ignoring case) are dropped.

    Args:
        values: The unlisted values of one outfit.

    Returns:
        list[UnlistedValue]: The cleaned values, at most MAX_UNLISTED_VALUES.
    """
    cleaned: dict[tuple[str, str], UnlistedValue] = {}
    for item in values:
        value = _clean_text(item.value)
        if not value or len(value) > MAX_UNLISTED_CHARS:
            continue
        listed = {known.casefold() for known in VOCABULARIES[VOCABULARY_OF_FIELD[item.field]].active}
        key = (item.field, value.casefold())
        if key[1] not in listed and key not in cleaned:
            cleaned[key] = UnlistedValue(field=item.field, value=value)
    return list(cleaned.values())[:MAX_UNLISTED_VALUES]


def _clean_outfit(outfit: OutfitExtraction, reference_text: str) -> OutfitExtraction:
    """Normalizes the free text, lists and the focal index of one outfit.

    Args:
        outfit: An outfit with valid image numbers.
        reference_text: The post's own text, used to verify brands.

    Returns:
        OutfitExtraction: The cleaned outfit.
    """
    focal = outfit.focal_garment_index
    if focal is not None and not 1 <= focal <= len(outfit.garments):
        focal = None
    garments = [
        garment.model_copy(update={
            "description": _clean_text(garment.description),
            "design_details": list(dict.fromkeys(garment.design_details)),
        })
        for garment in outfit.garments
    ]
    return outfit.model_copy(update={
        "image_indexes": sorted(set(outfit.image_indexes)),
        "focal_garment_index": focal,
        "style_detail": _clean_text(outfit.style_detail),
        "aesthetic_other": _clean_text(outfit.aesthetic_other),
        "aesthetic_tags": list(dict.fromkeys(outfit.aesthetic_tags)),
        "brand_mentions": _verified_brands(outfit.brand_mentions, reference_text),
        "garments": garments,
        "unlisted_values": clean_unlisted_values(outfit.unlisted_values),
    })


def clean_extraction(
    extraction: PostExtraction,
    image_count: int,
    reference_text: str,
    unusable_indexes: Sequence[int] = (),
) -> tuple[PostExtraction, list[int]]:
    """Validates the image numbers and normalizes the outfits of a response.

    Args:
        extraction: The model output for the whole post.
        image_count: Number of images of the post.
        reference_text: The post's own text, used to verify brands.
        unusable_indexes: Images of a failed part of a split request.

    Returns:
        tuple[PostExtraction, list[int]]: The cleaned extraction and the images
        that were neither assigned to an outfit nor rejected.
    """
    restricted = _restrict_indexes(extraction, image_count)
    outfits = []
    for outfit in restricted.outfits:
        if not outfit.image_indexes:
            logger.info("Dropped an outfit without valid image numbers.")
            continue
        outfits.append(_clean_outfit(outfit, reference_text))
    assigned = {index for outfit in outfits for index in outfit.image_indexes}
    rejected = {}
    for item in restricted.rejected_images:
        if item.index not in assigned and item.index not in rejected:
            rejected[item.index] = item
    unassigned = sorted(set(range(1, image_count + 1)) - assigned - set(rejected) - set(unusable_indexes))
    cleaned = restricted.model_copy(update={
        "outfits": outfits,
        "rejected_images": [rejected[index] for index in sorted(rejected)],
    })
    return cleaned, unassigned


def reference_text(post: PostContext, images: Sequence[ImageInput]) -> str:
    """Joins all text of a post in which brand names may appear.

    Args:
        post: Text context of the post.
        images: The images with alt texts and captions.

    Returns:
        str: The joined text.
    """
    pieces = [post.title or "", post.text, *post.tags, *post.link_texts]
    for image in images:
        pieces.extend([image.alt or "", image.caption or ""])
    return "\n".join(piece for piece in pieces if piece)


class ClaudeExtractor:
    """Sends the images of a post to Claude and returns the cleaned outfits.

    The extractor counts calls and tokens over a run and keeps a minimum
    interval between calls. It is synchronous; async callers use
    ``asyncio.to_thread``.

    Attributes:
        usage (UsageTotals): Calls and tokens of the run so far.
    """

    def __init__(
        self,
        settings: Settings,
        client: Optional[Any] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initializes the extractor.

        Args:
            settings: The run settings.
            client: An ``anthropic.Anthropic`` client or a compatible test double;
                created from ANTHROPIC_API_KEY if omitted.
            sleep: Function used to wait; replaceable in tests.
            clock: Monotonic clock in seconds; replaceable in tests.
        """
        self._settings = settings
        self._client = client if client is not None else create_client()
        self._sleep = sleep
        self._clock = clock
        self._last_call_at: Optional[float] = None
        # The instructions and the schema are the same in all requests of a run and are read from the prompt cache
        self._request_options: dict[str, Any] = {
            "model": settings.claude_model,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "system": [{"type": "text", "text": SYSTEM_INSTRUCTION, "cache_control": {"type": "ephemeral"}}],
            "output_config": {
                "effort": EFFORT,
                "format": {"type": "json_schema", "schema": anthropic.transform_schema(PostExtraction)},
            },
        }
        self.usage = UsageTotals()

    def extract(self, post: PostContext, images: Sequence[ImageInput]) -> ExtractionResult:
        """Extracts the outfits shown in the images of one post.

        Args:
            post: Text context of the post.
            images: The selected images, at most ``max_images_per_post``.

        Returns:
            ExtractionResult: The cleaned extraction.

        Raises:
            ValueError: If no images or too many images are passed.
            UnusableResponseError: If no usable response was obtained, also after splitting.
            TransientExtractionError: If a server error or timeout persisted.
            RunStopError: If the credit, the call budget or a client error ends the run.
        """
        if not images:
            raise ValueError("extract() needs at least one image")
        if len(images) > self._settings.max_images_per_post:
            raise ValueError(f"{len(images)} images exceed MAX_IMAGES_PER_POST ({self._settings.max_images_per_post})")
        context = reference_text(post, images)
        try:
            extraction = self._request(post, images)
        except _UnusableResponse as e:
            if len(images) < 2:
                raise UnusableResponseError(str(e)) from e
            logger.warning("Unusable response for %d images (%s). Retrying with the images split into two requests.", len(images), e)
            return self._extract_split(post, images, context)
        cleaned, unassigned = clean_extraction(extraction, len(images), context)
        return ExtractionResult(extraction=cleaned, unassigned_indexes=unassigned)

    def _extract_split(self, post: PostContext, images: Sequence[ImageInput], context: str) -> ExtractionResult:
        """Sends the two halves of the images as separate requests and merges the results.

        Args:
            post: Text context of the post.
            images: All images of the post.
            context: The post's own text, used to verify brands.

        Returns:
            ExtractionResult: The merged extraction. Images of a failed half are
            reported as unusable.

        Raises:
            UnusableResponseError: If both halves fail.
        """
        middle = (len(images) + 1) // 2
        analyses: list[str] = []
        outfits: list[OutfitExtraction] = []
        rejected = []
        unusable: list[int] = []
        for offset, part in ((0, images[:middle]), (middle, images[middle:])):
            try:
                partial = self._request(post, part)
            except _UnusableResponse as e:
                logger.warning("Images %d-%d are still unusable after the split (%s).", offset + 1, offset + len(part), e)
                unusable.extend(range(offset + 1, offset + len(part) + 1))
                continue
            shifted = _shift_indexes(_restrict_indexes(partial, len(part)), offset)
            analyses.append(shifted.visual_analysis)
            outfits.extend(shifted.outfits)
            rejected.extend(shifted.rejected_images)
        if len(unusable) == len(images):
            raise UnusableResponseError("both halves of the split request were unusable")
        merged = PostExtraction(visual_analysis="\n\n".join(analyses), outfits=outfits, rejected_images=rejected)
        cleaned, unassigned = clean_extraction(merged, len(images), context, unusable)
        return ExtractionResult(extraction=cleaned, unassigned_indexes=unassigned, unusable_indexes=unusable, split=True)

    def _request(self, post: PostContext, images: Sequence[ImageInput]) -> PostExtraction:
        """Sends one request and validates the response.

        Args:
            post: Text context of the post.
            images: The images of this request.

        Returns:
            PostExtraction: The validated output; image numbers refer to ``images``.

        Raises:
            _UnusableResponse: If the response cannot be used.
        """
        response = self._generate(build_content(post, images))
        return parse_response(response)

    def _wait_for_slot(self) -> None:
        """Waits until MIN_CALL_INTERVAL_S has passed since the previous call."""
        if self._last_call_at is None:
            return
        remaining = MIN_CALL_INTERVAL_S - (self._clock() - self._last_call_at)
        if remaining > 0:
            self._sleep(remaining)

    def _generate(self, content: list[dict[str, Any]]) -> Any:
        """Calls the model with budget, pacing and rate limit handling.

        Args:
            content: The content blocks of the user message.

        Returns:
            The ``Message`` returned by the API.

        Raises:
            CallBudgetExceededError: If the call budget of the run is used up.
            QuotaExhaustedError: If the credit or spend limit is used up or a rate limit does not recover.
            FatalRequestError: For other client errors.
            TransientExtractionError: For server errors, timeouts and connection errors.
        """
        waits = 0
        while True:
            if self.usage.calls >= self._settings.max_claude_calls_per_run:
                raise CallBudgetExceededError(
                    f"MAX_CLAUDE_CALLS_PER_RUN ({self._settings.max_claude_calls_per_run}) reached"
                )
            self._wait_for_slot()
            self.usage.calls += 1
            try:
                response = self._client.messages.create(
                    messages=[{"role": "user", "content": content}], **self._request_options
                )
            except anthropic.RateLimitError as e:
                wait = rate_limit_wait_s(e)
                if wait is None:
                    raise QuotaExhaustedError(f"Spend limit reached: {e.message}") from e
                if waits >= RATE_LIMIT_RETRIES:
                    raise QuotaExhaustedError(f"Rate limit still exceeded after {waits} waits: {e.message}") from e
                waits += 1
                logger.warning("Rate limit reached. Waiting %.0f s before retry %d.", wait, waits)
                self._sleep(wait)
                continue
            except anthropic.PaymentRequiredError as e:
                raise QuotaExhaustedError(f"Credit used up or billing problem: {e.message}") from e
            except (anthropic.InternalServerError, anthropic.RequestTimeoutError, anthropic.ConflictError) as e:
                raise TransientExtractionError(f"Claude API error after retries: {e}") from e
            except anthropic.APIStatusError as e:
                raise FatalRequestError(f"The Claude API rejected the request: {e}") from e
            except anthropic.APIConnectionError as e:
                raise TransientExtractionError(f"Network error after retries: {e!r}") from e
            finally:
                self._last_call_at = self._clock()
            usage = response.usage
            self.usage.add(usage)
            logger.info(
                "Claude call %d: input %s tokens, cache write %s, cache read %s, output %s.",
                self.usage.calls, usage.input_tokens, usage.cache_creation_input_tokens,
                usage.cache_read_input_tokens, usage.output_tokens,
            )
            return response
