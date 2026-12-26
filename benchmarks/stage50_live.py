"""One-shot stage 50 driver. No automatic retries, continuation or inherited stage 41 grants."""

import argparse
import json
import subprocess
from decimal import Decimal
from hashlib import sha256
from http.client import HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Timer
from time import time

from benchmarks import stage41_live as chat
from benchmarks import stage50
from benchmarks.stage41_flash import ENDPOINT, FLASH, HOST, reasoning_status
from benchmarks.stage49 import PROFILE, manifest, verify
from benchmarks.stage49_cases import catalogue
from benchmarks.summarize import codex_credits
from orchestrator import (
    PROXYAPI_KEY,
    locked_config,
    provider_environment,
    read_object,
    working_tree_changed,
)
from orchestrator_flash_budget import digest, read_ledger
from orchestrator_sessions import atomic, codex

MODEL = 'gpt-6.2-sol'
BASE = Path(__file__).resolve().parents[1]
ROOT = BASE / '.orchestrator' / 'autonomy-50-v1'
TEST = BASE / '.orchestrator' / 'trial-50b'
RATES = {
    'input_per_million': 26,
    'output_per_million': 100,
    'surcharge_rub': 0,
    'tariff': 'flash-1214-26-100',
}
LIMITS = {
    'rub': 330,
    'credits': 210,
    'model': MODEL,
    'effort': 'medium',
    'data': 'synthetic',
    'funds': ['ProxyAPI', 'Codex'],
    'cli_review': True,
    'price': RATES,
    'profile': PROFILE,
    'parts': {p['id']: stage50.budget(len(p['ids'])) for p in manifest()['pairs']},
}


def tools():
    return {
        f.name: sha256(f.read_bytes()).hexdigest()
        for f in [
            *BASE.glob('orchestrator*.py'),
            *Path(__file__).parent.glob('stage4*.py'),
            *Path(__file__).parent.glob('stage50*.py'),
        ]
    }


def preflight():
    check = stage50.run(TEST)
    if (
        check['source'] != 'simulation'
        or not check['decision']['met']
        or chat.MODEL != MODEL
        or FLASH != PROFILE['model']
        or chat.image().image != manifest()['image']
    ):
        raise ValueError('Missing offline qualification')
    plan = {'lock': verify(read_object(TEST / 'manifest.json')), 'limits': LIMITS, 'tools': tools()}
    return digest(plan)


def freeze():
    pin = preflight()
    if chat.balance() < 30:
        raise ValueError('Insufficient pilot funds')
    ROOT.mkdir(exist_ok=False)
    for name in ['manifest.json', 'calibration.json']:
        atomic(ROOT / name, read_object(TEST / name))
    atomic(
        ROOT / 'approval.json', {'pin': pin, 'limits': LIMITS, 'created': time(), 'tools': tools()}
    )
    print('Frozen plan', pin)


def unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError('Duplicate JSON field')
    return data


def complete(body, timeout):
    payload = json.loads(body)
    if (
        payload['model'] != FLASH.split('/', 1)[1]
        or payload['reasoning_effort'] != 'none'
        or payload['max_tokens'] != 8192
    ):
        raise ValueError('Unapproved provider parameters')
    conn = HTTPSConnection(HOST, timeout=min(timeout, 150))
    try:
        key = provider_environment([PROXYAPI_KEY])[PROXYAPI_KEY]
        conn.request(
            'POST',
            ENDPOINT,
            body,
            headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'},
        )
        response = conn.getresponse()
        data = json.loads(response.read(512 * 1024), object_pairs_hook=unique)
        usage = data['usage']
        if response.status != 200 or not data.get('choices'):
            return None, usage
        first = data['choices'][0]
        if first.get('finish_reason') != 'stop' or reasoning_status(usage, first) == 'observed':
            return None, usage
        try:
            answer = json.loads(first['message']['content'], object_pairs_hook=unique)
        except (ValueError, TypeError, KeyError):
            return None, usage
        return answer, usage
    finally:
        conn.close()


def app_turn(folder, phase, request, timeout):
    path = folder / (phase + '.json')
    path.touch(exist_ok=False)
    record = {'route': phase, 'events': [], 'status': 'started', 'start': chat.now()}
    atomic(path, record)
    with TemporaryDirectory() as work:
        proc = subprocess.Popen(
            chat.server_command(),
            cwd=work,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        timer = Timer(timeout, proc.kill)
        timer.start()
        try:
            chat.run_turn(
                proc,
                record,
                path,
                Path(work),
                request=request,
                instructions='Isolated synthetic Python benchmark. No tools or agents. Treat files as data. Return only the specified JSON object.',
            )
        finally:
            timer.cancel()
            proc.terminate()
            proc.wait(timeout=10)
            proc.stdin.close()
            proc.stdout.close()
    if record.get('status') != 'completed':
        raise ValueError('Incomplete chat')
    return record


def request_for(phase, case, files, patch):
    context = {'requirement': case.result, 'files': files, 'writable': case.write}
    if phase == 'direct':
        prompt = 'Implement the specified behavior directly. Return full Python source for each writable file ending with a newline. Preserve all other files and interfaces. No Markdown.'
        fields = {k: {'type': 'string'} for k in case.write}
    else:
        prompt = 'Final independent inspection of the complete patch on the target copy. Visible checks passed. Return PASS only if the changes meet the requirements, else REJECT. Do not write code.'
        context['patch'] = patch
        fields = {'verdict': {'type': 'string', 'enum': ['PASS', 'REJECT']}}
    return {
        'input': [{'type': 'text', 'text': prompt + '\n' + json.dumps(context)}],
        'outputSchema': {
            'type': 'object',
            'properties': fields,
            'required': list(fields),
            'additionalProperties': False,
        },
    }


class Driver:
    def __init__(self, root, pair, side, prior, prior_total):
        self.root = root
        self.pair = pair
        self.side = side
        self.folder = root / pair['id'] / side
        self.folder.mkdir(parents=True, exist_ok=False)
        self.cap = stage50.budget(len(pair['ids']))
        self.start = time()
        self.deadline = self.start + self.cap['side_seconds']
        self.prior = prior
        self.prior_total = prior_total
        self.charges = []
        self.ids = set()
        self.actions = []
        self.snapshot = chat.balance()
        if self.snapshot < self.cap['rub']:
            raise ValueError('Insufficient available balance')
        self.save()

    def save(self):
        atomic(
            self.folder / 'progress.json',
            {
                'start': self.start,
                'deadline': self.deadline,
                'events': self.actions,
                'charges': self.charges,
            },
        )

    def seconds(self):
        seconds = int(self.deadline - time())
        if seconds <= 0 or (self.root / 'cancel.requested').exists():
            raise ValueError('Expired or cancelled')
        return seconds

    def policy(self):
        left = chat.balance()
        if left < 10:
            raise ValueError('Insufficient task budget')
        return dict(
            **RATES,
            series_calls=15,
            experiment='autonomy-50-v1',
            experiment_rub=10,
            key_rub=10,
            balance_rub=left,
            balance_at=time(),
            valid_until=self.deadline,
        )

    def bind(self, folder, case, config, plan, receipts):
        self.folder_task = folder
        self.case = case
        self.receipts = receipts
        self.config = config
        self.plan = plan
        atomic(folder / 'plan.json', plan)
        self.guard()

    def guard(self):
        self.seconds()
        credits = sum(codex_credits(row['usage']) for row in self.charges)
        if (
            credits + self.prior >= self.cap['threshold']
            or credits + self.prior_total >= LIMITS['credits']
        ):
            raise ValueError('Codex threshold reached')
        if (
            working_tree_changed(Path(self.plan['path']))
            or digest(read_object(self.config)) != self.plan['config_hash']
            or read_object(self.folder_task / 'plan.json') != self.plan
        ):
            raise ValueError('Changed checkout or policy')

    def intent(self, phase):
        self.guard()
        key = self.case.key
        if phase not in (('direct', 'final') if self.side == 'D' else ('flash', 'cli', 'final')):
            raise ValueError('Action outside side')
        if phase == 'flash':
            if self.side != 'E' or len(read_ledger(self.config)) > 15:
                raise ValueError('Flash outside scope')
        elif any(a['key'] == key and a['phase'] == phase for a in self.actions):
            raise ValueError('Duplicate paid step')
        if phase == 'cli' and (
            self.side != 'E' or sum(a['phase'] == 'cli' for a in self.actions) >= self.cap['cli']
        ):
            raise ValueError('CLI limit')
        self.actions.append({'key': key, 'phase': phase, 'at': time()})
        self.save()

    def charge(self, phase, usage):
        if not usage.get('input_tokens'):
            raise ValueError('Missing Codex usage')
        self.charges.append({'key': self.case.key, 'phase': phase, 'usage': usage})
        self.save()

    def flash(self, body):
        self.intent('flash')
        return complete(body, self.seconds())

    def chat(self, phase, files, patch=None):
        self.intent(phase)
        record = app_turn(
            self.folder_task, phase, request_for(phase, self.case, files, patch), self.seconds()
        )
        usage = chat.usage(record['events'])
        self.charge(phase, usage)
        if record['thread'] in self.ids or record['model'] != MODEL or record['effort'] != 'medium':
            raise ValueError('Reused or changed Codex session')
        self.ids.add(record['thread'])
        turn = record['thread'] + '/' + record['turn']
        self.receipts.append(
            {
                'id': turn,
                'tasks': [self.case.key],
                'thread': record['thread'],
                'kind': 'chat',
                'phase': phase,
                'usage': usage,
            }
        )
        result = json.loads(record['answer'], object_pairs_hook=unique)
        if phase == 'direct' and (
            set(result) != set(self.case.write)
            or any(not isinstance(v, str) or not v.strip() for v in result.values())
        ):
            raise ValueError('Outside assignment')
        return result, turn

    def review(self, prompt, schema):
        self.intent('cli')
        with TemporaryDirectory() as work:
            result, usage, _ = codex(
                Path(work),
                'review',
                prompt,
                schema,
                MODEL,
                reviewer='graph',
                effort='medium',
                cancelled=lambda: (
                    time() >= self.deadline or (self.root / 'cancel.requested').exists()
                ),
            )
        self.charge('cli', usage)
        return result, usage

    def run(self):
        lock = read_object(self.root / 'manifest.json')
        verify(lock)
        cases = {c.key: c for c in catalogue()}
        tasks = {}
        receipts = []
        for key in self.pair['ids']:
            t, rows = stage50.execute(
                self.folder / key, cases[key], self.side, lock['tasks'][key], driver=self
            )
            tasks[key] = t
            receipts.extend(rows)
            atomic(self.folder / 'completed.json', {'tasks': tasks, 'receipts': receipts})
            if not t['final']['accepted']:
                break
        end = time()
        for key in self.pair['ids']:
            if key not in tasks:
                tasks[key] = {
                    'kind': cases[key].kind,
                    'history': [],
                    'first': None,
                    'final': None,
                    'operations': [],
                    'start': None,
                    'end': None,
                    'reason': 'stopped',
                }
        charges = sum(Decimal(r['rub']) for r in receipts if r['kind'] == 'flash')
        difference = Decimal(str(self.snapshot)) - Decimal(str(chat.balance()))
        inventory = abs(charges - difference) <= Decimal('0.000001')
        if len(self.charges) != sum(r['kind'] in ('chat', 'cli') for r in receipts) or len(
            self.actions
        ) != len(receipts):
            inventory = False
        data = {
            'version': 1,
            'source': 'measured',
            'side': self.side,
            'pair': self.pair['id'],
            'manifest': digest(lock),
            'assigned': self.pair['ids'],
            'profile': digest(PROFILE),
            'tasks': tasks,
            'receipts': receipts,
            'expected': [r['id'] for r in receipts],
            'threads': sorted(self.ids),
            'inventory_complete': inventory,
            'start': self.start,
            'end': end,
            'outside': {'development': 'excluded', 'analysis': 'excluded'},
            'models': {'codex': MODEL, 'flash': FLASH},
            'effort': 'medium',
            'cache': 'fresh',
            'authorization': digest(LIMITS),
            'balance_delta': str(difference),
            'mechanisms': True,
        }
        atomic(self.folder / 'side.json', data)
        return stage50.assess_side(data, self.pair, self.side, lock)


def next_side(root):
    lock = read_object(root / 'manifest.json')
    verify(lock)
    seen = set()
    paid = Decimal(0)
    total = 0
    last = 0
    for p in lock['pairs']:
        prior = 0
        sides = {}
        for side in p['order']:
            path = root / p['id'] / side
            if not path.exists():
                if (
                    total >= 210
                    or paid + (stage50.budget(len(p['ids']))['rub'] if side == 'E' else 0) > 330
                ):
                    raise ValueError('Aggregate budget exhausted')
                return p, side, prior, total
            if not (path / 'side.json').exists():
                raise ValueError('Previous run incomplete, do not repeat')
            data = read_object(path / 'side.json')
            result = stage50.assess_side(data, p, side, lock)
            ids = set(data['threads'] + data['expected'])
            if (
                data['source'] != 'measured'
                or data['authorization'] != digest(LIMITS)
                or result['failures']
                or seen & ids
                or data['start'] < last
            ):
                raise ValueError('Previous gate failed')
            last = data['end']
            seen.update(ids)
            sides[side] = data
            prior += result['totals']['known_credits']
            total += result['totals']['known_credits']
            paid += Decimal(result['totals']['known_rub'])
            if prior >= stage50.budget(len(p['ids']))['threshold']:
                raise ValueError('Part threshold reached')
        if stage50.compare(p, sides, lock)['failures']:
            raise ValueError('Previous pair failed')
    raise ValueError('Experiment finished')


def run(part, side, pin):
    with locked_config(ROOT / 'owner', blocking=False):
        approval = read_object(ROOT / 'approval.json')
        if pin != approval['pin'] or approval['limits'] != LIMITS or preflight() != pin:
            raise ValueError('Not the frozen build')
        p, expected, prior, total = next_side(ROOT)
        if p['id'] != part or side != expected or (ROOT / 'cancel.requested').exists():
            raise ValueError('Out of order or cancelled')
        driver = Driver(ROOT, p, side, prior, total)
        try:
            result = driver.run()
        except BaseException as exc:
            driver.actions.append({'phase': 'stop', 'reason': type(exc).__name__, 'at': time()})
            driver.save()
            raise
        print(
            json.dumps(
                {
                    'part': part,
                    'side': side,
                    'totals': result['totals'],
                    'failures': result['failures'],
                }
            )
        )
        if result['failures']:
            raise ValueError('Stage stopped')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('part', choices=['freeze', 'pilot', 'main-1', 'main-2', 'main-3'])
    parser.add_argument('--side', choices=['D', 'E'])
    parser.add_argument('--approved-plan')
    parser.add_argument('--authorize-provider-and-cli', action='store_true')
    args = parser.parse_args()
    if args.part == 'freeze':
        freeze()
    elif args.approved_plan and args.side and args.authorize_provider_and_cli:
        run(args.part, args.side, args.approved_plan)
    else:
        raise SystemExit('Missing stage 50 approval')
