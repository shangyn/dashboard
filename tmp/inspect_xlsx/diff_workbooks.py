# -*- coding: utf-8 -*-
import openpyxl
orig = r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx"
out = r"E:\System\数据源\2026-12_发货梯号明细 (53)_覆盖备注.xlsx"
wo = openpyxl.load_workbook(orig, data_only=True)
wn = openpyxl.load_workbook(out, data_only=True)
diffs = []
for sn in wo.sheetnames:
    a, b = wo[sn], wn[sn]
    if a.max_row != b.max_row or a.max_column != b.max_column:
        print("dimension differs", sn, a.dimensions, b.dimensions)
    for r in range(1, max(a.max_row, b.max_row)+1):
        for c in range(1, max(a.max_column, b.max_column)+1):
            va, vb = a.cell(r,c).value, b.cell(r,c).value
            if va != vb:
                diffs.append((sn, r, c, va, vb))
print("total cell value diffs:", len(diffs))
from collections import Counter
print("diffs by sheet:", Counter(d[0] for d in diffs))
print("diffs by column:", Counter(d[2] for d in diffs))
print("non-N diffs:", [d for d in diffs if d[2] != 14][:20])
print("N diffs sample:")
for d in [x for x in diffs if x[2]==14][:15]:
    print(d)
print("last N diffs:")
for d in [x for x in diffs if x[2]==14][-5:]:
    print(d)
