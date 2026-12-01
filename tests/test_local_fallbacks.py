from __future__ import annotations

import io
import json
import sys
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError

from GuidedAgent import Guided_Agent
from LLM import LLM_model
from Orchestrator import Orchestrator
from ToolsAgent import Tools_Agent
from config import QAgentConfig


class UrllibFallbackTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(sys.modules, {'openai': None})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.llm = LLM_model(provider='custom', base_url='https://example.test/v1/',
                             llm_key='test-key', temp=0.25, max_retries=2)

    def response(self, usage=None):
        response = io.BytesIO(json.dumps({
            'choices': [{'message': {'content': ' ok '}}],
            'usage': usage if usage is not None else {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5},
        }).encode('utf-8'))
        response.status = 200
        return response

    def http_error(self, code, message):
        return HTTPError('https://example.test/v1/chat/completions', code, message, {},
                         io.BytesIO(json.dumps({'error': {'message': message}}).encode('utf-8')))

    def test_post_headers_payload_and_usage(self):
        self.assertIsNone(self.llm.client)
        with patch('urllib.request.urlopen', return_value=self.response()) as opener:
            self.assertEqual(self.llm.generate('prompt', 'system', max_tokens=123), 'ok')
        request = opener.call_args.args[0]
        self.assertEqual(request.full_url, 'https://example.test/v1/chat/completions')
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(dict((key.lower(), value) for key, value in request.header_items()), {
            'authorization': 'Bearer test-key', 'content-type': 'application/json', 'user-agent': 'QAgent/0.5',
        })
        self.assertEqual(json.loads(request.data), {
            'model': self.llm.llm_choice, 'messages': [
                {'role': 'system', 'content': 'system'}, {'role': 'user', 'content': 'prompt'},
            ], 'max_tokens': 123, 'temperature': 0.25,
        })
        self.assertEqual(self.llm.usage_since_snapshot(), {'prompt': 3, 'completion': 2, 'total': 5})
        self.llm.snapshot_usage()
        with patch('urllib.request.urlopen', return_value=self.response({'prompt_tokens': 0, 'completion_tokens': 4})):
            self.assertEqual(self.llm.generate('prompt', 'system'), 'ok')
        self.assertEqual(self.llm.usage_since_snapshot(), {'prompt': 0, 'completion': 4, 'total': 4})
        self.assertEqual(self.llm.total_tokens, 9)

    def test_429_retries_recover_with_exact_jitter_and_usage(self):
        responses = [self.http_error(429, 'slow down'), self.http_error(429, 'slow down'), self.response()]
        with patch('urllib.request.urlopen', side_effect=responses) as opener, \
                patch('LLM.time.sleep') as sleep, patch('LLM.random.uniform', side_effect=[0.5, 1.5]) as jitter:
            self.assertEqual(self.llm.generate('prompt', 'system'), 'ok')
        self.assertEqual(opener.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1.5), call(9.0)])
        self.assertEqual(jitter.call_args_list, [call(0.5, 1.5), call(0.5, 1.5)])
        self.assertEqual(self.llm.usage_since_snapshot(), {'prompt': 3, 'completion': 2, 'total': 5})

    def test_429_retries_are_bounded_including_zero(self):
        for retries in (0, 2):
            with self.subTest(retries=retries):
                self.llm.max_retries = retries
                errors = [self.http_error(429, 'rate limited') for _ in range(retries + 1)]
                with patch('urllib.request.urlopen', side_effect=errors) as opener, patch('LLM.time.sleep') as sleep:
                    result = self.llm.generate('prompt', 'system')
                self.assertEqual(result, 'Error during chat call: HTTP 429: rate limited')
                self.assertEqual(opener.call_count, retries + 1)
                self.assertEqual(sleep.call_count, retries)
                self.assertEqual(self.llm.total_tokens, 0)

    def test_http_and_network_failures_do_not_retry(self):
        for error, expected in ((self.http_error(401, 'Invalid key'), 'HTTP 401: Invalid key'),
                                (self.http_error(400, 'Invalid\nmodel'), 'HTTP 400: Invalid model'),
                                (URLError('connection refused'), 'connection refused')):
            with self.subTest(error=error), patch('urllib.request.urlopen', side_effect=error) as opener, \
                    patch('LLM.time.sleep') as sleep:
                result = self.llm.generate('prompt', 'system')
                self.assertIn(expected, result)
                self.assertNotIn('\n', result)
                self.assertEqual(self.llm.total_tokens, 0)
                opener.assert_called_once()
                sleep.assert_not_called()

    def test_non_200_response_and_non_json_http_error(self):
        response = self.response()
        response.status = 201
        response.reason = 'Created'
        response.headers = {}
        with patch('urllib.request.urlopen', return_value=response):
            self.assertEqual(self.llm.generate('prompt', 'system'), 'Error during chat call: HTTP 201: Created')
        error = HTTPError('https://example.test', 502, 'Bad gateway', {}, io.BytesIO(b'<html>bad gateway</html>'))
        with patch('urllib.request.urlopen', side_effect=error):
            self.assertEqual(self.llm.generate('prompt', 'system'), 'Error during chat call: HTTP 502: Bad gateway')

    def test_default_temperature_omitted_and_ollama_key(self):
        llm = LLM_model(provider='ollama')
        with patch('urllib.request.urlopen', return_value=self.response()) as opener:
            self.assertEqual(llm.generate('prompt', 'system'), 'ok')
        request = opener.call_args.args[0]
        self.assertNotIn('temperature', json.loads(request.data))
        self.assertEqual(request.get_header('Authorization'), 'Bearer ollama')

    def test_http_errors_without_response_body(self):
        for status in (401, 429):
            error = HTTPError('https://example.test', status, 'Unavailable', {}, None)
            with self.subTest(status=status), patch('urllib.request.urlopen', side_effect=error) as opener, \
                    patch('LLM.time.sleep') as sleep:
                self.assertEqual(self.llm.generate('prompt', 'system'), f'Error during chat call: HTTP {status}: Unavailable')
                self.assertEqual(opener.call_count, 3 if status == 429 else 1)
                self.assertEqual(sleep.call_count, 2 if status == 429 else 0)


class OptionalRAGTests(unittest.TestCase):
    def test_orchestrator_initializes_without_rag_or_openai(self):
        with patch.dict(sys.modules, {'openai': None}), patch('Orchestrator.RAG', side_effect=ImportError('No module named faiss')):
            orchestrator = Orchestrator(config=QAgentConfig())
        self.assertIsNone(orchestrator.rag)
        self.assertIsNone(orchestrator.planner.rag)
        self.assertIs(orchestrator.planner.llm, orchestrator.llm)
        self.assertIsNone(orchestrator.llm.client)
        self.assertIsNotNone(orchestrator.guided.reviewer)
        self.assertIsNotNone(orchestrator.tools.reviewer)

    def test_non_import_rag_errors_remain_visible(self):
        with patch.dict(sys.modules, {'openai': None}), patch('Orchestrator.RAG', side_effect=RuntimeError('invalid index')):
            with self.assertRaisesRegex(RuntimeError, 'invalid index'):
                Orchestrator(config=QAgentConfig())


class NativeTesterTests(unittest.TestCase):
    qasm = 'OPENQASM 3.0; include "stdgates.inc"; qubit[2] q; bit[2] c; h q[0]; cx q[0], q[1]; c = measure q;'

    def loaders(self):
        return ((Guided_Agent(llm=Mock())._load_tester, 'GuidedAgent.load_function_from_script'),
                (Tools_Agent(llm=Mock())._load_qasm_tester, 'ToolsAgent.load_function_from_script'))

    def test_import_failures_use_real_native_simulation(self):
        from stitcher import verify_stitched_circuit

        for loader, target in self.loaders():
            for dependency in ('qiskit_aer', 'qiskit_qasm3_import'):
                with self.subTest(target=target, dependency=dependency), \
                        patch(target, side_effect=ImportError(f'No module named {dependency!r}')) as load:
                    tester = loader('ghz')
                load.assert_called_once_with('./kernels/ghz/universal_test.py', 'universal_check')
                with patch('stitcher.verify_stitched_circuit', wraps=verify_stitched_circuit) as verify:
                    self.assertEqual(tester(self.qasm, 2), (True, 1.0, 'passed all tests'))
                verify.assert_called_once()
                self.assertEqual(verify.call_args.args[0].num_qubits, 2)
                self.assertEqual(tester.test(self.qasm, 1), (True, 1.0, 'passed all tests'))
                ok, score, detail = tester(self.qasm, 3)
                self.assertEqual((ok, score), (False, 0.0))
                self.assertIn('got 2', detail)
                for qasm in ('bad qasm', 'OPENQASM 3.0;', self.qasm.replace('h q[0]', 'unsupported q[0]')):
                    with self.subTest(qasm=qasm):
                        ok, score, detail = tester(qasm, 0)
                        self.assertEqual((ok, score), (False, 0.0))
                        self.assertTrue(detail)

    def test_call_time_missing_optional_library_uses_native_checker(self):
        from qiskit.exceptions import MissingOptionalLibraryError

        for loader, target in self.loaders():
            check = Mock(side_effect=MissingOptionalLibraryError('qiskit_qasm3_import', 'qasm3.loads'))
            with self.subTest(target=target), patch(target, return_value=check):
                tester = loader('ghz')
                self.assertEqual(tester(self.qasm, 2), (True, 1.0, 'passed all tests'))
                check.assert_called_once_with(self.qasm, 2)

    def test_existing_tester_results_and_unrelated_errors_are_preserved(self):
        for loader, target in self.loaders():
            check = Mock(return_value=(False, 0.25, 'wrong algorithm'))
            with self.subTest(target=target), patch(target, return_value=check), patch('stitcher.parse_qasm3') as parse:
                tester = loader('ghz')
                self.assertEqual(tester(self.qasm, 2), (False, 0.25, 'wrong algorithm'))
                check.side_effect = ValueError('bad checker')
                with self.assertRaisesRegex(ValueError, 'bad checker'):
                    tester(self.qasm, 2)
                parse.assert_not_called()

    def test_native_simulation_failures_are_reported(self):
        for loader, target in self.loaders():
            with self.subTest(target=target), patch(target, side_effect=ImportError('qiskit_aer')), \
                    patch('stitcher.verify_stitched_circuit', return_value={'passed': False, 'error': 'simulation failed'}):
                self.assertEqual(loader('ghz')(self.qasm, 2), (False, 0.0, 'simulation failed'))


if __name__ == '__main__':
    unittest.main()
