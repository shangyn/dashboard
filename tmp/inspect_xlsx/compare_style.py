# -*- coding: utf-8 -*-
import openpyxl
for p in [r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx", r"E:\System\数据源\2026-12_发货梯号明细 (53)_覆盖备注.xlsx"]:
    wb = openpyxl.load_workbook(p)
    ws = wb["发货明细"]
    print("="*60)
    print(p)
    print("freeze:", ws.freeze_panes, "autofilter:", ws.auto_filter.ref, "sheet_view:", ws.sheet_view.showGridLines)
    print("col widths:", {k: round(v.width,1) if v.width else None for k,v in list(ws.column_dimensions.items())[:16]})
    print("row1 height:", ws.row_dimensions[1].height)
    c = ws.cell(1,14)
    print("header N1:", c.value, "font:", c.font.b, c.font.sz, c.font.name, "fill:", c.fill.fgColor.rgb, "align:", c.alignment.horizontal, c.alignment.vertical, "border:", c.border.left.style, c.border.bottom.style)
    c2 = ws.cell(2,14)
    print("N2:", repr(c2.value), "font:", c2.font.b, c2.font.sz, c2.font.name, "fill:", c2.fill.fgColor.rgb, "align:", c2.alignment.vertical, "wrap:", c2.alignment.wrap_text)
    print("dims:", ws.dimensions)
