from __future__ import annotations

import ast
import contextlib
from http.client import HTTPConnection
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from threading import Thread
import tokenize
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import cli
from config import load_config
import web_ui

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROMPT = 'Prepare a 3-qubit GHZ state, apply a 3-qubit permutation, then run a 3-qubit QFT.'


class WebUITests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(folder.cleanup)
        self.env_path = Path(folder.name) / '.env'
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.server = web_ui.create_server(port=0, env_path=self.env_path)
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, data=None, headers=None):
        connection = HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=60)
        try:
            connection.request(method, path, body=json.dumps(data) if data is not None else None,
                               headers=headers or {'Content-Type': 'application/json'})
            response = connection.getresponse()
            body = response.read().decode('utf-8')
            return response.status, body
        finally:
            connection.close()

    def post(self, path, data):
        status, body = self.request('POST', path, data)
        return status, json.loads(body)

    def test_static_files_and_no_comments(self):
        for path, marker in [('/', '<!doctype html>'), ('/styles.css', 'border-radius: 0'),
                             ('/app.js', 'renderDag')]:
            with self.subTest(path=path):
                status, body = self.request('GET', path)
                self.assertEqual(status, 200)
                self.assertIn(marker, body)
                self.assertNotIn('<!--', body)
                self.assertNotIn('/*', body)
                self.assertNotRegex(body, r'(^|\s)//')
        for path in ('/.env', '/../config.py', '/kernels/ghz/qasm_circuit/ghz_n3.qasm', '/%2e%2e/.env'):
            self.assertEqual(self.request('GET', path)[0], 404)

    def test_config_masks_secrets_and_preserves_unrelated_lines(self):
        self.env_path.write_text('UNRELATED=kept\n\nexport QAGENT_API_KEY="raw-secret-123"\nQAGENT_PROVIDER=old\n', encoding='utf-8')
        os.environ['QAGENT_API_KEY'] = 'stale-secret'
        status, body = self.request('GET', '/api/config')
        self.assertEqual(status, 200)
        self.assertNotIn('raw-secret-123', body)
        self.assertNotIn('stale-secret', body)
        config = json.loads(body)
        self.assertTrue(config['api_key_set'])
        self.assertEqual(config['api_key_masked'], web_ui.MASK)
        self.assertEqual(config['kernels'], sorted(config['kernels']))
        self.assertIn('ghz', config['kernels'])
        self.assertEqual(config['backends'], web_ui.BACKENDS)
        self.assertEqual(config['constraints'], web_ui.CONSTRAINTS)
        status, config = self.post('/api/config', {'provider': 'custom', 'base_url': 'http://localhost:1234/v1', 'api_key': 'new-secret'})
        self.assertEqual(status, 200)
        self.assertNotIn('new-secret', json.dumps(config))
        content = self.env_path.read_text()
        self.assertIn('UNRELATED=kept\n\n', content)
        self.assertEqual(content.count('QAGENT_API_KEY='), 1)
        self.assertEqual(load_config(self.env_path).llm_api_key, 'new-secret')
        self.assertEqual(os.environ['QAGENT_PROVIDER'], 'custom')
        self.assertEqual(os.environ['QAGENT_BASE_URL'], 'http://localhost:1234/v1')
        self.assertEqual(os.environ['QAGENT_API_KEY'], 'new-secret')
        for placeholder in ('', web_ui.MASK, '••••••••'):
            self.assertEqual(self.post('/api/config', {'api_key': placeholder})[0], 200)
            self.assertEqual(load_config(self.env_path).llm_api_key, 'new-secret')

    def test_config_creates_file_and_rejects_invalid_values(self):
        status, config = self.post('/api/config', {'provider': 'ollama', 'base_url': '', 'api_key': ''})
        self.assertEqual(status, 200)
        self.assertFalse(config['api_key_set'])
        self.assertTrue(self.env_path.is_file())
        for data in ({'api_key': 'key\nINJECTED=yes'}, {'provider': None}, {'base_url': 'file:///etc/passwd'}):
            self.assertEqual(self.post('/api/config', data)[0], 400)
        self.assertNotIn('INJECTED', self.env_path.read_text())

    def test_model_config_defaults_environment_and_persistence(self):
        self.assertEqual(json.loads(self.request('GET', '/api/config')[1])['model'], 'gpt-4o')
        os.environ['QAGENT_MODEL'] = 'environment-model'
        self.assertEqual(json.loads(self.request('GET', '/api/config')[1])['model'], 'environment-model')
        base_url = 'export QAGENT_BASE_URL = "http://localhost:1234/v1/"\n'
        self.env_path.write_text(base_url + 'export QAGENT_MODEL=old\nQAGENT_MODEL=duplicate\nUNRELATED=kept\n')
        for model in ('google/gemini-4-neon', 'Qwen/Qwen3-Coder-30B-A3B-Instruct', 'gpt-4o'):
            with self.subTest(model=model):
                status, config = self.post('/api/config', {'provider': 'custom', 'model': ' ' + model + ' ', 'api_key': 'model-secret'})
                self.assertEqual(status, 200)
                self.assertEqual(config['model'], model)
                self.assertEqual(config['provider'], 'custom')
                self.assertTrue(config['api_key_set'])
                self.assertEqual(config['api_key_masked'], web_ui.MASK)
                content = self.env_path.read_text()
                self.assertIn(base_url, content)
                self.assertIn('UNRELATED=kept\n', content)
                self.assertEqual(content.count('QAGENT_MODEL='), 1)
                self.assertEqual(os.environ['QAGENT_MODEL'], model)
                self.assertEqual(os.environ['QAGENT_PROVIDER'], 'custom')
                self.assertEqual(os.environ['QAGENT_API_KEY'], 'model-secret')
                del os.environ['QAGENT_MODEL']
                self.assertEqual(load_config(self.env_path).llm_model, model)
                self.assertEqual(json.loads(self.request('GET', '/api/config')[1])['model'], model)
        self.post('/api/config', {'provider': 'openai'})
        self.assertEqual(os.environ['QAGENT_MODEL'], 'gpt-4o')

    def test_invalid_models_do_not_save_connect_or_run(self):
        self.post('/api/config', {'model': 'gpt-4o'})
        original = self.env_path.read_bytes()
        invalid = [None, False, 42, [], {}, '', '   ', 'model\u2028name', 'model\u2029name']
        invalid.extend('model' + chr(code) + 'name' for code in list(range(32)) + list(range(127, 160)))
        with patch('web_ui.urlopen') as opener, patch('Orchestrator.Orchestrator') as factory:
            for path in ('/api/config', '/api/llm/test', '/api/run'):
                for model in invalid:
                    with self.subTest(path=path, model=model):
                        status, result = self.post(path, {'model': model, 'provider': 'changed', 'request': DEFAULT_PROMPT})
                        self.assertEqual(status, 400)
                        self.assertEqual(result['error'], 'Invalid model')
                        self.assertEqual(self.env_path.read_bytes(), original)
                        self.assertEqual(os.environ['QAGENT_MODEL'], 'gpt-4o')
                        self.assertNotIn('QAGENT_PROVIDER', os.environ)
            opener.assert_not_called()
            factory.assert_not_called()

    def test_llm_connectivity_saves_first(self):
        response = Mock(status=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)

        def check(request, timeout):
            self.assertEqual(request.full_url, 'http://localhost:1234/v1/models')
            self.assertEqual(request.get_header('Authorization'), 'Bearer connection-secret')
            self.assertEqual(timeout, 5)
            self.assertIn('connection-secret', self.env_path.read_text())
            self.assertEqual(load_config(self.env_path).llm_model, 'google/gemini-4-neon')
            self.assertEqual(os.environ['QAGENT_MODEL'], 'google/gemini-4-neon')
            return response

        base_url = 'QAGENT_BASE_URL="http://localhost:1234/v1/"\n'
        self.env_path.write_text(base_url)
        with patch('web_ui.urlopen', side_effect=check):
            status, result = self.post('/api/llm/test', {'provider': 'custom', 'model': 'google/gemini-4-neon', 'api_key': 'connection-secret'})
        self.assertEqual(status, 200)
        self.assertEqual(result, {'connected': True, 'status': 200, 'error': None})
        self.assertIn(base_url, self.env_path.read_text())
        self.assertEqual(json.loads(self.request('GET', '/api/config')[1])['model'], 'google/gemini-4-neon')

    def test_llm_http_and_network_failures(self):
        for error, expected in [(HTTPError('http://localhost', 401, 'secret-http', {}, None), 401),
                                (URLError('secret-network'), None), (TimeoutError('secret-timeout'), None)]:
            with self.subTest(error=type(error).__name__), patch('web_ui.urlopen', side_effect=error):
                status, result = self.post('/api/llm/test', {'provider': 'openai', 'api_key': 'secret'})
                self.assertEqual(status, 200)
                self.assertFalse(result['connected'])
                self.assertEqual(result['status'], expected)
                self.assertNotIn('secret', json.dumps(result))
        response = Mock(status=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch('web_ui.urlopen', return_value=response) as opener:
            self.post('/api/llm/test', {'provider': 'ollama', 'base_url': ''})
            self.assertEqual(opener.call_args.args[0].full_url, 'http://localhost:11434/v1/models')

    def dag(self):
        return {'nodes': [{'id': 'a', 'name': 'ghz', 'qubits': 3}, {'id': 'b', 'name': 'permutation', 'qubits': 3}],
                'edges': [{'source': 'a', 'target': 'b', 'transfer_mode': 'quantum'}],
                'backend': 'nisq_5q_linear', 'opt_level': 2, 'reuse_qubits': True,
                'max_readout_error': None, 'constraint_file': None}

    def test_real_offline_two_kernel_dag(self):
        with patch('web_ui.urlopen', side_effect=AssertionError('Offline')):
            status, result = self.post('/api/dag/run', self.dag())
        self.assertEqual(status, 200)
        self.assertTrue(result['success'], result['error'])
        self.assertIsNone(result['error'])
        self.assertIn('OPENQASM', result['stitched_qasm'])
        self.assertIn('OPENQASM', result['compiled_qasm'])
        self.assertTrue(result['top_counts'])
        self.assertEqual(sum(result['top_counts'].values()), 512)
        self.assertEqual([node['name'] for node in result['plan']['nodes']], ['ghz', 'permutation'])
        self.assertEqual(result['plan']['edges'], self.dag()['edges'])

    def test_qft_fallback_and_classical_dag(self):
        for data in ({'nodes': [{'id': 'q', 'name': 'qft', 'qubits': 2}], 'edges': []}, self.dag()):
            if data['edges']:
                data['edges'][0]['transfer_mode'] = 'classical'
            status, result = self.post('/api/dag/run', data)
            self.assertEqual(status, 200)
            self.assertTrue(result['success'], result['error'])
            self.assertTrue(result['top_counts'])
            self.assertTrue(result['compiled_qasm'])

    def test_invalid_dag_and_hardware(self):
        for override in ({'nodes': []}, {'nodes': [{'id': 'a', 'name': '../ghz', 'qubits': 3}]},
                         {'nodes': [{'id': 'a', 'name': 'ghz', 'qubits': 8}]},
                         {'backend': 'missing'}, {'opt_level': 8}, {'max_readout_error': 1.1},
                         {'constraint_file': '../secret'}, {'reuse_qubits': 'false'},
                         {'edges': [{'source': 'a', 'target': 'missing'}]}):
            with self.subTest(override=override):
                status, result = self.post('/api/dag/run', {**self.dag(), **override})
                self.assertEqual(status, 400)
                self.assertFalse(result['success'])
        data = self.dag()
        data['edges'].append({'source': 'b', 'target': 'a', 'transfer_mode': 'quantum'})
        status, result = self.post('/api/dag/run', data)
        self.assertEqual(status, 200)
        self.assertFalse(result['success'])
        self.assertIn('cycle', result['error'])

    def test_run_with_mocked_orchestrator(self):
        plan = self.dag()
        payload = {'enriched_plan': {'nodes': plan['nodes'], 'edges': plan['edges']},
                   'results': {'a': {'success': True}},
                   'stitched': {'success': True, 'stitched_qasm': 'OPENQASM 3.0;', 'verification': {'top_counts': {'000': 512}}},
                   'hardware': {'success': True, 'transpiled_qasm': 'OPENQASM 3.0; compiled'}}
        with patch('Orchestrator.Orchestrator') as factory:
            factory.return_value.run.return_value = payload
            status, result = self.post('/api/run', {'request': 'GHZ then permutation', 'stitch': True, 'compile': True,
                                                   'opt_level': 3, 'reuse_qubits': False, 'max_readout_error': 0.04,
                                                   'constraint_file': web_ui.CONSTRAINTS[0]})
            self.assertEqual(status, 200)
            self.assertTrue(result['success'])
            self.assertEqual(result['top_counts'], {'000': 512})
            self.assertEqual(result['compiled_qasm'], payload['hardware']['transpiled_qasm'])
            self.assertEqual(result['plan'], payload['enriched_plan'])
            factory.return_value.run.assert_called_once_with('GHZ then permutation', stitch=True, reuse_qubits=False,
                backend_name='nisq_5q_linear', optimization_level=3, max_readout_error=0.04,
                constraint_file=str(ROOT / web_ui.CONSTRAINTS[0]))
            self.assertEqual(factory.call_args.kwargs['config'].llm_provider, 'openai')

    def test_run_toggles_failures_and_secret_redaction(self):
        self.post('/api/config', {'api_key': 'run-private-secret'})
        with patch('Orchestrator.Orchestrator') as factory:
            factory.return_value.run.return_value = {'results': {'a': {'success': True}}, 'plan': {'nodes': [], 'edges': []}}
            status, result = self.post('/api/run', {'request': 'GHZ', 'stitch': False, 'compile': False})
            self.assertEqual(status, 200)
            self.assertTrue(result['success'])
            self.assertIsNone(factory.return_value.run.call_args.kwargs['backend_name'])
            self.assertFalse(factory.return_value.run.call_args.kwargs['stitch'])
            factory.return_value.run.return_value = {'results': {'a': {'success': False, 'report': 'run-private-secret'}}}
            status, result = self.post('/api/run', {'request': 'GHZ'})
            self.assertFalse(result['success'])
            self.assertNotIn('run-private-secret', json.dumps(result))
            factory.side_effect = RuntimeError('run-private-secret')
            status, result = self.post('/api/run', {'request': 'GHZ'})
            self.assertEqual(status, 500)
            self.assertFalse(result['success'])
            self.assertNotIn('run-private-secret', json.dumps(result))
        self.assertEqual(self.post('/api/run', {'request': ' '})[0], 400)

    def test_run_uses_configured_or_submitted_model(self):
        self.post('/api/config', {'model': 'google/gemini-4-neon'})
        with patch('Orchestrator.Orchestrator') as factory:
            factory.return_value.run.return_value = {'results': {'a': {'success': True}}}
            for submitted, expected in [({}, 'google/gemini-4-neon'),
                                        ({'model': 'Qwen/Qwen3-Coder-30B-A3B-Instruct'}, 'Qwen/Qwen3-Coder-30B-A3B-Instruct'),
                                        ({'model': ' gpt-4o '}, 'gpt-4o')]:
                with self.subTest(submitted=submitted):
                    status, result = self.post('/api/run', {'request': DEFAULT_PROMPT, 'stitch': False, 'compile': False, **submitted})
                    self.assertEqual(status, 200)
                    self.assertTrue(result['success'])
                    self.assertEqual(factory.call_args.kwargs['config'].llm_model, expected)
                    self.assertEqual(factory.return_value.run.call_args.args[0], DEFAULT_PROMPT)
        self.assertEqual(load_config(self.env_path).llm_model, 'google/gemini-4-neon')

    def test_unexpected_run_errors_are_concise_single_line_and_redacted(self):
        secret = 'run-private-secret'
        self.post('/api/config', {'api_key': secret})
        messages = ['HTTP 401\nInvalid model\t' + secret,
                    'x' * 135 + secret + '\n' + 'y' * 100,
                    'x' * 146 + secret + '\r\n' + 'y' * 100]
        for message in messages:
            with self.subTest(message=message), patch('Orchestrator.Orchestrator', side_effect=RuntimeError(message)):
                status, result = self.post('/api/run', {'request': 'GHZ'})
            self.assertEqual(status, 500)
            self.assertFalse(result['success'])
            expected = ' '.join(('RuntimeError: ' + message).replace(secret, web_ui.MASK).split())[:160]
            self.assertEqual(result['error'], expected)
            self.assertLessEqual(len(result['error']), 160)
            self.assertNotIn(secret, json.dumps(result))
            self.assertNotRegex(result['error'], r'[\r\n\t]')

    def test_api_input_and_origin_validation(self):
        self.assertEqual(self.post('/api/config', [1, 2])[0], 400)
        self.assertEqual(self.post('/api/missing', {})[0], 404)
        self.assertEqual(self.request('POST', '/api/config', {'provider': 'custom'},
                                      {'Origin': 'https://unrelated.example'})[0], 403)
        self.assertFalse(self.env_path.exists())


class UISourceTests(unittest.TestCase):
    def test_model_field_default_prompt_and_error_badges(self):
        class UIParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.elements = {}

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if 'id' in attrs:
                    self.elements[attrs['id']] = {'tag': tag, **attrs}

        html = (ROOT / 'ui/index.html').read_text()
        parser = UIParser()
        parser.feed(html)
        model = parser.elements['model']
        self.assertEqual(model['tag'], 'input')
        self.assertEqual(model['type'], 'text')
        self.assertEqual(model['placeholder'], 'google/gemini-4-neon')
        self.assertNotIn('list', model)
        self.assertNotIn('pattern', model)
        self.assertRegex(html, r'>Model<input id="model"')
        self.assertNotIn('base-url', parser.elements)
        self.assertNotIn('Base URL', html)
        request = parser.elements['request']
        self.assertEqual(request['tag'], 'textarea')
        self.assertEqual(request['placeholder'], DEFAULT_PROMPT)
        self.assertNotIn('required', request)
        self.assertRegex(html, r'<textarea[^>]*id="request"[^>]*></textarea>')
        self.assertRegex((ROOT / 'ui/styles.css').read_text(), r'textarea::placeholder\s*\{[^}]*color:\s*#8a9099;[^}]*opacity:\s*1;')
        node = shutil.which('node')
        if node is None:
            self.skipTest('Node.js required for UI interaction checks')
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
class Element {
  constructor(attrs = {}) {
    this.value = attrs.value || '';
    this.placeholder = attrs.placeholder || '';
    this.checked = Object.hasOwn(attrs, 'checked');
    this.hidden = Object.hasOwn(attrs, 'hidden');
    this.dataset = {tab: attrs['data-tab']};
    this.listeners = {};
    this.parentElement = {setAttribute() {}};
  }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  setAttribute() {}
  replaceChildren() {}
  append() {}
  focus() {}
}
const elements = Object.fromEntries(Object.entries(input.elements).map(([id, attrs]) => [id, new Element(attrs)]));
const requests = [];
let runResponse = null;
let runError = null;
const config = {provider: 'openai', model: 'gpt-4o', api_key_masked: '', kernels: ['ghz', 'permutation', 'qft']};
const context = {
  document: {
    getElementById: id => elements[id],
    querySelectorAll: () => Object.values(elements).filter(element => element.dataset.tab),
    createElementNS: () => new Element()
  },
  Option: function(text, value) { this.text = text; this.value = value; },
  fetch: async (path, options) => {
    const data = options.body ? JSON.parse(options.body) : null;
    requests.push({path, data});
    if (path === '/api/run' || path === '/api/dag/run') {
      if (runError) throw runError;
      if (runResponse) return {ok: runResponse.ok, json: async () => runResponse.payload};
    }
    const payload = path === '/api/run' ? {success: true, plan: {nodes: [], edges: []}} :
      path === '/api/llm/test' ? {connected: true} : config;
    return {ok: true, json: async () => payload};
  }
};
vm.runInNewContext(input.source, context);
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  await settle();
  assert.equal(elements.model.value, 'gpt-4o');
  const request = elements.request;
  assert.equal(request.value, '');
  assert.equal(request.placeholder, input.prompt);
  request.listeners.focus();
  assert.equal(request.placeholder, '');
  request.listeners.blur();
  assert.equal(request.placeholder, input.prompt);
  elements.model.value = 'Qwen/Qwen3-Coder-30B-A3B-Instruct';
  elements.model.listeners.input();
  assert.equal(elements['llm-status'].className, 'status-dot ');
  elements.model.listeners.change();
  await settle();
  assert.deepEqual(requests.at(-1), {path: '/api/config', data: {provider: 'openai', model: elements.model.value, api_key: ''}});
  await elements.test.listeners.click();
  assert.equal(requests.at(-1).path, '/api/llm/test');
  assert.equal(requests.at(-1).data.model, elements.model.value);
  assert.equal(elements['llm-status'].className, 'status-dot connected');
  for (const [value, expected] of [['', input.prompt], ['   ', input.prompt], ['My custom request', 'My custom request']]) {
    request.listeners.focus();
    request.value = value;
    request.listeners.blur();
    assert.equal(request.value, value);
    assert.equal(request.placeholder, value.trim() ? '' : input.prompt);
    let prevented = false;
    elements['run-form'].listeners.submit({preventDefault() { prevented = true; }});
    await settle();
    assert.equal(prevented, true);
    assert.equal(requests.at(-1).path, '/api/run');
    assert.equal(requests.at(-1).data.request, expected);
    assert.equal(requests.at(-1).data.model, elements.model.value);
    assert.equal(elements['run-error'].hidden, true);
  }
  request.value = '';
  request.listeners.blur();
  assert.equal(request.placeholder, input.prompt);
  request.listeners.focus();
  elements['run-form'].listeners.submit({preventDefault() {}});
  await settle();
  assert.equal(requests.at(-1).data.request, input.prompt);
  for (const [path, badge] of [['/api/run', 'run-error'], ['/api/dag/run', 'dag-error']]) {
    for (const [ok, error, expected] of [
      [true, 'No nodes planned', 'No nodes planned'],
      [false, 'HTTP 401: Invalid model', 'HTTP 401: Invalid model'],
      [true, '', 'Run failed'],
      [true, '  \n\t ', 'Run failed'],
      [true, 'Invalid\nmodel\tname', 'Invalid model name'],
      [true, 'x'.repeat(200), 'x'.repeat(120)],
      [true, '<img src=x onerror=alert(1)>', '<img src=x onerror=alert(1)>']
    ]) {
      runResponse = {ok, payload: {success: false, error}};
      await context.execute(path, {}, badge, false);
      assert.equal(elements[badge].textContent, expected);
      assert.equal(elements[badge].hidden, false);
      assert.equal(elements[badge].innerHTML, undefined);
      assert.equal(elements.run.disabled, false);
    }
    runResponse = null;
    for (const [error, expected] of [[new Error('Network unavailable'), 'Network unavailable'],
                                     [new Error(''), 'Run failed']]) {
      runError = error;
      await context.execute(path, {}, badge, false);
      assert.equal(elements[badge].textContent, expected);
      assert.equal(elements[badge].hidden, false);
    }
    runError = null;
    runResponse = {ok: true, payload: {success: true, plan: {nodes: [], edges: []}}};
    await context.execute(path, {}, badge, false);
    assert.equal(elements[badge].hidden, true);
  }
})().catch(error => { process.stderr.write(String(error.stack)); process.exitCode = 1; });
'''
        result = subprocess.run([node, '-e', script], input=json.dumps({
            'source': (ROOT / 'ui/app.js').read_text(), 'elements': parser.elements, 'prompt': DEFAULT_PROMPT
        }), text=True, capture_output=True, cwd=ROOT, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_python39_no_comments_or_docstrings(self):
        for filename in ('LLM.py', 'Orchestrator.py', 'GuidedAgent.py', 'ToolsAgent.py', 'web_ui.py',
                         'cli.py', 'tests/test_web_ui.py', 'tests/test_bugfixes.py', 'tests/test_local_fallbacks.py'):
            source = (ROOT / filename).read_text(encoding='utf-8')
            tree = ast.parse(source, feature_version=9)
            self.assertTrue(any(isinstance(item, ast.ImportFrom) and item.module == '__future__' for item in tree.body))
            self.assertFalse(any(item.type == tokenize.COMMENT for item in tokenize.generate_tokens(io.StringIO(source).readline)), filename)
            for item in ast.walk(tree):
                if isinstance(item, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertIsNone(ast.get_docstring(item), filename)
        for filename in ('ui/index.html', 'ui/styles.css', 'ui/app.js'):
            source = (ROOT / filename).read_text(encoding='utf-8')
            self.assertNotIn('<!--', source)
            self.assertNotIn('/*', source)
            self.assertNotRegex(source, r'(^|\s)//')

    def test_flat_palette_and_exact_tabs(self):
        css = (ROOT / 'ui/styles.css').read_text()
        self.assertNotIn('gradient', css)
        self.assertEqual(set(re.findall(r'#[0-9a-fA-F]{6}\b', css)), {'#ffffff', '#f5f5f5', '#d4d4d4', '#000000', '#8a9099'})
        self.assertIn('border-radius: 0', css)
        self.assertIn('box-shadow: none', css)

        class UIParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.tabs = []
                self.ids = []
                self.paragraphs = 0

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if attrs.get('role') == 'tab':
                    self.tabs.append(attrs['data-tab'])
                if 'id' in attrs:
                    self.ids.append(attrs['id'])
                if tag == 'p':
                    self.paragraphs += 1

        parser = UIParser()
        parser.feed((ROOT / 'ui/index.html').read_text())
        self.assertEqual(parser.tabs, ['run', 'qasm', 'dag'])
        self.assertEqual(len(parser.ids), len(set(parser.ids)))
        self.assertEqual(parser.paragraphs, 0)

    def test_cli_ui_defaults_custom_options_and_cleanup(self):
        for args, host, port, env in [(['ui'], '127.0.0.1', 8765, '.env'),
                                      (['--env-file', 'custom.env', 'ui', '--host', '0.0.0.0', '--port', '9876'], '0.0.0.0', 9876, 'custom.env')]:
            with patch('web_ui.create_server') as factory, contextlib.redirect_stdout(io.StringIO()):
                factory.return_value.server_address = (host, port)
                factory.return_value.serve_forever.side_effect = KeyboardInterrupt
                self.assertEqual(cli.main(args), 0)
                factory.assert_called_once_with(host=host, port=port, env_path=env)
                factory.return_value.server_close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
