# -*- coding: utf-8 -*-
import openpyxl
from collections import Counter, defaultdict
p = r"E:\System\数据源\2026-12_发货梯号明细 (53)_覆盖备注.xlsx"
wb = openpyxl.load_workbook(p, data_only=True); ws = wb["发货明细"]
by = defaultdict(list)
for r in range(2, ws.max_row+1):
    c = str(ws.cell(r,3).value)
    by[c].append((r, ws.cell(r,4).value, ws.cell(r,14).value))
for c in ['DHT-261089T','DHT-261623T','DHT-261612T','DHT-261656T','DHT-261660T','DHT-261683T','DHT-261684T','DHT-261539E','DHT-260905T']:
    print(c, "rows:", len(by[c]), "remark values:", Counter(str(x[2]) for x in by[c]))
    print("  sample:", by[c][:5])
