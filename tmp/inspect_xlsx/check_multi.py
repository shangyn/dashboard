# -*- coding: utf-8 -*-
import openpyxl
p2 = r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx"
wb = openpyxl.load_workbook(p2, data_only=True)
ws = wb["发货明细"]
want = {'DHT-261645T','DHT-261646T','DHT-261648T','DHT-261650T','DHT-261651T','DHT-261743T','DHT-261741T','DHT-261745T','DHT-261579T','DHT-261649T','DHT-261673T','DHT-261671T','DHT-261672T','DHT-260512T','DHT-261796T','DHT-261022T','DHT-261024T','DHT-261025T','DHT-261444T','DHT-261774T','DHT-261824T','DHT-261716T','DHT-261767T','DHT-261770T','DHT-261630T','DHT-261758T','DHT-261622T','DHT-261627T','DHT-261213T','DHT-261564T','DHT-261610T','DHT-261531T'}
for r in range(2, ws.max_row+1):
    c = str(ws.cell(r,3).value)
    if c in want:
        print(r, c, ws.cell(r,4).value, '|', repr(ws.cell(r,14).value))
