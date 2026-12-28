"""Owner activity privacy, pagination, and receipt projection contracts."""
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway.receipt_context import cost_marks
from gateway import admin_store, receipt_store
from gateway.activity_api import create_activity_router
from gateway.admin_api import AdminAuthError, AdminContext
from gateway.receipts import sanitize_route_metadata
from tests.support.access import service_app
from tests.support.work import count_work


@pytest.fixture
def activity(tmp_path):
    admin = tmp_path / 'admin.db'
    receipts = tmp_path / 'receipts.db'
    admin_store.init_db(admin)
    receipt_store.init_db(receipts)
    people = [admin_store.upsert_oidc_user('test', name, display_name=name, path=admin)
              for name in ('Alice', 'Bob')]
    apps = [admin_store.create_app(name, kind='personal', owner_user_id=person['id'], access_plan="person", path=admin)
            for name, person in zip(('Desktop', 'Phone'), people)]
    service_account = admin_store.ensure_service_account("svc_daisy", path=admin)
    service = service_app("Daisy", path=admin)
    def auth(request):
        role = request.headers.get('test-role', 'owner')
        if role == 'anonymous':
            raise AdminAuthError('Sign in', status_code=401)
        return AdminContext(subject='tester', roles=frozenset({role}))
    app = FastAPI()
    app.include_router(create_activity_router(auth=auth, admin_path=admin, receipts_path=receipts))
    return TestClient(app), receipts, people, apps, service


def seed(path, app, id):
    receipt_store.record({'request_id': id, 'intent': 'chat', 'status': 'succeeded',
                         'app_id': app['id'], 'metadata': {'private_note': 'never expose this'}}, created_at=1700000000, path=path)


def test_owner_reads_sanitized_receipts_and_stable_pages(activity):
    client, path, _, apps, _ = activity
    for id in ('a', 'b', 'c'):
        seed(path, apps[0], id)
    first = client.get('/admin/api/activity/requests?limit=2').json()
    assert [r['receipt']['request_id'] for r in first['records']] == ['c', 'b']
    assert first['records'][0]['person_label'] == 'Alice'
    assert first['records'][0]['app_label'] == 'Desktop'
    assert 'never expose this' not in json.dumps(first)
    second = client.get('/admin/api/activity/requests', params={'before': first['next_cursor'], 'limit': 2}).json()
    assert [r['receipt']['request_id'] for r in second['records']] == ['a']
    assert second['next_cursor'] is None


def test_person_filter_is_server_scoped_and_unknown_is_empty(activity):
    client, path, people, apps, _ = activity
    seed(path, apps[0], 'alice')
    seed(path, apps[1], 'bob')
    response = client.get('/admin/api/activity/requests', params={'person_id': people[1]['id']}).json()
    assert [r['receipt']['request_id'] for r in response['records']] == ['bob']
    assert client.get('/admin/api/activity/requests?person_id=missing').json()['records'] == []


def test_all_receipts_includes_nested_execution_receipts(activity):
    client, path, _, apps, _ = activity
    seed(path, apps[0], 'outer')
    receipt_store.record({'request_id': 'inner', 'parent_request_id': 'outer',
                         'intent': 'chat', 'status': 'succeeded', 'app_id': apps[0]['id']},
                         created_at=1700000001, path=path)
    records = client.get('/admin/api/activity/requests').json()['records']
    assert {row['receipt']['request_id'] for row in records} == {'inner', 'outer'}


@pytest.mark.parametrize(('role', 'status'), [('member', 403), ('admin', 403), ('anonymous', 401)])
def test_non_owners_cannot_read_any_receipts(activity, role, status):
    client, path, _, apps, _ = activity
    seed(path, apps[0], 'private')
    response = client.get('/admin/api/activity/requests', headers={'test-role': role})
    assert response.status_code == status
    assert 'private' not in response.text


def test_empty_and_invalid_cursor(activity):
    client, _, _, _, _ = activity
    assert client.get('/admin/api/activity/requests').json()['records'] == []
    assert client.get('/admin/api/activity/requests?before=broken').status_code == 400
    assert client.get('/admin/api/activity/requests?before=%5B1%5D').status_code == 400
    for cursor in ('[true, "id"]', '[NaN, "id"]', '[Infinity, "id"]'):
        assert client.get('/admin/api/activity/requests', params={'before': cursor}).status_code == 400
    assert client.get('/admin/api/activity/requests?limit=101').status_code == 422


def test_owner_activity_labels_and_filters_sources(activity):
    client, path, _, apps, service = activity
    seed(path, apps[0], 'alice')
    receipt_store.record({'request_id': 'service', 'intent': 'chat', 'status': 'succeeded',
                         'app_id': service['id']}, created_at=1700000001, path=path)
    receipt_store.record({'request_id': 'local', 'intent': 'chat', 'status': 'succeeded',
                         'app_id': None}, created_at=1700000002, path=path)

    all_rows = client.get('/admin/api/activity/requests').json()
    assert [row['receipt']['request_id'] for row in all_rows['records']] == ['local', 'service', 'alice']
    assert {'local-network', f"app:{service['id']}"} <= {source['id'] for source in all_rows['sources']}
    assert all_rows['records'][0]['source']['kind'] == 'local-network'
    assert all_rows['records'][0]['app_label'] == 'Local network · no key'
    assert all_rows['records'][1]['source']['label'] == 'Daisy'

    local = client.get('/admin/api/activity/requests?source=local-network').json()
    assert [row['receipt']['request_id'] for row in local['records']] == ['local']
    service_rows = client.get('/admin/api/activity/requests', params={'source': f"app:{service['id']}"}).json()
    assert [row['receipt']['request_id'] for row in service_rows['records']] == ['service']


def test_a_page_shows_each_receipt_as_reading_it_alone_does_in_the_same_number_of_statements(activity):
    """A page is read in one go. Each entry still shows what the store shows the owner for that one receipt, a
    private note stays out, and a longer page runs no more statements than a short one."""
    client, path, _, apps, _ = activity
    for n in range(12):
        receipt_store.record({
            'request_id': f'r{n:02}', 'intent': 'chat', 'status': 'succeeded' if n % 3 else 'failed',
            'app_id': apps[n % 2]['id'],
            'metadata': {'private_note': 'never expose this', **({'route_id': 'route-1'} if n % 2 else {})},
        }, created_at=1700000000 + n // 2, path=path)

    def page(limit):
        with count_work() as work:
            answer = client.get('/admin/api/activity/requests', params={'limit': limit})
        assert answer.status_code == 200
        return answer.json()['records'], work.statements

    page(2)  # fill the once-per-process caches
    short, few = page(2)
    records, many = page(12)
    assert [r['receipt']['request_id'] for r in records] == [f'r{n:02}' for n in reversed(range(12))]
    assert records[:2] == short
    assert 0 < many <= few
    assert 'never expose this' not in json.dumps(records)
    routed = 0
    for entry in records:
        row = receipt_store.get(entry['receipt']['request_id'], audience='admin', path=path)
        if row.get('route_id'):
            routed += 1
            internal = receipt_store.get(row['request_id'], audience='internal', path=path)
            row.update(sanitize_route_metadata(internal['metadata'], owner=True))
        row.update(cost_marks(receipt_store.stored([row['request_id']], path=path)[0]))
        assert entry['receipt'] == json.loads(json.dumps(row))
    assert 0 < routed < len(records), 'both kinds of receipt are on the page'


def test_a_receipt_deleted_while_the_page_is_read_is_left_out_and_the_next_page_goes_on(activity, monkeypatch):
    client, path, _, apps, _ = activity
    for id in ('a', 'b', 'c', 'd'):
        seed(path, apps[0], id)
    read = receipt_store.get_many
    monkeypatch.setattr(receipt_store, 'get_many', lambda ids, **kw: read([i for i in ids if i != 'c'], **kw))
    first = client.get('/admin/api/activity/requests?limit=2').json()
    assert [r['receipt']['request_id'] for r in first['records']] == ['d']
    second = client.get('/admin/api/activity/requests', params={'before': first['next_cursor'], 'limit': 2}).json()
    assert [r['receipt']['request_id'] for r in second['records']] == ['b', 'a']


def test_the_owner_reads_how_often_each_backup_model_answered(activity):
    client, path, _, apps, _ = activity
    now = int(time.time())
    steps = [('one', 'local', 'failed', now), ('two', 'plan', 'succeeded', now), ('three', 'plan', 'succeeded', now),
             ('four', 'local', 'succeeded', now), ('old', 'local', 'succeeded', now - 8 * 86400)]
    for id, model, status, at in steps:
        receipt_store.record({'request_id': id, 'intent': 'chat', 'status': status, 'app_id': apps[0]['id'],
                              'requested_model': 'helper', 'metadata': {'model_step': {'number': 1, 'of': 2, 'model': model}}},
                             created_at=at, path=path)
    seed(path, apps[0], 'plain')
    assert client.get('/admin/api/activity/backup-models').json() == {'names': [{'name': 'helper', 'answers': 3, 'steps': [
        {'model': 'plan', 'answers': 2}, {'model': 'local', 'answers': 1}]}]}


@pytest.mark.parametrize(('role', 'status'), [('member', 403), ('admin', 403), ('anonymous', 401)])
def test_only_the_owner_reads_the_backup_model_counts(activity, role, status):
    assert activity[0].get('/admin/api/activity/backup-models', headers={'test-role': role}).status_code == status


def test_the_person_is_the_one_who_asked_not_the_owner_of_the_app(activity):
    """Bob asks through Alice's app. The row, and the filter by person, name Bob; an old receipt with no maker still
    names the app's owner."""
    client, path, people, apps, _ = activity
    alice, bob = people
    seed(path, apps[0], 'old')
    for at, id, maker, app in ((1700000001, 'by-bob', bob, apps[0]['id']), (1700000002, 'by-alice', alice, apps[0]['id']),
                               (1700000003, 'bob-no-app', bob, None)):
        receipt_store.record({'request_id': id, 'intent': 'chat', 'status': 'succeeded', 'app_id': app,
                              'maker_person_id': maker['id']}, created_at=at, path=path)

    def rows(**params):
        return [(r['receipt']['request_id'], r['person_label'])
                for r in client.get('/admin/api/activity/requests', params=params).json()['records']]

    everything = [('bob-no-app', 'Bob'), ('by-alice', 'Alice'), ('by-bob', 'Bob'), ('old', 'Alice')]
    assert rows() == everything
    assert rows(person_id=bob['id']) == [everything[0], everything[2]]
    assert rows(person_id=alice['id']) == [everything[1], everything[3]]
    first = client.get('/admin/api/activity/requests', params={'person_id': alice['id'], 'limit': 1}).json()
    assert rows(person_id=alice['id'], limit=1, before=first['next_cursor']) == [everything[3]]
