"""P(good) of each model on the test requests that every model answered."""
import json,collections,statistics as st
R=[json.loads(l) for l in open('runs/sim/replay_test.jsonl')]
W={}
for l in open('data/workload/all.jsonl'):
    r=json.loads(l); W[r['id']]=r
el={r['id'] for r in map(json.loads,open('runs/quality/cloud_test.jsonl'))}
print(len(el)); r0=[r for r in R if r['id'] in el][0]
print({k:(list(v) if isinstance(v,dict) else v) for k,v in r0.items()})
o=open('runs/extra_tiers.jsonl','w')
T={'T1L':'T1:LOW','T1M':'T1:MID','T2F':'T2F','T2':'T2','T3':'T3'}
S=[r for r in R if r['id'] in el and W[r['id']]['gt']['task'] not in('mcq_check','admin_query')]
g=lambda r,k:(r['opts'].get(k) or (r['opts'].get('T3R') if k=='T3' else None) or {}).get('p_good')
C2=[r for r in S if all(g(r,k) is not None for k in T.values())]
print(len(S),len(C2))
for n,k in T.items():
    m=st.mean(g(r,k) for r in C2); o.write(json.dumps({'tier':n,'p_good':m,'n':len(C2)})+'\n')
    f=collections.defaultdict(list); [f[r['family']].append(g(r,k)) for r in C2]
    print(n,round(m,3),{a:(len(v),round(st.mean(v),2)) for a,v in f.items()})
