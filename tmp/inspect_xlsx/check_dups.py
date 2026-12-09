# -*- coding: utf-8 -*-
import openpyxl, re
from collections import Counter
p2 = r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx"
wb = openpyxl.load_workbook(p2, data_only=True)
ws = wb["发货明细"]
keys = []
for r in range(2, ws.max_row+1):
    c = str(ws.cell(r,3).value).strip()
    e = str(ws.cell(r,4).value).strip()
    keys.append((c,e))
dups = {k:v for k,v in Counter(keys).items() if v>1}
print("duplicate detail keys:", len(dups))
for k,v in list(dups.items())[:30]:
    print(k, v)
print("total detail rows:", len(keys), "unique:", len(set(keys)))
