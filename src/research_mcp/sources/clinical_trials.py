"""The ClinicalTrials.gov adapter: the v2 REST API, JSON over https, no credential
(LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 23: "port the existing adapter").

A study maps to a ``WorkRecord`` with its NCT number as an ``nct`` identifier and
``work_type="clinical-trial"``. The date is the date the study was first posted, falling
back to its start date; the overall status, phases, study type, lead sponsor and the PMIDs
of the study's references go in ``extra``. The responsible officials stand in for authors,
as in v1.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, IdentifierError, normalize_nct
from research_mcp.core.models import (
    Author,
    CitationPage,
    FulltextCandidate,
    JsonValue,
    ProbeResult,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "clinicaltrials.gov"
_STUDIES_URL = f"https://{_HOST}/api/v2/studies"
_PROBE_NCT = "NCT04280705"
_PARTIAL_DATE = re.compile(r"([0-9]{4})(?:-([0-9]{2}))?(?:-([0-9]{2}))?")


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="clinical_trials",
        title="ClinicalTrials.gov",
        group="biomed",
        capabilities=frozenset({Capability.SEARCH, Capability.GET}),
        id_schemes=frozenset({"nct"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # ClinicalTrials.gov asks for about 50 requests per minute per caller [assumption:
        # the figure in its API documentation, not a contractual limit].
        rate=RateSpec(rps=0.8, burst=5, concurrency=2),
        # The v2 API caps pageSize at 1000; a federated page never needs that.
        max_page_size=100,
        docs_url="https://clinicaltrials.gov/data-api/api",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _obj(value: Any) -> dict[str, Any]:
    """``value`` as a JSON object, or ``TypeError`` (``translate_errors`` maps it)."""
    if not isinstance(value, dict):
        raise TypeError("expected a JSON object")
    return value


def _list(value: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise TypeError("expected a JSON array")
    return value


def _module(protocol: dict[str, Any], name: str) -> dict[str, Any]:
    return _obj(protocol.get(name) or {})


def _partial_date(struct: Any) -> date | None:
    """A ``{"date": "2020-03"}`` struct; a missing month or day is the first."""
    raw = _obj(struct or {}).get("date")
    if not raw:
        return None
    match = _PARTIAL_DATE.fullmatch(str(raw))
    if match is None:
        raise ValueError("unexpected date form")
    return date(int(match[1]), int(match[2] or 1), int(match[3] or 1))


def _reference_pmids(protocol: dict[str, Any]) -> list[JsonValue]:
    references = _list(_module(protocol, "referencesModule").get("references"))
    return [str(_obj(ref)["pmid"]) for ref in references if _obj(ref).get("pmid")]


def _work_record(raw: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    protocol = _obj(_obj(raw)["protocolSection"])
    identification = _module(protocol, "identificationModule")
    nct = normalize_nct(str(identification["nctId"]))
    title = identification.get("briefTitle") or identification.get("officialTitle")
    if not title:
        raise ValueError("clinical trial has no title")
    status = _module(protocol, "statusModule")
    design = _module(protocol, "designModule")
    sponsor = _obj(_module(protocol, "sponsorCollaboratorsModule").get("leadSponsor") or {})
    officials = _list(_module(protocol, "contactsLocationsModule").get("overallOfficials"))
    started = _partial_date(status.get("startDateStruct"))
    published_at = _partial_date(status.get("studyFirstPostDateStruct")) or started
    return WorkRecord(
        ids=[Identifier("nct", nct)],
        title=" ".join(str(title).split()),
        authors=[Author(name=str(_obj(o)["name"])) for o in officials if _obj(o).get("name")],
        year=published_at.year if published_at else None,
        published_at=published_at,
        venue="ClinicalTrials.gov",
        work_type="clinical-trial",
        abstract=_module(protocol, "descriptionModule").get("briefSummary"),
        extra={
            "overall_status": status.get("overallStatus"),
            "phases": [str(p) for p in _list(design.get("phases"))],
            "study_type": design.get("studyType"),
            "lead_sponsor": sponsor.get("name"),
            "start_date": started.isoformat() if started else None,
            "reference_pmids": _reference_pmids(protocol),
        },
        provenance=Provenance(
            source=source_id,
            upstream_id=nct,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,40}")


def _study_id(ident: Identifier) -> str | None:
    """The NCT number ``ident`` names, normalized. A value that does not normalize but is a
    plain token goes to ClinicalTrials.gov as given, which answers 400 or 404 for an id it
    does not know (``_study`` maps both to None); anything else is None without a call."""
    try:
        return normalize_nct(ident.value)
    except IdentifierError:
        value = ident.value.strip()
        return value if _TOKEN.fullmatch(value) else None


class ClinicalTrialsAdapter:
    """Translates the ClinicalTrials.gov v2 API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _study(self, nct: str) -> Any:
        """One study by NCT number; None for a 404, or a 400 (an id the API rejects)."""
        try:
            return await self.ctx.http.get_json(
                f"{_STUDIES_URL}/{nct}", source=self.spec.id, params={"format": "json"}
            )
        except HttpError as exc:
            if exc.code is ErrorCode.NOT_FOUND or exc.status == 400:
                return None
            raise

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        params = {
            "query.term": req.query,
            "pageSize": str(limit),
            "countTotal": "true",
            "format": "json",
        }
        if req.cursor:
            params["pageToken"] = req.cursor
        data = _obj(await self.ctx.http.get_json(_STUDIES_URL, source=self.spec.id, params=params))
        now = self.ctx.clock.now()
        records = [_work_record(study, self.spec.id, now) for study in _list(data["studies"])]
        total = data.get("totalCount")
        token = data.get("nextPageToken")
        return SearchPage(
            records=records,
            total=int(total) if total is not None else None,
            next_cursor=str(token) if token else None,
        )

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        nct = _study_id(ident)
        if nct is None:
            return None
        data = await self._study(nct)
        if data is None:
            return None
        return _work_record(data, self.spec.id, self.ctx.clock.now())

    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        return []

    async def citations(
        self,
        ident: Identifier,
        direction: Literal["citing", "cited"],
        cursor: str | None,
        limit: int,
    ) -> CitationPage:
        return CitationPage(ids=[])

    async def search_authors(
        self, query: str | None, orcid: str | None, limit: int
    ) -> Sequence[BaseModel]:
        return []

    async def updates(self, ident: Identifier) -> Sequence[BaseModel]:
        return []

    async def probe(self) -> ProbeResult:
        started = self.ctx.clock.now()
        try:
            data = await self._study(_PROBE_NCT)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            identification = data["protocolSection"]["identificationModule"]
            shape_ok = bool(identification.get("nctId")) and bool(
                identification.get("briefTitle") or identification.get("officialTitle")
            )
        except (KeyError, TypeError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = ClinicalTrialsAdapter
