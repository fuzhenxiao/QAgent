from __future__ import annotations

import ast
from collections import Counter, deque
from dataclasses import dataclass
import importlib.util
import math
import operator
import re
from typing import Any, Optional

from qiskit import ClassicalRegister, QuantumCircuit, QuantumRegister, qasm3
from qiskit.circuit import Gate
from qiskit.quantum_info import Statevector
import numpy as np


@dataclass
class StitchResult:
    success: bool
    stitched_qasm: str
    circuit: Optional[Any]
    naive_total_qubits: int
    stitched_total_qubits: int
    qubits_saved: int
    node_qubit_mapping: dict[str, list[int]]
    edge_transfers: list[dict[str, Any]]
    verification: dict[str, Any]
    error: Optional[str] = None


def _angle(expression, parameters=None):
    names = dict(pi=math.pi, tau=math.tau, e=math.e)
    names.update(parameters or {})
    binary = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
              ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod}
    functions = {name: getattr(math, name) for name in ('sin', 'cos', 'tan', 'acos', 'asin', 'atan', 'sqrt', 'exp', 'log')}

    def visit(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return float(node.value)
        if isinstance(node, ast.Name) and node.id in names:
            return names[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            return visit(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
        if isinstance(node, ast.BinOp) and type(node.op) in binary:
            return binary[type(node.op)](visit(node.left), visit(node.right))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in functions and not node.keywords:
            return functions[node.func.id](*(visit(arg) for arg in node.args))
        raise ValueError(f'Unsupported angle expression: {expression}')

    result = float(visit(ast.parse(expression.replace('^', '**'), mode='eval').body))
    if not math.isfinite(result):
        raise ValueError('Angles must be finite')
    return result


def _comma_split(text):
    parts, start, depth = [], 0, 0
    for index, char in enumerate(text):
        if char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
        elif char == ',' and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    if text[start:].strip():
        parts.append(text[start:].strip())
    return parts


def _statements(text):
    result, position = [], 0
    while position < len(text):
        if text[position].isspace() or text[position] == ';':
            position += 1
            continue
        start = position
        while position < len(text) and text[position] not in ';{}':
            position += 1
        if position == len(text) or text[position] == '}':
            raise ValueError(f'Unterminated QASM statement: {text[start:position]}')
        header = text[start:position].strip()
        if text[position] == ';':
            result.append((header, None))
            position += 1
            continue
        position += 1
        start, depth = position, 1
        while position < len(text) and depth:
            depth += (text[position] == '{') - (text[position] == '}')
            position += 1
        if depth:
            raise ValueError('Unclosed QASM block')
        result.append((header, _statements(text[start:position - 1])))
    return result


def _native_parse(qasm_text):
    source = re.sub(r'/\*.*?\*/|//[^\n]*', '', qasm_text, flags=re.S)
    statements = _statements(source)
    if not statements or not re.fullmatch(r'OPENQASM\s+[23](?:\.0)?', statements[0][0]):
        raise ValueError('Expected OPENQASM 2.0 or 3.0 header')
    circuit = QuantumCircuit()
    quantum, classical, gates = {}, {}, {}
    oracle_template = bool(re.search(r'include\s+"oracle\.inc"', source))
    unresolved = set()
    for header, body in statements:
        if header.startswith('gate '):
            match = re.fullmatch(r'gate\s+(\w+)\s*(?:\((.*?)\))?\s+(.+)', header, re.S)
            if not match or body is None:
                raise ValueError(f'Invalid gate definition: {header}')
            name, parameters, operands = match.groups()
            if name in gates:
                raise ValueError(f'Duplicate gate: {name}')
            gates[name] = (_comma_split(parameters or ''), _comma_split(operands), body)

    def resolve(operand, registers, bindings=None):
        operand = operand.strip()
        if bindings is not None and operand in bindings:
            return [bindings[operand]]
        match = re.fullmatch(r'(\w+)(?:\[(\d+)\])?', operand)
        if not match or match[1] not in registers:
            raise ValueError(f'Unknown QASM operand: {operand}')
        register = registers[match[1]]
        if match[2] is None:
            return list(register)
        index = int(match[2])
        if index >= len(register):
            raise ValueError(f'QASM index out of range: {operand}')
        return [register[index]]

    def condition(expression):
        inverted = re.fullmatch(r'\s*!\s*(\w+(?:\[\d+\])?)\s*', expression)
        if inverted:
            expression = inverted[1] + ' == 0'
        match = re.fullmatch(r'\s*(\w+(?:\[\d+\])?)\s*(?:==\s*(\d+|true|false))?\s*', expression)
        if not match:
            raise ValueError(f'Unsupported classical condition: {expression}')
        bits = resolve(match[1], classical)
        value = 1 if match[2] in (None, 'true') else 0 if match[2] == 'false' else int(match[2])
        target = bits[0] if '[' in match[1] else classical[match[1]]
        return target, value

    def execute(items, bindings=None, parameters=None, stack=()):
        index = 0
        while index < len(items):
            header, body = items[index]
            index += 1
            if header.startswith(('OPENQASM ', 'include ', 'gate ')):
                if bindings is not None:
                    raise ValueError('Declarations are not allowed inside gates')
                continue
            declaration = re.fullmatch(r'(qubit|bit)(?:\[(\d+)\])?\s+(\w+)|(qreg|creg)\s+(\w+)\[(\d+)\]', header)
            if declaration:
                if bindings is not None:
                    raise ValueError('Registers are not allowed inside gates')
                kind, size, name, legacy, legacy_name, legacy_size = declaration.groups()
                name, size = name or legacy_name, int(size or legacy_size or 1)
                is_quantum = (kind or legacy) in ('qubit', 'qreg')
                register = (QuantumRegister if is_quantum else ClassicalRegister)(size, name)
                if name in quantum or name in classical:
                    raise ValueError(f'Duplicate register: {name}')
                (quantum if is_quantum else classical)[name] = register
                circuit.add_register(register)
                continue
            conditional = re.fullmatch(r'if\s*\(([^()]*)\)\s*(.*)', header, re.S)
            if conditional:
                if bindings is not None:
                    raise ValueError('Classical control is not allowed inside gates')
                with circuit.if_test(condition(conditional[1])) as otherwise:
                    execute(body if body is not None else [(conditional[2], None)])
                if index < len(items) and items[index][0] == 'else':
                    with otherwise:
                        execute(items[index][1])
                    index += 1
                continue
            if body is not None:
                raise ValueError(f'Unsupported QASM block: {header}')
            measured = re.fullmatch(r'(.+?)\s*=\s*measure\s+(.+)|measure\s+(.+?)\s*->\s*(.+)', header)
            if measured:
                if bindings is not None:
                    raise ValueError('Measurement is not allowed inside gates')
                destination, operand = (measured[1], measured[2]) if measured[1] else (measured[4], measured[3])
                qb, cb = resolve(operand, quantum), resolve(destination, classical)
                if len(qb) != len(cb):
                    raise ValueError('Measurement register sizes differ')
                circuit.measure(qb, cb)
                continue
            match = re.fullmatch(r'(\w+)\s*(?:\((.*)\))?\s*(.*?)', header, re.S)
            if not match:
                raise ValueError(f'Invalid QASM operation: {header}')
            name, arguments, operands = match.groups()
            values = [_angle(arg, parameters) for arg in _comma_split(arguments or '')]
            groups = [resolve(arg, quantum, bindings) for arg in _comma_split(operands)]
            if name == 'gphase':
                if len(values) != 1 or groups:
                    raise ValueError('Invalid global phase')
                circuit.global_phase += values[0]
                continue
            if name == 'barrier':
                circuit.barrier(*[bit for group in groups for bit in group])
                continue
            if not groups:
                raise ValueError(f'Gate has no qubit operands: {name}')
            width = max(map(len, groups))
            if any(len(group) not in (1, width) for group in groups):
                raise ValueError('Incompatible register broadcasting')
            for offset in range(width):
                qubits = [group[offset if len(group) > 1 else 0] for group in groups]
                if len(set(qubits)) != len(qubits):
                    raise ValueError(f'Duplicate gate operands: {name}')
                if name in gates:
                    if name in stack:
                        raise ValueError(f'Recursive gate definition: {name}')
                    formals, wires, instructions = gates[name]
                    if len(values) != len(formals) or len(qubits) != len(wires):
                        raise ValueError(f'Wrong arguments for custom gate: {name}')
                    execute(instructions, dict(zip(wires, qubits)), dict(zip(formals, values)), stack + (name,))
                elif name in ('U', 'u', 'u3'):
                    circuit.u(*values, *qubits)
                elif name == 'u2':
                    circuit.u(math.pi / 2, *values, *qubits)
                elif name in ('u1', 'cu1'):
                    getattr(circuit, 'p' if name == 'u1' else 'cp')(*values, *qubits)
                elif name == 'cu3':
                    circuit.cu(*values, 0, *qubits)
                elif name == 'mcx':
                    circuit.mcx(qubits[:-1], qubits[-1])
                elif name in {'id', 'p', 'cp', 'h', 'x', 'y', 'z', 's', 'sdg', 't', 'tdg', 'sx', 'sxdg', 'rx', 'ry', 'rz', 'cx', 'cy', 'cz', 'ch', 'crx', 'cry', 'crz', 'cu', 'swap', 'ccx', 'cswap', 'reset'}:
                    if bindings is not None and name == 'reset':
                        raise ValueError('Reset is not allowed inside gates')
                    getattr(circuit, name)(*values, *qubits)
                elif oracle_template and (name in ('Oracle', 'Psi') or re.fullmatch(r'CU_\d+', name)):
                    circuit.append(Gate(name, len(qubits), values), qubits)
                    unresolved.add(name)
                else:
                    raise ValueError(f'Unsupported or undefined QASM gate: {name}')

    execute(statements)
    if unresolved:
        circuit.metadata['unresolved_gates'] = sorted(unresolved)
    return circuit


def parse_qasm3(qasm_text: str) -> QuantumCircuit:
    if not isinstance(qasm_text, str) or not qasm_text.strip():
        raise ValueError('QASM must be a nonempty string')
    if importlib.util.find_spec('qiskit_qasm3_import') is not None and re.search(r'OPENQASM\s+3', qasm_text):
        try:
            return qasm3.loads(qasm_text)
        except Exception:
            pass
    return _native_parse(qasm_text)


def dump_qasm3(circuit: QuantumCircuit, defcal_includes: Optional[list[str]] = None) -> str:
    text = qasm3.dumps(circuit)
    includes = []
    for filename in defcal_includes or []:
        if not isinstance(filename, str) or not filename or any(char in filename for char in ('"', '\n', '\r', '\\')):
            raise ValueError('Invalid defcal include filename')
        line = f'include "{filename}";'
        if line not in includes and line not in text:
            includes.append(line)
    if includes:
        text = text.replace('include "stdgates.inc";', 'include "stdgates.inc";\n' + '\n'.join(includes), 1)
    if float(circuit.global_phase) % math.tau:
        text += f'gphase({float(circuit.global_phase)!r});\n'
    return text


def classify_edge_transfer(edge: dict[str, Any]) -> str:
    mode = str(edge.get('transfer_mode', '')).strip().lower()
    if mode in ('classical', 'quantum'):
        return mode
    description = (mode + ' ' + str(edge.get('description', ''))).lower()
    return 'classical' if any(word in description for word in ('classical', 'measured', 'bitstring', 'parameter passing', 'feed-forward', 'feed forward')) else 'quantum'


def _terminal_measurements(circuit):
    touched, classical_used, terminal = set(), set(), {}
    for index in range(len(circuit.data) - 1, -1, -1):
        instruction = circuit.data[index]
        if instruction.operation.name == 'barrier':
            continue
        if instruction.operation.name == 'measure' and instruction.qubits[0] not in touched and instruction.clbits[0] not in classical_used:
            terminal[circuit.find_bit(instruction.qubits[0]).index] = (index, circuit.find_bit(instruction.clbits[0]).index)
        touched.update(instruction.qubits)
        classical_used.update(instruction.clbits)
    return terminal


def stitch_workflow(enriched_plan: dict[str, Any], results: dict[str, dict[str, Any]], reuse_qubits: bool = True, defcal_includes: Optional[list[str]] = None, verify: bool = True, shots: int = 512, seed: int = 42) -> StitchResult:
    naive, mapping, transfers = 0, {}, []
    circuit = None
    try:
        nodes, edges = enriched_plan.get('nodes', []), enriched_plan.get('edges', [])
        ids = [node['id'] for node in nodes]
        if not ids or any(not isinstance(nid, str) or not nid for nid in ids) or len(set(ids)) != len(ids):
            raise ValueError('Workflow requires unique nonempty node IDs')
        incoming, outgoing = {nid: [] for nid in ids}, {nid: [] for nid in ids}
        degree = dict.fromkeys(ids, 0)
        for edge in edges:
            source, target = edge['source'], edge['target']
            if source not in outgoing or target not in incoming:
                raise ValueError(f'Unknown edge endpoint: {source} -> {target}')
            incoming[target].append(edge)
            outgoing[source].append(edge)
            degree[target] += 1
        ready, order = deque(nid for nid in ids if degree[nid] == 0), []
        while ready:
            nid = ready.popleft()
            order.append(nid)
            for edge in outgoing[nid]:
                degree[edge['target']] -= 1
                if degree[edge['target']] == 0:
                    ready.append(edge['target'])
        if len(order) != len(ids):
            raise ValueError('Workflow contains a cycle')
        circuits = {}
        for nid in order:
            result = results.get(nid, {})
            try:
                parsed = parse_qasm3(result.get('qasm') or result.get('code'))
                if not parsed.num_qubits:
                    raise ValueError('Circuit has no qubits')
                if parsed.metadata.get('unresolved_gates'):
                    raise ValueError('Unresolved oracle.inc gates: ' + ', '.join(parsed.metadata['unresolved_gates']))
                circuits[nid] = parsed
            except Exception as exc:
                raise ValueError(f'Invalid QASM for node {nid}: {exc}') from exc
        naive = sum(item.num_qubits for item in circuits.values())
        classical_maps, output_bits, bit_count = {}, {}, 0
        for nid in order:
            item = circuits[nid]
            classical_maps[nid] = list(range(bit_count, bit_count + item.num_clbits))
            bit_count += item.num_clbits
            if any(classify_edge_transfer(edge) == 'classical' for edge in outgoing[nid]):
                terminal = _terminal_measurements(item)
                needed = set()
                for edge in outgoing[nid]:
                    if classify_edge_transfer(edge) == 'classical':
                        count = min(item.num_qubits, circuits[edge['target']].num_qubits) if len(incoming[edge['target']]) == 1 else item.num_qubits
                        needed.update(edge.get('source_qubits', range(count)))
                bits = {}
                for local in sorted(needed):
                    if type(local) is not int or not 0 <= local < item.num_qubits:
                        raise ValueError('Transfer index out of range')
                    if local in terminal:
                        bits[local] = classical_maps[nid][terminal[local][1]]
                    else:
                        bits[local] = bit_count
                        bit_count += 1
                output_bits[nid] = bits
        work = QuantumCircuit(QuantumRegister(naive, 'q'))
        if bit_count:
            work.add_register(ClassicalRegister(bit_count, 'c'))
        pending = {nid: sum(classify_edge_transfer(edge) == 'quantum' for edge in outgoing[nid]) for nid in ids}
        free, allocated, processed = set(), 0, set()
        for nid in order:
            item = circuits[nid]
            assigned, destinations, edge_wires = {}, set(), []
            for edge in incoming[nid]:
                source = edge['source']
                mode = classify_edge_transfer(edge)
                source_indices = edge.get('source_qubits')
                target_indices = edge.get('target_qubits')
                if source_indices is None:
                    count = circuits[source].num_qubits
                    if len(incoming[nid]) == 1:
                        count = min(count, item.num_qubits)
                    source_indices = list(range(count))
                if any(type(i) is not int or not 0 <= i < circuits[source].num_qubits for i in source_indices):
                    raise ValueError('Transfer index out of range')
                if target_indices is None:
                    available = deque(i for i in range(item.num_qubits) if i not in destinations)
                    reverse = {physical: local for local, physical in assigned.items()}
                    target_indices = []
                    for local in source_indices:
                        physical = mapping[source][local]
                        if mode == 'quantum' and physical in reverse:
                            target_indices.append(reverse[physical])
                        elif available:
                            target_indices.append(available.popleft())
                if len(source_indices) != len(target_indices) or not source_indices:
                    raise ValueError(f'Incompatible transfer width: {source} -> {nid}')
                if len(set(source_indices)) != len(source_indices) or len(set(target_indices)) != len(target_indices):
                    raise ValueError('Transfer indices must be unique')
                if any(type(i) is not int or not 0 <= i < circuits[source].num_qubits for i in source_indices) or any(type(i) is not int or not 0 <= i < item.num_qubits for i in target_indices):
                    raise ValueError('Transfer index out of range')
                for src, dst in zip(source_indices, target_indices):
                    physical = mapping[source][src]
                    if dst in destinations and (mode != 'quantum' or assigned.get(dst) != physical):
                        raise ValueError('Incoming edges overlap target inputs')
                    if mode == 'quantum':
                        if any(other != dst and value == physical for other, value in assigned.items()):
                            raise ValueError('Quantum fan-in aliases the same physical qubit twice')
                        assigned[dst] = physical
                destinations.update(target_indices)
                edge_wires.append((edge, mode, source_indices, target_indices))
            for local in range(item.num_qubits):
                if local not in assigned:
                    if reuse_qubits and free:
                        physical = min(free)
                        free.remove(physical)
                        work.reset(physical)
                    else:
                        physical = allocated
                        allocated += 1
                    assigned[local] = physical
            mapping[nid] = [assigned[i] for i in range(item.num_qubits)]
            for edge, mode, sources, targets in edge_wires:
                source = edge['source']
                record = dict(source=source, target=nid, transfer_mode=mode,
                              source_qubits=[mapping[source][i] for i in sources],
                              target_qubits=[mapping[nid][i] for i in targets])
                if mode == 'classical':
                    bits = [output_bits[source][i] for i in sources]
                    record['classical_bits'] = bits
                    for bit, target in zip(bits, targets):
                        with work.if_test((work.clbits[bit], 1)):
                            work.x(mapping[nid][target])
                else:
                    pending[source] -= 1
                transfers.append(record)
            live_shared = {q for source in processed if pending[source] for q in mapping[source]}
            quantum_outputs = {local for local, physical in enumerate(mapping[nid]) if physical in live_shared}
            for edge in outgoing[nid]:
                if classify_edge_transfer(edge) == 'quantum':
                    quantum_outputs.update(edge.get('source_qubits', range(min(item.num_qubits, circuits[edge['target']].num_qubits) if len(incoming[edge['target']]) == 1 else item.num_qubits)))
            if quantum_outputs.intersection(output_bits.get(nid, {})):
                raise ValueError(f'Node {nid} cannot provide both coherent quantum and measured classical outputs')
            terminal = _terminal_measurements(item)
            stripped = {terminal[i][0] for i in quantum_outputs if i in terminal}
            fragment = item.copy_empty_like()
            for index, instruction in enumerate(item.data):
                if index not in stripped:
                    fragment.append(instruction.operation, instruction.qubits, instruction.clbits)
            work.compose(fragment, qubits=mapping[nid], clbits=classical_maps[nid], inplace=True)
            if nid in output_bits:
                for local, bit in output_bits[nid].items():
                    if local not in terminal:
                        work.measure(mapping[nid][local], bit)
            processed.add(nid)
            live = {q for source in processed if pending[source] for q in mapping[source]}
            free = set(range(allocated)) - live if reuse_qubits else set()
        circuit = QuantumCircuit(QuantumRegister(allocated, 'q'))
        if bit_count:
            circuit.add_register(ClassicalRegister(bit_count, 'c'))
        circuit.global_phase = work.global_phase
        for instruction in work.data:
            circuit.append(instruction.operation,
                           [circuit.qubits[work.find_bit(q).index] for q in instruction.qubits],
                           [circuit.clbits[work.find_bit(c).index] for c in instruction.clbits])
        stitched = dump_qasm3(circuit, defcal_includes)
        verification = verify_stitched_circuit(circuit, stitched, shots, seed) if verify else {'passed': None, 'skipped': True}
        success = not verify or verification['passed']
        return StitchResult(success, stitched, circuit, naive, allocated, naive - allocated, mapping, transfers, verification, verification.get('error') if not success else None)
    except Exception as exc:
        return StitchResult(False, '', circuit, naive, circuit.num_qubits if circuit else 0, 0, mapping, transfers, {}, str(exc))


def _dynamic(circuit):
    measured = False
    for instruction in circuit.data:
        name = instruction.operation.name
        if name in ('reset', 'if_else'):
            return True
        if name == 'measure':
            measured = True
        elif measured and name != 'barrier':
            return True
    return False


def _trajectory_counts(circuit, shots, seed):
    rng = np.random.default_rng(seed)
    counts = Counter()

    def execute(block, state, classical, qmap, cmap):
        for instruction in block.data:
            operation = instruction.operation
            qubits = [qmap[block.find_bit(q).index] for q in instruction.qubits]
            bits = [cmap[block.find_bit(c).index] for c in instruction.clbits]
            if operation.name == 'barrier':
                continue
            if operation.name in ('measure', 'reset'):
                qubit = qubits[0]
                probability = float(state.probabilities([qubit])[1])
                outcome = int(rng.random() < probability)
                data = state.data.copy()
                mask = ((np.arange(len(data)) >> qubit) & 1) == outcome
                data[~mask] = 0
                data /= np.linalg.norm(data)
                state = Statevector(data)
                if operation.name == 'measure':
                    classical[bits[0]] = outcome
                elif outcome:
                    flip = QuantumCircuit(1)
                    flip.x(0)
                    state = state.evolve(flip, [qubit])
            elif operation.name == 'if_else':
                target, value = operation.condition
                targets = list(target) if isinstance(target, ClassicalRegister) else [target]
                actual = sum(classical[cmap[block.find_bit(bit).index]] << index for index, bit in enumerate(targets))
                branch = 0 if actual == value else 1
                if branch < len(operation.blocks):
                    state = execute(operation.blocks[branch], state, classical, qubits, bits)
            else:
                state = state.evolve(operation, qubits)
        return state

    for _ in range(shots):
        state = Statevector.from_int(0, 2 ** circuit.num_qubits)
        classical = [0] * circuit.num_clbits
        state = execute(circuit, state, classical, list(range(circuit.num_qubits)), list(range(circuit.num_clbits)))
        if not np.isclose(np.linalg.norm(state.data), 1.0):
            raise ValueError('Trajectory state is not normalized')
        if circuit.num_clbits:
            key = ''.join(map(str, reversed(classical)))
        else:
            sample = rng.choice(len(state.data), p=state.probabilities())
            key = format(sample, f'0{circuit.num_qubits}b')
        counts[key] += 1
    return dict(sorted(counts.items()))


def _simulate(circuit, shots, seed):
    dynamic = _dynamic(circuit)
    if dynamic or circuit.num_qubits > 10:
        return dict(simulation_mode='dynamic_trajectory', counts=_trajectory_counts(circuit, shots, seed))
    unitary = circuit.remove_final_measurements(inplace=False)
    state = Statevector.from_instruction(unitary)
    norm = float(np.linalg.norm(state.data))
    if not np.isclose(norm, 1.0):
        raise ValueError('Statevector is not normalized')
    measurements = [(circuit.find_bit(item.qubits[0]).index, circuit.find_bit(item.clbits[0]).index) for item in circuit.data if item.operation.name == 'measure']
    probabilities = Counter()
    for index, probability in enumerate(state.probabilities()):
        if probability < 1e-15:
            continue
        if circuit.num_clbits:
            bits = [0] * circuit.num_clbits
            for qubit, bit in measurements:
                bits[bit] = (index >> qubit) & 1
            key = ''.join(map(str, reversed(bits)))
        else:
            key = format(index, f'0{circuit.num_qubits}b')
        probabilities[key] += float(probability)
    keys = sorted(probabilities)
    weights = np.array([probabilities[key] for key in keys])
    weights /= weights.sum()
    samples = np.random.default_rng(seed).multinomial(shots, weights)
    return dict(simulation_mode='statevector', state_norm=norm,
                probabilities=dict(probabilities), quantum_probabilities={str(key): float(value) for key, value in state.probabilities_dict().items()},
                counts={key: int(count) for key, count in zip(keys, samples) if count})


def verify_stitched_circuit(circuit: QuantumCircuit, stitched_qasm: str, shots: int = 512, seed: int = 42) -> dict[str, Any]:
    result = dict(passed=False, roundtrip_ok=False, simulation_mode=None,
                  num_qubits=circuit.num_qubits, num_clbits=circuit.num_clbits,
                  depth=circuit.depth(), gate_count=sum(item.operation.name not in ('measure', 'barrier', 'reset') for item in circuit.data),
                  op_counts=dict(circuit.count_ops()), top_counts={}, error=None)
    try:
        if type(shots) is not int or shots <= 0:
            raise ValueError('shots must be a positive integer')
        parsed = parse_qasm3(stitched_qasm)
        if (parsed.num_qubits, parsed.num_clbits) != (circuit.num_qubits, circuit.num_clbits):
            raise ValueError('Round-trip circuit register sizes differ')
        result['roundtrip_ok'] = True
        simulation = _simulate(circuit, shots, seed)
        result.update(simulation)
        repeated = _simulate(parsed, shots, seed)
        if simulation['simulation_mode'] == 'statevector' and repeated['simulation_mode'] == 'statevector':
            original_state = Statevector.from_instruction(circuit.remove_final_measurements(inplace=False))
            parsed_state = Statevector.from_instruction(parsed.remove_final_measurements(inplace=False))
            if not original_state.equiv(parsed_state):
                raise ValueError('Round-trip quantum state differs')
        if simulation['counts'] != repeated['counts']:
            raise ValueError('Round-trip simulation counts differ')
        result['top_counts'] = dict(sorted(simulation['counts'].items(), key=lambda pair: (-pair[1], pair[0]))[:10])
        result['passed'] = True
    except Exception as exc:
        result['error'] = str(exc)
    return result
