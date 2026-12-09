# -*- coding: utf-8 -*-
import importlib.util, re
import openpyxl
from collections import defaultdict

SRC = r"E:\System\数据源\船期.xlsx"
spec = importlib.util.spec_from_file_location("ship_excel_reader", r"E:\System\backend\ship_tracking\excel_reader.py")
helper = importlib.util.module_from_spec(spec); spec.loader.exec_module(helper)
normalize_text, canonical_ladder, expand_ladder_ranges = helper.normalize_text, helper.canonical_ladder, helper.expand_ladder_ranges

CONT_RE = re.compile(r"(?:DHT|DYT)[A-Z0-9-]+", re.IGNORECASE)
LAD_RE = re.compile(r"\d+\s*#?\s*(?:[-~～至]\s*\d+\s*#?)?")

def contracts(text): return [canonical_ladder(t) for t in CONT_RE.findall(str(text or "").upper()) if canonical_ladder(t)]
def chunks(text):
    text = str(text or "").replace("\r\n","\n").replace("\r","\n").replace("\u3000"," ")
    lines = [normalize_text(x) for x in text.split("\n") if normalize_text(x)]
    if len(lines)>1: return lines
    if not text.strip(): return []
    parts=[normalize_text(p) for p in re.split(r"\s{2,}", text.strip()) if normalize_text(p)]
    return parts or [normalize_text(text)]
def expr(v):
    text=normalize_text(v).replace("＃","#").replace("－","-")
    toks=[]
    for m in LAD_RE.findall(text):
        t=normalize_text(m)
        if t and t not in toks: toks.append(t)
    return ",".join(toks)
def expand(c,ch):
    out=[]; ck=canonical_ladder(c)
    for tok in expr(ch).split(","):
        if not tok: continue
        for lad in expand_ladder_ranges(tok, contract_no=c):
            k=canonical_ladder(lad)
            if ck and "/" not in k: k="%s/%s"%(ck,k)
            if k and k not in out: out.append(k)
    return out

def nums(text):
    out=[]
    for m in re.finditer(r"(\d+)\s*[-~—–]\s*(\d+)|(\d+)", str(text)):
        if m.group(1):
            a,b=int(m.group(1)),int(m.group(2)); out.extend(range(a,b+1) if a<=b and b-a<=2000 else [a,b])
        else: out.append(int(m.group(3)))
    return out
def split_groups(text,n):
    s=str(text).replace("\r","")
    lines=[x.strip() for x in s.split("\n") if x.strip()]
    if len(lines)==n: return lines
    parts=[x.strip() for x in re.split(r"[ \t\u3000]{2,}",s) if x.strip()]
    if len(parts)==n: return parts
    return None

wb=openpyxl.load_workbook(SRC,data_only=True); ws=wb["Sheet1"]
cur=set(); simp=set(); rowmap={}
for r in range(2,ws.max_row+1):
    ct,lt,rm=ws.cell(r,3).value,ws.cell(r,4).value,ws.cell(r,20).value
    cs=contracts(ct); chs=chunks(lt)
    if not cs or not chs: continue
    if len(cs)==1: pairs=[(cs[0]," ".join(chs))]
    elif len(chs)<=1: pairs=[(c,chs[0] if chs else "") for c in cs]
    else: pairs=[(c,chs[i]) for i,c in enumerate(cs) if i<len(chs)]
    cur_keys=[]
    for c,ch in pairs:
        for k in expand(c,ch):
            if k not in cur_keys: cur_keys.append(k)
    # simple
    if len(cs)>1:
        groups=split_groups(lt,len(cs))
        spairs=list(zip(cs,groups)) if groups else [(c,lt) for c in cs]
    else: spairs=[(cs[0],lt)]
    simp_keys=[]
    for c,g in spairs:
        for n in nums(g):
            k="%s/%d#"%(canonical_ladder(c),n)
            if k not in simp_keys: simp_keys.append(k)
    cur.update(cur_keys); simp.update(simp_keys)
    rowmap[r]=(cur_keys,simp_keys)

print("current keys:",len(cur),"simple keys:",len(simp))
print("current-only:",len(cur-simp))
for k in sorted(cur-simp): print("  C",k)
print("simple-only:",len(simp-cur))
for k in sorted(simp-cur): print("  S",k)
print("rows with differences:")
for r,(a,b) in rowmap.items():
    if set(a)!=set(b):
        print(" row",r,"cur-only",sorted(set(a)-set(b)),"simp-only",sorted(set(b)-set(a)))
