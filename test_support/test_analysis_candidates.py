"""Real SQL selection tests over synthetic postings in a disposable database."""
from pathlib import Path
import json
from uuid import uuid4

import pytest

psycopg = pytest.importorskip('psycopg')
from test_support.postgres import DatabaseUnavailable, migrated_database
from classifier.persistence import list_scoring_candidates
from classifier.test_core import profile_snapshot
from extractor.job import select_postings


@pytest.fixture(scope='module')
def database_url():
    try:
        with migrated_database(Path(__file__).parents[1] / 'supabase/migrations', through=28) as url:
            yield url
    except DatabaseUnavailable as error:
        pytest.skip(str(error))


@pytest.fixture
def connection(database_url):
    with psycopg.connect(database_url) as connection:
        connection.execute("delete from public.profile")
        for field, value in profile_snapshot().items():
            if field not in {"people", "connectors"}:
                connection.execute("insert into public.profile(field,value) values(%s,%s::jsonb)", (field,json.dumps(value)))
        yield connection
        connection.rollback()


def seed(connection, alive):
    posting_id = str(uuid4())
    connection.execute(
        "insert into public.postings(id,source,external_id,url,title,company,raw_jd,liveness) "
        "values(%s,'synthetic',%s,'https://example.test/job','Engineer','Example',"
        "repeat('Substantive synthetic engineering description. ',5),%s::jsonb)",
        (posting_id, posting_id, json.dumps(alive)),
    )
    connection.execute('insert into public.posting_status(posting_id) values(%s)', (posting_id,))
    return posting_id


@pytest.mark.parametrize('stage', ['score', 'extract'])
@pytest.mark.parametrize('mode', ['batch', 'assigned', 'claimable'])
def test_closed_is_skipped_before_limit_and_unknown_remains_eligible(connection, stage, mode):
    closed = seed(connection, {'alive': False})
    active = [seed(connection, value) for value in (
        {'alive': True}, {}, {'alive': None}, {'alive': 'false'},
    )]
    options = {'limit': 10}
    if mode == 'assigned':
        options['posting_ids'] = [closed, *active]
    if mode == 'claimable':
        options['claimable_stage'] = stage
    def selected(limit):
        options['limit'] = limit
        if stage == 'score':
            return list_scoring_candidates(connection, **options)
        return [row['id'] for row in select_postings(connection, **options)]
    assert set(selected(10)) == set(active)
    # A limit cannot let a closed row starve a valid row in either sort order.
    connection.execute("update public.postings set first_seen_at=now()-interval '1 day' where id=%s", (closed,))
    connection.execute('update public.postings set posted_at=now() where id=%s', (closed,))
    assert len(selected(1)) == 1
    assert selected(1)[0] in active


def candidates(connection, stage, **options):
    if stage == 'score':
        return list_scoring_candidates(connection, **options)
    return [row['id'] for row in select_postings(connection, **options)]


def age(connection, posting_id, days, *, posted_days=None):
    connection.execute(
        'update public.postings set first_seen_at=now()-make_interval(days=>%s), '
        'posted_at=case when %s::int is null then null else now()-make_interval(days=>%s) end where id=%s',
        (days, posted_days, posted_days, posting_id),
    )


@pytest.mark.parametrize('stage', ['extract', 'score'])
@pytest.mark.parametrize('mode', ['batch', 'assigned', 'claimable'])
def test_default_window_is_inclusive_and_newest_first(connection, monkeypatch, stage, mode):
    monkeypatch.delenv('ANALYSIS_MAX_POSTING_AGE_DAYS', raising=False)
    ids = [seed(connection, {}) for _ in range(5)]
    for posting_id, days in zip(ids, [1, 13, 14, 15, 30]):
        age(connection, posting_id, days)
    before = connection.execute('select id,relevance_gate from public.postings where id=any(%s::uuid[]) order by id',
        (ids[3:],)).fetchall()
    options = {'limit': 10}
    if mode == 'assigned':
        options['posting_ids'] = ids
    if mode == 'claimable':
        options['claimable_stage'] = stage
    assert candidates(connection, stage, **options) == ids[:3]
    assert candidates(connection, stage, **{**options, 'limit': 1}) == ids[:1]
    assert connection.execute('select id,relevance_gate from public.postings where id=any(%s::uuid[]) order by id',
        (ids[3:],)).fetchall() == before
    assert connection.execute('select count(*) from public.postings where id=any(%s::uuid[])', (ids,)).fetchone()[0] == 5


@pytest.mark.parametrize('stage', ['extract', 'score'])
def test_window_setting_changes_selection_and_zero_disables(connection, monkeypatch, stage):
    monkeypatch.delenv('ANALYSIS_MAX_POSTING_AGE_DAYS', raising=False)
    recent, old = seed(connection, {}), seed(connection, {})
    age(connection, recent, 5)
    age(connection, old, 20)
    assert candidates(connection, stage, limit=10) == [recent]
    monkeypatch.setenv('ANALYSIS_MAX_POSTING_AGE_DAYS', '30')
    assert candidates(connection, stage, limit=10) == [recent, old]
    monkeypatch.setenv('ANALYSIS_MAX_POSTING_AGE_DAYS', '7')
    assert candidates(connection, stage, limit=10) == [recent]
    monkeypatch.setenv('ANALYSIS_MAX_POSTING_AGE_DAYS', '0')
    assert candidates(connection, stage, limit=10) == [recent, old]


@pytest.mark.parametrize('stage', ['extract', 'score'])
def test_age_uses_the_stage_ordering_timestamp(connection, monkeypatch, stage):
    monkeypatch.delenv('ANALYSIS_MAX_POSTING_AGE_DAYS', raising=False)
    old_seen_new_post, new_seen_old_post, fallback = [seed(connection, {}) for _ in range(3)]
    age(connection, old_seen_new_post, 20, posted_days=1)
    age(connection, new_seen_old_post, 1, posted_days=20)
    age(connection, fallback, 2)
    expected = [new_seen_old_post, fallback] if stage == 'extract' else [old_seen_new_post, fallback]
    assert candidates(connection, stage, limit=10) == expected


def test_old_rows_are_not_claimed_or_redeferred(connection, monkeypatch):
    from scripts import local_analysis
    monkeypatch.delenv('ANALYSIS_MAX_POSTING_AGE_DAYS', raising=False)
    recent, old, deferred = [seed(connection, {}) for _ in range(3)]
    age(connection, recent, 1)
    age(connection, old, 20)
    age(connection, deferred, 30)
    connection.execute("insert into public.local_analysis_leases(stage,posting_id,worker_id,lease_expires_at,next_attempt_at,attempt_count,last_failure) "
        "values('extract',%s,%s,now()-interval '1 day',now()-interval '1 day',3,'PriorFailure')", (deferred, str(uuid4())))
    before = connection.execute('select * from public.local_analysis_leases where posting_id=%s', (deferred,)).fetchall()
    calls = []
    monkeypatch.setattr(local_analysis, '_run_stage', lambda _c, stage, item, *_a, **_k: calls.append(item) or 1)
    assert local_analysis.run_cycle(connection, max_items=6, timeout_seconds=10,
        lease_seconds=900, worker_id=str(uuid4()), embeddings_enabled=False) == 1
    assert calls == [recent, recent]
    assert connection.execute('select count(*) from public.local_analysis_leases where posting_id=%s', (old,)).fetchone()[0] == 0
    assert connection.execute('select * from public.local_analysis_leases where posting_id=%s', (deferred,)).fetchall() == before
