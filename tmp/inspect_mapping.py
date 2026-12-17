# -*- coding: utf-8 -*-
import os
import sys

import openpyxl

os.environ["PYTHONIOENCODING"] = "utf-8"
sys.path.insert(0, os.path.join(os.getcwd(), "backend"))

from dashboards.contract_completion import mapping_import as mi

path = os.path.join("数据源", "国家-市场-业务员12.16.xlsx")
wb = openpyxl.load_workbook(path, data_only=True)
print("sheets:", wb.sheetnames)
module_ws = mi._find_module_sheet(wb)
modules, people, notes = mi._parse_module_sheet(module_ws)
print("module_rows:", len(modules))
for row in list(module_ws.iter_rows(min_row=1, max_row=3, values_only=True)):
    print("header_row:", row)
print("notes:")
for note in notes:
    print("  ", repr(note))
print("parsed changes:", mi._parse_change_notes(notes))
print("sample modules:", [m["module_name"] for m in modules if "泰" in m["module_name"] or "配件" in m["module_name"]])
ws3 = mi._find_sheet3(wb)
for row in list(ws3.iter_rows(min_row=1, max_row=5, values_only=True)):
    print("sheet3_rows:", row)
parsed3 = mi._parse_sheet3(ws3, {m["module_name"] for m in modules})
for m in modules:
    name = m["module_name"]
    if not parsed3["module_regions"].get(name):
        print("no_sheet3_region:", name, "module_sheet_region=", m["region"], "raw=", m["raw_region"])
wb.close()
