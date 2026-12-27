"""
Weekly maintenance of the source registry.

The weekly run
1. re-checks the feeds of dormant and broken sources, so that they can return,
2. asks Claude with web search for the country and language of sources
   whose country was so far inferred only from the domain or the feed,
3. asks Claude with web search for new blogs, in up to SEARCHES_PER_WEEK
   searches with successive focuses, starting with the focus of the week, and
   admits the candidates that pass the admission rules.

Usage:
    uv run python src/discovery.py [--output-dir PATH]
"""
import argparse
import json
import logging
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, TypeVar
from urllib.parse import urlsplit

import anthropic
from dotenv import load_dotenv
from pydantic import AliasChoices, BaseModel, Field, ValidationError

from content import SHOP_DOMAINS, SOCIAL_DOMAINS
from extraction import (
    MIN_CALL_INTERVAL_S,
    CallBudgetExceededError,
    FatalRequestError,
    QuotaExhaustedError,
    RunStopError,
    TransientExtractionError,
    create_client,
)
from feeds import FeedError, Fetcher, ParsedFeed, fetch_feed, find_feed, http_get
from pipeline import LEGACY_DATA_DIR
from settings import Settings
from sources import (
    ADMITTED_STATUSES,
    MAX_ADMITTED_SOURCES,
    SourceEntry,
    SourceRegistry,
    evaluate_candidate,
    language_code,
    record_feed_result,
    seed_from_legacy,
)
from state import append_run_log
from urls import domain_id

logger = logging.getLogger(__name__)

MAX_DISCOVERY_CALLS = 12
LOOKUP_BATCH_SIZE = 20
LOOKUP_REPEAT_DAYS = 180
CANDIDATES_PER_SEARCH = 15
MAX_ADMISSIONS_PER_WEEK = 10
# Searches per weekly run, each with the next focus; together with the country lookups within MAX_DISCOVERY_CALLS
SEARCHES_PER_WEEK = 4
# Time budget of the weekly run: no search is started after it, so that the workflow commits the registry before
# its timeout. A search takes at most MAX_SEARCH_CONTINUATIONS + 1 requests of SEARCH_REQUEST_TIMEOUT_S.
MAINTENANCE_DEADLINE_MINUTES = 20
SEARCH_REQUEST_TIMEOUT_S = 300.0
# Beginning of an answer that named no blog, kept in the run log
ANSWER_EXCERPT_CHARS = 300
RECHECK_WORKERS = 8
# A search needs several steps; the lowest effort ends it early
SEARCH_EFFORT = "medium"
SEARCH_MAX_OUTPUT_TOKENS = 16_000
# Web searches per request; every search is billed in addition to the tokens
MAX_WEB_SEARCHES = 8
# The API pauses a long search; the request is then continued at most this often
MAX_SEARCH_CONTINUATIONS = 3
SEARCH_TOOL: dict[str, Any] = {"type": "web_search_20260318", "name": "web_search", "max_uses": MAX_WEB_SEARCHES}
# The focus changes every ISO week, to widen the sample beyond the US-centric legacy sources
SEARCH_FOCUS = (
    "menswear and men's personal style",
    "personal style blogs from France, Germany, Italy, Spain and Scandinavia",
    "plus-size fashion",
    "style over 50",
    "students and young adults",
    "petite fashion",
    "secondhand, vintage and sustainable fashion",
    "workwear and office outfits",
    "fashion bloggers in Asia",
    "fashion bloggers in the United Kingdom and Ireland",
    "fashion bloggers in Australia and New Zealand",
    "modest fashion",
)
MAX_CANDIDATES_EVALUATED = 30
# Hosts that are never personal blogs: platforms, magazines and newspapers
EXCLUDED_CANDIDATE_DOMAINS = SOCIAL_DOMAINS | SHOP_DOMAINS | frozenset({
    "google.com", "wikipedia.org", "reddit.com", "quora.com", "medium.com",
    "feedspot.com", "vogue.com", "vogue.co.uk", "elle.com", "harpersbazaar.com", "whowhatwear.com",
    "refinery29.com", "instyle.com", "glamour.com", "cosmopolitan.com", "marieclaire.com", "stylecaster.com",
    "thecut.com", "popsugar.com", "byrdie.com", "buzzfeed.com", "nytimes.com", "theguardian.com",
    "businessinsider.com", "forbes.com", "who.com", "people.com",
})
DOMAIN_PATTERN = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")

COUNTRY_PROMPT = """\
For each of the following fashion blogs, find out in which country the author lives and in which language the blog is written. Use the blog's about page and other sources found with web search.

Blogs:
{domains}

Return only a JSON array without other text, with one object per blog:
[{{"domain": "example.com", "country": "ISO 3166-1 alpha-2 code, or null if unknown", "language": "ISO 639-1 code, or null if unknown"}}]"""

DISCOVERY_PROMPT = """\
Use web search to find personal style blogs that published outfit posts with photos of the author's own outfits in {current_month} or {previous_month}. Search for example for "outfit of the day", "what I wore" or "outfit post" together with the focus.
Focus: {focus}.

Requirements:
- The blog published at least two outfit posts in the last two months.
- It is a personal blog, not a magazine, online shop, brand or social media profile.
- It has its own domain or is hosted on Blogger, WordPress.com or Substack.

Do not suggest these domains: {excluded}.

Return only a JSON array with up to {count} objects, without other text. For each blog, give the URL of a recent outfit post that you found in the search results:
[{{"post_url": "https://example.com/2026/10/fall-outfit/", "country": "ISO 3166-1 alpha-2 code of the author's country, or null", "language": "ISO 639-1 code of the blog's language, or null"}}]"""
# Answers that are common but not ISO 3166-1 alpha-2 codes
COUNTRY_ALIASES = {"UK": "GB", "EL": "GR"}


@dataclass(frozen=True)
class SearchAnswer:
    """Answer of a request with web search.

    Attributes:
        text (str): The answer text; empty if the model returned no text.
        source_domains (tuple[str, ...]): Domains of the web pages that the answer cites.
    """
    text: str
    source_domains: tuple[str, ...] = ()


def answer_text(content: Sequence[Any]) -> str:
    """Joins the text that follows the last web search of a response.

    Citations split an answer into several text blocks, and the model can write
    text between two searches, which is not part of the answer.

    Args:
        content: The content blocks of the response.

    Returns:
        str: The answer; empty if no text follows the last search.
    """
    parts: list[str] = []
    for block in content:
        if block.type == "text":
            parts.append(block.text)
        elif block.type != "thinking":
            parts.clear()
    return "".join(parts)


def _source_domains(content: Sequence[Any]) -> tuple[str, ...]:
    """Reads the domains of the pages that a response cites.

    Args:
        content: The content blocks of the response.

    Returns:
        tuple[str, ...]: Domains without duplicates, in answer order.
    """
    domains: dict[str, None] = {}
    for block in content:
        for citation in getattr(block, "citations", None) or []:
            name = (urlsplit(getattr(citation, "url", None) or "").hostname or "").lower().removeprefix("www.")
            if DOMAIN_PATTERN.match(name):
                domains.setdefault(name, None)
    return tuple(domains)


class DeadlineReachedError(RunStopError):
    """The run reached its time budget; no further request is started."""


class SearchModel:
    """Claude with the web search tool, for short JSON answers.

    Attributes:
        model (str): The Claude model id.
        calls (int): Prompts sent in this run.
        web_searches (int): Web searches of this run.
        durations (list[float]): Seconds per prompt, in order.
    """

    def __init__(self, settings: Settings, client: Optional[Any] = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 deadline_s: Optional[float] = None) -> None:
        """Initializes the model.

        Args:
            settings: The run settings.
            client: An ``anthropic.Anthropic`` client or a compatible test double; created from
                ANTHROPIC_API_KEY if omitted.
            sleep: Function used to wait between calls; replaceable in tests.
            clock: Monotonic clock in seconds; replaceable in tests.
            deadline_s: Seconds after which no further request is started; None for no limit.
        """
        self._client = client if client is not None else create_client(timeout_s=SEARCH_REQUEST_TIMEOUT_S)
        self.model = settings.claude_model
        self._sleep = sleep
        self._clock = clock
        self._deadline_s = deadline_s
        self._deadline = clock() + deadline_s if deadline_s is not None else None
        self.calls = 0
        self.web_searches = 0
        self.durations: list[float] = []

    @property
    def last_seconds(self) -> Optional[float]:
        """Duration of the latest request in seconds, or None before the first one."""
        return self.durations[-1] if self.durations else None

    def ask(self, prompt: str) -> SearchAnswer:
        """Sends a prompt with the web search tool enabled.

        Args:
            prompt: The prompt.

        Returns:
            SearchAnswer: The answer text and the domains of the cited pages.

        Raises:
            DeadlineReachedError: If the time budget of the run is used up.
            CallBudgetExceededError: After MAX_DISCOVERY_CALLS calls.
            QuotaExhaustedError: If the credit, the spend limit or the rate limit is exhausted.
            FatalRequestError: For other client errors.
            TransientExtractionError: For server errors and network errors after the SDK retries, and for an
                incomplete answer.
        """
        if self._deadline is not None and self._clock() >= self._deadline:
            raise DeadlineReachedError(f"time budget of {self._deadline_s / 60:g} minutes used up")
        if self.calls >= MAX_DISCOVERY_CALLS:
            raise CallBudgetExceededError(f"MAX_DISCOVERY_CALLS ({MAX_DISCOVERY_CALLS}) reached")
        if self.calls:
            self._sleep(MIN_CALL_INTERVAL_S)
        self.calls += 1
        started = self._clock()
        try:
            response = self._search(prompt)
        except (anthropic.RateLimitError, anthropic.PaymentRequiredError) as e:
            raise QuotaExhaustedError(f"Credit or rate limit exhausted: {e.message}") from e
        except (anthropic.InternalServerError, anthropic.RequestTimeoutError, anthropic.ConflictError) as e:
            raise TransientExtractionError(f"Claude API error after retries: {e}") from e
        except anthropic.APIStatusError as e:
            raise FatalRequestError(f"The Claude API rejected the request: {e}") from e
        except anthropic.APIConnectionError as e:
            raise TransientExtractionError(f"Network error after retries: {e!r}") from e
        finally:
            self.durations.append(round(self._clock() - started, 1))
        if response.stop_reason != "end_turn":
            raise TransientExtractionError(f"the search ended with the stop reason {response.stop_reason}")
        return SearchAnswer(text=answer_text(response.content), source_domains=_source_domains(response.content))

    def _search(self, prompt: str) -> Any:
        """Sends the request and continues it when the API pauses the search.

        Args:
            prompt: The prompt.

        Returns:
            The last ``Message`` returned by the API.
        """
        today = datetime.now(timezone.utc).date().isoformat()
        messages: list[dict[str, Any]] = [{"role": "user", "content": f"Today is {today}.\n\n{prompt}"}]
        options: dict[str, Any] = {}
        for _ in range(MAX_SEARCH_CONTINUATIONS + 1):
            response = self._client.messages.create(
                model=self.model, max_tokens=SEARCH_MAX_OUTPUT_TOKENS, output_config={"effort": SEARCH_EFFORT},
                tools=[SEARCH_TOOL], messages=messages, **options)
            usage = response.usage
            searches = usage.server_tool_use.web_search_requests if usage.server_tool_use else 0
            self.web_searches += searches
            logger.info("Search %d: input %s tokens, cache write %s, cache read %s, output %s, web searches %s.",
                        self.calls, usage.input_tokens, usage.cache_creation_input_tokens,
                        usage.cache_read_input_tokens, usage.output_tokens, searches)
            if response.stop_reason != "pause_turn":
                break
            messages.append({"role": "assistant", "content": response.content})
            if response.container is not None:
                options["container"] = response.container.id
        return response


class CountryAnswer(BaseModel):
    """One entry of the country lookup answer."""
    domain: str
    country: Optional[str] = None
    language: Optional[str] = None


class CandidateAnswer(BaseModel):
    """One blog proposed by the discovery prompt, identified by a recent post."""
    post_url: str = Field(validation_alias=AliasChoices("post_url", "url", "homepage"))
    country: Optional[str] = None
    language: Optional[str] = None


Answer = TypeVar("Answer", bound=BaseModel)


def parse_json_array(text: str) -> list[Any]:
    """Extracts the JSON array from a model answer that may contain code fences or other text.

    Args:
        text: The answer.

    Returns:
        list: The parsed array.

    Raises:
        ValueError: If the answer contains no valid JSON array.
    """
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end < start:
        raise ValueError("the answer contains no JSON array")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, list):
        raise ValueError("the answer is not a JSON array")
    return data


def parse_answers(text: str, model: type[Answer]) -> list[Answer]:
    """Parses a JSON array answer into models; invalid items are skipped.

    Args:
        text: The answer.
        model: The model of one item.

    Returns:
        list: The valid items.

    Raises:
        ValueError: If the answer contains no valid JSON array.
    """
    items = []
    for item in parse_json_array(text):
        try:
            items.append(model.model_validate(item))
        except ValidationError:
            logger.info("Skipped an invalid answer item: %r", item)
    return items


def valid_country(value: Optional[str]) -> Optional[str]:
    """Returns an ISO 3166-1 alpha-2 code in upper case, or None for anything else.

    Common aliases such as "UK" are mapped to their ISO codes.
    """
    code = (value or "").strip().upper()
    if len(code) != 2 or not code.isascii() or not code.isalpha():
        return None
    return COUNTRY_ALIASES.get(code, code)


MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
               "November", "December")


def _month_name(day: date) -> str:
    """Returns for example "October 2026", independent of the system locale."""
    return f"{MONTH_NAMES[day.month - 1]} {day.year}"


def weekly_focus(today: date) -> str:
    """Returns the search focus of the ISO week of a date."""
    return SEARCH_FOCUS[today.isocalendar().week % len(SEARCH_FOCUS)]


def _is_excluded_host(host: str) -> bool:
    """Returns True for hosts that are never personal blogs."""
    return any(host == domain or host.endswith("." + domain) for domain in EXCLUDED_CANDIDATE_DOMAINS)


def recheck_paused_sources(registry: SourceRegistry, today: date, fetch: Fetcher = http_get) -> list[tuple[str, str, str]]:
    """Fetches the feeds of dormant and broken sources and applies the lifecycle rules.

    Broken sources without a known feed are searched for a feed again.

    Args:
        registry: The source registry.
        today: Date of the run.
        fetch: Fetcher function.

    Returns:
        list: ``(source_id, old status, new status)`` for every change.
    """
    def check(source: SourceEntry) -> tuple[SourceEntry, Optional[ParsedFeed]]:
        if source.feed_url:
            try:
                return source, fetch_feed(source.feed_url, fetch)
            except FeedError as e:
                logger.info("Feed of %s still failing: %s", source.source_id, e)
                return source, None
        return source, find_feed(source.homepage, fetch).feed

    paused = registry.with_status("dormant", "broken")
    with ThreadPoolExecutor(max_workers=RECHECK_WORKERS) as pool:
        results = list(pool.map(check, paused))
    for source, feed in results:
        registry.put(record_feed_result(source, feed, today))
    return registry.apply_rules(today)


def lookup_countries(registry: SourceRegistry, model: Any, today: date) -> int:
    """Asks Claude for the country and language of sources not yet looked up.

    Sources whose country comes from the model are skipped, and so are sources
    looked up within LOOKUP_REPEAT_DAYS, including those the model could not place.

    Args:
        registry: The source registry.
        model: A ``SearchModel`` or a compatible test double.
        today: Date of the run.

    Returns:
        int: Number of sources whose country was set.
    """
    due = [
        entry for entry in registry.with_status("active", "probation", "dormant", "broken")
        if entry.country_basis != "model"
        and (entry.country_lookup is None or (today - entry.country_lookup).days >= LOOKUP_REPEAT_DAYS)
    ]
    updated = 0
    for start in range(0, len(due), LOOKUP_BATCH_SIZE):
        batch = due[start:start + LOOKUP_BATCH_SIZE]
        prompt = COUNTRY_PROMPT.format(domains="\n".join(entry.source_id for entry in batch))
        try:
            answers = {
                answer.domain.strip().lower().removeprefix("www."): answer
                for answer in parse_answers(model.ask(prompt).text, CountryAnswer)
            }
        except (TransientExtractionError, ValueError) as e:
            logger.warning("Country lookup for %d sources failed: %s", len(batch), e)
            continue
        for entry in batch:
            answer = answers.get(entry.source_id)
            update: dict[str, Any] = {"country_lookup": today}
            country = valid_country(answer.country) if answer else None
            if country:
                update.update(country=country, country_basis="model")
                updated += 1
            # The feed's language tag is often the WordPress default, so the model's answer takes precedence
            language = language_code(answer.language) if answer else None
            if language:
                update["language"] = language
            registry.put(entry.model_copy(update=update))
    return updated


def search_focuses(today: date, count: int = SEARCHES_PER_WEEK) -> list[str]:
    """Returns the focuses of the week's searches: the focus of the week, then the following ones.

    Args:
        today: Date of the run.
        count: Number of searches.

    Returns:
        list[str]: At most ``count`` different focuses.
    """
    start = SEARCH_FOCUS.index(weekly_focus(today))
    return [SEARCH_FOCUS[(start + offset) % len(SEARCH_FOCUS)] for offset in range(min(count, len(SEARCH_FOCUS)))]


def discover_sources(registry: SourceRegistry, model: Any, today: date, fetch: Fetcher = http_get,
                     focuses: Optional[Sequence[str]] = None,
                     search_log: Optional[list[dict[str, Any]]] = None) -> Counter:
    """Asks Claude for new blogs and admits those that pass the admission rules.

    One search is sent per focus, until MAX_ADMISSIONS_PER_WEEK sources are
    admitted, the registry is full or MAX_DISCOVERY_CALLS is reached. A search
    without results does not end the discovery; the next focus is tried.

    Args:
        registry: The source registry.
        model: A ``SearchModel`` or a compatible test double.
        today: Date of the run.
        fetch: Fetcher function.
        focuses: Search focuses in order; defaults to ``search_focuses(today)``.
        search_log: List that receives one entry per search, filled while the
            search runs, so that it is complete up to an error that ends the run.

    Returns:
        Counter: Candidates of all searches by result.
    """
    summary: Counter = Counter()
    admitted = 0
    for focus in focuses if focuses is not None else search_focuses(today):
        if registry.admitted_count() >= MAX_ADMITTED_SOURCES:
            if not summary["registry full"]:
                summary["registry full"] += 1
            break
        if admitted >= MAX_ADMISSIONS_PER_WEEK:
            break
        if model.calls >= MAX_DISCOVERY_CALLS:
            summary["call budget reached"] += 1
            break
        report: dict[str, Any] = {"focus": focus}
        if search_log is not None:
            search_log.append(report)
        admitted += _search(registry, model, today, fetch, focus, MAX_ADMISSIONS_PER_WEEK - admitted, summary,
                            report)
    return summary


def _search(registry: SourceRegistry, model: Any, today: date, fetch: Fetcher, focus: str, max_admissions: int,
            summary: Counter, report: dict[str, Any]) -> int:
    """Sends one discovery search and evaluates its candidates.

    Candidates are the blogs named in the answer and the domains of the pages
    that the answer cites. Every evaluated candidate is stored, also when it
    is rejected, so that it is not proposed again. At most MAX_CANDIDATES_EVALUATED
    candidates are evaluated.

    Args:
        registry: The source registry.
        model: A ``SearchModel`` or a compatible test double.
        today: Date of the run.
        fetch: Fetcher function.
        focus: Search focus.
        max_admissions: Number of sources that may still be admitted this week.
        summary: Candidates by result; updated in place.
        report: Log entry of this search; updated in place with the number of
            candidates, the admitted sources and, if the answer named no blog,
            the beginning of the answer.

    Returns:
        int: Number of admitted sources.
    """
    known = ", ".join(sorted(entry.source_id for entry in registry)) or "(none)"
    prompt = DISCOVERY_PROMPT.format(
        current_month=_month_name(today),
        previous_month=_month_name(today.replace(day=1) - timedelta(days=1)),
        focus=focus,
        count=CANDIDATES_PER_SEARCH,
        excluded=known,
    )
    try:
        answer = model.ask(prompt)
    except TransientExtractionError as e:
        if getattr(model, "last_seconds", None) is not None:
            report["seconds"] = model.last_seconds
        logger.warning("Discovery search failed (%s): %s", focus, e)
        summary["no answer"] += 1
        report["error"] = str(e)[:ANSWER_EXCERPT_CHARS]
        return 0
    seconds = getattr(model, "last_seconds", None)
    if seconds is not None:
        report["seconds"] = seconds
        logger.info("Discovery search (%s) answered in %.0f s.", focus, seconds)
    candidates: list[CandidateAnswer] = []
    try:
        candidates = parse_answers(answer.text, CandidateAnswer)
    except ValueError as e:
        logger.warning("Discovery answer without a JSON list (%s): %r", e, answer.text[:ANSWER_EXCERPT_CHARS])
        summary["answer without list"] += 1
        report["answer"] = answer.text[:ANSWER_EXCERPT_CHARS]
    # The domains of the cited pages are candidates too, also when the answer text is unusable
    proposed = set()
    for candidate in candidates:
        try:
            proposed.add(domain_id(candidate.post_url))
        except ValueError:
            continue
    for domain in answer.source_domains:
        if domain not in proposed:
            candidates.append(CandidateAnswer(post_url=f"https://{domain}/"))
            summary["from search sources"] += 1
    report["candidates"] = len(candidates)
    report["admitted"] = []
    if not candidates:
        logger.warning("Discovery search named no blog (%s): %r", focus, answer.text[:ANSWER_EXCERPT_CHARS])
        report["answer"] = answer.text[:ANSWER_EXCERPT_CHARS]
    admitted = 0
    for candidate in candidates[:MAX_CANDIDATES_EVALUATED]:
        if admitted >= max_admissions:
            summary["weekly limit reached"] += 1
            break
        url = candidate.post_url.strip()
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            summary["invalid url"] += 1
            continue
        try:
            source_id = domain_id(url)
        except ValueError:
            summary["invalid url"] += 1
            continue
        if source_id in registry:
            summary["known"] += 1
            continue
        if _is_excluded_host(source_id):
            summary["not a blog"] += 1
            continue
        # The post page links the blog's feed; the registry keeps the blog's root as homepage
        entry = evaluate_candidate(url, "discovery", today, fetch)
        country = valid_country(candidate.country)
        language = language_code(candidate.language)
        update: dict[str, Any] = {"homepage": f"{parts.scheme}://{parts.netloc}/"}
        if country:
            update.update(country=country, country_basis="model", country_lookup=today)
        if language:
            update["language"] = language
        stored = registry.admit(entry.model_copy(update=update))
        if stored is None:
            summary["registry full"] += 1
            break
        summary[stored.status] += 1
        if stored.status in ADMITTED_STATUSES:
            admitted += 1
            report["admitted"].append(stored.source_id)
    return admitted


def weekly_maintenance(settings: Settings, today: date, model: Any, fetch: Fetcher = http_get,
                       legacy_dir: Path = LEGACY_DATA_DIR) -> dict[str, Any]:
    """Runs the weekly maintenance and saves the registry.

    Args:
        settings: The run settings.
        today: UTC date of the run.
        model: A ``SearchModel`` or a compatible test double.
        fetch: Fetcher function.
        legacy_dir: Folder with the legacy records, used to seed an empty registry.

    Returns:
        dict: Summary of the run, also appended to the run log.
    """
    registry = SourceRegistry.load(settings.state_dir)
    if len(registry) == 0:
        seed_from_legacy(registry, legacy_dir, today, fetch)
    summary: dict[str, Any] = {"date": today.isoformat(), "mode": "maintenance"}
    changes = recheck_paused_sources(registry, today, fetch)
    summary["source_transitions"] = [{"source": s, "from": old, "to": new} for s, old, new in changes]
    registry.save()
    searches: list[dict[str, Any]] = []
    try:
        summary["countries_set"] = lookup_countries(registry, model, today)
        registry.save()
        summary["candidates"] = dict(discover_sources(registry, model, today, fetch, search_log=searches))
    except RunStopError as e:
        logger.warning("Weekly maintenance stopped: %s", e)
        summary["stopped_early"] = f"{type(e).__name__}: {e}"
        summary["fatal"] = isinstance(e, FatalRequestError)
    summary["searches"] = searches
    registry.save()
    summary["model_calls"] = model.calls
    if getattr(model, "web_searches", None):
        summary["web_searches"] = model.web_searches
    if getattr(model, "model", None):
        summary["model"] = model.model
    if getattr(model, "durations", None):
        summary["model_seconds"] = list(model.durations)
    summary["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    append_run_log(settings.state_dir, summary)
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    """Runs the weekly maintenance once.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        int: 0 on success, 1 if the Claude API rejected requests, 2 if the API key is missing.
    """
    parser = argparse.ArgumentParser(description="Weekly maintenance of the source registry.")
    parser.add_argument("--output-dir", type=Path,
                        help="folder with the state (default: data/ in GitHub Actions, ~/Downloads/style_dataset locally)")
    args = parser.parse_args(argv)
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    settings = Settings.from_env()
    if args.output_dir is not None:
        settings = replace(settings, output_dir=args.output_dir)
    try:
        model = SearchModel(settings, deadline_s=MAINTENANCE_DEADLINE_MINUTES * 60)
    except ValueError as e:
        logger.error("Cannot start the weekly maintenance: %s", e)
        return 2
    summary = weekly_maintenance(settings, datetime.now(timezone.utc).date(), model)
    logger.info("Weekly maintenance finished: %s", json.dumps(summary))
    return 1 if summary.get("fatal") else 0


if __name__ == "__main__":
    sys.exit(main())
