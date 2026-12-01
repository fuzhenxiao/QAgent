from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
from statistics import mean
from time import perf_counter
from typing import Any

from hardware import compile_and_evaluate
from stitcher import parse_qasm3, stitch_workflow


def _resolve(path, base):
    candidate = Path(path)
    return candidate if candidate.is_absolute() else base / candidate


def run_benchmark_suite(suite_path='benchmarks/multi_kernel_suite.json', backend_name='nisq_5q_linear',
                        output_dir=None, seed=42) -> dict[str, Any]:
    suite_file = Path(suite_path)
    document = json.loads(suite_file.read_text(encoding='utf-8'))
    tasks = document['tasks']
    if not isinstance(tasks, list) or not tasks:
        raise ValueError('Benchmark suite must contain a nonempty tasks list')
    records = []
    for task in tasks:
        started = perf_counter()
        nodes = task.get('nodes', [])
        record = dict(id=task.get('id', ''), num_kernels=len(nodes), naive_qubits=0, stitched_qubits=0,
                      qubits_saved=0, e2e_verified=False, transpiled_depth=0, two_qubit_gates=0,
                      before_fidelity=None, after_fidelity=None, fidelity_gain=None, elapsed_ms=0,
                      passed=False, error=None)
        try:
            if not 2 <= len(nodes) <= 4:
                raise ValueError('Each task must contain 2 to 4 kernels')
            results = {}
            for node in nodes:
                source = _resolve(node['qasm_file'], suite_file.parent).read_text(encoding='utf-8')
                width = parse_qasm3(source).num_qubits
                if not 2 <= width <= 4:
                    raise ValueError(f"Kernel {node['id']} must use 2 to 4 qubits")
                results[node['id']] = dict(qasm=source, success=True)
            stitched = stitch_workflow(task, results, reuse_qubits=True, seed=seed)
            record.update(naive_qubits=stitched.naive_total_qubits, stitched_qubits=stitched.stitched_total_qubits,
                          qubits_saved=stitched.qubits_saved, e2e_verified=bool(stitched.verification.get('passed')))
            if not stitched.success:
                raise ValueError(stitched.error)
            if not 2 <= stitched.stitched_total_qubits <= 4:
                raise ValueError('Stitched circuit must use 2 to 4 qubits')
            constraint = task.get('constraint_file')
            hardware = compile_and_evaluate(stitched.stitched_qasm, backend_name=backend_name,
                                            constraint_file=str(_resolve(constraint, suite_file.parent)) if constraint else None,
                                            seed=seed)
            record['hardware'] = asdict(hardware)
            if not hardware.success:
                raise ValueError(hardware.error)
            record.update(transpiled_depth=hardware.metrics['transpiled_depth'],
                          two_qubit_gates=hardware.metrics['two_qubit_gates'],
                          before_fidelity=hardware.before_calibration['estimated_fidelity'],
                          after_fidelity=hardware.after_calibration['estimated_fidelity'],
                          fidelity_gain=hardware.fidelity_gain,
                          simulation_mode=hardware.after_calibration['simulation_mode'],
                          passed=record['e2e_verified'])
        except Exception as exc:
            record['error'] = str(exc)
        record['elapsed_ms'] = round((perf_counter() - started) * 1000, 3)
        records.append(record)
    passed = [record for record in records if record['passed']]
    summary = dict(total_tasks=len(records), passed_tasks=len(passed), failed_tasks=len(records) - len(passed),
                   total_kernels=sum(record['num_kernels'] for record in records),
                   total_naive_qubits=sum(record['naive_qubits'] for record in records),
                   total_stitched_qubits=sum(record['stitched_qubits'] for record in records),
                   total_qubits_saved=sum(record['qubits_saved'] for record in records),
                   total_elapsed_ms=round(sum(record['elapsed_ms'] for record in records), 3))
    for field in ('transpiled_depth', 'two_qubit_gates', 'before_fidelity', 'after_fidelity', 'fidelity_gain'):
        summary['mean_' + field] = round(mean(record[field] for record in passed), 6) if passed else None
    report = dict(backend_name=backend_name, seed=seed, suite_path=str(suite_file), summary=summary, tasks=records)
    if output_dir is not None:
        folder = Path(output_dir)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'benchmark_report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        lines = ['# QAgent v0.4 Multi-Kernel Benchmark', '',
                 f"Backend: `{backend_name}` · Seed: {seed} · Passed: {len(passed)}/{len(records)}", '',
                 '| Task | Kernels | Naive | Stitched | Saved | E2E | Depth | 2Q gates | Before | After | Gain | ms | Passed |',
                 '|---|---:|---:|---:|---:|:---:|---:|---:|---:|---:|---:|---:|:---:|']
        for record in records:
            values = [str(record[field]) for field in ('id', 'num_kernels', 'naive_qubits', 'stitched_qubits', 'qubits_saved')]
            values += ['yes' if record['e2e_verified'] else 'no', str(record['transpiled_depth']), str(record['two_qubit_gates'])]
            values += ['—' if record[field] is None else f'{record[field]:.6f}' for field in ('before_fidelity', 'after_fidelity', 'fidelity_gain')]
            values += [f"{record['elapsed_ms']:.1f}", 'yes' if record['passed'] else 'no']
            lines.append('| ' + ' | '.join(values) + ' |')
        lines += ['', f"Total qubits saved across tasks: {summary['total_qubits_saved']}", '',
                  'Static circuits report pre-measurement density-matrix state fidelity. Dynamic circuits use an analytical estimate including readout errors; these measures are not directly interchangeable.', '',
                  'Calibration removes the modeled detuning. Gate errors and decoherence remain; this is an offline prediction, not a hardware measurement.']
        for record in records:
            if record['error']:
                lines += ['', f"- {record['id']}: {record['error']}"]
        (folder / 'benchmark_report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return report
