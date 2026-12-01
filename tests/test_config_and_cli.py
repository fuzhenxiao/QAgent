from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import cli
from config import QAgentConfig, load_config, load_dotenv_file
from Orchestrator import Orchestrator

ROOT = Path(__file__).resolve().parents[1]


class ConfigTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.env_file = Path(folder.name) / '.env'
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        dotenv = patch.dict(sys.modules, {'dotenv': None})
        dotenv.start()
        self.addCleanup(dotenv.stop)

    def test_dotenv_parsing_quotes_comments_and_export(self):
        self.env_file.write_text('''# comment

export QAGENT_MODEL="my model" # comment
QAGENT_PROVIDER='custom'
QAGENT_BASE_URL="https://example.test/v1#fragment"
QAGENT_API_KEY='a#quoted-key'
QAGENT_TEMPERATURE=0.25 # comment
QAGENT_SANDBOX_TIMEOUT=4.5
QAGENT_SANDBOX_MEMORY_MB=256
QAGENT_OUTPUT_DIR="./my reports"
INVALID LINE
''', encoding='utf-8')
        config = load_config(self.env_file)
        self.assertEqual(config.llm_model, 'my model')
        self.assertEqual(config.llm_provider, 'custom')
        self.assertEqual(config.llm_api_key, 'a#quoted-key')
        self.assertEqual(config.llm_base_url, 'https://example.test/v1#fragment')
        self.assertEqual(config.temperature, 0.25)
        self.assertEqual(config.sandbox_timeout, 4.5)
        self.assertEqual(config.sandbox_memory_mb, 256)
        self.assertEqual(config.output_dir, './my reports')

    def test_environment_precedence_and_explicit_overrides(self):
        self.env_file.write_text('QAGENT_MODEL=file-model\nQAGENT_API_KEY=file-key\n')
        os.environ.update(QAGENT_MODEL='env-model', QAGENT_API_KEY='env-key')
        self.assertEqual(load_config(self.env_file).llm_model, 'env-model')
        config = load_config(self.env_file, {'llm_model': 'cli-model', 'llm_provider': None})
        self.assertEqual(config.llm_model, 'cli-model')
        self.assertEqual(config.llm_api_key, 'env-key')
        load_dotenv_file(self.env_file, override=True)
        self.assertEqual(os.environ['QAGENT_MODEL'], 'file-model')

    def test_fallback_key_defaults_and_optional_values(self):
        os.environ['OPENAI_API_KEY'] = 'fallback'
        self.env_file.write_text('QAGENT_API_KEY=\nQAGENT_TEMPERATURE=\nQAGENT_BASE_URL=\n')
        config = load_config(self.env_file)
        self.assertEqual(config.llm_api_key, 'fallback')
        self.assertIsNone(config.temperature)
        self.assertIsNone(config.llm_base_url)
        self.assertEqual(config.sandbox_timeout, 30)
        self.assertFalse(load_dotenv_file(self.env_file.parent / 'missing'))

    def test_invalid_numeric_config(self):
        for values in ({'sandbox_timeout': 0}, {'sandbox_timeout': 'nan'},
                       {'sandbox_memory_mb': -1}, {'temperature': 'inf'}, {'unknown': 1}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                load_config(self.env_file, values)

    def test_optional_dotenv_package_used(self):
        fake = Mock()
        with patch.dict(sys.modules, {'dotenv': fake}):
            load_dotenv_file(self.env_file, override=True)
        fake.load_dotenv.assert_called_once_with(dotenv_path=self.env_file, override=True, interpolate=False)


class CLITests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('QAGENT_') and k != 'OPENAI_API_KEY'}

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'cli.py'), '--env-file',
                               str(self.folder / 'missing.env'), *args],
                              cwd=str(self.folder), env=self.env, capture_output=True,
                              text=True, timeout=15)

    def test_doctor_offline_and_masks_key(self):
        self.env['QAGENT_API_KEY'] = 'do-not-print-this-secret'
        result = self.run_cli('doctor')
        self.assertEqual(result.returncode, 0, result.stderr)
        for marker in ('Python:', 'qiskit:', 'openai:', 'faiss:', 'sentence_transformers:',
                       'dotenv:', 'Kernels (12)', 'Sandbox self-test: PASS'):
            self.assertIn(marker, result.stdout)
        self.assertNotIn(self.env['QAGENT_API_KEY'], result.stdout + result.stderr)

    def test_calibrate_offline_prints_and_writes(self):
        output = self.folder / 'q0.inc'
        result = self.run_cli('calibrate', '--constraint', str(ROOT / 'examples/constraint_demo_q0.json'),
                              '--qubit', 'q0', '--out', str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = (ROOT / 'examples/expected_defcal_q0.inc').read_text().strip()
        self.assertEqual(output.read_text().strip(), expected)
        self.assertEqual(result.stdout.strip(), expected)

    def test_calibrate_errors_exit_nonzero(self):
        result = self.run_cli('calibrate', '--constraint', str(ROOT / 'examples/constraint_demo_q0.json'), '--qubit', 'missing')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not found', result.stdout)

    def test_check_sandbox_success_blocked_and_timeout(self):
        script = self.folder / 'script.py'
        for source, code, marker in [('print("OPENQASM 3.0;")', 0, 'OPENQASM'),
                                     ('import os', 1, 'SandboxBlocked'),
                                     ('while True: pass', 1, 'TimeoutError')]:
            script.write_text('from __future__ import annotations\n' + source)
            result = self.run_cli('check-sandbox', str(script), '--timeout', '0.5')
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertIn(marker, result.stdout + result.stderr)

    def test_run_writes_reports_and_merges_cli_overrides(self):
        output = self.folder / 'reports'
        payload = {'final_report': '# Quantum Workflow Report', 'results': {'n1': {'success': True}}}
        with patch('Orchestrator.Orchestrator') as factory, patch.dict(os.environ, {'QAGENT_API_KEY': 'fake-key'}), contextlib.redirect_stdout(io.StringIO()):
            factory.return_value.run.return_value = payload
            result = cli.main(['--env-file', str(self.folder / 'missing.env'), 'run', 'Build GHZ',
                               '--model', 'fake-model', '--provider', 'custom',
                               '--base-url', 'http://localhost/v1', '--out', str(output)])
        self.assertEqual(result, 0)
        config = factory.call_args.kwargs['config']
        self.assertEqual((config.llm_model, config.llm_provider, config.llm_base_url),
                         ('fake-model', 'custom', 'http://localhost/v1'))
        self.assertEqual(len(list(output.glob('*.md'))), 1)
        self.assertEqual(json.loads(next(output.glob('*.json')).read_text()), payload)

    def test_orchestrator_configuration_propagates_and_legacy_constructor(self):
        with patch('Orchestrator.LLM_model') as llm, patch('Orchestrator.RAG'), \
                patch('Orchestrator.Tools_Agent') as tools, patch('Orchestrator.Guided_Agent') as guided, \
                patch('Orchestrator.Calibrate_Agent') as calibrate:
            config = QAgentConfig(llm_model='model', llm_api_key='key', llm_provider='custom',
                                  llm_base_url='http://localhost/v1', temperature=0.2,
                                  sandbox_timeout=2.5, sandbox_memory_mb=128)
            orchestrator = Orchestrator(config=config)
            for factory in (llm, tools, guided, calibrate):
                self.assertEqual(factory.call_args.args, ('model', 'key'))
                self.assertEqual(factory.call_args.kwargs,
                                 dict(provider='custom', base_url='http://localhost/v1', temp=0.2))
            self.assertEqual(orchestrator.tools.reviewer.sandbox_timeout, 2.5)
            self.assertEqual(orchestrator.tools.reviewer.sandbox_memory_mb, 128)
            Orchestrator('legacy-model', 'legacy-key', {'tools': ['ghz']})
            self.assertEqual(llm.call_args.args, ('legacy-model', 'legacy-key'))
            self.assertEqual(llm.call_args.kwargs['provider'], 'nebius')


if __name__ == '__main__':
    unittest.main()
