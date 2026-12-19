import unittest

from orchestrator_contracts import describe


class SignatureTests(unittest.TestCase):
    def describe(self, source, parameters=None, keys=(), typed=True):
        return describe(source, dict(function='run', parameters=parameters,
                                     keys=keys, typed=typed))

    def test_async_signature_without_dict_or_defaults(self):
        source = """
async def run(path: Path, /, n: int = 1234, *args: str,
              sheet: str | None, flag: bool = do_not_run(), **kw: Any
              ) -> typing.Iterator[dict[str, Any]]:
    raise NotImplementedError
"""
        names = ['path', 'n', 'args', 'sheet', 'flag', 'kw']
        self.assertEqual(self.describe(source, names),
                         'Signature: async run(path: Path, /, n: int=..., '
                         '*args: str, sheet: str | None, flag: bool=..., '
                         '**kw: Any) -> Iterator[dict[str, Any]]')
        self.assertEqual(self.describe(source, names, typed=False),
                         'Signature: async run(path, /, n=..., *args, '
                         'sheet, flag=..., **kw)')

    def test_no_private_annotations_or_literals(self):
        source = """
def run(a: internal.Customer, *, b: Literal['private'] = 'sensitive',
        c: evaluate(), d: 'Optional[list[int]]') -> 'Hidden':
    return {'x': 'private'}
"""
        self.assertEqual(self.describe(source, ['a', 'b', 'c', 'd']),
                         'Signature: run(a, *, b=..., c, '
                         'd: Optional[list[int]])')

    def test_field_hints_do_not_export_unrequested_names(self):
        source = """
def run(path: Path):
    items = [str(n).strip() for n in values]
    count = 0
    count += 1
    amount: Decimal = compute()
    return {'labels': items, 'rows': count, 'price': amount,
            'other': path, 'kind': dynamic()}
"""
        self.assertEqual(self.describe(
            source, keys=['labels', 'rows', 'price', 'kind']),
            'Static field type hints: labels: list[str], rows: int, '
            'price: Decimal, kind: unknown')

    def test_reject_renames_and_ambiguous_functions(self):
        for source in ('def run(name): pass', '@wrapper\ndef run(x): pass',
                       'def run(x): pass\ndef run(x): pass'):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.describe(source, ['x'])

    def test_conflicting_assignments(self):
        source = """
def run():
    n = 1
    if flag:
        n = 'one'
    return {'n': n}
"""
        self.assertEqual(self.describe(source, keys=['n']),
                         'Static field type hints: n: unknown')
