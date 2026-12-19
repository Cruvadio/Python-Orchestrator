"""Synthetic order import acceptance tests. No network or real data."""

from decimal import Decimal
import unittest

from amounts import cents
from duplicates import latest
from report import summarize


class Orders(unittest.TestCase):
    def test_api(self):
        for f in (cents, latest, summarize):
            self.assertTrue(callable(f))

    def test_amounts(self):
        for value, expected in [
            (' 12,305 ', 1231), ('-0.005', -1), ('0.004', 0),
            ('+9', 900), ('1.005', 101), ('-1.555', -156),
            ('9999999999999.99', 999999999999999),
        ]:
            with self.subTest(value=value):
                self.assertEqual(cents(value), expected)
                self.assertIs(type(cents(value)), int)

    def test_reject(self):
        for value in (None, '', True, Decimal('2'), 'inf', 'NaN',
                      '1e3', '.45', '2.', '1,0.2', '1 234', '1_2', '١'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                cents(value)

    def test_latest(self):
        rows = [dict(id=k, rev=r, seq=i) for i, (k, r) in enumerate(
            [(' b ', 1), ('a', 2), ('b', 4), ('a ', 2), ('b', 2)])]
        copy = [dict(row) for row in rows]
        result = latest(iter(rows))
        self.assertEqual(rows, copy)
        self.assertEqual(result, [rows[2], rows[3]])
        self.assertEqual(latest([]), [])

    def test_bad_rows(self):
        for row in ({}, dict(id=1, rev=2), dict(id=' ', rev=0),
                    dict(id='a', rev=-1), dict(id='a', rev=True),
                    dict(id='b', rev=1.5), None):
            with self.subTest(row=row), self.assertRaises(ValueError):
                latest([row])

    def test_summary(self):
        rows = [dict(id=k, rev=r, currency=c, amount=a, cancelled=x)
                for k, r, c, a, x in [
                    ('x', 1, 'usd', 'bad', False),
                    ('y', 0, 'EUR', '5,25', False),
                    ('x ', 2, ' usd ', '0.015', False),
                    ('z', 1, 'USD', '-1', False),
                    ('w', 3, 'JPY', 'bad', True),
                    ('k', 2, 'eur', '-5.25', False)]]
        self.assertEqual(summarize(iter(rows)), {'EUR': 0, 'USD': -98})
        self.assertEqual(summarize([]), {})
        self.assertEqual(summarize([dict(id='x', rev=0, amount='1',
                                         currency='usd')]), {'USD': 100})

    def test_invalid_summary(self):
        for c, a in [('eur', 'bad'), ('EU', '1'), ('a1b', '1'),
                     ('ßx', '1'), ('', '1'), (None, '1')]:
            with self.subTest(c=c), self.assertRaises(ValueError):
                summarize([dict(id='x', rev=1, amount=a, currency=c)])


if __name__ == '__main__':
    import sys
    from pathlib import Path
    mandatory = '--all' in sys.argv
    tests = ['test_api']
    for module, methods in [
        ('amounts', ['test_amounts', 'test_reject']),
        ('duplicates', ['test_latest', 'test_bad_rows']),
        ('report', ['test_summary', 'test_invalid_summary']),
    ]:
        if mandatory or Path(module + '.py').read_bytes() != (
                Path('original') / (module + '.py')).read_bytes():
            tests.extend(methods)
    suite = unittest.TestSuite(Orders(t) for t in tests)
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
