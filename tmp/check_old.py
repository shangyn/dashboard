import os, sys
os.environ['DATABASE_URL'] = 'sqlite:///E:/System/tmp/verify_system.db'
sys.path.insert(0, os.path.join(os.getcwd(), 'backend'))
from app import create_app
from ship_tracking.models import PlanItem, TrackingItem
from dashboards.contract_completion.models import LedgerContract
app = create_app()
old_names = ['配件-1','配件-2','泰国','泰国2','埃及-1','孟加拉','马来西亚','阿联酋-1','越南-1（工厂）','东欧']
with app.app_context():
    print('PLAN', [(r.id, r.ladder_key, r.module_name, r.business_region) for r in PlanItem.query.filter(PlanItem.module_name.in_(old_names)).all()])
    print('TRACK', [(r.id, r.ladder_key, r.module_name, r.business_region) for r in TrackingItem.query.filter(TrackingItem.module_name.in_(old_names)).all()])
    for field in ('mapped_module','personal_module'):
        col = getattr(LedgerContract, field)
        rows = LedgerContract.query.filter(col.in_(old_names)).limit(10).all()
        print(field, [(r.id, getattr(r, field)) for r in rows])
