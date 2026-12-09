# -*- coding: utf-8 -*-
import openpyxl, re
from collections import defaultdict

p1 = r"E:\System\数据源\船期.xlsx"
p2 = r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx"

def contracts(text):
    return re.findall(r"DHT-\d{6}[A-Z]", str(text))

def nums(text):
    out = []
    for m in re.finditer(r"(\d+)\s*[-~—–]\s*(\d+)|(\d+)", str(text)):
        if m.group(1):
            a, b = int(m.group(1)), int(m.group(2))
            out.extend(range(a, b+1) if a <= b and b-a <= 2000 else [a, b])
        else:
            out.append(int(m.group(3)))
    return out

def split_groups(text, n):
    s = str(text).replace("\r", "")
    lines = [x.strip() for x in s.split("\n") if x.strip()]
    if len(lines) == n: return lines
    parts = [x.strip() for x in re.split(r"[ \t\u3000]{2,}", s) if x.strip()]
    if len(parts) == n: return parts
    return None

wb1 = openpyxl.load_workbook(p1, data_only=True)
ws1 = wb1["Sheet1"]
src = defaultdict(list)
for r in range(2, ws1.max_row+1):
    ctext, etext, remark = ws1.cell(r,3).value, ws1.cell(r,4).value, ws1.cell(r,20).value
    cs = contracts(ctext)
    if not cs or etext is None: continue
    groups = split_groups(etext, len(cs)) if len(cs) > 1 else [etext]
    for c, g in zip(cs, groups):
        for num in nums(g):
            src[(c, num)].append((r, remark, ws1.cell(r,2).value))

wb2 = openpyxl.load_workbook(p2, data_only=True)
ws2 = wb2["发货明细"]
rows = []
for r in range(2, ws2.max_row+1):
    c = str(ws2.cell(r,3).value).strip()
    e = str(ws2.cell(r,4).value).strip()
    m = re.match(r"^(.+?)/(\d+)#$", e)
    rows.append((r, c, int(m.group(2)), ws2.cell(r,14).value))

with open(r"E:\System\tmp\inspect_xlsx\matches.tsv", "w", encoding="utf-8-sig") as f:
    f.write("detail_row\tcontract\tnum\told_remark\tsrc_rows\tsrc_country\tsrc_remarks\n")
    for r,c,n,old in rows:
        if (c,n) in src:
            v = src[(c,n)]
            f.write("\t".join([str(r), c, str(n), str(old), ";".join(str(x[0]) for x in v), ";".join(str(x[2]) for x in v), " || ".join(str(x[1]) for x in v)]) + "\n")

print("--- all matched rows where source remark None:")
for r,c,n,old in rows:
    if (c,n) in src and all(x[1] is None for x in src[(c,n)]):
        print(r, c, n, "old=", repr(old), "src=", src[(c,n)])
print("--- counts by source remark None/blank:")
print("detail old empty among matched:", sum(1 for r,c,n,old in rows if (c,n) in src and (old is None or str(old).strip()=='')))
print("detail old nonempty among matched:", sum(1 for r,c,n,old in rows if (c,n) in src and not (old is None or str(old).strip()=='')))
print("src final remark None/blank among matched:", sum(1 for r,c,n,old in rows if (c,n) in src and (src[(c,n)][-1][1] is None or str(src[(c,n)][-1][1]).strip()=='')))
