from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
import re
from uuid import UUID, uuid4

import pytest

from classifier import persistence
from classifier.test_core import profile_snapshot, wire_annotation
from scraper.brain import BrainResult, BrainTransportError

psycopg = pytest.importorskip("psycopg")
from test_support.postgres import DatabaseUnavailable, migrated_database  # noqa: E402

RAW_JD = "Build a Full-stack TypeScript and React product with Node.js. " * 12
MIGRATIONS = Path(__file__).parents[1] / "supabase/migrations"


@pytest.fixture(scope="module")
def migrated_database_url():
    try:
        with migrated_database(MIGRATIONS, through=6) as url:
            with psycopg.connect(url, autocommit=True) as db:
                db.execute((MIGRATIONS / "0028_relevance_gate.sql").read_text())
                db.execute((MIGRATIONS / "0037_location_eligibility_payload.sql").read_text())
            yield url
    except DatabaseUnavailable as error:
        pytest.skip(str(error))


@pytest.fixture
def connection(migrated_database_url):
    connection = psycopg.connect(migrated_database_url)
    connection.execute("select 1")
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


def seed(connection, *, status: str = "saved") -> str:
    posting_id = str(uuid4())
    connection.execute("delete from public.profile")
    for field, value in profile_snapshot().items():
        if field in {"people", "connectors"}:
            continue
        connection.execute(
            "insert into public.profile (field, value) values (%s, %s::jsonb)",
            (field, json.dumps(value)),
        )
    connection.execute(
        "insert into public.postings (id, source, external_id, url, title, company, "
        "location, raw_jd) values (%s, 'lane4b', %s, 'https://example.test/job', "
        "'Full-stack Engineer', 'Public Example', 'Tel Aviv', %s)",
        (posting_id, posting_id, RAW_JD),
    )
    connection.execute(
        "insert into public.posting_status (posting_id, status) values (%s, %s)",
        (posting_id, status),
    )
    jd_sha256 = hashlib.sha256(RAW_JD.encode()).hexdigest()
    connection.execute(
        "insert into public.posting_extractions (posting_id, brain, model, "
        "extractor_version, schema_sha256, jd_sha256, fingerprint, facts) values "
        "(%s, 'codex', 'configured:gpt-5.6-luna', 'test-1', %s, %s, %s, %s::jsonb)",
        (
            posting_id,
            "a" * 64,
            jd_sha256,
            "b" * 64,
            json.dumps(
                {
                    "location": {"value": None, "evidence_quote": None},
                    "remote": {"value": None, "evidence_quote": None},
                    "seniority": {"value": None, "evidence_quote": None},
                    "stack": [],
                    "salary": {"value": None, "evidence_quote": None},
                }
            ),
        ),
    )
    connection.execute(
        "insert into public.application_history "
        "(company, role, application_date, outcome) values "
        "('Prior Public Company', 'Frontend Engineer', '2026-01-15', 'withdrew')"
    )
    return posting_id


def runner_for(*, fit_score: int = 72):
    def accepted(request, _profile):
        match = re.search(r'"posting:([0-9a-f-]{36})"', request.prompt)
        assert match is not None
        response = wire_annotation(match.group(1), fit_score=fit_score)
        response["reasons"]["product_role_match"]["detail"] = (
            "The validated evidence supports a full-stack product role."
        )
        if fit_score < 40:
            response["fit_line"] = "Weak fit — limited alignment for this role."
        return BrainResult(
            response, "codex", "configured:gpt-5.6-luna", request=request
        )

    return accepted


runner = runner_for()


def score_state(connection, posting_id: str):
    return connection.execute(
        "select score, reasons, labels, brain, model, scorer_version, "
        "posting_sha256, profile_sha256, history_sha256, score_payload, "
        "scored_at, xmin::text from public.posting_scores where posting_id = %s",
        (posting_id,),
    ).fetchone()


def test_first_write_is_coherent_and_exact_repeat_does_not_churn(connection) -> None:
    posting_id = seed(connection)
    identity = connection.execute(
        "select p.source, p.external_id, p.url, p.title, p.company, s.status "
        "from public.postings p join public.posting_status s on s.posting_id = p.id "
        "where p.id = %s",
        (posting_id,),
    ).fetchone()

    assert (
        persistence.score_and_persist(connection, posting_id, brain_runner=runner)
        == "stored"
    )
    first = score_state(connection, posting_id)
    assert first is not None
    assert first[:6] == (
        72,
        first[1],
        {
            "role_type": "fullstack",
            "seniority_match": "positive",
            "remote_ok": "unknown",
            "red_flag_count": 0,
        },
        "codex",
        "configured:gpt-5.6-luna",
        persistence.SCORER_VERSION,
    )
    assert first[9]["fit_score"] == first[0]
    assert first[9]["reasons"] == first[1]
    assert first[9]["fit_tier"] == "good"
    assert first[9]["recommendation"] == "apply"
    assert all(len(value) == 64 for value in first[6:9])

    assert (
        persistence.score_and_persist(connection, posting_id, brain_runner=runner)
        == "unchanged"
    )
    assert score_state(connection, posting_id) == first
    assert (
        connection.execute(
            "select p.source, p.external_id, p.url, p.title, p.company, s.status "
            "from public.postings p join public.posting_status s on s.posting_id = p.id "
            "where p.id = %s",
            (posting_id,),
        ).fetchone()
        == identity
    )


def test_migration_preserves_a_genuine_pre_migration_score() -> None:
    try:
        database = migrated_database(MIGRATIONS, through=5)
        with database as url, psycopg.connect(url) as connection:
            legacy_id = str(uuid4())
            connection.execute(
                "insert into public.postings (id, source, external_id, url, title, company) "
                "values (%s, 'lane4b-legacy', %s, 'https://example.test/legacy', "
                "'Legacy', 'Example')",
                (legacy_id, legacy_id),
            )
            connection.execute(
                "insert into public.posting_scores (posting_id, score, brain) "
                "values (%s, 11, 'legacy')",
                (legacy_id,),
            )
            connection.commit()
            connection.execute(
                (MIGRATIONS / "0006_scoring_metadata.sql").read_text(encoding="utf-8")
            )
            connection.commit()
            assert connection.execute(
                "select score, model, posting_sha256, score_payload "
                "from public.posting_scores where posting_id = %s",
                (legacy_id,),
            ).fetchone() == (11, None, None, None)
            posting_id = seed(connection)
            with pytest.raises(psycopg.errors.CheckViolation), connection.transaction():
                connection.execute(
                    "insert into public.posting_scores (posting_id, score, brain) "
                    "values (%s, 11, 'new')",
                    (posting_id,),
                )
    except DatabaseUnavailable as error:
        pytest.skip(str(error))


@pytest.mark.parametrize(
    ("fit_score", "recommendation"), [(0, "skip"), (40, "review"), (60, "apply")]
)
def test_score_derived_recommendation_persists(
    connection, fit_score: int, recommendation: str,
) -> None:
    posting_id = seed(connection)
    assert (
        persistence.score_and_persist(
            connection, posting_id, brain_runner=runner_for(fit_score=fit_score)
        )
        == "stored"
    )
    assert score_state(connection, posting_id)[9]["recommendation"] == recommendation


def test_actual_stretch_tier_persists(connection) -> None:
    posting_id = seed(connection)
    assert (
        persistence.score_and_persist(
            connection,
            posting_id,
            brain_runner=runner_for(fit_score=50),
        )
        == "stored"
    )
    assert score_state(connection, posting_id)[9]["fit_tier"] == "stretch"


@pytest.mark.parametrize(
    "query",
    [
        "update public.posting_scores set posting_sha256=null where posting_id=%s",
        "update public.posting_scores set profile_sha256=null where posting_id=%s",
        "update public.posting_scores set history_sha256=null where posting_id=%s",
        "update public.posting_scores set score_payload=null where posting_id=%s",
        (
            "update public.posting_scores set score_payload=jsonb_set(score_payload, "
            "'{recommendation}', 'null') where posting_id=%s"
        ),
        (
            "update public.posting_scores set labels=jsonb_set(labels, "
            "'{seniority_match}', 'null') where posting_id=%s"
        ),
    ],
)
def test_complete_metadata_constraint_fails_closed(connection, query: str) -> None:
    posting_id = seed(connection)
    assert (
        persistence.score_and_persist(connection, posting_id, brain_runner=runner)
        == "stored"
    )
    with pytest.raises(psycopg.errors.CheckViolation), connection.transaction():
        connection.execute(query, (posting_id,))
    assert score_state(connection, posting_id) is not None


@pytest.mark.parametrize("race", ["jd", "profile", "history"])
def test_changed_input_during_call_causes_no_write(connection, race: str) -> None:
    posting_id = seed(connection)

    def racing_runner(request, snapshot):
        if race == "jd":
            connection.execute(
                "update public.postings set raw_jd = raw_jd || ' changed' where id = %s",
                (posting_id,),
            )
        elif race == "profile":
            connection.execute(
                "update public.profile set value = '\"Changed positioning\"'::jsonb "
                "where field = 'candidate.positioning'"
            )
        else:
            connection.execute(
                "insert into public.application_history (company) values ('New history')"
            )
        return runner(request, snapshot)

    assert (
        persistence.score_and_persist(
            connection, posting_id, brain_runner=racing_runner
        )
        == "stale"
    )
    assert score_state(connection, posting_id) is None


def test_failed_output_preserves_last_good_score(connection) -> None:
    posting_id = seed(connection)
    assert (
        persistence.score_and_persist(connection, posting_id, brain_runner=runner)
        == "stored"
    )
    before = score_state(connection, posting_id)

    def failed(*_args):
        raise BrainTransportError("provider failed")

    assert (
        persistence.score_and_persist(connection, posting_id, brain_runner=failed)
        == "failed"
    )
    assert score_state(connection, posting_id) == before


def test_selection_is_unscored_plus_open_rows_on_profile_change_only(
    connection,
) -> None:
    unscored = seed(connection, status="saved")
    seen = seed(connection, status="seen")
    saved = seed(connection, status="saved")
    assert (
        persistence.score_and_persist(connection, seen, brain_runner=runner) == "stored"
    )
    assert (
        persistence.score_and_persist(connection, saved, brain_runner=runner)
        == "stored"
    )
    connection.execute(
        "update public.profile set value = '\"Changed positioning\"'::jsonb "
        "where field = 'candidate.positioning'"
    )

    selected = persistence.list_scoring_candidates(connection, limit=20)

    assert unscored in selected
    assert seen in selected
    assert saved not in selected


def test_selection_prioritizes_unscored_before_newer_stale_refresh(connection) -> None:
    stale = seed(connection, status="seen")
    assert persistence.score_and_persist(connection, stale, brain_runner=runner) == "stored"
    connection.execute(
        "update public.postings set posted_at=now()-interval '1 hour' where id=%s", (stale,)
    )
    unscored = seed(connection, status="new")
    connection.execute(
        "update public.profile set value = '\"Changed positioning\"'::jsonb "
        "where field = 'candidate.positioning'"
    )
    connection.execute(
        "update public.postings set posted_at=null, first_seen_at=now()-interval '2 days' where id=%s",
        (unscored,),
    )

    assert persistence.list_scoring_candidates(connection, limit=1) == [unscored]


def test_unscored_null_posted_dates_order_by_first_seen(connection) -> None:
    older = seed(connection, status="new")
    newer = seed(connection, status="new")
    connection.execute(
        "update public.postings set posted_at=null, first_seen_at=now()-interval '2 days' where id=%s",
        (older,),
    )
    connection.execute(
        "update public.postings set posted_at=null, first_seen_at=now()-interval '1 day' where id=%s",
        (newer,),
    )

    assert persistence.list_scoring_candidates(connection, limit=2) == [newer, older]


def test_candidate_query_keeps_eligibility_leases_and_priority_order() -> None:
    class Result:
        def __init__(self, rows):
            self.rows = rows
        def fetchall(self):
            return self.rows

    class Connection:
        candidate_sql = ""
        candidate_params = ()
        def transaction(self):
            return nullcontext()
        def execute(self, sql, params=()):
            if "from public.profile" in sql:
                return Result(list(profile_snapshot().items()))
            if "select p.id::text,p.title,p.raw_jd" in sql:
                return Result([])
            self.candidate_sql = sql
            self.candidate_params = params
            return Result([("unscored",), ("stale",)])

    connection = Connection()
    assert persistence.list_scoring_candidates(
        connection, limit=2, claimable_stage="score"
    ) == ["unscored", "stale"]
    normalized = " ".join(connection.candidate_sql.split())
    assert "s.posting_id is null or (st.status in ('new','seen')" in normalized
    assert "l.stage = %s" in normalized
    assert normalized.endswith(
        "order by (s.posting_id is null) desc, "
        "coalesce(p.posted_at, p.first_seen_at) desc, p.id limit %s"
    )
    assert connection.candidate_params[-2:] == ("score", 2)


def test_explicit_eligible_id_beyond_general_scan_is_selected(connection) -> None:
    original = seed(connection)
    ids = [str(UUID(int=(1 << 128) - 1 - index)) for index in range(1002)]
    target = ids[0]
    with connection.cursor() as cursor:
        cursor.executemany(
            "insert into public.postings(id,source,external_id,url,title,company,raw_jd) "
            "values(%s,'candidate-boundary',%s,'https://example.test/job',"
            "'Engineer','Example',%s)", [(item, item, RAW_JD) for item in ids],
        )
        cursor.executemany(
            "insert into public.posting_status(posting_id,status) values(%s,'new')",
            [(item,) for item in ids],
        )
        cursor.executemany(
            "insert into public.posting_extractions(posting_id,brain,model,"
            "extractor_version,schema_sha256,jd_sha256,fingerprint,facts) "
            "select %s,brain,model,extractor_version,schema_sha256,jd_sha256,"
            "fingerprint,facts from public.posting_extractions where posting_id=%s",
            [(item, original) for item in ids],
        )
    assert target not in persistence.list_scoring_candidates(connection, limit=1000)
    assert persistence.list_scoring_candidates(
        connection, limit=1, posting_ids=[target, target]
    ) == [target]
    assert persistence.list_scoring_candidates(
        connection, limit=1, posting_ids=[str(uuid4())]
    ) == []


def test_raw_description_can_score_without_extraction_and_then_skip(connection) -> None:
    posting_id = seed(connection, status="new")
    connection.execute("delete from public.posting_extractions where posting_id=%s", (posting_id,))
    assert persistence.list_scoring_candidates(connection, limit=1, posting_ids=[posting_id]) == [posting_id]
    assert persistence.score_and_persist(connection, posting_id, brain_runner=runner) == "stored"
    assert persistence.list_scoring_candidates(connection, limit=1, posting_ids=[posting_id]) == []
    assert connection.execute("select status from public.posting_status where posting_id=%s", (posting_id,)).fetchone() == ("new",)


@pytest.mark.parametrize("raw_jd", [None, "", " \t\n", "x" * 199, " \t" + "x" * 199 + "\n "])
def test_unusable_description_is_not_selected(connection, raw_jd) -> None:
    posting_id = seed(connection, status="new")
    connection.execute("update public.postings set raw_jd=%s where id=%s", (raw_jd, posting_id))
    assert persistence.list_scoring_candidates(connection, limit=1, posting_ids=[posting_id]) == []


def test_explicit_score_request_runs_once_even_with_current_profile(connection):
    posting_id = seed(connection, status='new')
    assert persistence.score_and_persist(connection, posting_id, brain_runner=runner) == 'stored'
    connection.execute("update postings set relevance_gate='{\"override\":true,\"score_requested\":true}'::jsonb where id=%s", (posting_id,))
    assert persistence.list_scoring_candidates(connection, limit=1, posting_ids=[posting_id]) == [posting_id]
    assert persistence.score_and_persist(connection, posting_id, brain_runner=runner) == 'unchanged'
    assert persistence.list_scoring_candidates(connection, limit=1, posting_ids=[posting_id]) == []


@pytest.fixture(scope="module")
def eligibility_database_url():
    with migrated_database(MIGRATIONS, through=20) as url:
        with psycopg.connect(url, autocommit=True) as db:
            for name in ("0028_relevance_gate.sql", "0037_location_eligibility_payload.sql"):
                db.execute((MIGRATIONS / name).read_text())
        yield url


@pytest.fixture
def eligibility_connection(eligibility_database_url):
    with psycopg.connect(eligibility_database_url) as db:
        yield db
        db.rollback()


def central_posting(connection):
    posting_id = seed(connection, status="new")
    connection.execute(
        "update public.profile set value='[\"Central Israel\",\"Remote\"]'::jsonb "
        "where field='candidate.open_to.geographies'"
    )
    connection.execute(
        "update public.postings set location='Kibbutz Sasa, Israel' where id=%s",
        (posting_id,),
    )
    return posting_id


@pytest.mark.parametrize("field,value", [("work_mode", "on-site"), ("remote", False)])
def test_laptop_writer_uses_structured_office_inputs(eligibility_connection, field, value):
    db = eligibility_connection
    posting_id = central_posting(db)
    if field == "work_mode":
        db.execute(
            "update public.postings set work_mode=%s,work_mode_source='structured' where id=%s",
            (value, posting_id),
        )
    else:
        db.execute("update public.postings set remote=%s where id=%s", (value, posting_id))

    def privacy_checked_runner(request, profile):
        assert "Central Israel" not in request.prompt
        assert "work_mode" not in request.prompt
        return runner(request, profile)

    assert persistence.score_and_persist(db, posting_id, brain_runner=privacy_checked_runner) == "stored"
    payload = score_state(db, posting_id)[9]
    assert payload["eligibility"] == "blocked"
    assert payload["recommendation"] == "apply"


def test_laptop_writer_uses_verified_extraction(eligibility_connection):
    db = eligibility_connection
    posting_id = seed(db, status="new")
    jd = "Office: Herzliya. " + RAW_JD
    db.execute("update public.postings set location=null,raw_jd=%s where id=%s", (jd, posting_id))
    db.execute(
        "update public.posting_extractions set facts=jsonb_set(facts,'{location}',%s::jsonb) where posting_id=%s",
        (json.dumps({"value": "Herzliya", "evidence_quote": "Office: Herzliya"}), posting_id),
    )
    assert persistence.score_and_persist(db, posting_id, brain_runner=runner) == "stored"
    assert score_state(db, posting_id)[9]["eligibility"] == "eligible"


@pytest.mark.parametrize("race", ["work_mode", "remote", "extraction", "geography"])
def test_eligibility_input_change_during_scoring_prevents_stale_write(eligibility_connection, race):
    db = eligibility_connection
    posting_id = central_posting(db)

    def racing_runner(request, profile):
        if race == "work_mode":
            db.execute("update public.postings set work_mode='on-site',work_mode_source='structured' where id=%s", (posting_id,))
        elif race == "remote":
            db.execute("update public.postings set remote=false where id=%s", (posting_id,))
        elif race == "extraction":
            db.execute("update public.posting_extractions set facts=jsonb_set(facts,'{location,value}','\"Israel\"') where posting_id=%s", (posting_id,))
        else:
            db.execute("update public.profile set value='[\"Israel\"]'::jsonb where field='candidate.open_to.geographies'")
        return runner(request, profile)

    assert persistence.score_and_persist(db, posting_id, brain_runner=racing_runner) == "stale"
    assert score_state(db, posting_id) is None
