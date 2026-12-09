# -*- coding: utf-8 -*-
import openpyxl, re
from collections import defaultdict

p1 = r"E:\System\数据源\船期.xlsx"
p2 = r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx"

def contracts(text):
    return re.findall(r"DHT-\d{6}[A-Z]", str(text))

def nums(text):
    s = str(text)
    out = []
    for m in re.finditer(r"(\d+)\s*[-~—–]\s*(\d+)|(\d+)", s):
        if m.group(1):
            a, b = int(m.group(1)), int(m.group(2))
            if a <= b and b - a <= 2000:
                out.extend(range(a, b+1))
            else:
                out.extend([a, b])
        else:
            out.append(int(m.group(3)))
    return out

def split_groups(text, n):
    s = str(text).replace("\r", "")
    lines = [x.strip() for x in s.split("\n") if x.strip()]
    if len(lines) == n:
        return lines
    parts = [x.strip() for x in re.split(r"[ \t\u3000]{2,}", s) if x.strip()]
    if len(parts) == n:
        return parts
    return None

wb1 = openpyxl.load_workbook(p1, data_only=True)
ws1 = wb1["Sheet1"]
src = defaultdict(list)  # (contract, num) -> list of (row, remark)
src_rows = []
for r in range(2, ws1.max_row+1):
    ctext, etext, remark = ws1.cell(r,3).value, ws1.cell(r,4).value, ws1.cell(r,20).value
    cs = contracts(ctext)
    if not cs or etext is None:
        continue
    groups = split_groups(etext, len(cs)) if len(cs) > 1 else [etext]
    if groups is None:
        print("!! ambiguous multi-contract row", r, repr(ctext), repr(etext))
        groups = [etext]
        if len(cs) == 1:
            pass
        else:
            # cross product fallback
            for c in cs:
                for num in nums(etext):
                    src[(c, num)].append((r, remark))
            continue
    recs = []
    for c, g in zip(cs, groups):
        for num in nums(g):
            src[(c, num)].append((r, remark))
            recs.append((c, num))
    src_rows.append((r, cs, groups, recs, remark))

wb2 = openpyxl.load_workbook(p2, data_only=True)
ws2 = wb2["发货明细"]
detail = []
for r in range(2, ws2.max_row+1):
    c = str(ws2.cell(r,3).value).strip()
    e = str(ws2.cell(r,4).value).strip()
    m = re.match(r"^(.+?)/(\d+)#$", e)
    if not m:
        print("!! detail elevator format", r, repr(c), repr(e))
        continue
    if m.group(1) != c:
        print("!! detail contract mismatch", r, repr(c), repr(e))
    detail.append((r, c, int(m.group(2)), ws2.cell(r,14).value))

matched = [d for d in detail if (d[1], d[2]) in src]
print("detail rows:", len(detail), "matched:", len(matched))
print("detail matched with src remark None:", sum(1 for d in matched if all(x[1] is None for x in src[(d[1],d[2])])))
print("detail matched with src remark non-None:", sum(1 for d in matched if any(x[1] is not None for x in src[(d[1],d[2])])))
print("duplicate src keys:", sum(1 for k,v in src.items() if len(v)>1))
for k,v in list(src.items()):
    if len(v)>1:
        rems = set(str(x[1]) for x in v)
        if len(rems)>1:
            print("  conflict", k, v)
print("--- matched detail sample (first 60):")
for r,c,n,old in matched[:60]:
    new = src[(c,n)][-1][1]
    print(r, c, n, "old=", repr(old), "new=", repr(new))
