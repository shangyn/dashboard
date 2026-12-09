# -*- coding: utf-8 -*-
import openpyxl, re
from collections import Counter
p2 = r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx"
wb2 = openpyxl.load_workbook(p2, data_only=True)
ws2 = wb2["发货明细"]
print("detail rows:", ws2.max_row)
print("--- detail 合同号 distinct count:", len(set(str(ws2.cell(r,3).value) for r in range(2, ws2.max_row+1))))
print("--- detail 合同号 sample/format anomalies:")
for v, n in Counter(str(ws2.cell(r,3).value) for r in range(2, ws2.max_row+1)).most_common():
    if not re.fullmatch(r"DHT-\d{6}[A-Z]", v or ""):
        print("  anomaly:", repr(v), n)
print("--- detail 梯号 format (first 30):")
for r in range(2, 32):
    print(r, repr(ws2.cell(r,3).value), repr(ws2.cell(r,4).value), "| 备注:", repr(ws2.cell(r,14).value))
print("--- detail 备注 distinct top 50:")
for v, n in Counter(str(ws2.cell(r,14).value) for r in range(2, ws2.max_row+1)).most_common(50):
    print(repr(v), n)
