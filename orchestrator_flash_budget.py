"""One local ledger per provider account. All limits and prices are host settings."""

import argparse
import json
from contextlib import ExitStack, contextmanager
from datetime import date
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

from pydantic import BaseModel, ConfigDict, Field

from orchestrator import automation, budget_available, locked_config, read_object
from orchestrator_attempts import reasoning_status

UNIT = Decimal('0.0000001')
PHASES = {'implementation', 'repair', 'plan', 'context', 'self_review'}


class Denied(ValueError):
    """No permission to send another provider request."""


def money(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise Denied('Invalid price') from exc
    if not result.is_finite() or not 0 <= result <= 10**12:
        raise Denied('Invalid price')
    return result


class Policy(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    experiment: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    model: str = Field(pattern=r'^proxyapi/deepseek/deepseek-(v[0-9.]+-)?flash(-[0-9]+)?$')
    tariff: str = Field(min_length=1, max_length=64)
    input_per_million: float = Field(gt=0, le=10**6)
    output_per_million: float = Field(gt=0, le=10**6)
    surcharge_rub: float = Field(ge=0, le=10**6)
    max_input: int = Field(ge=1024, le=262144)
    max_output: int = Field(gt=0, le=8192)
    graph_rub: float = Field(gt=0)
    experiment_rub: float = Field(gt=0)
    key_rub: float = Field(gt=0)
    balance_rub: float = Field(gt=0)
    balance_at: float = Field(gt=0)
    valid_until: float = Field(gt=0)
    graph_calls: int = Field(gt=0, le=15)
    series_calls: int = Field(gt=0, le=45)
    repairs: int = Field(ge=0, le=3)
    minimal_after_progress: bool = False

    def price(self, inputs, outputs):
        if (
            type(inputs) is not int
            or type(outputs) is not int
            or not 0 < inputs <= self.max_input
            or not 0 < outputs <= self.max_output
        ):
            raise Denied('Token limit')
        amount = (
            inputs * money(self.input_per_million) + outputs * money(self.output_per_million)
        ) / 1_000_000
        return (amount + money(self.surcharge_rub)).quantize(UNIT, rounding=ROUND_CEILING)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def read_ledger(config):
    path = config.with_suffix('.budget.json')
    return read_object(path) if path.exists() else {}


def write_ledger(config, rows):
    path = config.with_suffix('.budget.json')
    with TemporaryDirectory(dir=config.parent) as tmp:
        pending = Path(tmp) / path.name
        pending.write_text(json.dumps(rows, allow_nan=False), encoding='utf8')
        pending.replace(path)


def event(row, state, **details):
    row['state'] = state
    row['events'].append(dict(at=time(), state=state, **details))


def lease(config, op):
    if len(op) != 64 or any(c not in '0123456789abcdef' for c in op):
        raise Denied('Invalid operation')
    directory = config.with_suffix('.budget-locks')
    directory.mkdir(exist_ok=True)
    return locked_config(directory / op, blocking=False)


def check_owners(config, rows):
    """Call under the account lock, including from the legacy reservation path."""
    for op, row in rows.items():
        if row.get('unresolved'):
            raise Denied('Unresolved charge')
        if row.get('state') in ('reserved', 'sent'):
            try:
                with lease(config, op):
                    # An interrupted owner cannot establish delivery from a timeout.
                    raise Denied('Abandoned reservation requires reconciliation')
            except BlockingIOError:
                pass


def available(config, settings, repo, rows, policy):
    now = time()
    if not policy.balance_at <= now < policy.valid_until:
        raise Denied('Expired balance or tariff')
    check_owners(config, rows)
    since_balance = key_total = experiment = Decimal(0)
    for row in rows.values():
        rub = money(row['rub'])
        key_total += rub
        if row['reserved'] or row.get('settled_at', now) >= policy.balance_at:
            since_balance += rub
        if row.get('experiment') == policy.experiment:
            experiment += rub
    return min(
        budget_available(rows, settings, repo, per_task=False),
        money(policy.experiment_rub) - experiment,
        money(policy.key_rub) - key_total,
        money(policy.balance_rub) - since_balance,
    )


def preflight(config, settings, repo, policy, sizes, budget, series_id=None):
    """One bounded completion per remaining node. Do not book a second wave reserve."""
    price = policy.price(policy.max_input, policy.max_output)
    with locked_config(config):
        if read_object(config) != settings:
            raise Denied('Configuration changed')
        rows = read_ledger(config)
        left = available(config, settings, repo, rows, policy)
        prior = [
            r
            for r in rows.values()
            if series_id and r.get('series') == series_id and r['state'] != 'released'
        ]
        remaining = money(budget) - sum(money(r['rub']) for r in prior)
    if (
        sizes
        and price > budget_available({}, settings, repo)
        or sum(sizes) + len(prior) > policy.series_calls
        or price * sum(sizes) > min(left, remaining)
        or any(n > policy.graph_calls or n * price > money(policy.graph_rub) for n in sizes)
    ):
        raise Denied('Insufficient budget for mandatory work')
    return price


def reconcile(config, op, actual, evidence):
    """Operator-confirmed charge for an interrupted or disputed operation. Never resend."""
    amount = money(actual)
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError('Receipt reference required')
    with locked_config(config):
        rows = read_ledger(config)
        row = rows[op]
        ref = digest(evidence)
        if (
            row.get('state') in ('reconciled', 'released')
            and row.get('evidence') == ref
            and money(row['rub']) == amount
        ):
            return
        if row.get('state') not in ('reserved', 'sent', 'uncertain'):
            raise Denied('Not an open operation')
        with lease(config, op):
            if row['state'] == 'reserved' and amount:
                raise Denied('No dispatch intent')
            row.update(
                rub=str(amount), reserved=False, unresolved=False, evidence=ref, settled_at=time()
            )
            state = 'released' if row['state'] == 'reserved' else 'reconciled'
            event(row, state, rub=str(amount), evidence=ref)
            write_ledger(config, rows)


class Budget:
    """One job in a pinned series. The same ledger serves all processes for the key."""

    def __init__(self, config, plan, task, task_id, deadline, cancelled):
        self.config = config
        self.policy = Policy(**plan['flash_budget'])
        self.plan = plan
        self.task = task
        self.task_id = task_id
        self.deadline = deadline
        self.cancelled = cancelled
        self.attempt = 0
        self.sequence = 0
        self.calls = 0
        self.spent = Decimal(0)
        self.unknown = False
        self.stop = None
        self.effort = 'none'
        self.ops = []
        if (
            task['series_id'] != plan['id']
            or task['model'] != self.policy.model
            or task['repo'] != plan['repo']
            or not task['graph_id']
            or not task['node_id']
            or task['phase'] not in PHASES
        ):
            raise Denied('Unbound Flash action')

    def start_attempt(self, number, previous=None):
        self.attempt = number
        self.sequence = 0
        self.effort = 'none'
        if (
            self.policy.minimal_after_progress
            and number > 1
            and previous
            and previous.get('resolved')
            and previous.get('diagnostics')
            and previous.get('decision') == 'retry'
        ):
            self.effort = 'minimal'

    def guard(self):
        if self.stop or self.cancelled() or time() >= self.deadline:
            raise Denied(self.stop or 'Cancelled or expired')
        settings = read_object(self.config)
        if digest(settings) != self.plan['config_hash']:
            raise Denied('Configuration changed')
        pinned = settings['repositories'][self.task['repo']]['isolation']['flash_budget']
        if Policy(**pinned) != self.policy:
            raise Denied('Unapproved policy')
        return settings

    def check(self, rows, price):
        settings = self.guard()
        p = self.policy
        task = self.task
        repo = task['repo']
        if not 1 <= self.attempt <= min(3, self.plan['attempts_per_worker']):
            raise Denied('Attempt limit')
        if price > available(self.config, settings, repo, rows, p):
            raise Denied('Account or experiment budget')
        series = [
            r
            for r in rows.values()
            if r.get('series') == self.plan['id'] and r['state'] != 'released'
        ]
        graph = [r for r in series if r['graph'] == task['graph_id']]
        if 'missions' in self.plan and task['phase'] in ('implementation', 'repair'):
            workers = {r['task'] for r in series if r['phase'] in ('implementation', 'repair')}
            if len(workers | {self.task_id}) > self.plan['limits']['max_worker_runs']:
                raise Denied('Series worker limit')
        node = [r for r in graph if r['node'] == task['node_id']]
        repairs = {r['task'] for r in graph if r['phase'] == 'repair'}
        if task['phase'] == 'repair':
            repairs.add(self.task_id)
        if len(repairs) > p.repairs:
            raise Denied('Repair limit')
        if (
            len({(r['task'], r['attempt']) for r in node} | {(self.task_id, self.attempt)})
            > self.plan['attempts_per_worker']
        ):
            raise Denied('Node attempt limit')
        if len(series) >= p.series_calls or len(graph) >= p.graph_calls:
            raise Denied('Flash call limit')
        common = automation(settings)
        local = automation(settings, settings['repositories'][repo])
        task_cap = money(min(common['task_usd'], local['task_usd'])) * money(common['rub_per_usd'])
        for group, cap in (
            (series, self.plan['limits']['budget_rub']),
            (graph, p.graph_rub),
            (node, task_cap),
        ):
            if sum(money(r['rub']) for r in group) + price > money(cap):
                raise Denied('Series, graph or task budget')

    @contextmanager
    def dispatch(self, inputs, outputs):
        p = self.policy
        self.sequence += 1
        identity = {
            'series': self.plan['id'],
            'graph': self.task['graph_id'],
            'node': self.task['node_id'],
            'task': self.task_id,
            'phase': self.task['phase'],
            'attempt': self.attempt,
            'call': self.sequence,
        }
        op = digest(identity)
        price = p.price(inputs, outputs)
        with ExitStack() as stack:
            with locked_config(self.config):
                rows = read_ledger(self.config)
                if op in rows:
                    raise Denied('Duplicate Flash operation')
                self.check(rows, price)
                stack.enter_context(lease(self.config, op))
                row = dict(
                    identity,
                    repo=self.task['repo'],
                    month=date.today().isoformat()[:7],
                    experiment=p.experiment,
                    tariff=p.tariff,
                    policy=digest(p.model_dump()),
                    model=p.model,
                    effort=self.effort,
                    inputs=inputs,
                    outputs=outputs,
                    rub=str(price),
                    reserved=True,
                    events=[],
                )
                event(row, 'reserved', rub=str(price))
                rows[op] = row
                write_ledger(self.config, rows)
            receipt = []
            self.observed_reasoning = False
            try:
                with locked_config(self.config):
                    rows = read_ledger(self.config)
                    row = rows[op]
                    if row['state'] != 'reserved':
                        raise Denied('Reservation changed')
                    settings = self.guard()
                    # Check the final balance and other owners again before handing
                    # the request to the transport. This operation is already held.
                    if available(self.config, settings, self.task['repo'], rows, p) < 0:
                        raise Denied('Balance changed before dispatch')
                    event(row, 'sent')
                    write_ledger(self.config, rows)
                    self.calls += 1
                    self.ops.append(op)
                yield receipt
            finally:
                with locked_config(self.config):
                    rows = read_ledger(self.config)
                    row = rows[op]
                    if row['state'] == 'reserved':
                        event(row, 'released')
                        row.update(rub='0', reserved=False)
                    else:
                        self.settle(row, price, receipt)
                    write_ledger(self.config, rows)

    def settle(self, row, price, receipt):
        evidence = {}
        try:
            if not receipt or any(r != receipt[0] for r in receipt):
                raise Denied('Missing or conflicting usage')
            usage = receipt[0]
            actual = money(usage['cost_rub'])
            signature = digest(usage)
            evidence = {'reported': str(actual), 'receipt': signature}
            if actual > price or any(
                type(usage.get(key, 0)) is not int or not 0 <= usage.get(key, 0) <= cap
                for key, cap in [
                    ('prompt_tokens', row['inputs']),
                    ('completion_tokens', row['outputs']),
                ]
            ):
                raise Denied('Unexpected charge or token count')
        except (ValueError, TypeError, KeyError, AttributeError):
            event(row, 'uncertain', **evidence)
            if evidence:
                row['rub'] = str(max(price, actual))
            row['unresolved'] = True
            self.unknown = True
            self.stop = 'cost_unknown'
            return
        self.spent += actual
        status = 'observed' if self.observed_reasoning else reasoning_status(usage, {})
        row['reasoning_status'] = status
        details = usage.get('completion_tokens_details') or {}
        inputs = usage.get('prompt_tokens_details') or {}
        counters = {
            'input': usage.get('prompt_tokens'),
            'output': usage.get('completion_tokens'),
            'reasoning': usage.get(
                'reasoning_tokens',
                details.get('reasoning_tokens') if isinstance(details, dict) else None,
            ),
            'cached': usage.get(
                'prompt_cache_hit_tokens',
                inputs.get('cached_tokens') if isinstance(inputs, dict) else None,
            ),
        }
        row['tokens'] = {k: v if type(v) is int and v >= 0 else None for k, v in counters.items()}
        if status == 'observed' and row['effort'] == 'none':
            self.stop = 'Unexpected reasoning'
        row.update(rub=str(actual), reserved=False, settled_at=time())
        event(row, 'settled', rub=str(actual), receipt=signature)


def monitor(relay, path, budget):
    """Broker stdin/stdout handshake. Streamed usage is settled once per request."""

    def reply(message):
        relay.stdin.write(message)
        relay.stdin.flush()

    with path.open('wb') as log:
        try:
            for line in relay.stdout:
                if line.strip() == b'READY':
                    log.write(line)
                    log.flush()
                    continue
                op, inputs, outputs = line.split()
                if op != b'FLASH_QUOTE':
                    raise ValueError('Invalid broker message')
                try:
                    with budget.dispatch(int(inputs), int(outputs)) as receipts:
                        log.write(b'REQUEST_STARTED\n')
                        log.flush()
                        reply(b'ALLOW\n')
                        complete = False
                        try:
                            for receipt in relay.stdout:
                                if receipt.strip() == b'FLASH_DONE':
                                    complete = True
                                    break
                                data = json.loads(receipt)
                                if data['model'] != budget.policy.model.split('/', 1)[1]:
                                    raise ValueError('Different model')
                                budget.observed_reasoning |= data.get('observed_reasoning') is True
                                receipts.append(data['usage'])
                                if len(receipts) == 1:
                                    log.write(receipt)
                                    log.flush()
                            if not complete:
                                raise ValueError('Incomplete broker stream')
                        finally:
                            if not complete:
                                receipts.clear()
                except Denied as exc:
                    budget.stop = str(exc)
                    log.write(b'BUDGET_STOP\n')
                    log.flush()
                    reply(b'DENY\n')
        except (OSError, ValueError, TypeError, KeyError):
            budget.unknown = True
            budget.stop = 'cost_unknown'
            relay.kill()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Reconcile one confirmed local Flash charge')
    parser.add_argument('config', type=Path)
    parser.add_argument('operation')
    parser.add_argument('rub')
    parser.add_argument('reference')
    args = parser.parse_args()
    reconcile(args.config, args.operation, args.rub, args.reference)
