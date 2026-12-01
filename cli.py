from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import platform
import sys

from config import load_config
from sandbox import run_python_in_sandbox

ROOT = Path(__file__).resolve().parent


def _doctor(config):
    print(f'Python: {platform.python_version()} ({sys.executable})')
    for package in ('qiskit', 'openai', 'faiss', 'sentence_transformers', 'dotenv'):
        print(f'{package}: {"available" if importlib.util.find_spec(package) else "not installed"}')
    summary = asdict(config)
    summary['llm_api_key'] = '*** (set)' if config.llm_api_key else '(not set)'
    print('Config: ' + json.dumps(summary, indent=2))
    kernels = sorted(p.name for p in (ROOT / 'kernels').iterdir()
                     if p.is_dir() and not p.name.startswith(('.', '__'))
                     and p.name not in {'kernel_tools', 'tools_descriptions'})
    print(f'Kernels ({len(kernels)}): ' + ', '.join(kernels))
    result = run_python_in_sandbox('print("sandbox OK")',
                                   timeout_seconds=config.sandbox_timeout,
                                   memory_limit_mb=config.sandbox_memory_mb)
    print(f'Sandbox self-test: {"PASS" if result.success else "FAIL"}')
    if not result.success:
        print(result.error_message)
    return 0 if result.success else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description='QAgent v0.5')
    parser.add_argument('--env-file', default='.env', help='Configuration file (default: .env)')
    commands = parser.add_subparsers(dest='command', required=True)
    ui = commands.add_parser('ui', help='Start the web UI')
    ui.add_argument('--host', default='127.0.0.1')
    ui.add_argument('--port', type=int, default=8765)
    commands.add_parser('doctor', help='Check configuration, packages, kernels, and sandbox')
    calibrate = commands.add_parser('calibrate', help='Generate a defcal offline from a constraint JSON file')
    calibrate.add_argument('--constraint', required=True, help='Path to constraint JSON')
    calibrate.add_argument('--qubit')
    calibrate.add_argument('--out')
    check = commands.add_parser('check-sandbox', help='Run generated Python in a child process')
    check.add_argument('script', type=Path)
    check.add_argument('--algo', help='Inject public tools for this kernel')
    check.add_argument('--timeout', type=float)
    run = commands.add_parser('run', help='Run the full LLM workflow and save reports')
    run.add_argument('request')
    run.add_argument('--model')
    run.add_argument('--provider')
    run.add_argument('--base-url')
    run.add_argument('--out')
    run.add_argument('--backend')
    run.add_argument('--constraint')
    stitch = commands.add_parser('stitch', help='Stitch a workflow into OpenQASM 3.0 offline')
    stitch.add_argument('--plan', required=True, type=Path)
    stitch.add_argument('--out', type=Path)
    stitch.add_argument('--no-reuse', action='store_true')
    stitch.add_argument('--shots', type=int, default=512)
    compile_parser = commands.add_parser('compile', help='Compile and evaluate hardware noise offline')
    compile_parser.add_argument('--qasm', required=True, type=Path)
    compile_parser.add_argument('--backend', default='nisq_5q_linear')
    compile_parser.add_argument('--constraint')
    compile_parser.add_argument('--opt-level', type=int, choices=range(4), default=2)
    compile_parser.add_argument('--max-readout-error', type=float)
    compile_parser.add_argument('--defcal-out')
    compile_parser.add_argument('--out', type=Path)
    benchmark_parser = commands.add_parser('benchmark', help='Run the offline multi-kernel benchmark suite')
    benchmark_parser.add_argument('--suite', default=str(ROOT / 'benchmarks/multi_kernel_suite.json'))
    benchmark_parser.add_argument('--backend', default='nisq_5q_linear')
    benchmark_parser.add_argument('--out-dir', default='./reports')
    args = parser.parse_args(argv)
    try:
        if args.command == 'ui':
            from web_ui import create_server

            server = create_server(host=args.host, port=args.port, env_path=args.env_file)
            try:
                print(f'QAgent: http://{args.host}:{server.server_address[1]}')
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
            return 0
        if args.command == 'compile':
            from hardware import compile_and_evaluate

            report = compile_and_evaluate(args.qasm.read_text(encoding='utf-8'), backend_name=args.backend,
                                          constraint_file=args.constraint, optimization_level=args.opt_level,
                                          max_readout_error=args.max_readout_error, defcal_out=args.defcal_out)
            if args.out and report.success:
                args.out.write_text(report.transpiled_qasm, encoding='utf-8')
            print(json.dumps(asdict(report), indent=2))
            return 0 if report.success else 1
        if args.command == 'benchmark':
            from benchmark import run_benchmark_suite

            report = run_benchmark_suite(args.suite, args.backend, args.out_dir)
            summary = report['summary']
            print(f"Benchmark: {summary['passed_tasks']}/{summary['total_tasks']} tasks passed")
            print(json.dumps(summary, indent=2))
            return 0 if summary['passed_tasks'] == summary['total_tasks'] else 1
        if args.command == 'stitch':
            from stitcher import stitch_workflow

            document = json.loads(args.plan.read_text(encoding='utf-8'))
            if not isinstance(document, dict):
                raise ValueError('Plan JSON must be an object')
            plan = document.get('enriched_plan', document)
            if not isinstance(plan, dict) or not isinstance(plan.get('nodes'), list):
                raise ValueError('Plan must contain a nodes list')
            results = dict(document.get('results', {}))
            for node in plan['nodes']:
                if not isinstance(node, dict) or 'id' not in node:
                    raise ValueError('Each node must contain an id')
                result = dict(results.get(node['id'], {}))
                if not (result.get('qasm') or result.get('code')):
                    if node.get('qasm'):
                        result['qasm'] = node['qasm']
                    elif node.get('qasm_file'):
                        path = Path(node['qasm_file'])
                        if not path.is_absolute():
                            path = args.plan.resolve().parent / path
                        result['qasm'] = path.read_text(encoding='utf-8')
                results[node['id']] = result
            stitched = stitch_workflow(plan, results, reuse_qubits=not args.no_reuse, shots=args.shots)
            summary = {key: value for key, value in vars(stitched).items() if key not in ('circuit', 'stitched_qasm')}
            print(json.dumps(summary, indent=2))
            if args.out and stitched.success:
                args.out.write_text(stitched.stitched_qasm, encoding='utf-8')
            return 0 if stitched.success else 1
        overrides = {}
        if args.command == 'run':
            overrides = dict(llm_model=args.model, llm_provider=args.provider,
                             llm_base_url=args.base_url, output_dir=args.out)
        elif args.command == 'check-sandbox':
            overrides = dict(sandbox_timeout=args.timeout)
        config = load_config(args.env_file, overrides)
        if args.command == 'doctor':
            return _doctor(config)
        if args.command == 'calibrate':
            from CalibrateAgent import Calibrate_Agent
            rendered, report, ok = Calibrate_Agent().solve_constraint_demo(
                args.constraint, logical_label=args.qubit, output_file=args.out,
            )
            print(rendered if ok else report)
            return 0 if ok else 1
        if args.command == 'check-sandbox':
            tools_path = None
            if args.algo:
                if not args.algo.isidentifier():
                    raise ValueError('Algorithm must be a kernel name.')
                tools_path = ROOT / 'kernels' / 'kernel_tools' / f'{args.algo}_tools.py'
                if not tools_path.is_file():
                    raise ValueError(f'Kernel tools not found: {args.algo}')
            result = run_python_in_sandbox(
                args.script.read_text(encoding='utf-8'), tools_path=tools_path,
                timeout_seconds=config.sandbox_timeout, memory_limit_mb=config.sandbox_memory_mb,
            )
            print(f'Status: {"success" if result.success else "failure"}')
            print('stdout:\n' + result.stdout)
            if result.stderr:
                print('stderr:\n' + result.stderr, file=sys.stderr)
            if result.error_type:
                print(f'{result.error_type}: {result.error_message}', file=sys.stderr)
            return 0 if result.success else 1
        from Orchestrator import Orchestrator
        if not config.llm_api_key and config.llm_provider != 'ollama' and not config.llm_base_url:
            raise ValueError('Set QAGENT_API_KEY or OPENAI_API_KEY before running the LLM workflow.')
        payload = Orchestrator(config=config).run(args.request, backend_name=args.backend, constraint_file=args.constraint)
        output = Path(config.output_dir)
        output.mkdir(parents=True, exist_ok=True)
        stem = 'report_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        md_path, json_path = output / (stem + '.md'), output / (stem + '.json')
        md_path.write_text(payload.get('final_report', ''), encoding='utf-8')
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(f'Markdown report: {md_path}\nJSON report: {json_path}')
        ok = all(item.get('success') for item in payload.get('results', {}).values())
        if payload.get('calibration'):
            ok = ok and payload['calibration'].get('success', False)
        if payload.get('stitched') is not None:
            ok = ok and payload['stitched'].get('success', False)
        if payload.get('hardware') is not None:
            ok = ok and payload['hardware'].get('success', False)
        return 0 if ok else 1
    except (OSError, ValueError, ImportError, RuntimeError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
