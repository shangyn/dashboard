# -*- coding: utf-8 -*-
import openpyxl, re
from collections import Counter

p1 = r"E:\System\数据源\船期.xlsx"
p2 = r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx"
wb1 = openpyxl.load_workbook(p1, data_only=True)
ws1 = wb1["Sheet1"]
print("船期 rows:", ws1.max_row)
print("--- 船期 合同号 distinct:")
for v, n in Counter(str(ws1.cell(r,3).value) for r in range(2, ws1.max_row+1)).most_common():
    print(repr(v), n)
print("--- 船期 梯号 distinct:")
for v, n in Counter(str(ws1.cell(r,4).value) for r in range(2, ws1.max_row+1)).most_common():
    print(repr(v), n)
print("--- 船期 备注 distinct (top 40):")
for v, n in Counter(str(ws1.cell(r,20).value) for r in range(2, ws1.max_row+1)).most_common(40):
    print(repr(v), n)
