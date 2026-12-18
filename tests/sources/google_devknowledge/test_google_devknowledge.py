"""Tests for the Google Developer Knowledge adapter (LLD-sources-v3 4, 5.1, 5.3;
PRD-sources-v5 SRC-20, catalog row 33: "v1 API; key in x-goog-api-key header").

The generic conformance checks run in
``tests/sources/test_conformance.py::test_conformance_passes[google_devknowledge]``. This
file covers the required key in the ``x-goog-api-key`` header and only on the API origin,
passages of one page folding into one record, and the page URL as the identifier that
``get`` turns back into a document name.
"""

from __future__ import annotations

from typing import Any

from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.google_devknowledge import ADAPTER, SPEC, document_name
from research_mcp.sources.registry import RegisteredSource

PAGE = "https://docs.cloud.google.com/storage/docs/creating-buckets"


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_google_devknowledge_spec_has_a_required_header_key() -> None:
    """@spec SRC-20: the key is required, in x-goog-api-key, sent only to the v1 API host."""
    assert SPEC.group == "vendor_docs"
    assert SPEC.capabilities == {Capability.SEARCH, Capability.GET}
    assert SPEC.hosts == {"developerknowledge.googleapis.com"}
    auth = SPEC.auth
    assert auth is not None
    assert auth.secrets == ("GOOGLE_DEVKNOWLEDGE_API_KEY",)
    assert auth.required is True
    assert (auth.placement, auth.param) == ("header", "x-goog-api-key")
    assert auth.origins == ("https://developerknowledge.googleapis.com",)
    assert auth.signup_url.startswith("https://")


async def test_google_devknowledge_search_folds_passages_by_page(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: passages of one page are one record with its most relevant passage."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="create a bucket", limit=3))

    request = harness.requests[0]
    assert request.url.path == "/v1/documents:searchDocumentChunks"
    assert request.url.params["query"] == "create a bucket"
    assert request.url.params["pageSize"] == "3"
    assert request.headers.get("x-goog-api-key") == "fake-google_devknowledge_api_key"
    assert "key" not in request.url.params
    # The fixture holds three passages from two pages.
    assert len(page.records) == 2
    first = page.records[0]
    assert first.ids == [
        Identifier(
            "url",
            normalize_url("https://docs.cloud.google.com/storage/docs/xml-api/put-bucket-create"),
        )
    ]
    assert first.abstract is not None and first.abstract.startswith("To create a bucket")
    assert first.work_type == "webpage"
    assert first.venue == "docs.cloud.google.com"
    assert page.next_cursor == "fixture-page-token-2"

    following = harness_for(source)
    following.serve(fixtures_of(source)["search_empty"])
    empty = await following.adapter.search(
        SearchRequest(query="create a bucket", cursor="fixture-page-token-2")
    )
    assert following.requests[0].url.params["pageToken"] == "fixture-page-token-2"
    assert empty.records == [] and empty.next_cursor is None


async def test_google_devknowledge_get_reads_the_basic_view(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: get turns the page url into a document name and reads its metadata."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("url", normalize_url(PAGE)))

    request = harness.requests[0]
    assert request.url.path == "/v1/documents/docs.cloud.google.com/storage/docs/creating-buckets"
    assert request.url.params["view"] == "DOCUMENT_VIEW_BASIC"
    assert record is not None
    assert record.title == "Create a bucket"
    assert record.ids == [Identifier("url", normalize_url(PAGE))]
    assert record.year == 2026


def test_google_devknowledge_document_name() -> None:
    """@spec SRC-20: a url, a bare host path and a resource name give one document name."""
    expected = "documents/docs.cloud.google.com/storage/docs/creating-buckets"
    assert document_name(Identifier("url", PAGE)) == expected
    assert document_name(Identifier("url", PAGE.removeprefix("https://"))) == expected
    assert document_name(Identifier("url", expected)) == expected
