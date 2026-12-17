import os, sys, sqlite3
os.environ['DATABASE_URL'] = 'sqlite:///E:/System/tmp/verify_system.db'
sys.path.insert(0, os.path.join(os.getcwd(), 'backend'))
from app import create_app
from monthly_forecast.models import UserScope
from models import User
app = create_app()
with app.app_context():
    users = {u.id: u for u in User.query.all()}
    for row in UserScope.query.order_by(UserScope.id).all():
        u = users.get(row.user_id)
        if (u and (u.real_name in ('吴航','赵莹','岳亮','马月','安鹏霖','武永佳','李知源','李军辉'))) or row.module_name in ('配件1','配件2','配件-1','配件-2') or (u and u.real_name in ('陈总','刘总')):
            print(row.id, u.username if u else '', u.real_name if u else '', '=>', row.module_name)

print('--- formal pre-import scope distinct ---')
c = sqlite3.connect('file:backend/instance/system.db?mode=ro', uri=True)
for row in c.execute('SELECT module_name, COUNT(*) FROM mf_user_scope GROUP BY module_name ORDER BY module_name'):
    print(row)
