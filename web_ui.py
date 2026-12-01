from __future__ import annotations

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
from threading import RLock
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from config import load_config, load_dotenv_file

ROOT = Path(__file__).resolve().parent
MASK = '********'
BACKENDS = ['nisq_5q_linear', 'nisq_7q_heavy_hex', 'nisq_27q_falcon', 'generic_5q', 'generic_7q']
CONSTRAINTS = ['examples/constraint_demo_q0.json', 'benchmarks/nisq_drift_constraint.json']
ENDPOINTS = {
    'openai': 'https://api.openai.com/v1',
    'nebius': 'https://api.studio.nebius.com/v1',
    'nscale': 'https://inference.api.nscale.com/v1',
    'huggingface': 'https://router.huggingface.co/v1',
    'openrouter': 'https://openrouter.ai/api/v1',
    'ollama': 'http://localhost:11434/v1',
}
CONFIG_LOCK = RLock()


def workspace_path(path):
    path = Path(path)
    resolved = (path if path.is_absolute() else ROOT / path).resolve()
    if not resolved.is_relative_to(ROOT):
        raise ValueError('Invalid workspace path')
    return resolved


def kernel_names():
    return sorted(path.name for path in (ROOT / 'kernels').iterdir()
                  if path.is_dir() and (path / 'qasm_circuit').is_dir())


def settings(env_path):
    with CONFIG_LOCK:
        load_dotenv_file(env_path, override=True)
        return load_config(env_path)


def public_config(config):
    return dict(provider=config.llm_provider, model=config.llm_model,
                api_key_set=bool(config.llm_api_key), api_key_masked=MASK if config.llm_api_key else '',
                kernels=kernel_names(), backends=BACKENDS, constraints=CONSTRAINTS)


def validate_model(value):
    if not isinstance(value, str) or not value.strip() or any(
            unicodedata.category(char) in ('Cc', 'Zl', 'Zp') for char in value):
        raise ValueError('Invalid model')
    return value.strip()


def save_config(env_path, data):
    updates = {}
    for field, name in [('provider', 'QAGENT_PROVIDER'), ('model', 'QAGENT_MODEL'), ('base_url', 'QAGENT_BASE_URL'),
                        ('api_key', 'QAGENT_API_KEY')]:
        if field not in data:
            continue
        value = data[field]
        if field == 'model':
            value = validate_model(value)
        if not isinstance(value, str) or any(char in value for char in '\r\n\x00'):
            raise ValueError('Invalid configuration')
        value = value.strip()
        if field == 'api_key' and (not value or value == MASK or set(value) <= {'*', '•', '●'}):
            continue
        if field == 'provider' and not value:
            raise ValueError('Provider required')
        if field == 'base_url' and value:
            endpoint = urlsplit(value)
            if endpoint.scheme not in ('http', 'https') or not endpoint.hostname or endpoint.username or endpoint.password:
                raise ValueError('Invalid Base URL')
        updates[name] = value
    with CONFIG_LOCK:
        if updates:
            lines = env_path.read_text(encoding='utf-8').splitlines(keepends=True) if env_path.exists() else []
            output, written = [], set()
            for line in lines:
                match = re.match(r'\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=', line)
                name = match.group(1) if match else None
                if name in updates:
                    if name not in written:
                        output.append(name + '=' + json.dumps(updates[name], ensure_ascii=False) + '\n')
                        written.add(name)
                else:
                    output.append(line)
            if output and not output[-1].endswith(('\n', '\r')):
                output[-1] += '\n'
            output.extend(name + '=' + json.dumps(value, ensure_ascii=False) + '\n'
                          for name, value in updates.items() if name not in written)
            env_path.parent.mkdir(parents=True, exist_ok=True)
            env_path.write_text(''.join(output), encoding='utf-8')
            os.environ.update(updates)
        return settings(env_path)


def test_connection(config):
    endpoint = config.llm_base_url or ENDPOINTS.get(config.llm_provider)
    if not endpoint:
        return dict(connected=False, status=None, error='Unknown provider')
    headers = {'Accept': 'application/json'}
    if config.llm_api_key:
        headers['Authorization'] = 'Bearer ' + config.llm_api_key
    try:
        request = Request(endpoint.rstrip('/') + '/models', headers=headers)
        with urlopen(request, timeout=5) as response:
            status = response.status
        return dict(connected=200 <= status < 300, status=status,
                    error=None if 200 <= status < 300 else 'Connection failed')
    except HTTPError as exc:
        return dict(connected=False, status=exc.code, error='HTTP ' + str(exc.code))
    except (URLError, OSError, ValueError):
        return dict(connected=False, status=None, error='Connection failed')


def boolean(data, key, default=True):
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ValueError('Invalid ' + key)
    return value


def hardware_options(data):
    backend = data.get('backend', BACKENDS[0])
    level = data.get('opt_level', 2)
    if backend not in BACKENDS or type(level) is not int or level not in range(4):
        raise ValueError('Invalid hardware settings')
    error = data.get('max_readout_error')
    if error == '':
        error = None
    if error is not None:
        if isinstance(error, bool):
            raise ValueError('Invalid readout error')
        error = float(error)
        if not math.isfinite(error) or not 0 <= error <= 1:
            raise ValueError('Invalid readout error')
    constraint = data.get('constraint_file')
    if constraint in (None, '', 'None'):
        constraint = None
    elif constraint not in CONSTRAINTS:
        raise ValueError('Invalid constraint')
    return dict(backend_name=backend, optimization_level=level, max_readout_error=error,
                constraint_file=str(workspace_path(constraint)) if constraint else None)


def response_payload(plan=None, stitched=None, compiled=None, success=False, error=None):
    stitched = stitched or {}
    compiled = compiled or {}
    return dict(stitched_qasm=stitched.get('stitched_qasm', ''),
                compiled_qasm=compiled.get('transpiled_qasm', ''),
                plan=plan or {'nodes': [], 'edges': []},
                top_counts=stitched.get('verification', {}).get('top_counts', {}),
                success=bool(success), error=error)


def run_request(data, config):
    from Orchestrator import Orchestrator

    config = replace(config, llm_model=validate_model(data.get('model', config.llm_model)))
    request = data.get('request')
    if not isinstance(request, str) or not request.strip():
        raise ValueError('Request required')
    options = hardware_options(data)
    stitch = boolean(data, 'stitch')
    compile_enabled = boolean(data, 'compile')
    if compile_enabled and not stitch:
        raise ValueError('Stitch required')
    if not compile_enabled:
        options['backend_name'] = None
    payload = Orchestrator(config=config).run(request.strip(), stitch=stitch,
                                             reuse_qubits=boolean(data, 'reuse_qubits'), **options)
    stitched, compiled = payload.get('stitched') or {}, payload.get('hardware') or {}
    failures = [item for item in payload.get('results', {}).values() if not item.get('success')]
    for item in (payload.get('calibration'), stitched if stitch else None, compiled if compile_enabled else None):
        if item is not None and not item.get('success'):
            failures.append(item)
    error = next((item.get('error') or item.get('report') for item in failures
                  if item.get('error') or item.get('report')), None)
    return response_payload(payload.get('enriched_plan') or payload.get('plan'), stitched, compiled,
                            not failures, (error or 'Run failed') if failures else None)


def run_dag(data):
    from hardware import compile_and_evaluate
    from stitcher import stitch_workflow

    options = hardware_options(data)
    nodes, edges = data.get('nodes'), data.get('edges', [])
    if not isinstance(nodes, list) or not nodes or len(nodes) > 32 or not isinstance(edges, list):
        raise ValueError('Invalid DAG')
    plan, results, ids = {'nodes': [], 'edges': []}, {}, set()
    names = kernel_names()
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError('Invalid node')
        nid, name, qubits = node.get('id'), node.get('name'), node.get('qubits')
        if not isinstance(nid, str) or not nid.strip() or len(nid) > 80 or nid in ids:
            raise ValueError('Invalid node ID')
        if name not in names or type(qubits) is not int or qubits not in range(2, 5):
            raise ValueError('Invalid kernel')
        path = workspace_path(ROOT / 'kernels' / name / 'qasm_circuit' / f'{name}_n{qubits}.qasm')
        if not path.is_file() and name == 'qft' and qubits == 2:
            path = workspace_path('benchmarks/qasm/qft_n2.qasm')
        if not path.is_file():
            raise ValueError('QASM unavailable')
        ids.add(nid)
        plan['nodes'].append(dict(id=nid, name=name, qubits=qubits, logical_parameter=qubits))
        results[nid] = {'qasm': path.read_text(encoding='utf-8'), 'success': True}
    seen = set()
    for edge in edges:
        if not isinstance(edge, dict):
            raise ValueError('Invalid edge')
        source, target, mode = edge.get('source'), edge.get('target'), edge.get('transfer_mode', 'quantum')
        if not isinstance(source, str) or not isinstance(target, str) or source not in ids or target not in ids or source == target:
            raise ValueError('Invalid edge endpoints')
        if mode not in ('quantum', 'classical') or (source, target) in seen:
            raise ValueError('Invalid edge transfer')
        seen.add((source, target))
        plan['edges'].append(dict(source=source, target=target, transfer_mode=mode))
    stitched = stitch_workflow(plan, results, reuse_qubits=boolean(data, 'reuse_qubits'))
    if not stitched.success:
        return response_payload(plan, vars(stitched), error=stitched.error)
    compiled = compile_and_evaluate(stitched.stitched_qasm, **options)
    return response_payload(plan, vars(stitched), vars(compiled), compiled.success, compiled.error)


def create_server(host='127.0.0.1', port=8765, env_path='.env'):
    env_path = workspace_path(env_path)
    if env_path == ROOT or env_path.relative_to(ROOT).parts[0] in ('kernels', 'history_version'):
        raise ValueError('Invalid configuration path')

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def send_body(self, body, content_type, status=200):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self'; script-src 'self'; object-src 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, payload, status=200):
            secret = os.environ.get('QAGENT_API_KEY') or os.environ.get('OPENAI_API_KEY', '')

            def redact(value):
                if isinstance(value, str):
                    return value.replace(secret, MASK) if secret else value
                if isinstance(value, dict):
                    return {key: redact(item) for key, item in value.items()}
                if isinstance(value, list):
                    return [redact(item) for item in value]
                return value

            payload = redact(payload)
            if status == 500 and isinstance(payload.get('error'), str):
                payload['error'] = ' '.join(payload['error'].split())[:160]
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            self.send_body(body.encode('utf-8'), 'application/json; charset=utf-8', status)

        def do_GET(self):
            path = urlsplit(self.path).path
            try:
                if path == '/api/config':
                    self.send_json(public_config(settings(env_path)))
                    return
                files = {'/': ('index.html', 'text/html'), '/styles.css': ('styles.css', 'text/css'),
                         '/app.js': ('app.js', 'text/javascript')}
                if path not in files:
                    self.send_json({'error': 'Not found'}, 404)
                    return
                filename, mime = files[path]
                self.send_body(workspace_path(ROOT / 'ui' / filename).read_bytes(), mime + '; charset=utf-8')
            except (OSError, ValueError):
                self.send_body(b'{"error":"Unavailable"}', 'application/json', 500)

        def do_POST(self):
            try:
                origin = self.headers.get('Origin')
                if origin and origin != 'http://' + self.headers.get('Host', ''):
                    self.send_json({'error': 'Invalid origin'}, 403)
                    return
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 1048576:
                    raise ValueError('Invalid request size')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                path = urlsplit(self.path).path
                if path == '/api/config':
                    payload = public_config(save_config(env_path, data))
                elif path == '/api/llm/test':
                    payload = test_connection(save_config(env_path, data))
                elif path == '/api/run':
                    payload = run_request(data, settings(env_path))
                elif path == '/api/dag/run':
                    payload = run_dag(data)
                else:
                    self.send_json({'error': 'Not found'}, 404)
                    return
                self.send_json(payload)
            except (ValueError, TypeError, KeyError, UnicodeError) as exc:
                self.send_json(response_payload(error=str(exc)), 400)
            except Exception as exc:
                self.send_json(response_payload(error=f'{type(exc).__name__}: {exc}'), 500)

    return ThreadingHTTPServer((host, port), Handler)
