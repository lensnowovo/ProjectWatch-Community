"""Thin HTTP-backed Studio MCP/CLI client, never a database adapter."""

from __future__ import annotations

import json
import os
import uuid
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from project_watch.studio.agent_contracts import ScopeWrite
from project_watch.studio.agent_result_contracts import MonitoringResults

MAX_RESPONSE_BYTES = 2 * 1024 * 1024


CONFLICT_REASONS = {
    'idempotency key already used with another payload':
        'idempotency key already used with another payload; use a new idempotency_key for new content',
    'project configuration changed; read current version': 'project configuration changed; read current version',
    'project configuration has changed; read latest version': 'project configuration changed; read current version',
    'project changed; read latest version': 'project configuration changed; read current version',
    'monitoring scope changed; read latest scope': 'monitoring scope changed; read latest scope',
    'object version changed; read latest object': 'object version changed; read latest object',
    'assessment inputs changed; reassess current facts': 'assessment inputs changed; reassess current facts',
    'assessment inputs changed before save': 'assessment inputs changed; reassess current facts',
}


def _conflict_reason(raw):
    try:
        detail = json.loads(raw).get('detail')
    except (ValueError, UnicodeError, AttributeError):
        return None
    return CONFLICT_REASONS.get(detail) if isinstance(detail, str) else None


class AgentClientError(ValueError):
    def __init__(self, message, *, http_status=None):
        super().__init__(message)
        self.http_status = http_status


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a project secret to a redirect destination.
        return None


def _transport(method, url, headers, body):
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(request, timeout=15) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            status = response.status
    except HTTPError as exc:
        with exc:
            raw = exc.read(MAX_RESPONSE_BYTES + 1)
            status = exc.code
    if len(raw) > MAX_RESPONSE_BYTES:
        raise AgentClientError("response exceeds bounded size")
    return status, raw


class AgentClient:
    def __init__(self, base_url: str, instance_id: str, project_id: str, token: str, *, transport=None):
        parsed = urlsplit(base_url)
        if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ("", "/")):
            raise ValueError("Studio Agent bridge requires an explicit loopback HTTP origin")
        if not instance_id or not project_id or not token.startswith("pwa_"):
            raise ValueError("instance, project and project grant are required")
        self.base_url = base_url.rstrip("/")
        self.instance_id = instance_id
        self.project_id = project_id
        self._token = token
        self._transport = transport or _transport
        self._project_path = "/api/studio/agent/projects/" + quote(project_id, safe="")

    def _request(self, method: str, path: str, payload: dict | bytes | None = None, *, content_type="application/json", envelope=True) -> dict:
        headers = {"Authorization": f"Bearer {self._token}", "X-ProjectWatch-Instance": self.instance_id,
                   "Content-Type": content_type}
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8") if payload is not None else None
        try:
            code, raw = self._transport(method, self.base_url + path, headers, body)
        except (OSError, TimeoutError) as exc:
            raise AgentClientError("Studio instance unavailable; no request was retried") from exc
        if code >= 300:
            # Status only: do not echo an arbitrary remote body/secret into logs. A conflict
            # names its reason only when it is one of Studio's own fixed messages.
            reason = _conflict_reason(raw) if code == 409 else None
            raise AgentClientError(f"Studio returned HTTP {code}: {reason}" if reason else
                                   f"Studio returned HTTP {code}; read current state or check project grant",
                                   http_status=code)
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise AgentClientError("invalid Studio response") from exc
        if (not isinstance(result, dict) or (envelope and (
                result.get("instance_id") != self.instance_id or result.get("schema_version") != 1))):
            raise AgentClientError("unexpected Studio instance or response schema")
        return result

    def runtime(self) -> dict:
        return self._request("GET", "/api/studio/agent/runtime")

    def project(self) -> dict:
        return self._request("GET", self._project_path)

    def search(self, query: str = "") -> dict:
        return self._request("GET", self._project_path + "/search?" + urlencode({"q": query}))

    def change_status(self, status: str, expected_version: int, idempotency_key: str) -> dict:
        return self._request("PATCH", self._project_path + "/status", {
            "status": status, "expected_version": expected_version, "idempotency_key": idempotency_key,
        })

    def receipt(self, operation_id: str) -> dict:
        return self._request("GET", self._project_path + "/operations/" + quote(operation_id, safe=""))

    def evidence(self, limit: int = 20, cursor: str | None = None) -> dict:
        query = {"limit": limit}
        if cursor is not None:
            query["cursor"] = cursor
        return self._request("GET", self._project_path + "/evidence?" + urlencode(query))

    def evidence_part(self, version_id: str, part_index: int) -> dict:
        return self._request("GET", self._project_path + "/evidence/" + quote(version_id, safe="")
                             + "/parts/" + str(part_index))

    def resolve_excerpt(self, version_id: str, part_index: int, start: int, end: int, quote_text: str) -> dict:
        return self._request("POST", self._project_path + "/evidence/resolve", {
            "evidence_version_id": version_id, "part_index": part_index, "start": start, "end": end,
            "quote": quote_text,
        })

    def objects(self, limit: int = 20, after: str = "") -> dict:
        return self._request("GET", self._project_path + "/objects?" + urlencode({"limit": limit, "after": after}))

    def object_detail(self, object_id: str) -> dict:
        return self._request("GET", self._project_path + "/objects/" + quote(object_id, safe=""))

    def object_facts(self, object_id: str) -> dict:
        return self._request("GET", self._project_path + "/objects/" + quote(object_id, safe="") + "/facts")

    def maintain_object(self, object_record: dict, expected_project_version: int, idempotency_key: str,
                        object_id: str | None = None, expected_object_version: int | None = None) -> dict:
        return self._request("POST", self._project_path + "/objects", {
            "object": object_record, "expected_project_version": expected_project_version,
            "object_id": object_id, "expected_object_version": expected_object_version, "idempotency_key": idempotency_key,
        })

    def changes(self, after: int = 0, limit: int = 20, through: int | None = None) -> dict:
        query = {"after": after, "limit": limit}
        if through is not None:
            query["through"] = through
        return self._request("GET", self._project_path + "/changes?" + urlencode(query))

    def submit_text(self, filename: str, text: str, expected_version: int, idempotency_key: str) -> dict:
        if not 1 <= len(text) <= 100000:
            raise ValueError("text submission must contain 1-100000 characters")
        return self._request("POST", self._project_path + "/text-sources", {
            "filename": filename, "text": text, "expected_version": expected_version, "idempotency_key": idempotency_key,
        })

    def submit_file(self, path, expected_version: int, idempotency_key: str) -> dict:
        # Only the explicit local CLI path is read. MCP has no server file-path tool.
        from pathlib import Path

        file_path = Path(path)
        with file_path.open("rb") as stream:
            data = stream.read()
        if not data:
            raise ValueError("file submission is empty")
        filename = file_path.name
        if any(c in filename for c in ('"', '\r', '\n')):
            raise ValueError("invalid filename")
        if type(expected_version) is not int or expected_version < 1 or not 1 <= len(idempotency_key) <= 100:
            raise ValueError("invalid version or idempotency key")
        boundary = "pw_" + uuid.uuid4().hex
        parts = []
        for name, value in (("expected_version", str(expected_version)), ("idempotency_key", idempotency_key)):
            if '\r' in value or '\n' in value:
                raise ValueError("invalid multipart field")
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        parts.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode(),
                      data, f'\r\n--{boundary}--\r\n'.encode()])
        return self._request("POST", self._project_path + "/sources", b"".join(parts), content_type=f"multipart/form-data; boundary={boundary}")

    def source_status(self, source_id: str) -> dict:
        return self._request("GET", self._project_path + "/sources/" + quote(source_id, safe=""))

    def relationships(self, limit: int = 20, after: str = "") -> dict:
        return self._request("GET", self._project_path + "/relationships?" + urlencode({"limit": limit, "after": after}))

    def correct_relationships(self, changes: list[dict], expected_version: int, idempotency_key: str) -> dict:
        return self._request("POST", self._project_path + "/relationships/corrections", {
            "changes": changes, "expected_version": expected_version, "idempotency_key": idempotency_key,
        })

    def health(self) -> dict:
        return self._request("GET", self._project_path + "/health")

    def material_package(self) -> dict:
        return self._request("GET", self._project_path + "/material-package")

    def observations(self, limit=50, after='') -> dict:
        return self._request('GET', self._project_path + '/observations?' + urlencode({'limit': limit, 'after': after}))

    def event_states(self) -> dict:
        return self._request('GET', self._project_path + '/event-states')

    def milestones(self) -> dict:
        return self._request('GET', self._project_path + '/milestones')

    def concerns(self) -> dict:
        return self._request('GET', self._project_path + '/concerns')

    def questions(self) -> dict:
        result = self._request('GET', self._project_path + '/questions', envelope=False)
        if not isinstance(result.get('questions'), list) or not isinstance(result.get('statuses'), dict):
            raise AgentClientError('unexpected question response schema')
        return result

    def submit_results(self, results: dict) -> dict:
        return self._request('POST', self._project_path + '/results', results)

    def submit_batch(self, results: dict) -> dict:
        return self._request('POST', self._project_path + '/results/draft', results)

    def round_context(self) -> dict:
        scope = self.monitoring_scope()
        context = self._request('GET', self._project_path + '/results/context')
        news = context['news']
        return {'config_version': scope['config_version'], 'scope_version': scope['scope_version'],
                'project': {k: scope.get(k) for k in ('name', 'legal_name', 'short_name', 'status')},
                'scope': [{k: w[k] for k in ('id','text','queries','axis','status','relation_target') if w.get(k)}
                          for w in scope['items'] if w.get('visibility') == 'public' and w.get('status') != 'retired'],
                'latest_event_at': news[0]['event_at'] if news else None, 'recent_news': news}

    def review_coverage(self, operation_ids: list[str]) -> dict:
        query = urlencode([('review_coverage', 'true'), *(('operation_id', value) for value in operation_ids)])
        result = self._request('GET', self._project_path + '/results/context?' + query)
        return result['coverage']

    def result_history(self) -> dict:
        return self._request('GET', self._project_path + '/results')

    def monitoring_scope(self) -> dict:
        return self._request('GET', self._project_path + '/scope')

    def update_scope(self, body: dict) -> dict:
        return self._request('POST', self._project_path + '/scope', body)

    def current_result(self) -> dict:
        return self._request('GET', self._project_path + '/results/current')

    def assess_question(self, watch_id: str, status: str, note: str, idempotency_key: str,
                        event_ids: list[str] | None = None, material_ids: list[str] | None = None) -> dict:
        result = self._request('POST', self._project_path + '/questions/' + quote(watch_id, safe='') + '/assessments', {
            'status': status, 'note': note, 'idempotency_key': idempotency_key,
            'event_ids': event_ids or [], 'material_ids': material_ids or []}, envelope=False)
        if result.get('actor') != 'agent' or result.get('watch_id') != watch_id:
            raise AgentClientError('unexpected assessment response schema')
        return result

    def concern_feedback(self, concern_id, status, reason, expected_version, idempotency_key) -> dict:
        return self._request('POST', self._project_path + '/concern-feedback', {
            'concern_id': concern_id, 'status': status, 'reason': reason,
            'expected_version': expected_version, 'idempotency_key': idempotency_key})


class InstanceAgentClient:
    """An unprivileged connection until the owner binds project grants in the UI."""

    def __init__(self, path, *, transport=None):
        from pathlib import Path

        self.path = Path(path)
        self.selected = None
        self.transport = transport or _transport

    def _config(self):
        try:
            config = json.loads(self.path.read_text(encoding='utf-8'))
            if config['mode'] != 'instance' or not isinstance(config['projects'], dict):
                raise ValueError('invalid connection')
            if config.get('desktop_marker'):
                from pathlib import Path

                from project_watch.studio.desktop import existing_url

                config['url'] = existing_url(Path(config['desktop_marker']))
            # Validate origin before any network access; check identity before sending grants.
            AgentClient(config['url'], config['instance_id'], 'validation', 'pwa_validation')
            status, raw = self.transport('GET', config['url'].rstrip('/') + '/api/studio/agent/runtime',
                                         {'X-ProjectWatch-Connection': self.path.stem}, None)
            runtime = json.loads(raw)
            if status != 200 or runtime.get('instance_id') != config['instance_id'] or runtime.get('schema_version') != 1:
                raise ValueError('changed instance')
            return config, runtime
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise AgentClientError('连接不可用或实例身份改变；请打开 ProjectWatch 并重新核对连接') from exc

    def runtime(self):
        return self._config()[1]

    def _client(self, config, project_id):
        grant = config['projects'].get(project_id)
        if not grant:
            raise AgentClientError('请先在 ProjectWatch 授权项目，再调用 select_project；未读取任何项目资料')
        return AgentClient(config['url'], config['instance_id'], project_id, grant['token'], transport=self.transport)

    def authorized_projects(self):
        config, _ = self._config()
        result = []
        for project_id in config['projects']:
            try:
                self._client(config, project_id).project()
            except AgentClientError:
                continue
            result.append({'project_id': project_id, 'name': config['projects'][project_id]['name']})
        return {'projects': result, 'selected_project_id': self.selected if any(p['project_id'] == self.selected for p in result) else None}

    def select_project(self, project_id):
        config, _ = self._config()
        result = self._client(config, project_id).project()
        self.selected = project_id
        return result

    def __getattr__(self, name):
        if name.startswith('_') or not callable(getattr(AgentClient, name, None)):
            raise AttributeError(name)
        def invoke(*args, **kwargs):
            config, _ = self._config()
            return getattr(self._client(config, self.selected), name)(*args, **kwargs)
        return invoke


def client_from_env() -> AgentClient | InstanceAgentClient:
    if os.environ.get('PROJECT_WATCH_AGENT_CONFIG'):
        from pathlib import Path

        try:
            config = json.loads(Path(os.environ['PROJECT_WATCH_AGENT_CONFIG']).read_text(encoding='utf-8'))
            if config.get('mode') == 'instance':
                return InstanceAgentClient(os.environ['PROJECT_WATCH_AGENT_CONFIG'])
            if config.get('desktop_marker'):
                from project_watch.studio.desktop import existing_url

                url = existing_url(Path(config['desktop_marker']))
                if not url:
                    raise AgentClientError('请先打开 ProjectWatch，再重新连接 Agent；未重试任何任务')
                # Verify persistent application identity without disclosing the token to a reused port.
                code, raw = _transport('GET', url.rstrip('/') + '/api/studio/agent/runtime', {}, None)
                if code != 200 or json.loads(raw).get('instance_id') != config['instance_id']:
                    raise AgentClientError('ProjectWatch instance changed; reconnect this project')
                config['url'] = url.rstrip('/')
            return AgentClient(config['url'], config['instance_id'], config['project_id'], config['token'])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AgentClientError('Local Agent connection file is missing or invalid; reconnect this project') from exc
    return AgentClient(os.environ.get("PROJECT_WATCH_AGENT_URL", ""),
                       os.environ.get("PROJECT_WATCH_AGENT_INSTANCE", ""),
                       os.environ.get("PROJECT_WATCH_AGENT_PROJECT", ""),
                       os.environ.get("PROJECT_WATCH_AGENT_TOKEN", ""))


def build_studio_mcp_server(client: AgentClient):
    try:
        from mcp.server import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError
        from mcp.types import ToolAnnotations
    except ImportError as exc:
        raise RuntimeError('Install the optional "mcp" extra for the Studio bridge') from exc

    server = MCPServer("ProjectWatch Studio", instructions=(
        "Bound to one local Studio instance. If available, use authorized_projects and select_project first. "
        "Project access requires owner approval in ProjectWatch. Read configuration version before writing. "
        "Status changes are saved, not searches or completed collection. No arbitrary HTTP or SQL tools."
    ))

    def invoke(function, *args):
        try:
            return function(*args)
        except AgentClientError as exc:
            raise ToolError(str(exc)) from exc

    from threading import Lock

    coverage_state = {}
    coverage_lock = Lock()

    def review_state():
        pid = client.selected if isinstance(client, InstanceAgentClient) else client.project_id
        return coverage_state.setdefault(pid, {'active': 0, 'unknown': False, 'receipts': set(), 'supplement': False})

    def invoke_write(function, *args):
        with coverage_lock:
            state = review_state()
            state['active'] += 1
        try:
            result = function(*args)
            with coverage_lock:
                if result.get('operation_status') == 'unknown':
                    state['unknown'] = True
                elif result.get('saved') is True and result.get('operation_id'):
                    state['receipts'].add(result['operation_id'])
            return result
        except AgentClientError as exc:
            if exc.http_status in (400, 401, 403, 404, 409, 413, 422):
                return {'saved': False, 'operation_status': 'rejected', 'http_status': exc.http_status,
                        'message': str(exc)}
            with coverage_lock:
                state['unknown'] = True
            raise ToolError(str(exc)) from exc
        finally:
            with coverage_lock:
                state['active'] -= 1

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def studio_runtime() -> dict[str, object]:
        """Read this instance's implemented capabilities. No network search."""
        return invoke(client.runtime)

    if isinstance(client, InstanceAgentClient):
        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def authorized_projects() -> dict[str, object]:
            """List only owner-approved, still-valid project grants. No global project discovery."""
            return invoke(client.authorized_projects)

        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def select_project(project_id: str) -> dict[str, object]:
            """Select an already authorized project for subsequent tools; grants no new permissions."""
            return invoke(client.select_project, project_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitor_health() -> dict[str, object]:
        """Read saved source coverage and bounded task states; no retry or raw provider errors."""
        return invoke(client.health)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def material_package() -> dict[str, object]:
        """Read bounded facts/identities/relations/evidence metadata in one snapshot. No raw files, bodies or AI briefs."""
        return invoke(client.material_package)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def project_overview() -> dict[str, object]:
        """Read stable project identity and current configuration version."""
        return invoke(client.project)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitoring_scope() -> dict[str, object]:
        """Read permitted monitoring questions, queries and current project/scope versions. No web search."""
        return invoke(client.monitoring_scope)

    @server.tool()
    def update_monitoring_scope(change: ScopeWrite) -> dict[str, object]:
        """Save one explicit scope addition/replacement with version checks and idempotency.

        Read monitoring_scope first for expected_version (= config_version) and expected_scope_version.
        Omit watch_id to add; include it to replace that item. Set status retired to stop tracking.
        Only public items are created. Do not put private BP content in a public scope item.
        No search, provider call or job is started; receipt is a saved change, not completed research.
        """
        return invoke_write(client.update_scope, change.model_dump(mode='json'))

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def search_project(query: str = "") -> dict[str, object]:
        """Search only the granted project, not other local projects."""
        return invoke(client.search, query)

    @server.tool()
    def set_monitoring_status(status: str, expected_version: int, idempotency_key: str) -> dict[str, object]:
        """Persist active/paused. Does not cancel in-flight jobs or run collection."""
        return invoke(client.change_status, status, expected_version, idempotency_key)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def operation_receipt(operation_id: str) -> dict[str, object]:
        """Read saved-operation receipt separately from background work."""
        return invoke(client.receipt, operation_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def evidence_versions(limit: int = 20, cursor: str | None = None) -> dict[str, object]:
        """List immutable version metadata in a snapshot; internal material requires explicit grant scope."""
        return invoke(client.evidence, limit, cursor)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def evidence_part(version_id: str, part_index: int) -> dict[str, object]:
        """Read one exact stored fragment, preserving its original locator and scope."""
        return invoke(client.evidence_part, version_id, part_index)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def resolve_excerpt(version_id: str, part_index: int, start: int, end: int, quote_text: str) -> dict[str, object]:
        """Validate a verbatim quote against immutable version offsets; paraphrases are rejected."""
        return invoke(client.resolve_excerpt, version_id, part_index, start, end, quote_text)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitor_objects(limit: int = 20, after: str = "") -> dict[str, object]:
        """List permitted company/product/person identities; similar names are not merged."""
        return invoke(client.objects, limit, after)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitor_object(object_id: str) -> dict[str, object]:
        """Read identity version, aliases, provenance and scope."""
        return invoke(client.object_detail, object_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def object_facts(object_id: str) -> dict[str, object]:
        """Read source assertions scoped to this exact subject, not aggregated to its parent."""
        return invoke(client.object_facts, object_id)

    @server.tool()
    def maintain_object(object_record: dict[str, object], expected_project_version: int, idempotency_key: str,
                        object_id: str | None = None, expected_object_version: int | None = None) -> dict[str, object]:
        """Persist an explicit user identity correction. New identity is user-specified, not regulatory-verified.

        Read versions first. Internal data needs explicit internal grant. No collection is run by this write.
        """
        return invoke(client.maintain_object, object_record, expected_project_version, idempotency_key,
                      object_id, expected_object_version)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitor_changes(after: int = 0, limit: int = 20, through: int | None = None) -> dict[str, object]:
        """Read saved evidence lifecycle changes without refreshing sources. Carry snapshot_through while paging.

        A source-read failure is coverage loss, not company deterioration or business withdrawal.
        """
        return invoke(client.changes, after, limit, through)

    @server.tool()
    def submit_text_source(filename: str, text: str, expected_version: int, idempotency_key: str) -> dict[str, object]:
        """Save a bounded TXT document for local parsing. Internal write grant required.

        This does NOT authorize model disclosure; owner authorization for the current provider is separate.
        Read operation receipt and source_status; queued parsing is not completed analysis.
        """
        return invoke(client.submit_text, filename, text, expected_version, idempotency_key)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def source_status(source_id: str) -> dict[str, object]:
        """Read actual parser state and current model permission. No provider call."""
        return invoke(client.source_status, source_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitor_relationships(limit: int = 20, after: str = "") -> dict[str, object]:
        """Read scoped candidates/user-selected relations and explicit exclusions. Not investment judgements."""
        return invoke(client.relationships, limit, after)

    @server.tool()
    def correct_relationships(changes: list[dict[str, object]], expected_version: int, idempotency_key: str) -> dict[str, object]:
        """Atomically include/exclude/reset scoped company/product relationships. Read stable object IDs first.

        User-selected is not evidence-verified. Exclusion survives research and aliases; reset preserves history.
        Does not start paid research or silently refresh sources.
        """
        return invoke(client.correct_relationships, changes, expected_version, idempotency_key)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitor_observations(limit: int = 50, after: str = '') -> dict[str, object]:
        """Read saved scoped commercial roles/policy conditions, never implied sales or legal/investment conclusions."""
        return invoke(client.observations, limit, after)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitor_event_states() -> dict[str, object]:
        """Read saved attributed event stages, dated changes and uncertainty; no paid calls or assumed stage order."""
        return invoke(client.event_states)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitor_milestones() -> dict[str, object]:
        """Read saved original/adjusted/actual/delay source assertions and history, not cash-gap estimates."""
        return invoke(client.milestones)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitor_concerns() -> dict[str, object]:
        """Read cited neutral changes and human feedback; source failures are not business decline."""
        return invoke(client.concerns)

    @server.tool()
    def maintain_concern(concern_id: str, status: str, reason: str, expected_version: int, idempotency_key: str) -> dict[str, object]:
        """Save explicit human concern feedback (open/resolved/dismissed) with CAS/idempotency, no paid calls."""
        return invoke(client.concern_feedback, concern_id, status, reason, expected_version, idempotency_key)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def tracked_questions() -> dict[str, object]:
        """Read permitted tracked questions, source references and separate human/system/Agent histories."""
        return invoke(client.questions)

    @server.tool()
    def submit_monitoring_results(results: MonitoringResults) -> dict[str, object]:
        """Publish an attributed, cited news/company/brief/deep bundle. No provider calls.

        Read project_overview for expected_version; use a stable idempotency_key.
        The /results OpenAPI contract defines sources, news, company, brief and deep.
        Internal sources need allow_internal and an existing document locator.
        Never submit vendor records as public news. Human notes remain untouched.
        """
        return invoke_write(client.submit_results, results.model_dump(mode='json'))

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitoring_round_context() -> dict[str, object]:
        """Read config and scope versions, active queries and recent event identities in one compact call."""
        return invoke(client.round_context)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def review_monitoring_coverage(operation_ids: list[str]) -> dict[str, object]:
        """Check saved public background for the first monitoring round in this session.

        Pass operation_id values from confirmed writes in this round. If a write result is unknown, stop
        instead of omitting it. If coverage is partial and supplement_allowed, search just the missing
        directions once in this session, save new excerpts, then check coverage again. Report any gaps.
        This tool does not send any provider request and is not used on routine incremental updates.
        """
        with coverage_lock:
            state = review_state()
            if state['active'] or state['unknown'] or not set(operation_ids) <= state['receipts']:
                return {'status': 'unknown', 'missing': [], 'supplement_allowed': False}
        result = invoke(client.review_coverage, operation_ids)
        with coverage_lock:
            result['supplement_allowed'] = bool(result['supplement_allowed'] and not
                                                 (state['active'] or state['unknown'] or state['supplement']))
            if result['supplement_allowed']:
                state['supplement'] = True
        return result

    @server.tool()
    def submit_monitoring_batch(results: dict[str, object]) -> dict[str, object]:
        """Write cited public outputs in independent batches. Returns saved and compact rejected field paths.

        Envelope: expected_version (integer), idempotency_key (stable string), producer (string), sources (list).
        Source example: {id:"S1",kind:"public",title:"公告",url:"https://...",published_at:"YYYY-MM-DD",read_scope:"partial",text:"原文"}.
        A fact is {text:"一句话",refs:["S1"]}. A news row is {key:"stable",title:"标题",summary:"事实",impact:"意义",
        category:"company",importance:"major",event_at:"YYYY-MM-DD",refs:["S1"]}; chain is a supported category.
        Write news first, then optional company, brief, deep, pages and relations, with only the sources each batch uses.
        brief={headline:"结论",summary:{text:"结论和意义",refs:["S1"]}}; process goes in research_notes (string).
        pages={external:{sentences:[{text:"进展与意义",refs:["S1"]}],details:[]}}.
        relations=[{target:"对象名",role:"customer",basis:{text:"带出处的关系依据",refs:["S1"]}}].
        background=[{direction:"technology",refs:["S1"]}] saves original public excerpts as background, without creating news.
        Directions: company, technology, competitor, chain, industry, policy. Use partial/full excerpts, never search summaries.
        In an interactive Agent's first round, call review_monitoring_coverage after these independently saved batches.
        Background from older, attributed sources should remain separate from news.
        deep uses the same positions and cited-claim contract as submit_monitoring_results. Keep a known receipt;
        submit only rejected entries with a new stable batch key after a confirmed partial save. Never repeat unknown writes.
        """
        return invoke_write(client.submit_batch, results)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def monitoring_result_history() -> dict[str, object]:
        """List permitted external Agent batch metadata. No internal content export or I/O."""
        return invoke(client.result_history)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def current_monitoring_result() -> dict[str, object]:
        """Read the latest permitted Agent report and its source catalog to continue/revise a conversation."""
        return invoke(client.current_result)

    @server.tool()
    def write_question_assessment(watch_id: str, status: str, note: str, idempotency_key: str,
                                  event_ids: list[str] | None = None, material_ids: list[str] | None = None) -> dict[str, object]:
        """Append an Agent judgement shown on the project page. Never overwrite the person's judgement.

        Read tracked_questions first; use its status codes and permitted evidence IDs. This does not run a model.
        """
        return invoke(client.assess_question, watch_id, status, note, idempotency_key, event_ids, material_ids)

    return server


def main() -> None:
    build_studio_mcp_server(client_from_env()).run(transport="stdio")


if __name__ == "__main__":
    main()
