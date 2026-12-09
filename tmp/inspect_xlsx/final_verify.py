# -*- coding: utf-8 -*-
import importlib.util, re, openpyxl
from collections import defaultdict
spec = importlib.util.spec_from_file_location("h", r"E:\System\backend\ship_tracking\excel_reader.py")
h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
normalize_text, canonical_ladder, expand_ladder_ranges = h.normalize_text, h.canonical_ladder, h.expand_ladder_ranges
CONT_RE=re.compile(r"(?:DHT|DYT)[A-Z0-9-]+", re.I); LAD_RE=re.compile(r"\d+\s*#?\s*(?:[-~～至]\s*\d+\s*#?)?")
def cs(t): return [canonical_ladder(x) for x in CONT_RE.findall(str(t or "").upper()) if canonical_ladder(x)]
def ch(t):
    t=str(t or "").replace("\r\n","\n").replace("\r","\n").replace("\u3000"," ")
    ls=[normalize_text(x) for x in t.split("\n") if normalize_text(x)]
    if len(ls)>1: return ls
    if not t.strip(): return []
    ps=[normalize_text(x) for x in re.split(r"\s{2,}",t.strip()) if normalize_text(x)]
    return ps or [normalize_text(t)]
def ex(v):
    t=normalize_text(v).replace("＃","#").replace("－","-"); out=[]
    for m in LAD_RE.findall(t):
        x=normalize_text(m)
        if x and x not in out: out.append(x)
    return ",".join(out)
def expand(c,g):
    out=[]; ck=canonical_ladder(c)
    for tok in ex(g).split(","):
        if not tok: continue
        for lad in expand_ladder_ranges(tok, contract_no=c):
            k=canonical_ladder(lad)
            if ck and "/" not in k: k="%s/%s"%(ck,k)
            if k and k not in out: out.append(k)
    return out
sw=openpyxl.load_workbook(r"E:\System\数据源\船期.xlsx",data_only=True)["Sheet1"]
remarks={}; occ=defaultdict(list)
for r in range(2,sw.max_row+1):
    c=cs(sw.cell(r,3).value); g=ch(sw.cell(r,4).value); rem=normalize_text(sw.cell(r,20).value)
    if not c or not g: continue
    pairs=[(c[0]," ".join(g))] if len(c)==1 else ([(x,g[0] if g else "") for x in c] if len(g)<=1 else [(x,g[i]) for i,x in enumerate(c) if i<len(g)])
    ks=[]
    for cc,gg in pairs:
        for k in expand(cc,gg):
            if k not in ks: ks.append(k)
    for k in ks:
        occ[k].append(rem)
        if rem: remarks[k]=rem

orig=openpyxl.load_workbook(r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx",data_only=True)["发货明细"]
out=openpyxl.load_workbook(r"E:\System\数据源\2026-12_发货梯号明细 (53)_覆盖备注.xlsx",data_only=True)["发货明细"]
errs=[]; ok_nonempty=0; ok_blank_preserved=0; unmatched=0
for r in range(2,out.max_row+1):
    e=normalize_text(out.cell(r,4).value); k=canonical_ladder(e)
    old=normalize_text(orig.cell(r,14).value); new=normalize_text(out.cell(r,14).value)
    if k in remarks:
        ok_nonempty+=1
        if new!=remarks[k]: errs.append((r,k,remarks[k],new))
    elif k in occ:
        ok_blank_preserved+=1
        if new!=old: errs.append((r,k,'KEEP '+old,new))
    else:
        unmatched+=1
        if new!=old: errs.append((r,k,'KEEP '+old,new))
print("verified non-empty updates:",ok_nonempty,"blank-source preserved:",ok_blank_preserved,"unmatched untouched:",unmatched)
print("errors:",len(errs))
for x in errs[:20]: print(x)
