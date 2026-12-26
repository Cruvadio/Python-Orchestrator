"""Independent scripted responses for the direct side of the offline rehearsal only."""

from benchmarks.stage49_cases import function

DIRECT = {
    'pilot-wrap': 'q,r=divmod(x+180,360)\nreturn r-180',
    'pilot-depth': "depth=0\npeak=0\nfor ch in x:\n    if ch=='(': depth+=1\n    if ch==')': depth-=1\n    if depth>peak: peak=depth\nreturn peak",
    'pilot-roman': (
        "return [1,5,10]['IVX'.index(x)]",
        'total=last=0\nfor c in reversed(x):\n    n=helper(c)\n    total+=n if n>=last else -n\n    last=n\nreturn total',
    ),
    'leap': 'import calendar\nreturn calendar.isleap(x)',
    'percentile': 'from statistics import median\nreturn median(x)',
    'windows': 'return [x[i-3:i] for i in range(3,len(x)+1)]',
    'prefix': "return x[4:] if x.startswith('tmp-') else x",
    'floor-root': 'lo,hi=0,x+1\nwhile hi-lo>1:\n    mid=(hi+lo)//2\n    if mid*mid>x: hi=mid\n    else: lo=mid\nreturn lo',
    'runs': 'out=[]\nfor c in x:\n    if out and out[-1][0]==c: out[-1]=(c,out[-1][1]+1)\n    else: out.append((c,1))\nreturn out',
    'transpose': 'return [[row[i] if i<len(row) else None for row in x] for i in range(max(map(len,x),default=0))]',
    'delta': 'a=[]\nlast=0\nfor d in x:\n    if d is None:\n        last=0\n        continue\n    last+=d\n    a.append(last)\nreturn a',
    'path-map': 'def walk(t,path):\n    for key,v in t.items():\n        p=path+(key,)\n        if isinstance(v,dict): yield from walk(v,p)\n        else: yield p,v\nreturn dict(walk(x,()))',
    'csv': 'from csv import reader\nrow,=reader((x,))\nreturn row',
    'squares': 'values=[a**2 for a in x if not a<0]\nreturn values',
    'directions': "moves={'S':(0,-1),'N':(0,1)}\nreturn moves.get(x,(0,0))",
    'negative': 'return any(0>value for value in x)',
    'render': "return ''.join('%s:'%v for v in map(str,x))",
    'gcd': 'u,v=x\nwhile u: v,u=u,v%u\nreturn v',
    'palindrome': "assert solve('No on') is True\nassert not solve('ab')",
    'clamp': 'assert [solve(i) for i in (-4,0,50,203)]==[0,0,50,100]',
    'factorial': 'assert [solve(i) for i in range(4)]==[1,1,2,6]',
    'intersection': 'assert solve(([5,5,3],[3,5]))==[3,5]',
    'extension': "assert [solve(i) for i in ('a.b.c','.config')]==['.c','']",
    'duration': ('return x//60,x%60', "m,s=helper(x)\nreturn f'{m:02}:{s:02}'"),
    'cartesian': (
        'return [(i,j) for i in x[0] for j in x[1]]',
        'return list(filter(lambda pair:pair[0]!=pair[1],helper(x)))',
    ),
    'checksum': ('return sum(x)&255', "return format(helper(x),'02X')"),
    'histogram': (
        'counts={}\nfor c in x: counts[c]=counts.get(c,0)+1\nreturn counts',
        'd=helper(x)\nreturn max(sorted(d),key=d.get,default=None)',
    ),
    'overlap': (
        'starts,ends=zip(*x)\nreturn max(starts),min(ends)',
        'lo,hi=helper(x)\nreturn len(range(lo,hi+1))',
    ),
    'rotate': 'if not x: return []\nsplit=(-k)%len(x)\nreturn x[split:]+x[:split]',
    'escape': 'from html import escape as quote\ns=str(x)\nreturn s if not escape else quote(s)',
    'chunks': 'if n is None: return [x]\nif n<1: raise ValueError\nparts=[]\nwhile x:\n    parts.append(x[:n])\n    x=x[n:]\nreturn parts',
    'nearest': 'for i,v in enumerate(x):\n    if v==value or insert and v>value: return i\nreturn len(x) if insert else -1',
    'unique': 'if distinct: return sorted(dict.fromkeys(x),reverse=True)\nreturn sorted(x)',
}


def respond(key, public):
    body = DIRECT[key]
    if isinstance(body, tuple):
        return {
            'helper.py': function(body[0]),
            'solution.py': 'from helper import solve as helper\n' + function(body[1]),
        }
    if 'test_solution.py' in public:
        return {'test_solution.py': 'from solution import solve\n' + body + '\n'}
    args = public['solution.py'].split('(', 1)[1].split(')', 1)[0]
    return {'solution.py': function(body, args)}
