from __future__ import annotations

import ast
import builtins
import contextlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from CalibrateAgent import Calibrate_Agent, batch_calibrate
from Calibrator import Calibrator
from G_Reviewer import G_Reviewer
from LLM import LLM_model
from ToolsAgent import Tools_Agent
from tools import RAG

ROOT = Path(__file__).resolve().parents[1]


class BugFixTests(unittest.TestCase):
    def test_guided_reviewer_instantiates(self):
        self.assertEqual(G_Reviewer(Mock()).history, [])

    def test_batch_calibrate_valid_and_fenced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'backend.inc'
            for fenced in (False, True):
                path.write_text('const float q8_freq = 1.0;\n', encoding='utf-8')
                payload = '[{"variable_name": "q8_freq", "value": 5660000000}]'
                if fenced:
                    payload = '```json\n' + payload + '\n```'
                batch_calibrate(payload, filename=str(path))
                self.assertIn('5660000000.000', path.read_text())

    def test_batch_calibrate_rejects_invalid_payload_before_mutation(self):
        for payload in ('invalid', '{}', 'null', '[null]', '[3]', '[{}]',
                        '[{"variable_name": "x", "value": "abc"}]',
                        '[{"variable_name": "x", "value": true}]',
                        '[{"variable_name": "x", "value": NaN}]',
                        '[{"variable_name": "x", "value": 2}, {}]'):
            with self.subTest(payload=payload), patch('CalibrateAgent.calibrate') as calibrate:
                with self.assertRaises(ValueError):
                    batch_calibrate(payload)
                calibrate.assert_not_called()

    def test_offline_calibration_matches_fixture(self):
        with patch('CalibrateAgent.LLM_model', side_effect=AssertionError('LLM must not initialize')):
            agent = Calibrate_Agent()
            rendered, _, ok = agent.solve_constraint_demo(str(ROOT / 'examples/constraint_demo_q0.json'))
        self.assertTrue(ok)
        self.assertEqual(rendered.strip(), (ROOT / 'examples/expected_defcal_q0.inc').read_text().strip())

    def test_calibration_retry_messages(self):
        llm = Mock()
        llm.generate.side_effect = ValueError('bad output')
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            result = Calibrate_Agent(llm=llm, max_trial=1).solve_standard('calibrate')
        self.assertFalse(result[2])
        self.assertIn('error: bad output', stream.getvalue())
        self.assertIn('retry: 0', stream.getvalue())

    def test_prompt_qubit_mapping_and_json_examples(self):
        llm = Mock()
        Calibrator(llm).generate_calibration_instructions('calibrate')
        prompt = llm.generate.call_args.args[0]
        self.assertIn("qubit-8's frequency = q8_freq", prompt)
        self.assertNotIn("qubit-8's frequency = q9_freq", prompt)
        examples = re.findall(r'\[\s*\{.*?\}\s*\]', prompt, flags=re.DOTALL)
        self.assertEqual(len(examples), 2)
        for example in examples:
            self.assertIsInstance(json.loads(example), list)

    def test_tools_agent_returns_verified_qasm(self):
        agent = Tools_Agent(llm=Mock())
        agent._load_qasm_tester = Mock()
        agent.advisor = Mock()
        agent.advisor.conclude_coding_info.return_value = ('tools', 'plan', None)
        agent.coder = Mock()
        agent.coder.generate_code.return_value = 'print("QASM")'
        agent.reviewer = Mock()
        agent.reviewer.generate_reflection.return_value = (True, 'OPENQASM 3.0;', 'passed')
        code, record, ok = agent.solve_without_reflection('ghz', 2)
        self.assertTrue(ok)
        self.assertEqual(code, 'OPENQASM 3.0;')
        self.assertTrue(record)

    def test_optional_imports_absent(self):
        script = '''from __future__ import annotations
import sys
for name in ('openai', 'huggingface_hub', 'faiss', 'numpy', 'sentence_transformers', 'requests', 'bs4'):
    sys.modules[name] = None
import tools, LLM, CalibrateAgent, G_Reviewer, Orchestrator
assert tools.extract_code('<<THE CODE>>ok<<END OF CODE>>') == 'ok'
assert LLM.LLM_model(provider='openai').client is None
assert CalibrateAgent.Calibrate_Agent().LLM is None
'''
        result = subprocess.run([sys.executable, '-c', script], cwd=str(ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_python39_syntax_and_postponed_annotations(self):
        files = ['sandbox.py', 'config.py', 'cli.py', 'CalibrateAgent.py', 'Calibrator.py',
                 'LLM.py', 'T_Advisor.py', 'G_Reviewer.py', 'T_Reviewer.py', 'ToolsAgent.py', 'GuidedAgent.py',
                 'tools.py', 'Orchestrator.py', 'demo.py']
        files.extend(str(path.relative_to(ROOT)) for path in (ROOT / 'tests').glob('*.py'))
        for filename in files:
            tree = ast.parse((ROOT / filename).read_text(), feature_version=9)
            self.assertTrue(any(isinstance(node, ast.ImportFrom) and node.module == '__future__'
                                and any(alias.name == 'annotations' for alias in node.names)
                                for node in tree.body), filename)

    def test_rag_skips_metadata_binary_and_unreadable_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('__pycache__', '.git'):
                (root / name).mkdir()
                (root / name / 'ignored.txt').write_text('ignore')
            for name, content in {'good.txt': b'quantum', '.DS_Store': b'metadata',
                                  'bad.pyc': b'bytecode', 'null.bin': b'abc\x00def',
                                  'invalid.bin': b'\xff\xfe', 'unreadable.txt': b'no access'}.items():
                (root / name).write_bytes(content)
            rag = RAG.__new__(RAG)
            rag.root_folder = directory
            rag.model = Mock()
            rag.model.encode.return_value = [0.1, 0.2]
            fake_numpy = types.ModuleType('numpy')
            fake_numpy.float32 = float
            fake_numpy.asarray = Mock(return_value=Mock())
            fake_faiss = types.ModuleType('faiss')
            fake_faiss.IndexFlatL2 = Mock()
            original_open = builtins.open
            def checked_open(path, *args, **kwargs):
                if str(path).endswith('unreadable.txt'):
                    raise PermissionError('unreadable')
                return original_open(path, *args, **kwargs)
            with patch.dict(sys.modules, {'numpy': fake_numpy, 'faiss': fake_faiss}), patch('builtins.open', side_effect=checked_open):
                rag.build_index()
            self.assertEqual(rag.files, [str(root / 'good.txt')])
            rag.model.encode.assert_called_once()


class LLMTests(unittest.TestCase):
    def setUp(self):
        self.sdk = types.ModuleType('openai')
        self.sdk.OpenAI = Mock()
        self.client = self.sdk.OpenAI.return_value
        self.patcher = patch.dict(sys.modules, {'openai': self.sdk})
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def response(self):
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=' ok '))],
                                     usage=types.SimpleNamespace(prompt_tokens=0, completion_tokens=2, total_tokens=2))

    def test_all_provider_endpoints_and_custom_base_url(self):
        for provider in ('openai', 'nebius', 'nscale', 'huggingface', 'openrouter', 'ollama'):
            llm = LLM_model(provider=provider, llm_key='test')
            self.assertIn('http', llm.base_url)
            self.assertEqual(self.sdk.OpenAI.call_args.kwargs['max_retries'], 0)
            self.client.chat.completions.create.return_value = self.response()
            self.assertEqual(llm.generate('prompt', 'system'), 'ok')
        llm = LLM_model(provider='custom', base_url='http://localhost:8888/v1')
        self.assertEqual(llm.base_url, 'http://localhost:8888/v1')

    def test_429_retry_bound_and_jitter(self):
        error = RuntimeError('rate limited')
        error.status_code = 429
        self.client.chat.completions.create.side_effect = error
        llm = LLM_model(provider='openai', max_retries=2)
        with patch('LLM.time.sleep') as sleep, patch('LLM.random.uniform', return_value=1) as jitter:
            result = llm.generate('prompt', 'system')
        self.assertIn('rate limited', result)
        self.assertEqual(self.client.chat.completions.create.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        jitter.assert_called_with(0.5, 1.5)

    def test_retry_recovers_and_usage_records_zero_values(self):
        error = RuntimeError('rate limited')
        error.status_code = 429
        self.client.chat.completions.create.side_effect = [error, self.response()]
        llm = LLM_model(max_retries=1)
        llm.snapshot_usage()
        with patch('LLM.time.sleep'):
            self.assertEqual(llm.generate('prompt', 'system'), 'ok')
        self.assertEqual(llm.usage_since_snapshot(), {'prompt': 0, 'completion': 2, 'total': 2})

    def test_non_rate_limit_errors_do_not_retry(self):
        self.client.chat.completions.create.side_effect = RuntimeError('bad request')
        self.assertIn('bad request', LLM_model().generate('prompt', 'system'))
        self.client.chat.completions.create.assert_called_once()


if __name__ == '__main__':
    unittest.main()
