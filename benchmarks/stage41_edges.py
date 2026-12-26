"""Early orders checks. Run inside a single synthetic package in Docker."""

import sys
import unittest


class Amounts(unittest.TestCase):
    def test_rounding(self):
        from amounts import cents

        for value, expected in (
            (' 12,305 ', 1231),
            ('-0.005', -1),
            ('2.025', 203),
            ('-9.995', -1000),
            ('1.00499999', 100),
            ('-0,0049', 0),
        ):
            with self.subTest(value=value):
                actual = cents(value)
                self.assertIs(type(actual), int)
                self.assertEqual(actual, expected)

    def test_long_digits(self):
        from amounts import cents

        # Do not stringify the result even on failure under the 640-digit limit.
        for value, expected in (
            ('1' + '0' * 4500, 10**4502),
            ('-' + '9' * 4501 + ',995', -(10**4503)),
            ('2.005' + '0' * 4500, 201),
        ):
            with self.subTest(prefix=value[:6]):
                actual = cents(value)
                self.assertIs(type(actual), int)
                self.assertTrue(actual == expected, 'precision loss on a long amount')
                self.assertEqual(sys.get_int_max_str_digits(), 640)


class Duplicates(unittest.TestCase):
    def test_exact_revision(self):
        from duplicates import latest

        class Revision(int):
            pass

        for rev in (Revision(1), Revision(0), True, False, 1.0, -1):
            with self.subTest(kind=type(rev).__name__), self.assertRaises(ValueError):
                latest(iter([{'id': 'k', 'rev': rev}]))
        first = {'id': ' k', 'rev': 0}
        last = {'id': 'k ', 'rev': 0}
        winners = latest(iter([first, last]))
        self.assertEqual(len(winners), 1)
        self.assertIs(winners[0], last)


class Report(unittest.TestCase):
    def test_cancellation_and_currency(self):
        from report import summarize

        rows = [
            {'id': 'a', 'rev': 0, 'cancelled': True},
            {'id': 'b', 'rev': 1, 'amount': '1.005', 'currency': ' gbp ', 'cancelled': 1},
            {'id': 'c', 'rev': 1, 'amount': '-1.005', 'currency': 'GBP'},
        ]
        self.assertEqual(summarize(iter(rows)), {'GBP': 0})
        with self.assertRaises(ValueError):
            summarize([{'id': 'x', 'rev': 1, 'currency': 'ßx', 'amount': '1'}])


if __name__ == '__main__':
    suites = {'amounts.py': Amounts, 'duplicates.py': Duplicates, 'report.py': Report}
    tests = unittest.TestSuite(
        unittest.defaultTestLoader.loadTestsFromTestCase(suites[name]) for name in sys.argv[1:]
    )
    if not tests.countTestCases():
        raise ValueError('Missing changed file')
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(tests).wasSuccessful())
