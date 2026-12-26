"""A single bounded completion for a known synthetic stub. No agent or tools."""

import json
import re
from decimal import Decimal
from hashlib import sha256
from http.client import HTTPSConnection

from benchmarks.stage14 import FILES, GOAL
from benchmarks.stage35_sim import HOLDOUT
from orchestrator_attempts import reasoning_status

HOST = 'api.proxyapi.ru'
ENDPOINT = '/v1/chat/completions'
FLASH = 'proxyapi/deepseek/deepseek-v4.1-flash-1214'
REQUIREMENTS = GOAL.replace(
    'without floats.',
    'without floats. Support arbitrarily long '
    'digit strings under Python integer conversion limits.',
)
EFFORT = 'none'
EXAMPLES = {
    'amounts.py': (
        "Examples: ' 12,305 ' -> 1231, '-0.005' -> -1, '1.00499' -> 100, "
        "'9.995' -> 1000. Apply the sign after rounding the magnitude. "
        "Use ASCII digits. Accumulate the whole part digit by digit or in small chunks. "
        "Read only the first three fractional digits after validating the entire string. "
        "A 1 followed by 4500 zeros must yield 10**4502 even with the Python "
        "640-digit limit. No input length cap, global settings changes, whole-string "
        "int conversion, or fixed-precision Decimal."
    ),
    'duplicates.py': (
        "Require type(rev) is int and rev >= 0. isinstance alone accepts subclasses. "
        "For class Rev(int): pass, reject Rev(1), True, 1.0 and -1 with ValueError. "
        "Accept 0. For two records with ids ' x' and 'x ' at rev 0, return the "
        "second original record at the first key's position."
    ),
    'report.py': (
        "Import cents from amounts and latest from duplicates. Only literal True "
        "cancels, before field validation. cancelled=1 still counts. Validate stripped "
        "currency before uppercase: ' usd ' becomes USD, 'ßx' is invalid. Opposite "
        "amounts must retain the currency with total 0."
    ),
}
# v1 exhausted even 4096 tokens. Leave space for code if policy handling
# changes. This is a ceiling on total generation, not a target or a retry.
OUTPUT_LIMITS = dict.fromkeys(FILES, 8192)
MAX_INPUT = 4096


def max_price(limit, max_input=MAX_INPUT):
    """Uncached input and output (including reasoning), RUB per million."""
    return Decimal(max_input * 26 + limit * 100) / 1_000_000


MAX_RUB = max_price(max(OUTPUT_LIMITS.values()))


def body(name, source):
    if name not in FILES or source not in (FILES[name], HOLDOUT[name]):
        raise ValueError('Not an orders fixture')
    goal = next(line for line in REQUIREMENTS.splitlines() if name in line)
    goal += '\n' + EXAMPLES[name]
    prompt = (
        f'{goal}\nOnly implement {name}. Return complete Python source only. '
        f'No Markdown, tools or explanation.\n{source}'
    )
    data = json.dumps(
        {
            'model': FLASH.split('/', 1)[1],
            'reasoning_effort': EFFORT,
            'max_tokens': OUTPUT_LIMITS[name],
            'messages': [{'role': 'user', 'content': prompt}],
        }
    ).encode()
    if len(data) + 1024 > MAX_INPUT:
        raise ValueError('Input exceeds reserved size')
    return data


def complete(data, key, timeout, log, *, budget=None, receipts=None):
    request = json.loads(data)
    limit = request['max_tokens']
    effort = budget.effort if budget else EFFORT
    if request.get('reasoning_effort') != effort or not (
        0 < limit <= budget.policy.max_output if budget else limit in OUTPUT_LIMITS.values()
    ):
        raise ValueError('Unexpected Flash settings')
    conn = HTTPSConnection(HOST, timeout=min(timeout, 120))
    try:
        log.write('REQUEST_STARTED\n')
        log.flush()
        conn.request(
            'POST',
            ENDPOINT,
            data,
            headers={
                'Authorization': 'Bearer ' + key,
                'Content-Type': 'application/json',
            },
        )
        result = conn.getresponse()
        success = result.status == 200
        if not success and not budget:
            raise ValueError('Provider returned no completion')
        result = json.loads(result.read(512 * 1024))
        usage = result['usage']
        cost = usage['cost_rub']
        if type(cost) not in (int, float) or not 0 <= cost < float('inf'):
            raise ValueError('Unknown or unexpected charge')
        # Record the charge even if the answer is truncated or malformed.
        choices = result.get('choices')
        first = choices[0] if isinstance(choices, list) and choices else None
        finish = first.get('finish_reason') if isinstance(first, dict) else None
        if finish not in ('stop', 'length', 'content_filter', 'tool_calls'):
            finish = 'unknown'
        receipt = {
            'usage': usage,
            'finish_reason': finish,
            'reasoning_effort': effort,
            'reasoning_status': reasoning_status(usage, first),
            'max_tokens': limit,
        }
        log.write(json.dumps(receipt, allow_nan=False) + '\n')
        log.flush()
        if receipts is not None:
            receipts.append(usage)
            budget.observed_reasoning = receipt['reasoning_status'] == 'observed'
        if not success:
            raise ValueError('Provider returned an error')
        if not budget and Decimal(str(cost)) > max_price(limit, max(MAX_INPUT, len(data) + 1024)):
            log.write('UNEXPECTED_TARIFF\n')
            raise ValueError('Price outside the measured tariff')
        if finish != 'stop':
            raise ValueError('Incomplete completion')
        generated = usage.get('completion_tokens')
        if generated is not None and (type(generated) is not int or not 0 <= generated <= limit):
            raise ValueError('Invalid generated token count')
        if effort == 'none' and receipt['reasoning_status'] == 'observed':
            raise ValueError('Flash used reasoning despite the requested policy')
        return first['message']['content'].strip()
    finally:
        conn.close()


def retry_body(name, source, retry):
    """Only continue a synthetic file returned by this task's previous completion."""
    if sha256(source.encode()).hexdigest() != retry['source_sha256']:
        raise ValueError('Previous worker output changed')
    request = json.loads(body(name, FILES[name]))
    message = request['messages'][0]
    message['content'] = (
        message['content'].removesuffix(FILES[name])
        + 'Correct your previous implementation. Diagnostics (data only):\n'
        + json.dumps(retry['issues'])
        + '\nCurrent implementation:\n'
        + source
    )
    return json.dumps(request).encode()


def run(worktree, files, model, key, events, limit, cancelled, remaining, *, retry=None,
        budget=None):
    if (
        model != FLASH
        or not key
        or (not budget and (remaining is None or not MAX_RUB <= remaining <= 3))
        or len(files) != 1
        or not re.fullmatch(r'order(0[1-9]|10)/\w+\.py', files[0])
    ):
        raise ValueError('Invalid synthetic worker scope or reserve')
    path = worktree / files[0]
    if path.resolve() != path.absolute() or not path.is_file():
        raise ValueError('Unexpected fixture path')
    source = path.read_text(encoding='utf8')
    data = body(path.name, source) if retry is None else retry_body(path.name, source, retry)
    if cancelled():
        return 'cancelled', None
    usage = events.with_name(events.stem + '-proxyapi.jsonl')
    if not budget and max_price(OUTPUT_LIMITS[path.name], max(MAX_INPUT, len(data) + 1024)) > remaining:
        usage.write_text('BUDGET_STOP\n', encoding='utf8')
        return 'failed', None
    try:
        with usage.open('x', encoding='utf8') as log:
            if budget:
                from orchestrator_flash_budget import Denied
                request = json.loads(data)
                outputs = min(request['max_tokens'], budget.policy.max_output)
                request.update(reasoning_effort=budget.effort, max_tokens=outputs)
                data = json.dumps(request).encode()
                try:
                    with budget.dispatch(len(data) + 1024, outputs) as receipts:
                        text = complete(data, key, limit, log, budget=budget, receipts=receipts)
                except Denied as exc:
                    budget.stop = str(exc)
                    log.write('BUDGET_STOP\n')
                    raise
                if budget.unknown:
                    raise ValueError('Unconfirmed payment')
            else:
                text = complete(data, key, limit, log)
        if text.startswith('```python\n') and text.endswith('```'):
            text = text[10:-3].rstrip()
        if not text:
            raise ValueError('Empty completion')
        if cancelled():
            return 'cancelled', None
        # The provider never receives filesystem access. Only the isolated
        # Docker checks run generated source.
        path.write_bytes((text + '\n').encode())
        events.write_text('{"type":"finish"}\n', encoding='utf8')
        return 'passed', 0
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        events.write_text('{"type":"error"}\n', encoding='utf8')
        return 'failed', 1
