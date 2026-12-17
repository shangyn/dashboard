import os
import sys
from collections import Counter

os.environ['DATABASE_URL'] = 'sqlite:///E:/System/tmp/verify_system.db'
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
sys.path.insert(0, os.path.join(os.getcwd(), 'backend'))

from app import create_app
from models import db
from dashboards.contract_completion import master_data as md
from dashboards.contract_completion.models import (
    AnnualTarget, CountryMapping, LedgerContract, ModuleAlias, ModuleMaster,
)
from dashboards.contract_completion.handlers import parse_country_mapping
from monthly_forecast.models import UserScope
from ship_tracking.models import PlanItem, TrackingItem

DATA = os.path.join(os.getcwd(), '数据源', '国家-市场-业务员12.16.xlsx')
app = create_app()

with app.app_context():
    def counts():
        return {
            'module_master': ModuleMaster.query.count(),
            'module_active': ModuleMaster.query.filter_by(is_active=True).count(),
            'alias': ModuleAlias.query.count(),
            'country_mapping': CountryMapping.query.count(),
            'annual_target': AnnualTarget.query.count(),
            'user_scope': UserScope.query.count(),
            'plan_item': PlanItem.query.count(),
            'tracking_item': TrackingItem.query.count(),
        }

    print('BEFORE', counts())
    print('OLD_ALIASES', [(r.alias_name, r.target_name, r.alias_type) for r in ModuleAlias.query.order_by(ModuleAlias.id).all()])

    result = parse_country_mapping(DATA)
    print('IMPORT1', result)
    print('AFTER1', counts())
    print('ACTIVE_MODULES', len(md.get_active_module_names()))
    print('HAS_NEW', [n for n in ('文莱/金三角','泰国','埃及','孟加拉1','马来西亚1','阿联酋','配件1','配件2','越南-1','东欧各国','孟加拉2','马来西亚2') if n in md.get_active_module_names()])
    print('OLD_STILL_ACTIVE', [n for n in ('泰国3','秘鲁2','商贸3','商贸4','备件3','备件4','阿联酋2','埃及2') if n in md.get_active_module_names()])
    print('KEMOLUO', [(r.module_name, r.region) for r in CountryMapping.query.filter_by(country='科摩罗').all()])
    print('ALIASES', [(r.alias_name, r.target_name, r.alias_type) for r in ModuleAlias.query.order_by(ModuleAlias.id).all()])

    # temp workbook expected: 255 mappings, 25 invalid, 4 duplicates
    print('DUPLICATE_COUNTRIES', [r.country for r in CountryMapping.query.all() if r.country in ('南苏丹','日本','韩国','菲律宾3')])

    # historical renamed modules
    old_names = ['配件-1','配件-2','泰国','泰国2','埃及-1','孟加拉','马来西亚','阿联酋-1','越南-1（工厂）','东欧']
    for model, field in ((LedgerContract, 'mapped_module'), (LedgerContract, 'personal_module')):
        col = getattr(model, field)
        rows = model.query.filter(col.in_(old_names)).count()
        print('OLD_LEDGER', field, rows)
    print('OLD_PLAN', PlanItem.query.filter(PlanItem.module_name.in_(old_names)).count())
    print('OLD_TRACK', TrackingItem.query.filter(TrackingItem.module_name.in_(old_names)).count())

    print('SCOPE_TOTAL', UserScope.query.count())
    for uid_row in UserScope.query.order_by(UserScope.id).all():
        print('SCOPE_ROW', uid_row.id, uid_row.user_id, uid_row.match_key, uid_row.module_name)

    # annual targets for renamed modules
    rows = AnnualTarget.query.filter(AnnualTarget.target_year == 2026, AnnualTarget.module_name.in_(['配件1','配件2','泰国','文莱/金三角','东欧各国'])).all()
    grouped = {}
    for r in rows:
        if r.module_name:
            grouped.setdefault((r.region, r.module_name), {})[r.metric_key] = r.target_value
    for key in sorted(grouped):
        print('TARGET', key, grouped[key]['sign_amount'] if 'sign_amount' in grouped[key] else None)

    # repeat import for idempotency
    result2 = parse_country_mapping(DATA)
    print('IMPORT2', result2)
    print('AFTER2', counts())
    print('ACTIVE_MODULES_2', len(md.get_active_module_names()))
