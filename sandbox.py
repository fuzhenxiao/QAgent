from __future__ import annotations

import ast
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import signal
import site
import subprocess
import sys
import tempfile
from typing import Optional

SAFE_MODULES = {
    'math', 'cmath', 'random', 'itertools', 'functools', 'collections',
    'typing', 'numpy', 'scipy', 'qiskit', 'qiskit_aer', 're', 'json',
    'fractions', 'decimal', 'dataclasses', 'enum', 'kernels',
    'kernels.kernel_tools.*',
}
DANGEROUS_NAMES = {
    'eval', 'exec', 'compile', 'open', '__import__', 'globals', 'locals',
    'vars', 'getattr', 'setattr', 'delattr', 'breakpoint', 'input', 'memoryview',
}


@dataclass
class SandboxResult:
    success: bool
    stdout: str = ''
    stderr: str = ''
    error_type: Optional[str] = None
    error_message: str = ''
    timed_out: bool = False
    blocked_reason: Optional[str] = None


def _module_allowed(name, allowed):
    for module in allowed:
        if module.endswith('.*'):
            prefix = module[:-2]
            if name == prefix or name.startswith(prefix + '.'):
                return True
        elif name == module or (module != 'kernels' and name.startswith(module + '.')):
            return True
    return False


def validate_code_ast(code: str, allowed_modules: Optional[set[str]] = None) -> tuple[bool, Optional[str]]:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, TypeError) as exc:
        return False, f'SyntaxError: {exc}'
    allowed = SAFE_MODULES if allowed_modules is None else allowed_modules
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == '__future__' and not node.level:
            if all(alias.name == 'annotations' for alias in node.names):
                continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    return False, 'Relative imports are blocked.'
                modules = [node.module or '']
                if node.module == 'kernels':
                    modules.extend('kernels.' + alias.name for alias in node.names)
            else:
                modules = [alias.name for alias in node.names]
            for module in modules:
                if not _module_allowed(module, allowed):
                    return False, f'Import blocked: {module}'
            for alias in node.names:
                if alias.name in DANGEROUS_NAMES or alias.name.startswith('__'):
                    return False, f'Import blocked: {alias.name}'
        if isinstance(node, ast.Name) and (node.id in DANGEROUS_NAMES or node.id.startswith('__')):
            return False, f'Name blocked: {node.id}'
        if isinstance(node, ast.Attribute) and (node.attr.startswith('__') or node.attr in DANGEROUS_NAMES):
            return False, f'Attribute blocked: {node.attr}'
    return True, None


_CHILD = r'''
from __future__ import annotations
import builtins
import importlib.util
import json
import math
import sys
import traceback

payload = json.loads(sys.stdin.read())
status = {}
stage = 'execute'
try:
    try:
        import resource
    except ImportError:
        resource = None
    if resource is not None:
        cpu = max(1, math.ceil(payload['timeout'])) + 1
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
        memory = payload['memory'] * 1024 * 1024
        for limit_name in ('RLIMIT_AS', 'RLIMIT_DATA'):
            limit = getattr(resource, limit_name, None)
            if limit is not None:
                try:
                    resource.setrlimit(limit, (memory, memory))
                except (ValueError, OSError):
                    pass
    sys.path.extend(path for path in payload['package_paths'] if path not in sys.path)
    sys.path.insert(0, payload['root'])
    namespace = {'__name__': '__main__'}
    if payload['tools']:
        stage = 'load_kernel_tools'
        spec = importlib.util.spec_from_file_location('_qagent_kernel_tools', payload['tools'])
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        namespace.update({k: v for k, v in vars(module).items() if not k.startswith('_')})
    stage = 'execute'
    safe_builtins = dict(vars(builtins))
    for name in payload['blocked']:
        safe_builtins.pop(name, None)
    original_import = builtins.__import__
    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        allowed = payload['allowed']
        def permits(module):
            for item in allowed:
                prefix = item[:-2] if item.endswith('.*') else item
                if module == prefix or (item != 'kernels' and module.startswith(prefix + '.')):
                    return True
            return False
        future_annotations = name == '__future__' and tuple(fromlist) == ('annotations',)
        if level or not (permits(name) or future_annotations):
            raise ImportError('Import blocked: ' + name)
        return original_import(name, globals, locals, fromlist, level)
    safe_builtins['__import__'] = guarded_import
    namespace['__builtins__'] = safe_builtins
    exec(compile(payload['code'], '<sandbox>', 'exec'), namespace, namespace)
except BaseException as exc:
    status = {'error_type': type(exc).__name__, 'error_message': str(exc), 'stage': stage}
    traceback.print_exc()
finally:
    with open(payload['status'], 'w', encoding='utf-8') as handle:
        json.dump(status, handle)
if status:
    sys.exit(1)
'''


def run_python_in_sandbox(code: str, tools_path: Optional[str] = None,
                          timeout_seconds: float = 30.0, memory_limit_mb: int = 512,
                          allowed_modules: Optional[set[str]] = None) -> SandboxResult:
    valid, reason = validate_code_ast(code, allowed_modules)
    if not valid:
        syntax = reason.startswith('SyntaxError:')
        return SandboxResult(False, error_type='SyntaxError' if syntax else 'SandboxBlocked',
                             error_message=reason, blocked_reason=None if syntax else reason)
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0 or memory_limit_mb <= 0:
        raise ValueError('Sandbox timeout and memory limit must be positive and finite.')
    tools_path = str(Path(tools_path).resolve()) if tools_path is not None else None
    with tempfile.TemporaryDirectory(prefix='qagent-sandbox-') as directory:
        status_path = Path(directory) / 'status.json'
        payload = dict(code=code, tools=tools_path, timeout=timeout_seconds,
                       memory=memory_limit_mb, root=str(Path(__file__).resolve().parent),
                       package_paths=([site.getusersitepackages()] if site.ENABLE_USER_SITE else []),
                       status=str(status_path), blocked=sorted(DANGEROUS_NAMES),
                       allowed=sorted(SAFE_MODULES if allowed_modules is None else allowed_modules))
        env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'WINDIR') if k in os.environ}
        env.update(HOME=directory, TMPDIR=directory, OMP_NUM_THREADS='1',
                   OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')
        try:
            completed = subprocess.run(
                [sys.executable, '-I', '-u', '-c', _CHILD], input=json.dumps(payload),
                cwd=directory, env=env, timeout=timeout_seconds, capture_output=True,
                text=True, encoding='utf-8', errors='replace',
            )
        except subprocess.TimeoutExpired as exc:
            def as_text(value):
                return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else value or ''
            return SandboxResult(False, as_text(exc.stdout), as_text(exc.stderr),
                                 'TimeoutError', f'Execution exceeded {timeout_seconds:g} seconds.', True)
        except OSError as exc:
            return SandboxResult(False, error_type=type(exc).__name__, error_message=str(exc))
        if completed.returncode == -getattr(signal, 'SIGXCPU', 24):
            return SandboxResult(False, completed.stdout, completed.stderr,
                                 'TimeoutError', 'CPU time limit exceeded.', True)
        try:
            status = json.loads(status_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            status = {'error_type': 'ProcessError', 'error_message': 'Child exited without a result.'}
        if completed.returncode != 0 or status:
            message = status.get('error_message', f'Child exited with status {completed.returncode}.')
            if status.get('stage') == 'load_kernel_tools':
                message = 'load_kernel_tools: ' + message
            return SandboxResult(False, completed.stdout, completed.stderr,
                                 status.get('error_type', 'ProcessError'), message)
        return SandboxResult(True, completed.stdout, completed.stderr)
