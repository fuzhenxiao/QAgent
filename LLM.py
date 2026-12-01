from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.request


class LLM_model:
    def __init__(self, llm_choice='gpt-4o', llm_key='', temp=None, provider='nebius',
                 base_url=None, max_retries: int = 5):
        if not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError('max_retries must be a non-negative integer')
        endpoints = {
            'openai': 'https://api.openai.com/v1',
            'nebius': 'https://api.studio.nebius.com/v1/',
            'nscale': 'https://inference.api.nscale.com/v1',
            'huggingface': 'https://router.huggingface.co/v1',
            'openrouter': 'https://openrouter.ai/api/v1',
            'ollama': 'http://localhost:11434/v1',
        }
        if not base_url and provider not in endpoints:
            raise ValueError(f'Unknown provider {provider!r}; supply base_url for a custom provider.')
        try:
            from openai import OpenAI
        except ImportError:
            OpenAI = None
        self.llm_choice = llm_choice
        self.llm_key = llm_key
        self.provider = provider
        self.base_url = base_url or endpoints[provider]
        self.use_openai = provider == 'openai'
        self.temp = temp
        self.max_retries = max_retries
        self.backoff_factor = 3
        self.jitter_factor = 1
        self.client = OpenAI(base_url=self.base_url,
                             api_key=llm_key or ('ollama' if provider == 'ollama' else ''),
                             max_retries=0) if OpenAI is not None else None
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_tokens = 0
        self._snap_prompt = 0
        self._snap_completion = 0
        self._snap_total = 0

    def _record_usage(self, response):
        usage = response.get('usage') if isinstance(response, dict) else getattr(response, 'usage', None)
        if usage is None:
            return
        def read(name, default=0):
            value = usage.get(name, default) if isinstance(usage, dict) else getattr(usage, name, default)
            return int(value or 0)
        p, c = read('prompt_tokens'), read('completion_tokens')
        self.total_prompt_tokens += p
        self.total_completion_tokens += c
        self.total_tokens += read('total_tokens', p + c)

    def snapshot_usage(self):
        self._snap_prompt = self.total_prompt_tokens
        self._snap_completion = self.total_completion_tokens
        self._snap_total = self.total_tokens

    def usage_since_snapshot(self):
        return {
            'prompt': self.total_prompt_tokens - self._snap_prompt,
            'completion': self.total_completion_tokens - self._snap_completion,
            'total': self.total_tokens - self._snap_total,
        }

    def generate(self, prompt, system_prompt, max_tokens=200):
        out, response = self._generate_openai(prompt, system_prompt, max_tokens)
        self._record_usage(response)
        return out

    def _request_urllib(self, payload):
        key = self.llm_key or ('ollama' if self.provider == 'ollama' else '')
        request = urllib.request.Request(
            self.base_url.rstrip('/') + '/chat/completions',
            data=json.dumps(payload).encode('utf-8'),
            headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json',
                     'User-Agent': 'QAgent/0.5'}, method='POST',
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                if response.status != 200:
                    error = RuntimeError(f'HTTP {response.status}: {response.reason}')
                    error.status_code = response.status
                    raise error
                return json.load(response)
        except urllib.error.HTTPError as exc:
            detail = str(exc.reason)
            if exc.fp is not None:
                try:
                    body = json.loads(exc.read().decode('utf-8'))
                    error = body.get('error', {})
                    if isinstance(error, dict):
                        detail = error.get('message') or detail
                    else:
                        detail = str(error or detail)
                except (ValueError, OSError, AttributeError):
                    pass
                finally:
                    exc.close()
            error = RuntimeError(f'HTTP {exc.code}: {detail}')
            error.status_code = exc.code
            raise error from exc

    def _generate_openai(self, prompt, system_prompt, max_tokens=200):
        kwargs = dict(model=self.llm_choice, messages=[
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ], max_tokens=max_tokens)
        if self.temp is not None:
            kwargs['temperature'] = self.temp
        for attempt in range(self.max_retries + 1):
            try:
                if self.client is None:
                    response = self._request_urllib(kwargs)
                    return (response['choices'][0]['message']['content'] or '').strip(), response
                response = self.client.chat.completions.create(**kwargs)
                return (response.choices[0].message.content or '').strip(), response
            except Exception as exc:
                if getattr(exc, 'status_code', None) != 429 or attempt == self.max_retries:
                    detail = ' '.join(str(exc).split())
                    return f'Error during chat call: {detail}', {'usage': None}
                delay = self.backoff_factor * min(attempt + 1, 10) * random.uniform(0.5, 1.5)
                time.sleep(delay)

    def _generate_huggingface_chat(self, prompt, system_prompt, max_tokens=200):
        return self._generate_openai(prompt, system_prompt, max_tokens)
