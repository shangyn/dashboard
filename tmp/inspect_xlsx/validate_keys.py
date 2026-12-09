# -*- coding: utf-8 -*-
import importlib.util, re, openpyxl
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
wb=openpyxl.load_workbook(r"E:\System\数据源\船期.xlsx",data_only=True); ws=wb["Sheet1"]
keys=[]
for r in range(2,ws.max_row+1):
    c=cs(ws.cell(r,3).value); g=ch(ws.cell(r,4).value)
    if not c or not g: continue
    pairs=[(c[0]," ".join(g))] if len(c)==1 else ([(x,g[0] if g else "") for x in c] if len(g)<=1 else [(x,g[i]) for i,x in enumerate(c) if i<len(g)])
    for cc,gg in pairs:
        for k in expand(cc,gg):
            if k not in keys: keys.append(k)
bad=[k for k in keys if not re.fullmatch(r"DHT-\d{6}[A-Z]/\d+#", k)]
print("total keys",len(keys),"bad",len(bad))
print(bad[:50])
# Print keys with weird contracts
weird=[k for k in keys if not k.startswith("DHT-")]
print("weird",weird[:20])
