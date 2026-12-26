"""FOCAL against each policy on the requests both were scored on, with intervals over question
templates. Reads the per-request rows of run_baselines.py. Usage: compare_shared.py [steady|burst]"""
import sys,json,re,glob,collections
sys.path[:0]=['.','scripts']
import numpy as np
from resplit import skeleton
W={}
for l in open('data/workload/all.jsonl'):
    r=json.loads(l); W[r['id']]=r
ro=json.load(open('data/workload/roster.json')); ro=ro if isinstance(ro,list) else ro.get('students',ro)
names=sorted({p for s in ro for p in [s['name'],*s['name'].split()]},key=len,reverse=True)
nre=re.compile(r'\b('+'|'.join(map(re.escape,names))+r')\b',re.I)
sk={i:(r['gt']['task'],skeleton(r['text'],nre)) for i,r in W.items()}
sc=sys.argv[1] if len(sys.argv)>1 else 'steady'
def load(p):
    d={}
    for f in sorted(glob.glob(f'runs/baselines/test/{sc}/{p}/seed*.jsonl')):
        for l in open(f):
            r=json.loads(l); d[(r['id'],r['seed'],r['n'])]=r
    return d
def ci(rows,key):
    by=collections.defaultdict(list)
    for i,d in rows: by[key(i)].append(d)
    s=np.array([sum(v) for v in by.values()]); n=np.array([len(v) for v in by.values()])
    rng=np.random.default_rng(0); ix=rng.integers(0,len(s),(10000,len(s))); m=s[ix].sum(1)/n[ix].sum(1)
    return round(float(s.sum()/n.sum()),4),[round(float(x),4) for x in np.percentile(m,[2.5,97.5])],len(s)
F=load('focal'); out={}
SCHOOL={'mcq_check','admin_query'}
pol=[p.split('/')[-1] for p in sorted(glob.glob(f'runs/baselines/test/{sc}/*')) if not p.split('/')[-1].startswith('abl') and '/focal' not in p] if sc=='steady' else ['cloud_only','tools_first','learned_router_gate']
for p in pol:
    B=load(p); o={}
    for tag,ok in [('all',lambda a,b:True),('measured',lambda a,b:not a['imputed'] and not b['imputed']),('no_school_data',lambda a,b:a['task'] not in SCHOOL),('measured_no_school_data',lambda a,b:a['task'] not in SCHOOL and not a['imputed'] and not b['imputed'])]:
        rows=[];fa=[];ba=[]
        for k,a in F.items():
            b=B.get(k)
            if not b or a['p_good'] is None or b['p_good'] is None or not ok(a,b): continue
            rows.append((k[0],a['p_good']-b['p_good'])); fa.append(a['p_good']); ba.append(b['p_good'])
        o[tag]={'n':len({r[0] for r in rows}),'focal':round(float(np.mean(fa)),4),'policy':round(float(np.mean(ba)),4),'req':ci(rows,lambda i:i),'tpl':ci(rows,sk.get)}
    out[p]=o
    print(p); [print('   ',t,v) for t,v in o.items()]
B=load('cloud_only')
for lev in ('family','task'):
    t=collections.defaultdict(list)
    for k,a in F.items():
        b=B.get(k)
        if b and a['p_good'] is not None and b['p_good'] is not None: t[a['family'] if lev=='family' else a['family']+'/'+a['task']].append((k[0],a['p_good'],b['p_good'],b['imputed'],a['final']))
    out['by_'+lev]={k:{'n':len({x[0] for x in v}),'focal':round(float(np.mean([x[1] for x in v])),4),'cloud':round(float(np.mean([x[2] for x in v])),4),'imputed':round(float(np.mean([x[3] for x in v])),3),'d':ci([(x[0],x[1]-x[2]) for x in v],lambda i:i),'dt':ci([(x[0],x[1]-x[2]) for x in v],sk.get),'by':dict(collections.Counter(x[4] for x in v))} for k,v in t.items()}
    for k,v in sorted(out['by_'+lev].items()): print(k,v)
s=collections.Counter(r['final'] for r in F.values() if r['served']); n=sum(s.values()); out['share']={k:round(v/n,4) for k,v in s.items()}; print(out['share'],n)
json.dump(out,open(f'runs/extra_{sc}.json','w'),indent=1)
