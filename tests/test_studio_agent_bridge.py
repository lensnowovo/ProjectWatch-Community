import asyncio
import json

import pytest
from test_studio_application_parity import setup_app

from project_watch.studio.agent_bridge import AgentClient, AgentClientError, build_studio_mcp_server


@pytest.mark.parametrize("url", ["https://remote.example", "http://10.0.0.1", "http://user:pass@localhost",
                                  "http://localhost?token=secret", "http://localhost#fragment"])
def test_only_loopback_no_secret_urls(url):
    with pytest.raises(ValueError):
        AgentClient(url, "instance", "project", "pwa_synthetic")


def test_adapter_round_trip_no_database_or_worker(tmp_path):
    app, web, pid, grant = setup_app(tmp_path)

    def transport(method, url, headers, body):
        response = web.request(method, url, headers=headers, content=body)
        return response.status_code, response.content

    client = AgentClient("http://127.0.0.1:8831", grant["instance_id"], pid, grant["token"], transport=transport)
    assert client.runtime()["instance_id"] == grant["instance_id"]
    assert client.search("Optics")["items"][0]["id"] == pid
    version = client.project()["config_version"]
    saved = client.change_status("paused", version, "bridge-pause")
    assert saved["job_status"] == "not_requested"
    assert client.receipt(saved["operation_id"]) == saved
    assert client.project()["status"] == "paused"
    assert not app.state.studio_store.jobs(pid)
    web.delete(f"/api/studio/projects/{pid}/agent-grants/{grant['id']}")
    with pytest.raises(AgentClientError):
        client.project()


def test_adapter_rejects_wrong_instance_and_response_schema():
    def other(*_args):
        return 200, json.dumps({"instance_id": "other", "schema_version": 1}).encode()

    client = AgentClient("http://localhost", "expected", "project", "pwa_synthetic", transport=other)
    with pytest.raises(AgentClientError):
        client.runtime()


def test_optional_mcp_tools_are_bounded(tmp_path):
    pytest.importorskip("mcp")
    from mcp import Client

    _, web, pid, grant = setup_app(tmp_path)

    def transport(method, url, headers, body):
        response = web.request(method, url, headers=headers, content=body)
        return response.status_code, response.content

    client = AgentClient("http://localhost", grant["instance_id"], pid, grant["token"], transport=transport)
    server = build_studio_mcp_server(client)

    async def exercise():
        async with Client(server) as connection:
            tools = {t.name: t for t in (await connection.list_tools()).tools}
            assert tools['project_overview'].annotations.read_only_hint is True
            assert tools['tracked_questions'].annotations.read_only_hint is True
            assert not tools['write_question_assessment'].annotations or not tools['write_question_assessment'].annotations.read_only_hint
            assert {t.name for t in (await connection.list_tools()).tools} == {
                "studio_runtime", "project_overview", "search_project", "set_monitoring_status", "operation_receipt",
                "evidence_versions", "evidence_part", "resolve_excerpt",
                "monitor_objects", "monitor_object", "object_facts", "maintain_object",
                "monitor_changes", "submit_text_source", "source_status", "monitor_relationships", "correct_relationships", "monitor_health", "material_package",
                "monitor_observations", "monitor_event_states", "monitor_milestones", "monitor_concerns", "maintain_concern",
                "tracked_questions", "write_question_assessment",
                "submit_monitoring_results", "submit_monitoring_batch", "monitoring_round_context", "review_monitoring_coverage",
                "monitoring_result_history", "current_monitoring_result",
                "monitoring_scope", "update_monitoring_scope",
            }
            overview = (await connection.call_tool("project_overview", {})).structured_content
            assert overview["id"] == pid
            context = (await connection.call_tool("monitoring_round_context", {})).structured_content
            assert context["config_version"] == overview["config_version"]
            assert context["recent_news"] == [] and context["latest_event_at"] is None
            versions = (await connection.call_tool("evidence_versions", {})).structured_content
            assert versions["items"] == [] and versions["project_id"] == pid
            packet = (await connection.call_tool("material_package", {})).structured_content
            assert packet['project_id'] == pid and packet['facts'] == [] and packet['disclosure']['raw_files'] is False
            saved = (await connection.call_tool("set_monitoring_status", {
                "status": "paused", "expected_version": overview["config_version"], "idempotency_key": "mcp-pause",
            })).structured_content
            assert saved["saved"] is True
            assert web.get(f"/api/studio/projects/{pid}").json()["project"]["status"] == "paused"
            web.delete(f"/api/studio/projects/{pid}/agent-grants/{grant['id']}")
            assert (await connection.call_tool("project_overview", {})).is_error

    asyncio.run(exercise())


def test_question_mcp_write_is_visible_without_overwriting_human(tmp_path):
    pytest.importorskip('mcp')
    from mcp import Client

    from project_watch.studio.questions import Assessment

    app, web, pid, grant = setup_app(tmp_path)
    pipeline = app.state.studio_pipeline
    watch = pipeline.monitor.add_watchpoint(pid, '客户交付是否推进', '交付', ['合成交付'], '交付情况',
                                           False, visibility='public')
    human = pipeline.questions.record(pid, watch['id'], 'human',
                                      Assessment(status='insufficient', note='人的原始看法', visibility='public'))

    def transport(method, url, headers, body):
        response = web.request(method, url, headers=headers, content=body)
        return response.status_code, response.content

    client = AgentClient('http://localhost', grant['instance_id'], pid, grant['token'], transport=transport)

    async def exercise():
        async with Client(build_studio_mcp_server(client)) as connection:
            questions = (await connection.call_tool('tracked_questions', {})).structured_content
            assert questions['questions'][0]['id'] == watch['id']
            args = {'watch_id': watch['id'], 'status': 'insufficient', 'note': '助手补充：尚无交付原文',
                    'idempotency_key': 'synthetic-codex-assessment'}
            saved = (await connection.call_tool('write_question_assessment', args)).structured_content
            assert saved['actor'] == 'agent'
            assert (await connection.call_tool('write_question_assessment', args)).structured_content == saved
            visible = pipeline.questions.view(pid)[0]['latest']
            assert visible['agent']['note'] == args['note']
            assert visible['human']['id'] == human['id']
            web.delete(f"/api/studio/projects/{pid}/agent-grants/{grant['id']}")
            assert (await connection.call_tool('tracked_questions', {})).is_error

    asyncio.run(exercise())


def test_private_connection_file_rejects_remote_endpoint(tmp_path, monkeypatch):
    from project_watch.studio.agent_bridge import client_from_env

    path = tmp_path / 'connection.json'
    path.write_text(json.dumps({'url': 'https://remote.example', 'instance_id': 'synthetic',
                               'project_id': 'synthetic', 'token': 'pwa_synthetic'}))
    monkeypatch.setenv('PROJECT_WATCH_AGENT_CONFIG', str(path))
    with pytest.raises(AgentClientError, match='missing or invalid'):
        client_from_env()


def test_failed_batch_mcp_distinguishes_version_conflict_from_transport_failure(tmp_path):
    pytest.importorskip("mcp")
    from mcp import Client
    from test_studio_agent_results import payload

    _, web, pid, grant = setup_app(tmp_path)
    seen = []

    def transport(method, url, headers, body):
        if method == 'POST' and seen.count(200) >= 1:
            raise TimeoutError
        response = web.request(method, url, headers=headers, content=body)
        seen.append(response.status_code)
        return response.status_code, response.content

    client = AgentClient("http://localhost", grant["instance_id"], pid, grant["token"], transport=transport)

    async def exercise():
        async with Client(build_studio_mcp_server(client)) as connection:
            version = web.get(f'/api/studio/projects/{pid}').json()['project']['config_version']
            stale = await connection.call_tool('submit_monitoring_batch', {'results': payload(version + 1)})
            assert not stale.is_error and stale.structured_content['saved'] is False
            assert stale.structured_content['http_status'] == 409
            assert stale.structured_content['message'].endswith('project configuration changed; read current version')
            body = payload(version)
            body['sources'][0]['read_scope'] = 'partial'
            body['background'] = [{'direction': 'company', 'refs': ['N1']}]
            corrected = await connection.call_tool('submit_monitoring_batch', {'results': body})
            assert corrected.structured_content['saved'] is True
            args = {'operation_ids': [corrected.structured_content['operation_id']]}
            result = await connection.call_tool('review_monitoring_coverage', args)
            coverage = result.structured_content
            assert coverage['status'] == 'partial' and coverage['supplement_allowed']
            assert coverage['missing'] == ['technology', 'competitor', 'chain', 'industry', 'policy']
            repeated = await connection.call_tool('review_monitoring_coverage', args)
            assert not repeated.structured_content['supplement_allowed']
            unknown = await connection.call_tool('submit_monitoring_batch', {'results': body})
            assert unknown.is_error and not unknown.structured_content
            for review_args in (args, {'operation_ids': ['different-session']}):
                bad = await connection.call_tool('review_monitoring_coverage', review_args)
                assert bad.structured_content == {'status': 'unknown', 'missing': [], 'supplement_allowed': False}

    asyncio.run(exercise())
    assert seen == [409, 200, 200, 200]


def test_a_conflict_names_only_studios_own_fixed_reason():
    replies = iter([
        (409, b'{"detail": "idempotency key already used with another payload", "code": "version_conflict"}'),
        (409, b'{"detail": "secret-ish remote text"}'),
        (409, b'not json'),
        (403, b'{"detail": "idempotency key already used with another payload"}'),
    ])
    client = AgentClient("http://localhost", "instance", "project", "pwa_token", transport=lambda *a: next(replies))
    messages = []
    for _ in range(4):
        with pytest.raises(AgentClientError) as caught:
            client.project()
        messages.append(str(caught.value))
    assert 'use a new idempotency_key' in messages[0]
    assert all('secret-ish' not in m for m in messages)
    assert messages[1] == messages[2] == 'Studio returned HTTP 409; read current state or check project grant'
    assert messages[3] == 'Studio returned HTTP 403; read current state or check project grant'


def test_scope_axis_choices_are_published_in_the_tool_schema_and_match_the_plan():
    from typing import get_args

    from project_watch.studio.agent_contracts import SCOPE_AXIS, ScopeFields
    from project_watch.studio.monitoring_plan import AXES

    assert set(get_args(SCOPE_AXIS)) == set(AXES)
    # A live round sent axis "competitor" and got a bare 422; the schema now names the choices.
    assert set(ScopeFields.model_json_schema()['properties']['axis']['enum']) == set(AXES)
