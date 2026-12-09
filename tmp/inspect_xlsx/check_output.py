# -*- coding: utf-8 -*-
import openpyxl
p = r"E:\System\数据源\2026-12_发货梯号明细 (53)_覆盖备注.xlsx"
wb = openpyxl.load_workbook(p, data_only=True)
ws = wb["发货明细"]
for r in [27,29,32,39,47,58,60,63,67,68,71,75,80]:
    pass
# print rows for selected contracts
want = ['DHT-261651T','DHT-261743T','DHT-261645T','DHT-261646T','DHT-261648T','DHT-261650T','DHT-261649T','DHT-261579T','DHT-261674T','DHT-261570T','DHT-261610T','DHT-261671T','DHT-261673T','DHT-261672T']
for r in range(2, ws.max_row+1):
    c = str(ws.cell(r,3).value)
    if c in want:
        print(r, c, ws.cell(r,4).value, '->', repr(ws.cell(r,14).value))
