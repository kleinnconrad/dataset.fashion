"""Tests for the schema 2.0 models in src/schema.py."""
import hashlib
import json
from pathlib import Path
from typing import Any

import anthropic
import pytest
from pydantic import ValidationError

from schema import (
    GARMENT_CATEGORY_BY_TYPE,
    GARMENT_TYPES_BY_CATEGORY,
    SCHEMA_VERSION,
    PostExtraction,
    describe_models,
    region_for_country,
)

FIXTURE = Path(__file__).parent / "fixtures" / "post_extraction.json"

# sha256 of describe_models(include_descriptions=False, include_values=False) per schema version. A change
# of field names, types, fixed lists or required flags must come with a new SCHEMA_VERSION. A change of the
# values of a list is versioned by vocabulary_version, so the snapshot names the lists, not their values.
SCHEMA_SNAPSHOTS = {
    # 2.0: computed with the values of the lists
    "2.0": "203566060a94c0d44a71d53837d4013e961b5f2f072baa998e1413cc4cd0855a",
    # 2.1: unlisted_values (filled by the model) and vocabulary_version (records)
    "2.1": "641becdee9ad2ea141d67c480abb61f360ff012580274acbdf14f849efa3e028",
}


def load_fixture() -> dict[str, Any]:
    """Returns a fresh copy of the fixture response."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_fixture_validates() -> None:
    extraction = PostExtraction.model_validate(load_fixture())
    assert len(extraction.outfits) == 2
    assert extraction.outfits[0].garments[0].garment_type == "Coat"


def test_layering_complexity_is_clamped() -> None:
    extraction = PostExtraction.model_validate(load_fixture())
    assert extraction.outfits[1].layering_complexity == 5


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("outfits", 0, "weather"), "Drizzle"),
        (("outfits", 0, "garments", 0, "garment_type"), "Poncho jacket"),
        (("rejected_images", 0, "reason"), "Blurry"),
    ],
)
def test_values_outside_the_vocabulary_are_rejected(path: tuple, value: str) -> None:
    data = load_fixture()
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValidationError):
        PostExtraction.model_validate(data)


def test_fields_are_required() -> None:
    data = load_fixture()
    del data["outfits"][0]["weather"]
    with pytest.raises(ValidationError):
        PostExtraction.model_validate(data)


def test_garment_types_are_unique_across_categories() -> None:
    type_count = sum(len(types) for types in GARMENT_TYPES_BY_CATEGORY.values())
    assert len(GARMENT_CATEGORY_BY_TYPE) == type_count


def _collect_properties(schema: dict[str, Any], definitions: dict[str, Any], path: str = "") -> list[tuple[str, Any]]:
    """Returns all object properties of a JSON schema with their paths."""
    found = []
    if "$ref" in schema:
        schema = definitions[schema["$ref"].rsplit("/", 1)[-1]]
    for name, prop in schema.get("properties", {}).items():
        found.append((f"{path}.{name}", prop))
        found.extend(_collect_properties(prop, definitions, f"{path}.{name}"))
    if "items" in schema:
        found.extend(_collect_properties(schema["items"], definitions, f"{path}[]"))
    return found


def test_the_schema_of_the_requests_keeps_descriptions_and_enums() -> None:
    # Catches changes of the conversion after dependency updates
    converted = anthropic.transform_schema(PostExtraction)
    properties = _collect_properties(converted, converted["$defs"])
    missing = [path for path, prop in properties if not prop.get("description")]
    assert not missing, f"Properties without description: {missing}"
    garment_type = dict(properties)[".outfits[].garments[].garment_type"]
    assert len(garment_type["enum"]) == len(GARMENT_CATEGORY_BY_TYPE)
    assert next(iter(converted["properties"])) == "visual_analysis"


def test_schema_snapshot_matches_version() -> None:
    current = hashlib.sha256(describe_models(include_descriptions=False, include_values=False).encode("utf-8")
                             ).hexdigest()
    assert SCHEMA_VERSION in SCHEMA_SNAPSHOTS, f"Add a snapshot for schema version {SCHEMA_VERSION}: {current}"
    assert SCHEMA_SNAPSHOTS[SCHEMA_VERSION] == current, (
        "The schema 2.x models changed. Bump SCHEMA_VERSION and add the new snapshot: " + current
    )


def test_snapshot_text_excludes_descriptions() -> None:
    assert "description=" in describe_models(include_descriptions=True)
    assert "description=" not in describe_models(include_descriptions=False)


def test_snapshot_text_names_the_lists_and_the_extraction_hash_text_their_values() -> None:
    snapshot = describe_models(include_descriptions=False, include_values=False)
    assert "  hair_style_type: Vocabulary[hair_style_type] required=True" in snapshot
    assert "  secondary_color: Vocabulary[base_color,'Not applicable'] required=True" in snapshot
    assert "  aesthetic_tags: list[Vocabulary[aesthetic_tag]] required=True" in snapshot
    assert "'Ponytail'" not in snapshot
    assert "Literal['model','domain','feed_language','unknown']" in snapshot
    assert "'Ponytail'" in describe_models(include_descriptions=True)


@pytest.mark.parametrize(
    ("country", "region"),
    [("US", "North America"), ("gb", "Europe"), ("DE", "Europe"), ("BR", "South America"),
     ("ZZ", "Other"), (None, "Unknown"), ("", "Unknown")],
)
def test_region_for_country(country: Any, region: str) -> None:
    assert region_for_country(country) == region
