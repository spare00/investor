"""Reproduce diagnostic proxies from perf_review_extract.sql output (not FX-adjusted alpha)."""
import csv, io, json, sys
from datetime import date
from math import prod
from pathlib import Path
s=Path(sys.argv[1]).read_text()
def section(n):
    t=s.split('===== '+n+' ',1)[1].split('=====\n',1)[1].split('\n===== ',1)[0]
    return list(csv.DictReader(io.StringIO('\n'.join(l for l in t.splitlines() if l and not l.startswith('('))),delimiter='|'))
p={r['d']:r for r in section('03_snapshots_daily')}
b={sym:{r['d']:float(r['last']) for r in section('05_benchmark_daily') if r['symbol']==sym} for sym in ['SPY','QQQ','VAS','IOZ']}
dates=sorted(set(p).intersection(*(set(v) for v in b.values())))
dates=[d for d in dates if date.fromisoformat(d).weekday()<5]
def calc(start,end):
    ds=[d for d in dates if start<=d<=end]
    rets=[sum(b[x][d]/b[x][a]-1 for x in b)/4 for a,d in zip(ds,ds[1:])]
    nav=[float(p[d]['equity']) for d in ds]
    result={'start':ds[0],'end':ds[-1],'observations':len(ds),'account_pct':100*(nav[-1]/nav[0]-1),'basket_pct':100*(prod(1+r for r in rets)-1),'80pct_policy_pct':100*(prod(1+.8*r for r in rets)-1),'lag_exposure_proxy_pct':100*(prod(1+float(p[a]['gross_pct'])/100*r for a,r in zip(ds,rets))-1),'mean_eod_cash_pct':sum(float(p[d]['cash_pct']) for d in ds)/len(ds),'max_eod_drawdown_pct':100*max(1-v/max(nav[:i+1]) for i,v in enumerate(nav)),'indices_pct':{x:100*(b[x][ds[-1]]/b[x][ds[0]]-1) for x in b}}
    print(json.dumps(result,ensure_ascii=False,indent=2))
for a,z in [('2026-08-10','2026-10-14'),('2026-08-10','2026-09-21'),('2026-09-21','2026-10-06'),('2026-10-06','2026-10-14'),('2026-10-08','2026-10-14')]:calc(a,z)
