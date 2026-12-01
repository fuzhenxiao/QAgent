from __future__ import annotations

import ast
import contextlib
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tokenize
import unittest
from unittest.mock import Mock

from qiskit import QuantumCircuit
from qiskit.quantum_info import Statevector

import cli
from benchmark import run_benchmark_suite
from CalibrateAgent import generate_defcal_for_qubits, generate_defcal_from_constraint
from hardware import apply_constraint_file, compile_and_evaluate, estimate_noisy_fidelity, generate_multi_qubit_defcal, get_backend_profile, transpile_for_backend
from Orchestrator import Orchestrator
from stitcher import dump_qasm3, parse_qasm3

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / 'benchmarks/multi_kernel_suite.json'
CONSTRAINT = ROOT / 'benchmarks/nisq_drift_constraint.json'


def bell():
    circuit = QuantumCircuit(2, 2)
    circuit.h(0)
    circuit.cx(0, 1)
    circuit.measure(range(2), range(2))
    return circuit


class HardwareTests(unittest.TestCase):
    def test_profiles_deterministic_and_complete(self):
        for name, width in [('nisq_5q_linear', 5), ('nisq_7q_heavy_hex', 7),
                            ('nisq_27q_falcon', 27), ('generic_5q', 5), ('generic_7q', 7)]:
            with self.subTest(backend=name):
                profile = get_backend_profile(name)
                self.assertEqual(profile, get_backend_profile(name))
                self.assertEqual(profile.num_qubits, width)
                self.assertIn('cx', profile.basis_gates)
                self.assertTrue(profile.coupling_map)
                for field in ('single_qubit_error', 'readout_error', 't1_us', 't2_us', 'resonance_freq_hz', 'drift_hz', 'drive_ports'):
                    self.assertEqual(set(getattr(profile, field)), set(range(width)))
                self.assertEqual(set(profile.two_qubit_error), {tuple(edge) for edge in profile.coupling_map})
                self.assertTrue(all(0 <= error < 1 for error in profile.readout_error.values()))
                report = compile_and_evaluate(dump_qasm3(bell()), name)
                self.assertTrue(report.success, report.error)
                self.assertIsNotNone(report.after_calibration['density_matrix_fidelity'])
        self.assertEqual(get_backend_profile('nisq_7q_heavy_hex').readout_error[6], .08)
        self.assertEqual(get_backend_profile('nisq_27q_falcon').resonance_freq_hz[0], 4762541968.964)
        with self.assertRaises(ValueError):
            get_backend_profile('missing')

    def test_constraints_copy_and_multi_qubit_calibration(self):
        original = get_backend_profile()
        snapshot = deepcopy(original)
        profile = apply_constraint_file(original, str(CONSTRAINT))
        self.assertEqual(original, snapshot)
        self.assertEqual(profile.drift_hz[4], 350000)
        self.assertEqual(profile.t1_us[0], 125)
        single = apply_constraint_file(original, str(ROOT / 'examples/constraint_demo_q0.json'))
        self.assertEqual(single.resonance_freq_hz[0], 5.2e9)
        self.assertEqual(single.drift_hz[0], 1e5)
        self.assertEqual(single.drift_hz[1], original.drift_hz[1])
        text = generate_multi_qubit_defcal(profile)
        self.assertEqual(text.count('defcalgrammar'), 1)
        self.assertEqual(text.count('newframe('), 5)
        for q in range(5):
            self.assertIn(f'calibrated_freq_q{q}', text)
        selected = generate_multi_qubit_defcal(profile, [1, 3])
        self.assertEqual(selected.count('newframe('), 2)
        self.assertNotIn('base_freq_q0', selected)
        profile.drift_hz[1] = 0
        profile.drift_hz[3] = -300000
        self.assertEqual(generate_multi_qubit_defcal(profile, [1, 3]).count('newframe('), 1)
        self.assertEqual(generate_multi_qubit_defcal(profile, [1, 3], 0).count('newframe('), 2)
        self.assertEqual(generate_multi_qubit_defcal(profile, []).count('newframe('), 0)
        self.assertEqual(generate_defcal_for_qubits(str(CONSTRAINT)).count('newframe('), 5)
        self.assertEqual(generate_defcal_for_qubits(str(CONSTRAINT), ['q2', 'q4']).count('newframe('), 2)
        with self.assertRaises(ValueError):
            generate_defcal_for_qubits(str(CONSTRAINT), ['q9'])
        expected = (ROOT / 'examples/expected_defcal_q0.inc').read_text().strip()
        self.assertEqual(generate_defcal_from_constraint(str(ROOT / 'examples/constraint_demo_q0.json')).strip(), expected)

    def test_routing_basis_exclusions_and_export(self):
        logical = QuantumCircuit(4, 4)
        logical.h(0)
        logical.cx(0, 3)
        logical.cx(0, 2)
        logical.cx(1, 3)
        logical.measure(range(4), range(4))
        for name in ('nisq_5q_linear', 'nisq_7q_heavy_hex'):
            profile = get_backend_profile(name)
            excluded = [6] if profile.num_qubits == 7 else [4]
            compiled, metrics = transpile_for_backend(logical, profile, exclude_qubits=excluded)
            self.assertFalse(set(metrics['active_physical_qubits']) & set(excluded))
            self.assertLessEqual(len(metrics['active_physical_qubits']), 4)
            for instruction in compiled.data:
                operation = instruction.operation
                self.assertIn(operation.name, profile.basis_gates + ['measure', 'barrier'])
                if operation.num_qubits == 2:
                    pair = [compiled.find_bit(q).index for q in instruction.qubits]
                    self.assertIn(pair, profile.coupling_map)
            self.assertEqual(metrics['total_gates'], metrics['one_qubit_gates'] + metrics['two_qubit_gates'])
            self.assertGreaterEqual(metrics['swap_overhead'], 0)
            parsed = parse_qasm3(metrics['transpiled_qasm'])
            self.assertEqual(parsed.num_qubits, compiled.num_qubits)
        report = compile_and_evaluate(dump_qasm3(logical), 'nisq_7q_heavy_hex', max_readout_error=.05)
        self.assertTrue(report.success, report.error)
        self.assertEqual(report.excluded_qubits, [6])
        self.assertNotIn(6, report.active_physical_qubits)

    def test_calibration_improves_native_fidelity(self):
        report = compile_and_evaluate(dump_qasm3(bell()), constraint_file=str(CONSTRAINT))
        self.assertTrue(report.success, report.error)
        before, after = report.before_calibration, report.after_calibration
        self.assertEqual(before['simulation_mode'], 'density_matrix')
        self.assertTrue(before['drift_penalty_active'])
        self.assertFalse(after['drift_penalty_active'])
        self.assertGreater(after['density_matrix_fidelity'], before['density_matrix_fidelity'])
        self.assertGreater(after['analytical_fidelity'], before['analytical_fidelity'])
        self.assertEqual(report.fidelity_gain, round(after['estimated_fidelity'] - before['estimated_fidelity'], 6))
        self.assertLess(after['density_matrix_fidelity'], 1)
        for result in (before, after):
            for key in ('density_matrix_fidelity', 'analytical_fidelity', 'estimated_fidelity'):
                self.assertLessEqual(result[key], 1)
                self.assertGreaterEqual(result[key], 0)

    def test_exact_fidelity_maps_final_layout_and_ignores_idle_backend_qubits(self):
        profile = get_backend_profile('nisq_27q_falcon')
        profile.single_qubit_error = dict.fromkeys(range(27), 0.0)
        profile.two_qubit_error = dict.fromkeys(profile.two_qubit_error, 0.0)
        profile.t1_us = dict.fromkeys(range(27), 1e30)
        profile.t2_us = dict.fromkeys(range(27), 1e30)
        profile.drift_hz = dict.fromkeys(range(27), 0.0)
        logical = QuantumCircuit(4)
        logical.x(0)
        logical.h(2)
        logical.cx(0, 3)
        logical.cx(3, 1)
        logical.ry(.6, 1)
        compiled, _ = transpile_for_backend(logical, profile, exclude_qubits=list(range(15)))
        result = estimate_noisy_fidelity(logical, compiled, profile)
        self.assertEqual(result['simulation_mode'], 'density_matrix')
        self.assertAlmostEqual(result['density_matrix_fidelity'], 1, places=10)
        wrong = QuantumCircuit(4)
        wrong.x(1)
        self.assertLess(estimate_noisy_fidelity(wrong, compiled, profile)['density_matrix_fidelity'], .99)

    def test_readout_only_affects_analytical_estimate(self):
        profile = get_backend_profile()
        logical = bell()
        compiled, _ = transpile_for_backend(logical, profile)
        before = estimate_noisy_fidelity(logical, compiled, profile, True)
        profile.readout_error = dict.fromkeys(range(5), .9)
        after = estimate_noisy_fidelity(logical, compiled, profile, True)
        self.assertLess(after['analytical_fidelity'], before['analytical_fidelity'])
        self.assertAlmostEqual(after['density_matrix_fidelity'], before['density_matrix_fidelity'])

    def test_dynamic_and_midcircuit_measurement_fallback(self):
        circuit = QuantumCircuit(2, 2)
        circuit.h(0)
        circuit.measure(0, 0)
        circuit.reset(0)
        with circuit.if_test((circuit.clbits[0], 1)):
            circuit.x(1)
        report = compile_and_evaluate(dump_qasm3(circuit))
        self.assertTrue(report.success, report.error)
        self.assertEqual(report.before_calibration['simulation_mode'], 'analytical_dynamic')
        self.assertIsNone(report.before_calibration['density_matrix_fidelity'])
        self.assertGreater(report.fidelity_gain, 0)
        circuit = QuantumCircuit(2, 1)
        circuit.h(0)
        circuit.measure(0, 0)
        circuit.cx(0, 1)
        profile = get_backend_profile()
        compiled, _ = transpile_for_backend(circuit, profile)
        self.assertIsNone(estimate_noisy_fidelity(circuit, compiled, profile)['density_matrix_fidelity'])

    def test_invalid_inputs_and_disconnected_exclusion(self):
        for text, kwargs in [('invalid', {}), (dump_qasm3(bell()), {'backend_name': 'absent'}),
                             (dump_qasm3(bell()), {'optimization_level': 4}),
                             (dump_qasm3(bell()), {'max_readout_error': -1}),
                             (dump_qasm3(QuantumCircuit(6)), {})]:
            report = compile_and_evaluate(text, **kwargs)
            self.assertFalse(report.success)
            self.assertTrue(report.error)
        with self.assertRaisesRegex(ValueError, 'connected'):
            transpile_for_backend(QuantumCircuit(3), get_backend_profile(), exclude_qubits=[1, 3])
        report = compile_and_evaluate(dump_qasm3(bell()), max_readout_error=0)
        self.assertTrue(report.success, report.error)
        self.assertEqual(report.excluded_qubits, [])

    def test_defcal_output_include(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            target = Path(folder) / 'calibration.inc'
            report = compile_and_evaluate(dump_qasm3(bell()), defcal_out=str(target))
            self.assertTrue(report.success, report.error)
            self.assertEqual(target.read_text(), report.defcal_qasm)
            self.assertIn('include "calibration.inc";', report.transpiled_qasm)
            self.assertGreater(parse_qasm3(report.transpiled_qasm).num_qubits, 0)


class BenchmarkIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(dir=ROOT)
        cls.report = run_benchmark_suite(str(SUITE), output_dir=cls.folder.name)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_full_fifteen_task_suite(self):
        report = self.report
        self.assertEqual(len(report['tasks']), 15)
        self.assertEqual(report['summary']['passed_tasks'], 15, [(task['id'], task['error']) for task in report['tasks'] if not task['passed']])
        self.assertEqual([sum(task['num_kernels'] == n for task in report['tasks']) for n in (2, 3, 4)], [5, 6, 4])
        for task in report['tasks']:
            with self.subTest(task=task['id']):
                self.assertTrue(2 <= task['num_kernels'] <= 4)
                self.assertTrue(2 <= task['stitched_qubits'] < 5)
                self.assertTrue(task['e2e_verified'])
                self.assertTrue(task['passed'])
                self.assertGreaterEqual(task['after_fidelity'], 0)
                self.assertLessEqual(task['after_fidelity'], 1)
                self.assertEqual(task['qubits_saved'], task['naive_qubits'] - task['stitched_qubits'])
        self.assertEqual(sum(task['num_kernels'] for task in report['tasks']), 44)

    def test_all_references_exist_and_have_expected_width(self):
        suite = json.loads(SUITE.read_text())
        self.assertEqual(len({task['id'] for task in suite['tasks']}), 15)
        for task in suite['tasks']:
            for node in task['nodes']:
                path = SUITE.parent / node['qasm_file']
                self.assertTrue(path.is_file(), str(path))
                self.assertEqual(parse_qasm3(path.read_text()).num_qubits, node['resource_parameter'])
                self.assertTrue(2 <= node['resource_parameter'] <= 4)
                self.assertTrue(2 <= node['logical_parameter'] <= 4)
                if node['name'] != 'qft' or node['logical_parameter'] != 2:
                    self.assertIn(ROOT / 'kernels', path.resolve().parents)
            if task.get('constraint_file'):
                self.assertTrue((SUITE.parent / task['constraint_file']).is_file())
        fixture = parse_qasm3((ROOT / 'benchmarks/qasm/qft_n2.qasm').read_text()).remove_final_measurements(inplace=False)
        expected = Statevector([.5, -.5, .5j, -.5j])
        self.assertTrue(Statevector.from_instruction(fixture).equiv(expected))

    def test_report_artifacts_and_failure_reporting(self):
        folder = Path(self.folder.name)
        self.assertEqual(json.loads((folder / 'benchmark_report.json').read_text())['summary'], self.report['summary'])
        markdown = (folder / 'benchmark_report.md').read_text()
        self.assertIn('Passed: 15/15', markdown)
        for task in self.report['tasks']:
            self.assertIn(task['id'], markdown)
        broken = folder / 'broken.json'
        broken.write_text(json.dumps({'tasks': [{'id': 'missing', 'nodes': [{'id': 'a', 'qasm_file': 'missing.qasm'}, {'id': 'b', 'qasm_file': 'missing.qasm'}]}]}))
        report = run_benchmark_suite(str(broken))
        self.assertEqual(report['summary']['failed_tasks'], 1)
        self.assertTrue(report['tasks'][0]['error'])

    def test_cli_compile_and_benchmark(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            folder = Path(directory)
            source, compiled, calibration = folder / 'bell.qasm', folder / 'compiled.qasm', folder / 'defcal.inc'
            source.write_text(dump_qasm3(bell()))
            result = subprocess.run([sys.executable, str(ROOT / 'cli.py'), 'compile', '--qasm', str(source),
                                     '--backend', 'nisq_7q_heavy_hex', '--constraint', str(CONSTRAINT),
                                     '--max-readout-error', '.05', '--opt-level', '1',
                                     '--out', str(compiled), '--defcal-out', str(calibration)],
                                    cwd=ROOT, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = json.loads(result.stdout)
            self.assertTrue(report['success'])
            self.assertIn('include "defcal.inc";', compiled.read_text())
            self.assertTrue(calibration.is_file())
            result = subprocess.run([sys.executable, str(ROOT / 'cli.py'), 'benchmark', '--backend', 'nisq_5q_linear',
                                     '--suite', str(SUITE), '--out-dir', str(folder / 'reports')],
                                    cwd=ROOT, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('15/15 tasks passed', result.stdout)
            self.assertTrue((folder / 'reports/benchmark_report.md').is_file())

    def test_orchestrator_mocked_agents(self):
        orchestrator = Orchestrator.__new__(Orchestrator)
        task = json.loads(SUITE.read_text())['tasks'][0]
        orchestrator.planner = Mock()
        orchestrator.planner.decompose.return_value = task
        orchestrator.planner.enrich.return_value = task
        orchestrator.planner.build_dispatch_plan.return_value = {}
        orchestrator.guided = Mock()
        orchestrator.guided.solve_standard.side_effect = [((SUITE.parent / node['qasm_file']).read_text(), 'passed', True) for node in task['nodes']]
        with contextlib.redirect_stdout(io.StringIO()):
            payload = orchestrator.run('GHZ and permutation', backend_name='nisq_5q_linear', constraint_file=str(CONSTRAINT))
        self.assertTrue(payload['hardware']['success'], payload['hardware']['error'])
        self.assertIn('## Hardware Compilation & Calibration', payload['final_report'])
        self.assertIn('Before fidelity:', payload['final_report'])
        json.dumps(payload)

    def test_python39_zero_comments_and_docstrings(self):
        for filename in ('hardware.py', 'benchmark.py', 'tests/test_hardware_and_benchmark.py',
                         'CalibrateAgent.py', 'Orchestrator.py', 'cli.py'):
            source = (ROOT / filename).read_text()
            tree = ast.parse(source, feature_version=9)
            self.assertTrue(any(isinstance(item, ast.ImportFrom) and item.module == '__future__' for item in tree.body))
            self.assertFalse(any(token.type == tokenize.COMMENT for token in tokenize.generate_tokens(io.StringIO(source).readline)), filename)
            for item in ast.walk(tree):
                if isinstance(item, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertIsNone(ast.get_docstring(item), filename)


if __name__ == '__main__':
    unittest.main()
