# -*- coding: utf-8 -*-
import sys, datetime as dt
sys.path.insert(0, r"E:\System\backend")
import openpyxl
import ship_tracking.services as s

src = openpyxl.load_workbook(r"E:\System\数据源\2026-12_发货梯号明细 (55).xlsx", data_only=True)["发货明细"]
items = []
for r in range(2, src.max_row + 1):
    vals = [src.cell(r, c).value for c in range(1, 15)]
    if not vals[3]:
        continue
    def d(v):
        return v.date().isoformat() if isinstance(v, dt.datetime) else (v.isoformat() if isinstance(v, dt.date) else '')
    items.append({
        'region': vals[0] or '', 'module_name': vals[1] or '', 'contract_no': vals[2] or '',
        'ladder_no': vals[3] or '', 'project_name': vals[4] or '', 'unit_count': vals[5] or 0,
        'amount_wan': vals[6] or 0, 'price_term': '', 'source_label': vals[7] or '',
        'reporter': vals[8] or '', 'schedule_finish_date': d(vals[9]),
        'whole_ship_date': d(vals[10]), 'expected_ship_date': d(vals[11]),
        'actual_ship_date': '', 'actual_ship_source_label': '', 'booking_applied': '否',
        'booking_success': '否', 'shipping_schedule': vals[12] or '',
        'payment_ratio': 0, 'business_remark': vals[13] or '', 'status': 'pending',
    })
s.can_full_view = lambda user: True
s.query_tracking = lambda user, filters: {'items': items}
s.today = lambda: dt.date(2026, 12, 9)
out = s.export_tracking(None, {'month': '2026-12'})
wb = openpyxl.load_workbook(out); ws = wb['发货明细']
orange = []
for r in range(2, ws.max_row + 1):
    if ws.cell(r,1).fill.fgColor.rgb in ('00FFE0B2', 'FFFFE0B2'):
        orange.append((ws.cell(r,4).value, ws.cell(r,20).value))
print('rows exported:', ws.max_row - 1)
print('orange rows:', len(orange))
for x in orange: print(x)
assert len(orange) == 12, len(orange)
print('actual-file export check ok')
