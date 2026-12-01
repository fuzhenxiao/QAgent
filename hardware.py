from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from itertools import product
import json
import math
from pathlib import Path
import re
from typing import Any, Optional

import numpy as np
from qiskit import QuantumCircuit, transpile
from qiskit.circuit.library import RZGate
from qiskit.providers.fake_provider import GenericBackendV2
from qiskit.quantum_info import DensityMatrix, Kraus, Statevector, state_fidelity
from qiskit.transpiler import CouplingMap

from stitcher import dump_qasm3, parse_qasm3


@dataclass
class BackendProfile:
    name: str
    num_qubits: int
    coupling_map: list[list[int]]
    basis_gates: list[str]
    single_qubit_error: dict[int, float]
    two_qubit_error: dict[tuple[int, int], float]
    readout_error: dict[int, float]
    t1_us: dict[int, float]
    t2_us: dict[int, float]
    resonance_freq_hz: dict[int, float]
    drift_hz: dict[int, float]
    drive_ports: dict[int, str]


@dataclass
class HardwareReport:
    success: bool
    backend_name: str
    optimization_level: int
    active_physical_qubits: list[int]
    excluded_qubits: list[int]
    transpiled_qasm: str
    defcal_qasm: str
    metrics: dict[str, Any]
    before_calibration: dict[str, Any]
    after_calibration: dict[str, Any]
    fidelity_gain: float
    error: Optional[str] = None


def get_backend_profile(name: str = 'nisq_5q_linear') -> BackendProfile:
    sizes = {'nisq_5q_linear': 5, 'nisq_7q_heavy_hex': 7, 'nisq_27q_falcon': 27,
             'generic_5q': 5, 'generic_7q': 7}
    if name not in sizes:
        raise ValueError(f'Unknown backend: {name}')
    n = sizes[name]
    edges = [(i, i + 1) for i in range(n - 1)]
    if n == 7:
        edges = [(0, 1), (1, 2), (1, 3), (3, 5), (4, 5), (5, 6)]
    if n == 27:
        edges = [(0, 1), (1, 2), (1, 4), (2, 3), (3, 5), (4, 7), (5, 8),
                 (6, 7), (7, 10), (8, 9), (8, 11), (10, 12), (11, 14),
                 (12, 13), (12, 15), (13, 14), (14, 16), (15, 18), (16, 19),
                 (17, 18), (18, 21), (19, 20), (19, 22), (21, 23), (22, 25),
                 (23, 24), (24, 25), (25, 26)]
    coupling = [list(edge) for a, b in edges for edge in ((a, b), (b, a))]
    profile = BackendProfile(name, n, coupling, ['rz', 'sx', 'x', 'cx'],
                             {q: .001 + .0004 * (q % 6) for q in range(n)},
                             {tuple(edge): .01 + .003 * (min(edge) % 6) for edge in coupling},
                             {q: .015 + .006 * (q % 6) for q in range(n)},
                             {q: 120.0 + 5 * (q % 7) for q in range(n)},
                             {q: 80.0 + 8 * (q % 7) for q in range(n)},
                             {q: 5.0e9 + 4.0e7 * q for q in range(n)},
                             {q: 1.5e5 + 5.0e4 * (q % 6) for q in range(n)},
                             {q: f'd{q}' for q in range(n)})
    if name == 'nisq_7q_heavy_hex':
        profile.readout_error[6] = .08
    if n == 27:
        source = (Path(__file__).parent / 'backend_27q.inc').read_text(encoding='utf-8')
        for qubit, frequency in re.findall(r'const float q(\d+)_freq = ([\d.]+);', source):
            profile.resonance_freq_hz[int(qubit)] = float(frequency)
        profile.drive_ports = {q: f'q{q}' for q in range(n)}
    if name.startswith('generic_'):
        backend = GenericBackendV2(num_qubits=n, seed=42)
        profile.coupling_map = [list(edge) for edge in backend.coupling_map.get_edges()]
        profile.basis_gates = [gate for gate in backend.operation_names
                               if gate not in ('measure', 'reset', 'delay')]
        profile.two_qubit_error = {tuple(edge): float(backend.target['cx'][tuple(edge)].error or 0)
                                   for edge in profile.coupling_map}
        for q in range(n):
            props = backend.qubit_properties(q)
            profile.single_qubit_error[q] = float(backend.target['sx'][(q,)].error or 0)
            profile.readout_error[q] = float(backend.target['measure'][(q,)].error or 0)
            profile.t1_us[q], profile.t2_us[q] = props.t1 * 1e6, props.t2 * 1e6
            profile.resonance_freq_hz[q] = props.frequency
        profile.drift_hz = dict.fromkeys(range(n), 0.0)
    return profile


def apply_constraint_file(profile: BackendProfile, constraint_file: str) -> BackendProfile:
    result = deepcopy(profile)
    data = json.loads(Path(constraint_file).read_text(encoding='utf-8'))
    for item in data.get('qubits', []):
        label = item.get('logical_label', f"q{item.get('id', '')}")
        q = int(item['id']) if 'id' in item else int(label.removeprefix('q'))
        if not 0 <= q < profile.num_qubits:
            raise ValueError(f'Constraint qubit outside backend: {label}')
        for field in ('resonance_freq_hz', 'readout_error', 't1_us', 't2_us'):
            if field in item:
                value = float(item[field])
                if not math.isfinite(value) or (not 0 <= value <= 1 if field == 'readout_error' else value <= 0):
                    raise ValueError(f'Invalid {field} for {label}')
                getattr(result, field)[q] = value
        if 'drive_port' in item:
            result.drive_ports[q] = item['drive_port']
        drift = data.get('metadata', {}).get('drift_hz', {}).get(label, result.drift_hz.get(q, 0))
        if not math.isfinite(float(drift)):
            raise ValueError(f'Invalid drift for {label}')
        result.drift_hz[q] = float(drift)
    return result


def generate_multi_qubit_defcal(profile: BackendProfile, target_qubits: Optional[list[int]] = None,
                                min_drift_hz: float = 1.0) -> str:
    if not math.isfinite(min_drift_hz) or min_drift_hz < 0:
        raise ValueError('min_drift_hz must be finite and nonnegative')
    lines = ['defcalgrammar "openpulse";', '', 'cal {']
    ports = set()
    for q in sorted(set(range(profile.num_qubits) if target_qubits is None else target_qubits)):
        if not 0 <= q < profile.num_qubits:
            raise ValueError(f'Unknown physical qubit: {q}')
        drift = profile.drift_hz.get(q, 0.0)
        if abs(drift) < min_drift_hz:
            continue
        port = profile.drive_ports[q]
        if not isinstance(port, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', port):
            raise ValueError(f'Invalid drive port: {port}')
        lines.extend([f'    float base_freq_q{q} = {profile.resonance_freq_hz[q]!r};',
                      f'    float delta_q{q} = {drift!r};',
                      f'    float calibrated_freq_q{q} = base_freq_q{q} + delta_q{q};'])
        if port not in ports:
            lines.append(f'    extern port {port};')
            ports.add(port)
        lines.append(f'    frame fr_q{q} = newframe({port}, calibrated_freq_q{q}, 0.0);')
    return '\n'.join(lines + ['}', ''])


def _layout(profile, width, excluded):
    allowed = set(range(profile.num_qubits)) - set(excluded)
    if width < 1 or width > len(allowed):
        raise ValueError('Not enough available physical qubits')
    adjacency = {q: set() for q in allowed}
    for a, b in profile.coupling_map:
        if a in allowed and b in allowed:
            adjacency[a].add(b)
            adjacency[b].add(a)
    candidates = {frozenset([q]) for q in allowed}
    for _ in range(width - 1):
        candidates = {subset | {q} for subset in candidates
                      for q in set().union(*(adjacency[p] for p in subset)) - subset}
    if not candidates:
        raise ValueError('No connected layout remains after qubit exclusion')
    def score(subset):
        errors = [value for (a, b), value in profile.two_qubit_error.items() if a in subset and b in subset]
        return (sum(profile.readout_error.get(q, 0) for q in subset)
                + (sum(errors) / len(errors) if errors else 0), tuple(sorted(subset)))
    return sorted(min(candidates, key=score))


def _instructions(circuit, physical=None):
    physical = list(range(circuit.num_qubits)) if physical is None else physical
    for item in circuit.data:
        qubits = [physical[circuit.find_bit(q).index] for q in item.qubits]
        if getattr(item.operation, 'blocks', ()):
            for block in item.operation.blocks:
                yield from _instructions(block, qubits)
        else:
            yield item.operation, qubits


def _export(circuit, includes=None):
    portable = circuit.copy()
    portable._layout = None
    return dump_qasm3(portable, includes)


def transpile_for_backend(circuit: QuantumCircuit, profile: BackendProfile, optimization_level: int = 2,
                          exclude_qubits: Optional[list[int]] = None, seed: int = 42) -> tuple[QuantumCircuit, dict[str, Any]]:
    if optimization_level not in range(4):
        raise ValueError('optimization_level must be between 0 and 3')
    excluded = exclude_qubits or []
    if any(type(q) is not int or not 0 <= q < profile.num_qubits for q in excluded):
        raise ValueError('Invalid excluded physical qubit')
    layout = _layout(profile, circuit.num_qubits, excluded)
    coupling = CouplingMap(profile.coupling_map)
    compiled = transpile(circuit, basis_gates=profile.basis_gates, coupling_map=coupling,
                         initial_layout=layout, optimization_level=optimization_level, seed_transpiler=seed)
    active = {q for op, qs in _instructions(compiled) if op.name != 'barrier' for q in qs}
    if not active.issubset(layout):
        restricted = CouplingMap()
        for q in range(profile.num_qubits):
            restricted.add_physical_qubit(q)
        for a, b in profile.coupling_map:
            if a in layout and b in layout:
                restricted.add_edge(a, b)
        compiled = transpile(circuit, basis_gates=profile.basis_gates, coupling_map=restricted,
                             initial_layout=layout, optimization_level=optimization_level, seed_transpiler=seed)
    compiled.metadata = dict(compiled.metadata or {}, hardware_initial_layout=layout)
    gates = [(op, qs) for op, qs in _instructions(compiled) if op.name not in ('measure', 'barrier', 'reset', 'delay')]
    active = sorted({q for op, qs in _instructions(compiled) if op.name != 'barrier' for q in qs})
    baseline = transpile(circuit, basis_gates=profile.basis_gates, optimization_level=optimization_level,
                         seed_transpiler=seed)
    baseline_two = sum(len(qs) == 2 for op, qs in _instructions(baseline) if op.name != 'barrier')
    two = sum(len(qs) == 2 for op, qs in gates)
    metrics = dict(logical_depth=circuit.depth(), transpiled_depth=compiled.depth(), total_gates=len(gates),
                   one_qubit_gates=sum(len(qs) == 1 for op, qs in gates), two_qubit_gates=two,
                   swap_overhead=max(0, two - baseline_two) / 3.0,
                   routing_extra_two_qubit_gates=max(0, two - baseline_two),
                   initial_layout=layout, active_physical_qubits=active, transpiled_qasm=_export(compiled))
    return compiled, metrics


def _duration(operation):
    if operation.name in ('rz', 'p', 'z', 's', 't', 'barrier', 'measure'):
        return 0.0
    if operation.name == 'delay':
        units = {'s': 1, 'ms': 1e-3, 'us': 1e-6, 'ns': 1e-9, 'ps': 1e-12, 'dt': 2.22e-10}
        return float(operation.duration) * units[operation.unit]
    return 300e-9 if operation.num_qubits == 2 else 50e-9


@lru_cache(maxsize=256)
def _depolarizing(width, error):
    paulis = [np.eye(2), np.array([[0, 1], [1, 0]]), np.array([[0, -1j], [1j, 0]]), np.diag([1, -1])]
    matrices = []
    for indices in product(range(4), repeat=width):
        matrix = np.ones((1, 1))
        for index in indices:
            matrix = np.kron(matrix, paulis[index])
        weight = 1 - error if not any(indices) else error / (4 ** width - 1)
        matrices.append(math.sqrt(weight) * matrix)
    return Kraus(matrices)


def _dynamic(circuit):
    measured = False
    for item in circuit.data:
        if item.operation.name == 'reset' or getattr(item.operation, 'blocks', ()):
            return True
        if item.operation.name == 'measure':
            measured = True
        elif measured and item.operation.name != 'barrier':
            return True
    return False


def estimate_noisy_fidelity(logical_circuit: QuantumCircuit, transpiled_circuit: QuantumCircuit,
                            profile: BackendProfile, calibrated: bool = False) -> dict[str, Any]:
    instructions = list(_instructions(transpiled_circuit))
    analytical, drift_active = 1.0, False
    for operation, qubits in instructions:
        if operation.name == 'barrier':
            continue
        if operation.name == 'measure':
            analytical *= 1 - profile.readout_error.get(qubits[0], 0)
            continue
        if len(qubits) == 1 and operation.name not in ('delay', 'reset'):
            analytical *= 1 - profile.single_qubit_error.get(qubits[0], 0)
        elif len(qubits) == 2:
            analytical *= 1 - profile.two_qubit_error.get(tuple(qubits), .02)
        duration = _duration(operation)
        for q in qubits:
            analytical *= math.exp(-duration / (profile.t2_us[q] * 1e-6))
            if not calibrated and profile.drift_hz.get(q, 0) and duration:
                phase = math.tau * profile.drift_hz[q] * duration
                analytical *= math.cos(phase / 2) ** 2
                drift_active = True
    exact = None
    mode = 'analytical_dynamic' if _dynamic(logical_circuit) or _dynamic(transpiled_circuit) else 'analytical_large'
    if logical_circuit.num_qubits <= 5 and mode != 'analytical_dynamic':
        final = (transpiled_circuit.layout.final_index_layout() if transpiled_circuit.layout
                 else list(range(logical_circuit.num_qubits)))
        active = sorted(set(final) | {q for op, qs in instructions if op.name != 'barrier' for q in qs})
        if len(active) <= 5:
            compact = {q: i for i, q in enumerate(active)}
            ideal = Statevector.from_int(0, 2 ** len(active)).evolve(
                logical_circuit.remove_final_measurements(inplace=False), [compact[q] for q in final])
            noisy = DensityMatrix.from_int(0, 2 ** len(active))
            for operation, qubits in instructions:
                if operation.name in ('measure', 'barrier'):
                    continue
                indices = [compact[q] for q in qubits]
                if operation.name != 'delay':
                    noisy = noisy.evolve(operation, indices)
                    error = (profile.single_qubit_error.get(qubits[0], 0) if len(qubits) == 1
                             else profile.two_qubit_error.get(tuple(qubits), .02))
                    noisy = noisy.evolve(_depolarizing(len(qubits), error), indices)
                duration = _duration(operation)
                for q, index in zip(qubits, indices):
                    gamma = 1 - math.exp(-duration / (profile.t1_us[q] * 1e-6))
                    noisy = noisy.evolve(Kraus([np.diag([1, math.sqrt(1 - gamma)]),
                                               np.array([[0, math.sqrt(gamma)], [0, 0]])]), [index])
                    rate = max(0, 1 / (profile.t2_us[q] * 1e-6) - 1 / (2 * profile.t1_us[q] * 1e-6))
                    dephase = (1 - math.exp(-duration * rate)) / 2
                    noisy = noisy.evolve(Kraus([math.sqrt(1 - dephase) * np.eye(2),
                                               math.sqrt(dephase) * np.diag([1, -1])]), [index])
                    if not calibrated and profile.drift_hz.get(q, 0) and duration:
                        noisy = noisy.evolve(RZGate(math.tau * profile.drift_hz[q] * duration), [index])
            exact = float(np.clip(state_fidelity(ideal, noisy), 0, 1))
            mode = 'density_matrix'
    analytical = float(np.clip(analytical, 0, 1))
    return dict(calibrated=calibrated, analytical_fidelity=analytical, density_matrix_fidelity=exact,
                estimated_fidelity=analytical if exact is None else exact,
                drift_penalty_active=drift_active, simulation_mode=mode)


def compile_and_evaluate(stitched_qasm: str, backend_name: str = 'nisq_5q_linear',
                         constraint_file: Optional[str] = None, optimization_level: int = 2,
                         max_readout_error: Optional[float] = None, defcal_out: Optional[str] = None,
                         seed: int = 42) -> HardwareReport:
    report = HardwareReport(False, backend_name, optimization_level, [], [], '', '', {}, {}, {}, 0.0)
    try:
        circuit = parse_qasm3(stitched_qasm)
        profile = get_backend_profile(backend_name)
        if constraint_file:
            profile = apply_constraint_file(profile, constraint_file)
        if max_readout_error is not None and not 0 <= max_readout_error <= 1:
            raise ValueError('max_readout_error must be between 0 and 1')
        before, _ = transpile_for_backend(circuit, profile, optimization_level, seed=seed)
        report.before_calibration = estimate_noisy_fidelity(circuit, before, profile)
        if max_readout_error is not None:
            excluded = [q for q, value in profile.readout_error.items() if value > max_readout_error]
            if profile.num_qubits - len(excluded) >= circuit.num_qubits:
                report.excluded_qubits = sorted(excluded)
        compiled, report.metrics = transpile_for_backend(circuit, profile, optimization_level, report.excluded_qubits, seed)
        report.active_physical_qubits = report.metrics['active_physical_qubits']
        report.defcal_qasm = generate_multi_qubit_defcal(profile, report.active_physical_qubits)
        report.transpiled_qasm = _export(compiled, [Path(defcal_out).name] if defcal_out else None)
        report.metrics['transpiled_qasm'] = report.transpiled_qasm
        report.after_calibration = estimate_noisy_fidelity(circuit, compiled, profile, calibrated=True)
        report.fidelity_gain = round(report.after_calibration['estimated_fidelity'] - report.before_calibration['estimated_fidelity'], 6)
        if defcal_out:
            Path(defcal_out).write_text(report.defcal_qasm, encoding='utf-8')
        report.success = True
    except Exception as exc:
        report.error = str(exc)
    return report
