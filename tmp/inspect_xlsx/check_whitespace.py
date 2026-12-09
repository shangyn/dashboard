# -*- coding: utf-8 -*-
import openpyxl, re
ws = openpyxl.load_workbook(r"E:\System\数据源\船期.xlsx", data_only=True)["Sheet1"]
seen=set()
for r in range(2, ws.max_row+1):
    v=ws.cell(r,20).value
    if v is None: continue
    s=str(v)
    if s in seen: continue
    seen.add(s)
    if s != s.strip() or re.search(r"\s{2,}", s) or "\n" in s or "\r" in s:
        print(r, repr(s), "->", repr(re.sub(r"\s+", " ", s.strip())))
