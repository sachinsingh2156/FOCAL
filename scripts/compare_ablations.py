"""FOCAL without one part, and FOCAL against cloud only by kind of task. Run after compare_shared.py."""
import sys,json,collections; sys.argv=['x','steady']
import io,contextlib
src=open('scripts/compare_shared.py').read().split("F=load('focal')")[0]; exec(src)
F=load('focal'); ab={}
for p in('abl_no_t0','abl_no_skip','abl_no_cache','abl_pairwise','abl_queue_blind'):
    B=load(p); rows=[(k[0],a['p_good']-B[k]['p_good']) for k,a in F.items() if k in B and a['p_good'] is not None and B[k]['p_good'] is not None]
    ab[p]=[*ci(rows,sk.get)[:2],ci(rows,lambda i:i)[1]]
json.dump(ab,open('runs/extra_ablation.json','w')); print(ab)
B=load('cloud_only'); t=collections.defaultdict(list)
for k,a in F.items():
    b=B.get(k)
    if b and a['p_good'] is not None and b['p_good'] is not None and not a['imputed'] and not b['imputed']: t[a['family']].append((k[0],a['p_good'],b['p_good']))
o={f:{'n':len({x[0] for x in v}),'focal':float(np.mean([x[1] for x in v])),'cloud':float(np.mean([x[2] for x in v])),'d':ci([(x[0],x[1]-x[2]) for x in v],sk.get)} for f,v in t.items()}
json.dump(o,open('runs/extra_family_measured.json','w')); print(o,sum(v['n'] for v in o.values()))
