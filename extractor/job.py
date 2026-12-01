"""Bounded database-backed structured extraction batch."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from functools import partial
from typing import Protocol
from uuid import UUID

from extractor.core import (
    MAX_RAW_JD_BYTES,
    MAX_REQUEST_TIMEOUT_SECONDS,
    MIN_RAW_JD_CHARS,
    extract_posting,
)
from extractor.evidence import ExtractionValidationError
from extractor.persistence import persist_extraction
from scraper.brain import provider_diagnostic_scope, run_brain
from scraper.relevance import refresh_gate, SELECTION_GUARD, VERSION
from scraper.stage_config import analysis_max_posting_age_days, load_stage_profile, stage_settings
from scraper.brain_contract import (
    BrainValidationError,
    UnsupportedBrainError,
    resolve_brain,
)

MAX_BATCH_SIZE = 30
IMPLEMENTED_BRAINS = frozenset({"ollama", "codex"})


class Result(Protocol):
    def fetchall(self) -> list[tuple[object, ...]]: ...
    def fetchone(self) -> tuple[object, ...] | None: ...


class Connection(Protocol):
    def execute(self, query: str, params: tuple[object, ...] = ()) -> Result: ...
    def transaction(self) -> AbstractContextManager[object]: ...


def _log(**fields: object) -> None:
    print(json.dumps(fields, ensure_ascii=True, separators=(",", ":"), sort_keys=True), flush=True)


def _safe_validation_diagnostic(error: Exception) -> dict[str, str]:
    if isinstance(error, ExtractionValidationError):
        return {"failure_category": error.category, "failure_field": error.field}
    if isinstance(error, BrainValidationError):
        return {"failure_category": "provider_schema", "failure_field": "unknown"}
    return {}


def _assignment_fields(
    posting_ids: Sequence[str], selected_ids: Sequence[str], limit: int,
) -> dict[str, object]:
    requested = list(dict.fromkeys(posting_ids))
    selected = list(selected_ids)
    if not requested or len(requested) > limit:
        return {}
    if len(selected) != len(set(selected)) or not set(selected) <= set(requested):
        return {}
    selected_set = set(selected)
    skipped = [item for item in requested if item not in selected_set]
    return {
        "skipped": len(skipped),
        "selected_posting_ids": selected,
        "skipped_posting_ids": skipped,
    }


def load_runtime_profile(connection: Connection) -> dict[str, object]:
    """Capture committed stage model settings and the legacy provider fallback."""

    return load_stage_profile(connection)


def select_postings(
    connection: Connection,
    *,
    limit: int,
    posting_ids: Sequence[str] = (),
    claimable_stage: str | None = None,
    max_posting_age_days: int | None = None,
) -> list[dict[str, object]]:
    """Select bounded substantive JDs that have no extraction receipt."""

    if claimable_stage not in (None, "extract"):
        raise ValueError("claimable stage must be extract")
    age_env = None if max_posting_age_days is None else {'ANALYSIS_MAX_POSTING_AGE_DAYS': max_posting_age_days}
    age_days = analysis_max_posting_age_days(age_env)
    requested = list(dict.fromkeys(posting_ids)) or None
    refresh_gate(connection, posting_ids=requested or (), max_posting_age_days=age_days, use_posted_at=True)
    lease_filter = (
        "and not exists (select 1 from public.local_analysis_leases l "
        "where l.stage = %s and l.posting_id = p.id and "
        "(l.lease_expires_at > clock_timestamp() or l.next_attempt_at > clock_timestamp())) "
        if claimable_stage else ""
    )
    rows = connection.execute(
        "select p.id::text, p.raw_jd, p.title from public.postings p "
        "where p.liveness->'alive' is distinct from 'false'::jsonb "
        "and p.raw_jd is not null and p.raw_jd ~ '[^[:space:]]' "
        "and char_length(regexp_replace(p.raw_jd, "
        "'(^[[:space:]]+|[[:space:]]+$)', '', 'g')) >= %s "
        "and octet_length(p.raw_jd) <= %s "
        "and not exists (select 1 from public.posting_extractions e "
        "where e.posting_id = p.id) "
        "and (%s::uuid[] is null or p.id = any(%s::uuid[])) "
        + SELECTION_GUARD
        + "and (%s = 0 or coalesce(p.posted_at, p.first_seen_at) >= now()-make_interval(days=>%s)) "
        + lease_filter + "order by coalesce(p.posted_at, p.first_seen_at) desc, p.id limit %s",
        (MIN_RAW_JD_CHARS, MAX_RAW_JD_BYTES, requested, requested, VERSION, age_days, age_days)
        + ((claimable_stage,) if claimable_stage else ()) + (limit,),
    ).fetchall()
    selected = []
    for posting_id, raw_jd, title in rows:
        if not isinstance(raw_jd, str) or len(raw_jd.strip()) < MIN_RAW_JD_CHARS:
            continue
        try:
            within_limit = len(raw_jd.encode("utf-8")) <= MAX_RAW_JD_BYTES
        except UnicodeEncodeError:
            continue
        if within_limit:
            selected.append({"id": str(posting_id), "raw_jd": raw_jd, "title": title})
    return selected


def run_batch(
    connection: Connection,
    *,
    limit: int,
    timeout_seconds: int | float,
    posting_ids: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    allow_legacy_settings: bool = True,
    extractor: Callable[..., dict[str, object]] | None = None,
    persister: Callable[..., str] = persist_extraction,
) -> int:
    """Run a bounded batch, returning nonzero after any typed row failure."""

    if type(limit) is not int or not 1 <= limit <= MAX_BATCH_SIZE:
        raise ValueError("batch limit must be between 1 and 30")
    if (
        type(timeout_seconds) not in (int, float)
        or not 0 < timeout_seconds <= MAX_REQUEST_TIMEOUT_SECONDS
    ):
        raise ValueError("timeout must be between 0 and 120 seconds")
    profile = load_runtime_profile(connection)
    settings = stage_settings('extractor', profile, env, allow_legacy=allow_legacy_settings)
    provider = resolve_brain(profile, settings)
    if extractor is None:
        extractor = partial(extract_posting, runner=partial(run_brain, env=settings))
    if provider not in IMPLEMENTED_BRAINS:
        _log(selected=0, extracted=0, failed=1, provider=provider,
             failure=UnsupportedBrainError.__name__)
        return 1
    postings = select_postings(connection, limit=limit, posting_ids=posting_ids,
        max_posting_age_days=analysis_max_posting_age_days(env))
    assignment = _assignment_fields(
        posting_ids, [str(posting["id"]) for posting in postings], limit,
    )
    _log(selected=len(postings), provider=provider)
    extracted = failed = 0
    for posting in postings:
        posting_id = str(posting["id"])
        raw_jd = str(posting["raw_jd"])
        try:
            with provider_diagnostic_scope(lambda event: _log(event="provider_request", **event)):
                result = extractor(posting, profile, timeout_seconds=timeout_seconds)
            outcome = persister(connection, posting_id, raw_jd, result)
            if outcome == "stale":
                failed += 1
                _log(posting_id=posting_id, provider=result["brain"], model=result["model"],
                     outcome="stale", failure="StaleJD")
                continue
            if outcome not in ("stored", "unchanged"):
                raise RuntimeError("persistence returned an unsupported outcome")
            extracted += 1
            _log(posting_id=posting_id, provider=result["brain"], model=result["model"],
                 outcome=outcome)
        except Exception as error:  # Keep later rows eligible; emit only the safe type.
            failed += 1
            failure = (
                BrainValidationError.__name__
                if isinstance(error, BrainValidationError)
                else type(error).__name__
            )
            _log(
                posting_id=posting_id,
                provider=provider,
                failure=failure,
                **_safe_validation_diagnostic(error),
            )
    _log(
        selected=len(postings), extracted=extracted, failed=failed,
        provider=provider, **assignment,
    )
    return 1 if failed else 0


def _bounded_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if not 1 <= parsed <= MAX_BATCH_SIZE:
        raise argparse.ArgumentTypeError("must be between 1 and 30")
    return parsed


def _bounded_timeout(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a number") from error
    if not 0 < parsed <= MAX_REQUEST_TIMEOUT_SECONDS:
        raise argparse.ArgumentTypeError("must be between 0 and 120")
    return parsed


def _posting_id(value: str) -> str:
    try:
        return str(UUID(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a UUID") from error


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", required=True, type=_bounded_int)
    parser.add_argument("--timeout-seconds", required=True, type=_bounded_timeout)
    parser.add_argument("--posting-id", action="append", default=[], type=_posting_id)
    args = parser.parse_args(argv)
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        _log(selected=0, extracted=0, failed=1, failure="MissingDatabaseURL")
        return 1
    try:
        import psycopg

        with psycopg.connect(database_url, autocommit=True) as connection:
            return run_batch(
                connection,
                limit=args.limit,
                timeout_seconds=args.timeout_seconds,
                posting_ids=args.posting_id,
                allow_legacy_settings=False,
            )
    except Exception as error:
        _log(selected=0, extracted=0, failed=1, failure=type(error).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
