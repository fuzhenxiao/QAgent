from __future__ import annotations

from dataclasses import dataclass, fields
import math
import os
from pathlib import Path
import re
from typing import Optional


@dataclass
class QAgentConfig:
    llm_model: str = 'gpt-4o'
    llm_api_key: str = ''
    llm_provider: str = 'openai'
    llm_base_url: Optional[str] = None
    temperature: Optional[float] = None
    sandbox_timeout: float = 30.0
    sandbox_memory_mb: int = 512
    output_dir: str = './reports'


def load_dotenv_file(env_path='.env', override=False):
    try:
        from dotenv import load_dotenv
    except ImportError:
        pass
    else:
        return load_dotenv(dotenv_path=env_path, override=override, interpolate=False)
    path = Path(env_path)
    if not path.is_file():
        return False
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[7:].lstrip()
        match = re.match(r'([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$', line)
        if not match:
            continue
        name, value = match.groups()
        if value.startswith(('"', "'")):
            quote = value[0]
            quoted = re.match(r'''^(["'])((?:\\.|(?!\1).)*)\1\s*(?:#.*)?$''', value)
            if quoted is None:
                continue
            value = quoted.group(2)
            if quote == '"':
                escapes = {'n': '\n', 'r': '\r', 't': '\t', '"': '"', '\\': '\\'}
                value = re.sub(r'\\([nrt"\\])', lambda m: escapes[m.group(1)], value)
            else:
                value = value.replace("\\'", "'").replace('\\\\', '\\')
        else:
            value = re.split(r'\s+#', value, maxsplit=1)[0].strip()
        if override or name not in os.environ:
            os.environ[name] = value
    return True


def load_config(env_path='.env', overrides=None) -> QAgentConfig:
    load_dotenv_file(env_path)
    mapping = {
        'llm_model': 'QAGENT_MODEL', 'llm_api_key': 'QAGENT_API_KEY',
        'llm_provider': 'QAGENT_PROVIDER', 'llm_base_url': 'QAGENT_BASE_URL',
        'temperature': 'QAGENT_TEMPERATURE', 'sandbox_timeout': 'QAGENT_SANDBOX_TIMEOUT',
        'sandbox_memory_mb': 'QAGENT_SANDBOX_MEMORY_MB', 'output_dir': 'QAGENT_OUTPUT_DIR',
    }
    values = {key: os.environ[name] for key, name in mapping.items() if name in os.environ}
    values['llm_api_key'] = values.get('llm_api_key') or os.environ.get('OPENAI_API_KEY', '')
    if overrides:
        unknown = set(overrides) - {field.name for field in fields(QAgentConfig)}
        if unknown:
            raise ValueError(f'Unknown configuration fields: {sorted(unknown)}')
        values.update({k: v for k, v in overrides.items() if v is not None})
    for name in ('temperature', 'sandbox_timeout'):
        if name in values:
            values[name] = None if name == 'temperature' and values[name] == '' else float(values[name])
    if 'sandbox_memory_mb' in values:
        values['sandbox_memory_mb'] = int(values['sandbox_memory_mb'])
    if not values.get('llm_base_url'):
        values['llm_base_url'] = None
    config = QAgentConfig(**values)
    if not math.isfinite(config.sandbox_timeout) or config.sandbox_timeout <= 0 or config.sandbox_memory_mb <= 0:
        raise ValueError('Sandbox timeout and memory must be positive and finite.')
    if config.temperature is not None and not math.isfinite(config.temperature):
        raise ValueError('Temperature must be finite.')
    return config
