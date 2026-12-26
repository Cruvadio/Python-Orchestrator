"""Sealed synthetic catalogue. Never copy this module into either participant checkout."""

import ast
from dataclasses import dataclass

from orchestrator_flash_budget import digest

KINDS = ('small_fix', 'transform', 'refactor', 'unit_test', 'integration', 'feature')


@dataclass(frozen=True)
class Case:
    key: str
    kind: str
    result: str
    base: dict
    correct: dict
    wrong: dict
    visible: str
    hidden: str
    mutant: str = ''
    rule: str = ''

    @property
    def write(self):
        return sorted(self.correct)

    @property
    def files(self):
        return {**self.base, 'visible.py': self.visible}

    def public(self):
        return {
            'id': self.key,
            'kind': self.kind,
            'result': self.result,
            'write': self.write,
            'read': sorted(self.files),
            'difficulty': 'linked'
            if len(self.write) > 1
            else 'structural'
            if self.rule or self.mutant
            else 'bounded',
            'base': digest(self.files),
            'checks': digest(self.visible),
            'acceptance': digest([self.hidden, self.mutant, self.rule]),
            'calibration': digest([self.correct, self.wrong]),
        }

    def scope(self, candidate):
        return not (
            set(candidate) != set(self.files)
            or any(candidate[k] != v for k, v in self.files.items() if k not in self.write)
            or not all(
                isinstance(candidate[k], str) and candidate[k] != self.base[k] for k in self.write
            )
        )

    def structure(self, code):
        if not self.rule:
            return True
        tree = ast.parse(code)
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
        if len(functions) != 1 or ast.dump(functions[0].args) != ast.dump(
            ast.parse(self.base['solution.py']).body[0].args
        ):
            return False
        nodes = list(ast.walk(tree))
        return {
            'comprehension': any(isinstance(n, ast.ListComp) for n in nodes)
            and not any(isinstance(n, ast.For) for n in nodes),
            'dispatch': any(isinstance(n, ast.Dict) for n in nodes)
            and not any(isinstance(n, (ast.If, ast.IfExp)) for n in nodes),
            'builtin': any(
                isinstance(n, ast.Call) and getattr(n.func, 'id', '') == 'any' for n in nodes
            )
            and not any(isinstance(n, ast.For) for n in nodes),
            'join': any(
                isinstance(n, ast.Call) and getattr(n.func, 'attr', '') == 'join' for n in nodes
            )
            and not any(isinstance(n, ast.AugAssign) for n in nodes),
            'iterative': any(isinstance(n, ast.While) for n in nodes)
            and not any(
                isinstance(n, ast.Call) and getattr(n.func, 'id', '') == 'solve' for n in nodes
            ),
        }[self.rule]


def function(body, args='x'):
    return (
        'def solve(' + args + '):\n' + ''.join('    ' + line + '\n' for line in body.splitlines())
    )


def simple(key, kind, goal, old, right, wrong, visible, hidden, rule='', args='x'):
    variants = [{'solution.py': function(body, args)} for body in (old, right, wrong)]
    prefix = 'from solution import solve\n'
    return Case(
        key, kind, goal, *variants, prefix + visible + '\n', prefix + hidden + '\n', rule=rule
    )


def paired(key, goal, helper, call, bad, visible, hidden):
    def files(h, f):
        return {
            'helper.py': function(h),
            'solution.py': 'from helper import solve as helper\n' + function(f),
        }

    return Case(
        key,
        'integration',
        goal,
        files('return None', 'return None'),
        files(helper, call),
        files(helper, bad),
        'from solution import solve\n' + visible + '\n',
        'from solution import solve\nfrom helper import solve as check\n' + hidden + '\n',
    )


def test_task(key, goal, good, bad, sample, extra):
    prefix = 'from solution import solve\n'
    # The mutable test file is the deliverable. The oracle implementations are host-only.
    return Case(
        key,
        'unit_test',
        'Add executable top-level assertions in test_solution.py. ' + goal,
        {'solution.py': function(good), 'test_solution.py': prefix},
        {'test_solution.py': prefix + sample + '\n' + extra + '\n'},
        {'test_solution.py': prefix + sample + '\n'},
        'import test_solution\n',
        'import test_solution\n',
        mutant=function(bad),
    )


def catalogue():
    empty = 'raise NotImplementedError'
    fix, transform, refactor, _, _, feature = KINDS
    return [
        simple(
            'dev-triple',
            fix,
            'Triple an integer.',
            'return x',
            'return 3*x',
            'return abs(3*x)',
            'assert solve(2)==6',
            'assert solve(-2)==-6',
        ),
        paired(
            'dev-separator',
            'helper.solve returns trimmed input. solution.solve wraps trimmed input in brackets.',
            'return x.strip()',
            "return '['+helper(x)+']'",
            "return '['+x+']'",
            "assert solve('a')=='[a]'",
            "assert check(' a ' )=='a' and solve(' a ' )=='[a]'",
        ),
        simple(
            'pilot-wrap',
            fix,
            'Return angle in [-180,180) for integer degrees.',
            'return x%360',
            'return (x+180)%360-180',
            'return x-360 if x>=180 else x',
            'assert solve(270)==-90',
            'assert [solve(i) for i in (-541,180,901)]==[179,-180,-179]',
        ),
        simple(
            'pilot-depth',
            transform,
            'Return maximum nesting of balanced parentheses, ignoring letters.',
            empty,
            "d=m=0\nfor c in x:\n    d+=(c=='(')-(c==')')\n    m=max(d,m)\nreturn m",
            "return x.count('(')",
            "assert solve('(a(b))')==2",
            "assert solve('()((a))()')==2 and solve('')==0",
        ),
        paired(
            'pilot-roman',
            'helper.solve maps one Roman digit I,V,X to its value. solution.solve sums digits subtracting each smaller digit before a larger one.',
            "return {'I':1,'V':5,'X':10}[x]",
            'v=list(map(helper,x))+[0]\nreturn sum(-a if a<b else a for a,b in zip(v,v[1:]))',
            'return sum(map(helper,x))',
            "assert solve('XVI')==16",
            "assert check('V')==5 and solve('XIV')==14 and solve('IX')==9",
        ),
        simple(
            'leap',
            fix,
            'Gregorian leap year predicate for positive years.',
            'return x%4==0',
            'return x%400==0 or x%4==0 and x%100!=0',
            'return x%4==0 and x%100!=0',
            'assert solve(2024) and not solve(2023)',
            'assert solve(2000) and not solve(1900) and not solve(2100)',
        ),
        simple(
            'percentile',
            fix,
            'Return median of nonempty numbers without changing input.',
            'return sorted(x)[len(x)//2]',
            'v=sorted(x)\nn=len(v)\nreturn (v[n//2]+v[(n-1)//2])/2',
            'x.sort()\nreturn (x[len(x)//2]+x[(len(x)-1)//2])/2',
            'assert solve([1,4])==2.5',
            'a=[9,1,2]\nassert solve(a)==2 and a==[9,1,2]\nassert solve([-2,1])==-0.5',
        ),
        simple(
            'windows',
            fix,
            'All overlapping length-three slices of a string in input order.',
            'return [x[i:i+3] for i in range(len(x)-3)]',
            'return [x[i:i+3] for i in range(len(x)-2)]',
            'return [x[i:i+3] for i in range(max(1,len(x)-2))]',
            "assert solve('abcd')==['abc','bcd']",
            "assert solve('ab')==[] and solve('aaaa')==['aaa','aaa']",
        ),
        simple(
            'prefix',
            fix,
            'Remove exactly one leading literal tmp- prefix, preserve remaining characters.',
            "return x.lstrip('tmp-')",
            "return x.removeprefix('tmp-')",
            "return x.replace('tmp-','',1)",
            "assert solve('tmp-map')=='map'",
            "assert solve('x-tmp-z')=='x-tmp-z' and solve('tmp-tmp-x')=='tmp-x'",
        ),
        simple(
            'floor-root',
            fix,
            'Exact integer square root of any nonnegative integer.',
            'return round(x**.5)',
            'from math import isqrt\nreturn isqrt(x)',
            'return int(x**.5)',
            'assert solve(8)==2',
            'assert solve(10**60-1)==10**30-1 and solve(0)==0',
        ),
        simple(
            'runs',
            transform,
            'Run-length encode consecutive letters as a list of (letter,count).',
            empty,
            'from itertools import groupby\nreturn [(k,len(list(g))) for k,g in groupby(x)]',
            'return [(c,x.count(c)) for c in dict.fromkeys(x)]',
            "assert solve('aab')==[('a',2),('b',1)]",
            "assert solve('aba')==[('a',1),('b',1),('a',1)] and solve('')==[]",
        ),
        simple(
            'transpose',
            transform,
            'Transpose ragged lists into lists, padding missing cells with None.',
            empty,
            'from itertools import zip_longest\nreturn list(map(list,zip_longest(*x)))',
            'return list(map(list,zip(*x)))',
            'assert solve([[1],[2]])==[[1,2]]',
            'assert solve([[1,2],[],[3]])==[[1,None,3],[2,None,None]] and solve([])==[]',
        ),
        simple(
            'delta',
            transform,
            'Decode a list of signed deltas to cumulative totals, resetting at None without emitting that marker.',
            empty,
            'out=[]\nn=0\nfor v in x:\n    if v is None:\n        n=0\n    else:\n        n+=v\n        out.append(n)\nreturn out',
            'from itertools import accumulate\nreturn list(accumulate(v for v in x if v is not None))',
            'assert solve([2,-1])==[2,1]',
            'assert solve([0,5,None,-3,None,None,1])==[0,5,-3,1]',
        ),
        simple(
            'path-map',
            transform,
            'Flatten nested dictionaries to a dict of tuple paths to leaves, omitting empty dictionaries.',
            empty,
            'out={}\nfor k,v in x.items():\n    if isinstance(v,dict):\n        out.update({(k,*p):a for p,a in solve(v).items()})\n    else:\n        out[(k,)]=v\nreturn out',
            'return {(k,t):a for k,v in x.items() for t,a in v.items()}',
            "assert solve({'a':{'b':2}})=={('a','b'):2}",
            "assert solve({'a.b':False,'a':{'b':{'c':0}},'z':{}})=={('a.b',):False,('a','b','c'):0}",
        ),
        simple(
            'csv',
            transform,
            'Parse one comma-separated CSV record including quoted commas and escaped double quotes using standard CSV rules.',
            empty,
            'import csv\nreturn next(csv.reader([x]))',
            """return [i.strip('"') for i in x.split(',')]""",
            "assert solve('a,b')==['a','b']",
            """assert solve('"a,b","c""d",')==['a,b','c"d','']""",
        ),
        simple(
            'squares',
            refactor,
            'Replace the loop with one list comprehension for squares of nonnegative values. Preserve interface and order.',
            'a=[]\nfor v in x:\n    if v>=0: a.append(v*v)\nreturn a',
            'return [v*v for v in x if v>=0]',
            'return [v*v for v in x if v>0]',
            'assert solve([2,-1])==[4]',
            'assert solve(iter([0,2,2]))==[0,4,4] and solve([])==[]',
            'comprehension',
        ),
        simple(
            'directions',
            refactor,
            'Replace branching by a dictionary lookup for compass deltas with fallback (0,0).',
            "if x=='N': return (0,1)\nif x=='S': return (0,-1)\nreturn (0,0)",
            "return {'N':(0,1),'S':(0,-1)}.get(x,(0,0))",
            "return {'N':(0,1),'S':(0,-1)}[x]",
            "assert solve('N')==(0,1)",
            "assert solve('?')==(0,0) and solve('S')==(0,-1)",
            'dispatch',
        ),
        simple(
            'negative',
            refactor,
            'Use builtin any and preserve short-circuiting on the first negative.',
            'for v in x:\n    if v<0: return True\nreturn False',
            'return any(v<0 for v in x)',
            'return any([v<0 for v in x])',
            'assert solve([1,-3])',
            'assert solve(iter([-1,None])) and not solve([0])',
            'builtin',
        ),
        simple(
            'render',
            refactor,
            'Replace string accumulation with join preserving the trailing colon after each value.',
            "out=''\nfor v in x: out+=str(v)+':'\nreturn out",
            "return ''.join(str(v)+':' for v in x)",
            "return ':'.join(map(str,x))+':'",
            "assert solve([1,2])=='1:2:'",
            "assert solve([])=='' and solve([None])=='None:'",
            'join',
        ),
        simple(
            'gcd',
            refactor,
            'Replace recursion with a while loop, preserving gcd of a nonnegative integer pair.',
            'a,b=x\nreturn a if b==0 else solve((b,a%b))',
            'a,b=x\nwhile b: a,b=b,a%b\nreturn a',
            'a,b=x\nwhile b: a,b=b,a%b\nreturn a or 1',
            'assert solve((8,6))==2',
            'assert solve((0,0))==0 and solve((7,0))==7',
            'iterative',
        ),
        test_task(
            'palindrome',
            'Text palindrome ignores case and spaces.',
            "s=x.replace(' ','').casefold()\nreturn s==s[::-1]",
            'return x==x[::-1]',
            "assert solve('aba')",
            "assert solve('A b a') and not solve('xy')",
        ),
        test_task(
            'clamp',
            'Clamp to [0,100].',
            'return max(0,min(100,x))',
            'return max(0,x)',
            'assert solve(-1)==0',
            'assert solve(101)==100 and solve(25)==25',
        ),
        test_task(
            'factorial',
            'Return factorial including zero.',
            'import math\nreturn math.factorial(x)',
            'import math\nreturn math.factorial(x) if x else 0',
            'assert solve(3)==6',
            'assert solve(0)==1',
        ),
        test_task(
            'intersection',
            'Return sorted intersection with no duplicates for a pair of integer lists.',
            'return sorted(set(x[0])&set(x[1]))',
            'return sorted(i for i in x[0] if i in x[1])',
            'assert solve(([2],[2]))==[2]',
            'assert solve(([2,1,1],[1,2]))==[1,2]',
        ),
        test_task(
            'extension',
            'Return last suffix with dot, empty for dotfiles without extension.',
            'from pathlib import PurePosixPath\nreturn PurePosixPath(x).suffix',
            "return x[x.rfind('.'):] if '.' in x else ''",
            "assert solve('x.py')=='.py'",
            "assert solve('.profile')==''",
        ),
        paired(
            'duration',
            'helper.solve decomposes integer seconds into (total minutes,seconds). solution.solve renders MM:SS with at least two digits for each.',
            'return divmod(x,60)',
            "return '%02d:%02d'%helper(x)",
            "a,b=helper(x)\nreturn '%02d:%02d'%(a%60,b)",
            "assert solve(61)=='01:01'",
            "assert check(125)==(2,5) and solve(6000)=='100:00'",
        ),
        paired(
            'cartesian',
            'helper.solve returns Cartesian pairs of two lists in nested-loop order. solution.solve filters equal elements.',
            'from itertools import product\nreturn list(product(*x))',
            'return [(a,b) for a,b in helper(x) if a!=b]',
            'return list(dict.fromkeys((a,b) for a,b in helper(x) if a!=b))',
            'assert solve(([1],[1,2]))==[(1,2)]',
            'assert check(([2],[2]))==[(2,2)] and solve(([1,1],[2]))==[(1,2),(1,2)]',
        ),
        paired(
            'checksum',
            'helper.solve computes integer sum of bytes modulo 256. solution.solve returns two uppercase hexadecimal digits.',
            'return sum(x)%256',
            "return '%02X'%helper(x)",
            "return '%02x'%helper(x)",
            "assert solve(bytes([1,2]))=='03'",
            "assert check(bytes([255,2]))==1 and solve(bytes([255]))=='FF'",
        ),
        paired(
            'histogram',
            'helper.solve counts letters in a string. solution.solve returns the most frequent letter breaking ties lexicographically, or None.',
            'from collections import Counter\nreturn dict(Counter(x))',
            'd=helper(x)\nreturn min(d,key=lambda k:(-d[k],k),default=None)',
            'd=helper(x)\nreturn max(d,key=d.get,default=None)',
            "assert solve('abb')=='b'",
            "assert check('aa')=={'a':2} and solve('ba')=='a' and solve('') is None",
        ),
        paired(
            'overlap',
            'helper.solve intersects a pair of closed integer intervals as (max start,min end). solution.solve returns number of common integers.',
            'a,b=x\nreturn max(a[0],b[0]),min(a[1],b[1])',
            'a,b=helper(x)\nreturn max(0,b-a+1)',
            'a,b=helper(x)\nreturn b-a+1',
            'assert solve(((1,3),(2,6)))==2',
            'assert check(((2,5),(3,3)))==(3,3) and solve(((1,2),(9,10)))==0',
        ),
        simple(
            'rotate',
            feature,
            'Extend identity copy of list with optional signed right rotation k, returning a fresh list.',
            'return x.copy()',
            'n=k%len(x) if x else 0\nreturn x[-n:]+x[:-n]',
            'return x[-k:]+x[:-k]',
            'assert solve([1,2],1)==[2,1]',
            'a=[1,2,3]\nassert solve(a)==a and solve(a) is not a and solve(a,-4)==[2,3,1] and solve([],4)==[]',
            args='x,k=0',
        ),
        simple(
            'escape',
            feature,
            'Extend rendering str(x) with optional HTML escaping including quotes.',
            'return str(x)',
            'import html\nreturn html.escape(str(x)) if escape else str(x)',
            'import html\nreturn html.escape(str(x),quote=False) if escape else str(x)',
            "assert solve('<',True)=='&lt;'",
            "assert solve(chr(34),True)=='&quot;' and solve('<')=='<' and solve(2)=='2'",
            args='x,escape=False',
        ),
        simple(
            'chunks',
            feature,
            'Extend single-list wrapping with optional positive chunk size n. Invalid n raises ValueError.',
            'return [x]',
            'if n is None: return [x]\nif n<=0: raise ValueError\nreturn [x[i:i+n] for i in range(0,len(x),n)]',
            'if n is None: return [x]\nreturn [x[i:i+n] for i in range(0,len(x),n)]',
            'assert solve([1,2,3],2)==[[1,2],[3]]',
            'assert solve([])==[[]] and solve([],1)==[]\ntry: solve([1],-2)\nexcept ValueError: pass\nelse: raise AssertionError',
            args='x,n=None',
        ),
        simple(
            'nearest',
            feature,
            'Extend exact sorted list search to optionally return insertion index for a missing value. Use first duplicate.',
            'return x.index(value) if value in x else -1',
            'from bisect import bisect_left\ni=bisect_left(x,value)\nreturn i if insert or i<len(x) and x[i]==value else -1',
            'from bisect import bisect_right\nreturn bisect_right(x,value) if insert else x.index(value) if value in x else -1',
            'assert solve([1,3],2,True)==1',
            'assert solve([2,2],2,True)==0 and solve([2],3)==-1 and solve([],1,True)==0',
            args='x,value,insert=False',
        ),
        simple(
            'unique',
            feature,
            'Extend sorted numeric output with optional distinct descending mode, while preserving default duplicates.',
            'return sorted(x)',
            'return sorted(set(x),reverse=True) if distinct else sorted(x)',
            'return sorted(set(x),reverse=distinct)',
            'assert solve([1,2,2],True)==[2,1]',
            'assert solve([1,1])==[1,1] and solve([],True)==[] and solve([0,-1,0,3],True)==[3,0,-1]',
            args='x,distinct=False',
        ),
    ]
