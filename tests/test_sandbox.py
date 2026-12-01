from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from sandbox import run_python_in_sandbox, validate_code_ast
from T_Reviewer import T_Reviewer

ROOT = Path(__file__).resolve().parents[1]
QASM = 'OPENQASM 3.0;\nqubit[2] q;'


class SandboxTests(unittest.TestCase):
    def test_valid_execution(self):
        result = run_python_in_sandbox(f'print({QASM!r})')
        self.assertTrue(result.success, result)
        self.assertEqual(result.stdout.strip(), QASM)
        self.assertEqual(result.stderr, '')

    def test_real_tool_without_optional_dependencies(self):
        with tempfile.TemporaryDirectory() as folder:
            loader = Path(folder) / 'loader.py'
            loader.write_text('''from __future__ import annotations
import sys
import types
import importlib.util
for name in ('qiskit', 'qiskit.circuit', 'qiskit.circuit.library', 'qiskit.qasm3'):
    sys.modules[name] = types.ModuleType(name)
sys.modules['qiskit'].QuantumCircuit = object
sys.modules['qiskit'].QuantumRegister = object
sys.modules['qiskit.circuit.library'].PermutationGate = object
sys.modules['qiskit.qasm3'].loads = None
sys.modules['qiskit.qasm3'].dump = None
spec = importlib.util.spec_from_file_location('real_tool', ''' + repr(str(ROOT / 'kernels/kernel_tools/permutation_tools.py')) + ''')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
make_shift_permutation_pattern = module.make_shift_permutation_pattern
''', encoding='utf-8')
            result = run_python_in_sandbox('print(make_shift_permutation_pattern(4))', tools_path=str(loader))
        self.assertTrue(result.success, result)
        self.assertEqual(result.stdout.strip(), '[1, 2, 3, 0]')

    @unittest.skipUnless(importlib.util.find_spec('qiskit'), 'Optional Qiskit is not installed')
    def test_real_quantum_tool_qasm(self):
        result = run_python_in_sandbox(
            'qc, q = create_permutation_template_circuit(3)\n'
            'implement_permutation_logic(qc, q, make_shift_permutation_pattern(3))\n'
            'print(circuit_to_qasm_str(qc.decompose()))',
            tools_path=str(ROOT / 'kernels/kernel_tools/permutation_tools.py'),
        )
        self.assertTrue(result.success, result)
        self.assertIn('OPENQASM', result.stdout)

    def test_ast_blocks_dangerous_code(self):
        for code in ('import os', 'import subprocess', "open('/etc/passwd')",
                     "eval('1+1')", '().__class__.__subclasses__()',
                     'f = eval\nf("1")', 'from math import __loader__',
                     'from kernels import ghz', 'from . import math'):
            with self.subTest(code=code):
                self.assertFalse(validate_code_ast(code)[0])
                result = run_python_in_sandbox(code)
                self.assertFalse(result.success)
                self.assertEqual(result.error_type, 'SandboxBlocked')
                self.assertTrue(result.blocked_reason)

    def test_import_whitelist(self):
        for code in ('import math, numpy', 'from qiskit.circuit import QuantumCircuit',
                     'from kernels.kernel_tools.permutation_tools import make_shift_permutation_pattern'):
            self.assertTrue(validate_code_ast(code)[0])
        self.assertFalse(validate_code_ast('import math', set())[0])
        result = run_python_in_sandbox('import math\nprint(math.sqrt(9))', allowed_modules={'math'})
        self.assertTrue(result.success, result)
        self.assertEqual(result.stdout.strip(), '3.0')

    def test_syntax_and_runtime_errors(self):
        result = run_python_in_sandbox('if:')
        self.assertEqual(result.error_type, 'SyntaxError')
        result = run_python_in_sandbox('print("before")\n1 / 0')
        self.assertEqual(result.error_type, 'ZeroDivisionError')
        self.assertIn('before', result.stdout)
        self.assertIn('ZeroDivisionError', result.stderr)

    def test_real_timeout(self):
        start = time.monotonic()
        result = run_python_in_sandbox('print("started", flush=True)\nwhile True: pass', timeout_seconds=1.0)
        self.assertTrue(result.timed_out, result)
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, 'TimeoutError')
        self.assertIn('started', result.stdout)
        self.assertLess(time.monotonic() - start, 5)

    def test_child_has_temporary_cwd_and_no_parent_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            loader = Path(folder) / 'loader.py'
            loader.write_text('from __future__ import annotations\nimport os\n'
                              'def inspect_environment():\n'
                              '    print(os.getcwd())\n'
                              '    print(os.environ.get("QAGENT_API_KEY", "absent"))\n', encoding='utf-8')
            with patch.dict('os.environ', {'QAGENT_API_KEY': 'secret-value'}):
                result = run_python_in_sandbox('inspect_environment()', tools_path=str(loader))
        self.assertTrue(result.success, result)
        cwd, key = result.stdout.strip().splitlines()
        self.assertNotEqual(cwd, str(ROOT))
        self.assertFalse(Path(cwd).exists())
        self.assertEqual(key, 'absent')


class ReviewerTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.loader = Path(self.folder.name) / 'tools.py'
        self.loader.write_text('from __future__ import annotations\nanswer = 42\n', encoding='utf-8')
        self.llm = Mock()
        self.llm.generate.return_value = 'Fix the circuit.'
        self.reviewer = T_Reviewer(self.llm, sandbox_timeout=1.0)
        patcher = patch.object(self.reviewer, '_kernel_tools_path', return_value=str(self.loader))
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_stage(self, code, stage):
        result = self.reviewer.generate_reflection(code, 'permutation', 2)
        self.assertEqual(len(result), 3)
        self.assertEqual(self.reviewer.history[-1]['stage'], stage)
        return result

    def test_blocked_and_timeout_end_to_end(self):
        self.assertFalse(self.assert_stage('import os', 'sandbox_blocked')[0])
        self.assertFalse(self.assert_stage('while True: pass', 'timeout')[0])
        self.llm.generate.assert_not_called()

    def test_reviewer_stages(self):
        self.assert_stage('if:', 'syntax_check')
        self.assert_stage('1 / 0', 'execute')
        self.assert_stage('pass', 'no_qasm_output')
        self.assert_stage(f'print({QASM!r})', 'tester_missing')
        tester = self.reviewer.qasm_tester = Mock()
        tester.test.side_effect = ValueError('bad dialect')
        self.assert_stage(f'print({QASM!r})', 'tester_exception')
        tester.test.side_effect = None
        tester.test.return_value = (True, 1.0, 'passed')
        self.assertEqual(self.assert_stage(f'print({QASM!r})', 'verified')[1], QASM)
        tester.test.return_value = (False, 0.0, 'failed')
        self.assertFalse(self.assert_stage(f'print({QASM!r})', 'tested_failed')[0])
        self.loader.write_text('from __future__ import annotations\nraise ImportError("missing tool dependency")\n', encoding='utf-8')
        self.assert_stage('pass', 'load_kernel_tools')

    def test_missing_kernel_and_history_limit(self):
        reviewer = T_Reviewer(self.llm, max_history=2)
        for _ in range(3):
            self.assertFalse(reviewer.generate_reflection('pass', '../absent', 2)[0])
        self.assertEqual(len(reviewer.history), 2)
        self.assertEqual(reviewer.history[-1]['stage'], 'load_kernel_tools')


if __name__ == '__main__':
    unittest.main()
