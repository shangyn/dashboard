# -*- coding: utf-8 -*-
import sys, datetime as dt, io
sys.path.insert(0, r"E:\System\backend")
import openpyxl
import ship_tracking.services as s

def item(ladder, remark, actual=None, expected='2026-12-20', module='测试模块'):
    return {
        'region': '大区1', 'module_name': module, 'contract_no': ladder.split('/')[0],
        'ladder_no': ladder, 'project_name': '测试项目', 'unit_count': 1,
        'amount_wan': 10.0, 'price_term': 'FOB', 'source_label': '单月填报生成',
        'reporter': '测试', 'schedule_finish_date': '2026-12-01',
        'whole_ship_date': '2026-12-01', 'expected_ship_date': expected,
        'actual_ship_date': actual, 'actual_ship_source_label': '',
        'booking_applied': '否', 'booking_success': '否', 'shipping_schedule': '',
        'payment_ratio': 0.5, 'business_remark': remark, 'status': 'shipped' if actual else 'pending',
    }

items = [
    item('DHT-000001T/1#', '确认不发货'),
    item('DHT-000002T/1#', '等合箱发货 确认不发货'),
    item('DHT-000003T/1#', '普通备注'),
    item('DHT-000004T/1#', '确认不发货', actual='2026-12-08'),
    item('DHT-000005T/1#', '普通已发货', actual='2026-12-08'),
    item('DHT-000006T/1#', '普通逾期', expected='2026-12-01'),
]
s.can_full_view = lambda user: True
s.query_tracking = lambda user, filters: {'items': items}
s.today = lambda: dt.date(2026, 12, 9)
out = s.export_tracking(None, {'month': '2026-12'})
wb = openpyxl.load_workbook(out)
ws = wb['发货明细']
for r in range(2, ws.max_row+1):
    print(ws.cell(r,4).value, repr(ws.cell(r,20).value), 'fill=', ws.cell(r,1).fill.fgColor.rgb)
print('legend:')
sm = wb['发货汇总']
for r in range(1, sm.max_row+1):
    v = sm.cell(r,2).value
    if v and ('确认不发货' in str(v) or '已发货' == str(v) or '未发货' in str(v)):
        print(r, repr(v), sm.cell(r,1).fill.fgColor.rgb)
