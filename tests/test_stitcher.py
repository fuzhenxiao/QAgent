from __future__ import annotations

import ast
import contextlib
import io
import json
import math
from pathlib import Path
import re
import tempfile
import tokenize
import unittest
from unittest.mock import Mock, patch

import numpy as np
from qiskit import QuantumCircuit
from qiskit.quantum_info import Operator, Statevector

import cli
from Orchestrator import Orchestrator
from PlanAgent import Plan_Agent
from stitcher import classify_edge_transfer, dump_qasm3, parse_qasm3, stitch_workflow, verify_stitched_circuit

ROOT = Path(__file__).resolve().parents[1]


def kernel(name, size):
    return (ROOT / 'kernels' / name / 'qasm_circuit' / f'{name}_n{size}.qasm').read_text()


def qasm(size, operations='', bits=0):
    classical = f'bit[{bits}] c;' if bits else ''
    return f'OPENQASM 3.0; include "stdgates.inc"; qubit[{size}] q; {classical} {operations}'


def workflow(artifacts, edges):
    plan = {'nodes': [{'id': nid} for nid in artifacts], 'edges': edges}
    return plan, {nid: {'code': code, 'success': True} for nid, code in artifacts.items()}


def edge(source, target, mode='quantum', **kwargs):
    return dict(source=source, target=target, transfer_mode=mode, **kwargs)


class ParserTests(unittest.TestCase):
    def test_all_real_small_kernel_files_without_import_plugin(self):
        families, files = set(), []
        for path in sorted((ROOT / 'kernels').glob('*/qasm_circuit/*.qasm')):
            text = path.read_text()
            width = sum(map(int, re.findall(r'qubit\[(\d+)\]', text)))
            if 2 <= width <= 4 or re.search(r'_n[234]\.qasm$', path.name):
                files.append(path)
        with patch('stitcher.importlib.util.find_spec', return_value=None):
            for path in files:
                with self.subTest(path=path):
                    circuit = parse_qasm3(path.read_text())
                    self.assertGreater(circuit.num_qubits, 0)
                    self.assertGreater(len(circuit.data), 0)
                    families.add(path.parents[1].name)
        self.assertEqual(len(families), 12)
        self.assertGreaterEqual(len(files), 35)

    def test_opaque_oracle_is_not_fabricated(self):
        circuit = parse_qasm3(kernel('grover', 2))
        self.assertEqual(circuit.metadata['unresolved_gates'], ['Oracle'])
        result = stitch_workflow(*workflow({'a': kernel('grover', 2)}, []))
        self.assertFalse(result.success)
        self.assertIn('Unresolved oracle.inc', result.error)
        defined = kernel('grover', 2).replace('include "oracle.inc";', 'gate Oracle a,b { cz a,b; }')
        result = stitch_workflow(*workflow({'a': defined}, []))
        self.assertTrue(result.success, result.error)

    def test_nested_parameterized_gates_and_safe_expressions(self):
        text = '''OPENQASM 3.0;
include "stdgates.inc";
gate inner(theta) a { ry(theta/2) a; }
gate outer(phi) a,b { inner(-phi) a; cp(3*pi/8) a,b; }
qubit[2] q;
outer(pi/2) q[0],q[1];
rz(1.5707963) q[1];
'''
        actual = parse_qasm3(text)
        expected = QuantumCircuit(2)
        expected.ry(-math.pi / 4, 0)
        expected.cp(3 * math.pi / 8, 0, 1)
        expected.rz(1.5707963, 1)
        self.assertTrue(Operator(actual).equiv(Operator(expected)))
        for expression in ('__import__("os")', 'pi.__class__', '[0][0]'):
            with self.subTest(expression=expression), self.assertRaises((ValueError, SyntaxError)):
                parse_qasm3(qasm(1, f'rx({expression}) q[0];'))

    def test_all_standard_gates_and_roundtrip(self):
        operations = '''U(pi/2,0,pi) q[0]; u(0,0,pi/4) q[1];
u1(pi/4) q[0]; u2(0,pi) q[0]; u3(pi/2,0,pi) q[0];
p(pi/4) q[0]; cp(pi/4) q[0],q[1]; h q[0]; x q[0]; y q[0]; z q[0];
s q[0]; sdg q[0]; t q[0]; tdg q[0]; sx q[0]; sxdg q[0];
rx(pi/4) q[0]; ry(pi/4) q[0]; rz(pi/4) q[0];
cx q[0],q[1]; cy q[0],q[1]; cz q[0],q[1]; ch q[0],q[1];
crx(pi/4) q[0],q[1]; cry(pi/4) q[0],q[1]; crz(pi/4) q[0],q[1];
cu(pi/2,0,pi,0) q[0],q[1]; cu1(pi/4) q[0],q[1]; cu3(pi/2,0,pi) q[0],q[1];
swap q[0],q[1]; ccx q[0],q[1],q[2]; cswap q[0],q[1],q[2];
mcx q[0],q[1],q[2],q[3]; barrier q;'''
        circuit = parse_qasm3(qasm(4, operations))
        verification = verify_stitched_circuit(circuit, dump_qasm3(circuit), shots=64)
        self.assertTrue(verification['passed'], verification['error'])

    def test_qasm2_measurements_registers_and_conditions(self):
        text = '''OPENQASM 2.0; include "qelib1.inc";
qreg q[2]; creg c[2]; x q[0]; measure q -> c;
if (c==1) x q[1]; measure q[1] -> c[1];'''
        circuit = parse_qasm3(text)
        result = verify_stitched_circuit(circuit, dump_qasm3(circuit), shots=64)
        self.assertTrue(result['passed'], result['error'])
        self.assertEqual(result['counts'], {'11': 64})
        circuit = parse_qasm3(qasm(2, 'x q[0]; c = measure q; if (c[0] == 1) x q[1]; if (c[1]) z q[0];', 2))
        self.assertEqual(circuit.count_ops()['if_else'], 2)

    def test_if_else_nested_control_and_reset(self):
        text = qasm(2, '''x q[0]; c[0] = measure q[0];
if (c[0]) { if (c[1] == 0) { x q[1]; } } else { z q[1]; }
reset q[0]; c[0] = measure q[0]; c[1] = measure q[1];''', 2)
        circuit = parse_qasm3(text)
        result = verify_stitched_circuit(circuit, dump_qasm3(circuit), shots=32)
        self.assertTrue(result['passed'], result['error'])
        self.assertEqual(result['counts'], {'10': 32})

    def test_invalid_qasm_fails(self):
        cases = ['', 'qubit[1] q;', qasm(1, 'unknown q[0];'), qasm(1, 'x q[9];'),
                 qasm(1, 'x q[0]'), qasm(1, 'if (missing) x q[0];'),
                 'OPENQASM 3.0; gate recurse a { recurse a; } qubit q; recurse q;']
        for text in cases:
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_qasm3(text)

    def test_defcal_includes_and_global_phase(self):
        circuit = QuantumCircuit(1, global_phase=0.23)
        circuit.h(0)
        text = dump_qasm3(circuit, ['backend.inc', 'pulse.inc', 'backend.inc'])
        self.assertIn('include "stdgates.inc";\ninclude "backend.inc";\ninclude "pulse.inc";', text)
        parsed = parse_qasm3(text)
        self.assertTrue(np.allclose(Statevector(circuit).data, Statevector(parsed).data))
        with self.assertRaises(ValueError):
            dump_qasm3(circuit, ['bad"; x q[0];'])


class StitcherTests(unittest.TestCase):
    def test_edge_classification(self):
        for description in ('classical result', 'measured bits', 'bitstring', 'parameter passing', 'feed-forward'):
            self.assertEqual(classify_edge_transfer({'description': description}), 'classical')
        self.assertEqual(classify_edge_transfer({'description': 'direct state transfer'}), 'quantum')
        self.assertEqual(classify_edge_transfer({'transfer_mode': 'quantum', 'description': 'measured'}), 'quantum')

    def test_two_kernel_quantum_transfers(self):
        for first, second in [('ghz', 'permutation'), ('w_state', 'qft')]:
            with self.subTest(first=first):
                result = stitch_workflow(*workflow({'a': kernel(first, 3), 'b': kernel(second, 3)}, [edge('a', 'b')]))
                self.assertTrue(result.success, result.error)
                self.assertEqual((result.naive_total_qubits, result.stitched_total_qubits, result.qubits_saved), (6, 3, 3))
                self.assertEqual(result.node_qubit_mapping['a'], result.node_qubit_mapping['b'])
                self.assertTrue(result.verification['roundtrip_ok'])
                self.assertEqual(result.verification['simulation_mode'], 'statevector')
                self.assertTrue(result.verification['passed'])
                expected = parse_qasm3(kernel(first, 3)).remove_final_measurements(inplace=False)
                expected.compose(parse_qasm3(kernel(second, 3)).remove_final_measurements(inplace=False), inplace=True)
                actual = result.circuit.remove_final_measurements(inplace=False)
                self.assertTrue(Statevector(actual).equiv(Statevector(expected)))

    def test_source_terminal_measurements_are_stripped(self):
        source = qasm(2, 'h q[0]; cx q[0],q[1]; c = measure q;', 2)
        target = qasm(2, 'cx q[0],q[1]; h q[0];')
        result = stitch_workflow(*workflow({'a': source, 'b': target}, [edge('a', 'b')]))
        self.assertTrue(result.success, result.error)
        self.assertNotIn('measure', result.circuit.count_ops())
        self.assertEqual(result.verification['simulation_mode'], 'statevector')
        self.assertAlmostEqual(result.verification['quantum_probabilities']['00'], 1)

    def test_classical_reuse_and_no_reuse(self):
        plan, results = workflow({'a': kernel('qrng', 2), 'b': kernel('ghz', 2)}, [edge('a', 'b', 'classical')])
        for reuse, width in [(True, 2), (False, 4)]:
            result = stitch_workflow(plan, results, reuse_qubits=reuse, shots=64)
            self.assertTrue(result.success, result.error)
            self.assertEqual(result.stitched_total_qubits, width)
            self.assertIn('if (c[', result.stitched_qasm)
            self.assertEqual(result.verification['simulation_mode'], 'dynamic_trajectory')
            self.assertEqual(sum(result.verification['counts'].values()), 64)
            self.assertEqual(result.circuit.count_ops().get('reset', 0), 2 if reuse else 0)
            repeated = stitch_workflow(plan, results, reuse_qubits=reuse, shots=64)
            self.assertEqual(repeated.verification['counts'], result.verification['counts'])

    def test_feed_forward_values_and_synthesized_measurements(self):
        plan, results = workflow({'a': qasm(2, 'x q[0];'), 'b': qasm(2, 'c = measure q;', 2)}, [edge('a', 'b', 'classical')])
        result = stitch_workflow(plan, results, shots=32)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.verification['counts'], {'0101': 32})
        self.assertEqual(len(result.edge_transfers[0]['classical_bits']), 2)

    def test_three_and_four_kernel_chains(self):
        for names in [('ghz', 'permutation', 'qft'), ('ghz', 'permutation', 'cluster', 'qft')]:
            plan, results = workflow({str(i): kernel(name, 3) for i, name in enumerate(names)}, [edge(str(i), str(i + 1)) for i in range(len(names) - 1)])
            plan['nodes'].reverse()
            result = stitch_workflow(plan, results)
            self.assertTrue(result.success, result.error)
            self.assertEqual(result.stitched_total_qubits, 3)
            self.assertEqual(result.qubits_saved, (len(names) - 1) * 3)

    def test_branching_and_fan_in_shared_state(self):
        plan, results = workflow({nid: kernel(name, 3) for nid, name in [('a', 'ghz'), ('b', 'permutation'), ('c', 'cluster'), ('d', 'qft')]},
                                 [edge('a', 'b'), edge('a', 'c'), edge('b', 'd'), edge('c', 'd')])
        result = stitch_workflow(plan, results)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.stitched_total_qubits, 3)
        self.assertEqual(len(result.edge_transfers), 4)
        self.assertTrue(all(value == [0, 1, 2] for value in result.node_qubit_mapping.values()))

    def test_branch_terminal_measurements_preserve_live_shared_state(self):
        plan, results = workflow({'a': qasm(1, 'h q[0];'),
                                  'b': qasm(1, 'c = measure q;', 1),
                                  'c': qasm(1, 'h q[0];')},
                                 [edge('a', 'b'), edge('a', 'c')])
        result = stitch_workflow(plan, results)
        self.assertTrue(result.success, result.error)
        self.assertNotIn('measure', result.circuit.count_ops())
        self.assertEqual(result.verification['simulation_mode'], 'statevector')
        self.assertAlmostEqual(result.verification['quantum_probabilities']['0'], 1)

    def test_distinct_quantum_sources_fan_in(self):
        plan, results = workflow({'a': qasm(1, 'x q[0];'), 'b': qasm(1, 'h q[0];'), 'c': qasm(2, 'cx q[0],q[1];')}, [edge('a', 'c'), edge('b', 'c')])
        result = stitch_workflow(plan, results)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.stitched_total_qubits, 2)
        self.assertEqual(result.node_qubit_mapping['c'], [0, 1])
        self.assertAlmostEqual(result.verification['quantum_probabilities']['01'], .5)
        self.assertAlmostEqual(result.verification['quantum_probabilities']['11'], .5)

    def test_independent_nodes_reset_and_preserve_live_branch(self):
        plan, results = workflow({'a': qasm(1, 'x q[0];'), 'dead': qasm(1, 'x q[0];'), 'b': qasm(1, 'x q[0];'), 'c': qasm(1, 'x q[0];')}, [edge('a', 'c')])
        result = stitch_workflow(plan, results, shots=16)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.stitched_total_qubits, 2)
        self.assertEqual(result.node_qubit_mapping['a'], result.node_qubit_mapping['c'])
        self.assertEqual(result.node_qubit_mapping['dead'], result.node_qubit_mapping['b'])
        self.assertNotEqual(result.node_qubit_mapping['a'], result.node_qubit_mapping['b'])
        self.assertEqual(result.circuit.count_ops()['reset'], 1)

    def test_partial_quantum_transfer(self):
        plan, results = workflow({'a': qasm(3, 'x q[2]; c = measure q;', 3), 'b': qasm(2, 'x q[1];')},
                                 [edge('a', 'b', source_qubits=[2], target_qubits=[1])])
        result = stitch_workflow(plan, results, shots=16)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.node_qubit_mapping['b'][1], 2)
        self.assertEqual(result.circuit.count_ops()['measure'], 2)

    def test_cycle_missing_invalid_and_conflicting_outputs(self):
        plan, results = workflow({'a': qasm(2), 'b': qasm(2)}, [edge('a', 'b'), edge('b', 'a')])
        self.assertIn('cycle', stitch_workflow(plan, results).error)
        plan['edges'] = [edge('a', 'missing')]
        self.assertIn('endpoint', stitch_workflow(plan, results).error)
        plan['edges'] = []
        del results['b']
        self.assertIn('node b', stitch_workflow(plan, results).error)
        results['b'] = {'code': 'OPENQASM 3.0;'}
        self.assertFalse(stitch_workflow(plan, results).success)
        plan, results = workflow({'a': qasm(1), 'b': qasm(1), 'c': qasm(1)}, [edge('a', 'b'), edge('a', 'c', 'classical')])
        self.assertIn('both coherent', stitch_workflow(plan, results).error)

    def test_disjoint_mixed_quantum_and_classical_outputs(self):
        plan, results = workflow({'a': qasm(2, 'h q[0]; x q[1]; c = measure q;', 2),
                                  'b': qasm(1, 'h q[0];'), 'c': qasm(1, 'c = measure q;', 1)},
                                 [edge('a', 'b', source_qubits=[0]), edge('a', 'c', 'classical', source_qubits=[1])])
        result = stitch_workflow(plan, results, shots=16)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.verification['counts'], {'110': 16})
        self.assertEqual(result.node_qubit_mapping['a'][0], result.node_qubit_mapping['b'][0])

    def test_skip_verification_and_invalid_shots(self):
        plan, results = workflow({'a': qasm(1, 'h q[0];')}, [])
        result = stitch_workflow(plan, results, verify=False)
        self.assertTrue(result.success)
        self.assertTrue(result.verification['skipped'])
        result = stitch_workflow(plan, results, shots=0)
        self.assertFalse(result.success)
        self.assertIn('shots', result.error)

    def test_verification_rejects_changed_roundtrip(self):
        circuit = parse_qasm3(qasm(1, 'h q[0];'))
        result = verify_stitched_circuit(circuit, qasm(1, 'x q[0];'))
        self.assertFalse(result['passed'])
        self.assertIn('differs', result['error'])
        result = verify_stitched_circuit(circuit, 'invalid')
        self.assertFalse(result['roundtrip_ok'])


class IntegrationTests(unittest.TestCase):
    def test_solver_params_and_legacy_signatures(self):
        class Parameterized:
            def solve(self, algo, qubit_num, params=None):
                return algo, qubit_num, params

        class Legacy:
            def solve_standard(self, algo, qubit_num):
                return algo, qubit_num

        class Keywords:
            def __call__(self, **kwargs):
                return kwargs

        self.assertEqual(Orchestrator._call_solver(Parameterized(), 'permutation', 3, {'shift': 1}), ('permutation', 3, {'shift': 1}))
        self.assertEqual(Orchestrator._call_solver(Legacy(), 'ghz', 2, {'shift': 1}), ('ghz', 2))
        self.assertEqual(Orchestrator._call_solver(Keywords(), 'ghz', 2, {})['params'], {})

    def test_planner_prompts_preserve_params(self):
        llm = Mock()
        plan = {'nodes': [{'id': 'a', 'name': 'permutation', 'params': {'shift': 1}}], 'edges': []}
        llm.generate.return_value = json.dumps(plan)
        planner = Plan_Agent(llm, Mock())
        self.assertEqual(planner.decompose('shift')['nodes'][0]['params'], {'shift': 1})
        self.assertIn('params', llm.generate.call_args.args[1])
        with patch.object(planner, '_collect_related_schemas', return_value=''):
            self.assertEqual(planner.enrich(plan, 'shift')['nodes'][0]['params'], {'shift': 1})
        self.assertIn('"params": {}', llm.generate.call_args.args[1])

    def test_orchestrator_payload_report_and_disable(self):
        orchestrator = Orchestrator.__new__(Orchestrator)
        plan = {'nodes': [{'id': 'a', 'name': 'ghz', 'logical_parameter': 3},
                          {'id': 'b', 'name': 'permutation', 'logical_parameter': 3, 'params': {'shift': 1}}],
                'edges': [edge('a', 'b')]}
        orchestrator.planner = Mock()
        orchestrator.planner.decompose.return_value = plan
        orchestrator.planner.enrich.return_value = plan
        orchestrator.planner.build_dispatch_plan.return_value = {'a': {'route': 'guided'}, 'b': {'route': 'tools'}}
        orchestrator.guided, orchestrator.tools = Mock(), Mock()
        orchestrator.guided.solve_standard.return_value = (kernel('ghz', 3), 'passed', True)
        orchestrator.tools.solve_standard.return_value = (kernel('permutation', 3), 'passed', True)
        with contextlib.redirect_stdout(io.StringIO()):
            payload = orchestrator.run('GHZ followed by a shift')
        self.assertTrue(payload['stitched']['success'])
        self.assertEqual(payload['stitched']['qubits_saved'], 3)
        json.dumps(payload)
        orchestrator.tools.solve_standard.assert_called_once_with(algo='permutation', qubit_num=3, params={'shift': 1})
        for title in ('Naive vs Stitched Qubits (Saved)', 'Stitched End-to-End OpenQASM 3.0', 'End-to-End Verification'):
            self.assertIn(title, payload['final_report'])
        with contextlib.redirect_stdout(io.StringIO()):
            payload = orchestrator.run('GHZ followed by a shift', stitch=False)
        self.assertNotIn('stitched', payload)

    def test_cli_inline_file_and_enriched_formats(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            folder = Path(directory)
            source = folder / 'source.qasm'
            source.write_text(kernel('qrng', 2))
            plan, results = workflow({'a': kernel('qrng', 2), 'b': kernel('ghz', 2)}, [edge('a', 'b', 'classical')])
            inline = {'nodes': [{'id': 'a', 'qasm_file': 'source.qasm'}, {'id': 'b', 'qasm': kernel('ghz', 2)}], 'edges': plan['edges']}
            for document in (inline, {'enriched_plan': plan, 'results': results}):
                plan_file, out = folder / 'plan.json', folder / 'stitched.qasm'
                plan_file.write_text(json.dumps(document))
                for options, width in [([], 2), (['--no-reuse'], 4)]:
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        status = cli.main(['stitch', '--plan', str(plan_file), '--out', str(out), '--shots', '32'] + options)
                    self.assertEqual(status, 0, output.getvalue())
                    summary = json.loads(output.getvalue())
                    self.assertEqual(summary['stitched_total_qubits'], width)
                    self.assertEqual(sum(summary['verification']['counts'].values()), 32)
                    self.assertEqual(parse_qasm3(out.read_text()).num_qubits, width)
            plan_file.write_text(json.dumps({'nodes': [{'id': 'a', 'qasm': 'invalid'}]}))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(['stitch', '--plan', str(plan_file)]), 1)

    def test_python39_no_comments_or_docstrings(self):
        for filename in ('stitcher.py', 'tests/test_stitcher.py', 'PlanAgent.py', 'Orchestrator.py', 'cli.py'):
            source = (ROOT / filename).read_text()
            tree = ast.parse(source, feature_version=9)
            self.assertTrue(any(isinstance(item, ast.ImportFrom) and item.module == '__future__' for item in tree.body))
            self.assertFalse(any(item.type == tokenize.COMMENT for item in tokenize.generate_tokens(io.StringIO(source).readline)), filename)
            for item in ast.walk(tree):
                if isinstance(item, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertIsNone(ast.get_docstring(item), filename)


if __name__ == '__main__':
    unittest.main()
