import json
from flask_bcrypt import Bcrypt
from models import db, Role, User
from dashboards.contract_completion.models import (
    LedgerContract, CountryMapping, PaymentCollection, AnnualTarget,
    ScheduleTracking, ShipmentData, ModuleMaster, ModuleAlias
)
from dashboards.contract_completion.year_utils import current_data_year

bcrypt = Bcrypt()


def seed_database(app):
    """首次运行时自动创建管理员账号和角色"""
    with app.app_context():
        db.create_all()

        # 兼容性迁移
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        with db.engine.connect() as conn:
            # upload_config: 加 parent_id
            uc_cols = [c['name'] for c in inspector.get_columns('upload_config')]
            if 'parent_id' not in uc_cols:
                conn.execute(text('ALTER TABLE upload_config ADD COLUMN parent_id INTEGER REFERENCES upload_config(id)'))
            if 'handler_script' not in uc_cols:
                conn.execute(text("ALTER TABLE upload_config ADD COLUMN handler_script VARCHAR(200) DEFAULT ''"))
            if 'dashboard_module_id' not in uc_cols:
                conn.execute(text("ALTER TABLE upload_config ADD COLUMN dashboard_module_id INTEGER REFERENCES module(id)"))
            if 'script_dir' not in uc_cols:
                conn.execute(text("ALTER TABLE upload_config ADD COLUMN script_dir VARCHAR(300) DEFAULT 'dashboards/generate_dashboard'"))
            # file_upload: 加 ip_address
            fu_cols = [c['name'] for c in inspector.get_columns('file_upload')]
            if 'ip_address' not in fu_cols:
                conn.execute(text("ALTER TABLE file_upload ADD COLUMN ip_address VARCHAR(50) DEFAULT ''"))
            # cc_schedule_tracking: 加 mech_warehouse_raw / elec_warehouse_raw
            st_cols = [c['name'] for c in inspector.get_columns('cc_schedule_tracking')]
            if 'mech_warehouse_raw' not in st_cols:
                conn.execute(text("ALTER TABLE cc_schedule_tracking ADD COLUMN mech_warehouse_raw VARCHAR(100)"))
            if 'elec_warehouse_raw' not in st_cols:
                conn.execute(text("ALTER TABLE cc_schedule_tracking ADD COLUMN elec_warehouse_raw VARCHAR(100)"))
            if 'data_date' not in st_cols:
                conn.execute(text("ALTER TABLE cc_schedule_tracking ADD COLUMN data_date DATE"))
            # cc_ledger_contract: 加 personal_module / personal_region（报表a个人业绩归属）
            lc_cols = [c['name'] for c in inspector.get_columns('cc_ledger_contract')]
            if 'personal_module' not in lc_cols:
                conn.execute(text("ALTER TABLE cc_ledger_contract ADD COLUMN personal_module VARCHAR(100)"))
            if 'personal_region' not in lc_cols:
                conn.execute(text("ALTER TABLE cc_ledger_contract ADD COLUMN personal_region VARCHAR(50)"))
            if 'whole_ship_date' not in lc_cols:
                conn.execute(text("ALTER TABLE cc_ledger_contract ADD COLUMN whole_ship_date DATE"))
            if 'schedule_finish_date' not in lc_cols:
                conn.execute(text("ALTER TABLE cc_ledger_contract ADD COLUMN schedule_finish_date DATE"))
            if 'payment_ratio' not in lc_cols:
                conn.execute(text("ALTER TABLE cc_ledger_contract ADD COLUMN payment_ratio FLOAT"))
            if 'price_term' not in lc_cols:
                conn.execute(text("ALTER TABLE cc_ledger_contract ADD COLUMN price_term VARCHAR(100)"))
            # cc_install_module_data: 加 payment_amount（安装台账回款）
            imd_cols = [c['name'] for c in inspector.get_columns('cc_install_module_data')]
            if 'payment_amount' not in imd_cols:
                conn.execute(text('ALTER TABLE cc_install_module_data ADD COLUMN payment_amount FLOAT DEFAULT 0'))
            # mf_monthly_input: 加 ship_manual_units / ship_manual_amount（无梯号发货预估）
            mf_cols = [c['name'] for c in inspector.get_columns('mf_monthly_input')]
            if 'ship_manual_units' not in mf_cols:
                conn.execute(text('ALTER TABLE mf_monthly_input ADD COLUMN ship_manual_units FLOAT DEFAULT 0'))
            if 'ship_manual_amount' not in mf_cols:
                conn.execute(text('ALTER TABLE mf_monthly_input ADD COLUMN ship_manual_amount FLOAT DEFAULT 0'))
            if 'payment_amount' not in mf_cols:
                conn.execute(text('ALTER TABLE mf_monthly_input ADD COLUMN payment_amount FLOAT DEFAULT 0'))
            if 'commission_amount' not in mf_cols:
                conn.execute(text('ALTER TABLE mf_monthly_input ADD COLUMN commission_amount FLOAT DEFAULT 0'))
            if 'install_amount' not in mf_cols:
                conn.execute(text('ALTER TABLE mf_monthly_input ADD COLUMN install_amount FLOAT DEFAULT 0'))
            if 'travel_amount' not in mf_cols:
                conn.execute(text('ALTER TABLE mf_monthly_input ADD COLUMN travel_amount FLOAT DEFAULT 0'))
            if 'other_expense_amount' not in mf_cols:
                conn.execute(text('ALTER TABLE mf_monthly_input ADD COLUMN other_expense_amount FLOAT DEFAULT 0'))
            conn.commit()

        # 数据架构迁移：停用重复的上传配置，新增预算上传入口
        _migrate_upload_configs()

        # 种子年度指标 — 每次启动都检查（独立于角色初始化）
        _seed_annual_targets()

        if Role.query.count() > 0:
            return  # 已初始化，跳过

        # 创建管理员角色
        admin_permissions = [
            'dashboard',
            'user_manage', 'role_manage', 'module_manage', 'upload_manage',
            'dashboard_receivables', 'dashboard_performance',
            'dashboard_daily', 'dashboard_ledger',
            'dashboard_function', 'dashboard_spare_parts',
            'upload_performance', 'upload_module_target',
            'upload_payment', 'upload_spare_parts',
            'upload_trade', 'upload_delivery', 'upload_offline_quote',
            'dashboard_schedule', 'upload_schedule',
            'dashboard_contract_completion', 'upload_contract_completion',
            'upload_contract_ledger', 'upload_contract_mapping',
            'upload_contract_payment', 'upload_contract_report_a',
            'upload_contract_report_b',
            'upload_contract_trade_data',
            'upload_contract_trade_data_2027',
            'upload_contract_overseas_diff',
        ]

        admin_role = Role(
            role_name='管理员',
            is_admin=True,
        )
        admin_role.set_permissions(admin_permissions)
        db.session.add(admin_role)
        db.session.flush()

        # 创建管理员用户
        admin_user = User(
            username='admin',
            password=bcrypt.generate_password_hash('admin123').decode('utf-8'),
            real_name='管理员',
            role_id=admin_role.id,
            is_active=True,
        )
        db.session.add(admin_user)
        db.session.commit()
        print('[Seed] 管理员账号已创建: admin / admin123')


def _seed_annual_targets():
    """仅在年度指标表完全为空时写入种子数据。

    运行期模块与年度目标以数据库为准；映射表导入会迁移/补齐目标。
    启动时绝不再按历史常量整表重建，否则会覆盖正式库中已调整的目标。
    """
    if AnnualTarget.query.count() > 0:
        return

    from dashboards.contract_completion.constants import ANNUAL_TARGET_METRIC_KEYS
    from dashboards.contract_completion import master_data as master

    if master.has_module_master():
        active_modules = master.get_active_modules()
        module_targets = {
            (item.get('region') or '', item.get('module_name') or ''):
                {field: 0 for field in ANNUAL_TARGET_METRIC_KEYS}
            for item in active_modules if item.get('module_name')
        }
        region_order = master.get_region_order()
    else:
        from dashboards.contract_completion.constants import REGION_ORDER, ANNUAL_TARGETS
        module_targets = {key: dict(value) for key, value in ANNUAL_TARGETS.items()}
        region_order = list(REGION_ORDER)

    target_year = current_data_year()
    for (region, module), targets in module_targets.items():
        for field, metric_key in ANNUAL_TARGET_METRIC_KEYS.items():
            db.session.add(AnnualTarget(
                target_year=target_year, region=region, module_name=module,
                metric_key=metric_key, target_value=targets.get(field, 0) or 0,
            ))

    for region in region_order:
        sums = {metric_key: 0 for metric_key in ANNUAL_TARGET_METRIC_KEYS.values()}
        for (row_region, _module), targets in module_targets.items():
            if row_region != region:
                continue
            for field, metric_key in ANNUAL_TARGET_METRIC_KEYS.items():
                sums[metric_key] += targets.get(field, 0) or 0
        for metric_key, total in sums.items():
            db.session.add(AnnualTarget(
                target_year=target_year, region=region, module_name='',
                metric_key=metric_key, target_value=round(total, 2),
            ))

    db.session.commit()
    print('[Seed] 年度指标为空，已写入初始种子: %d 模块 + %d 大区级'
          % (len(module_targets), len(region_order)))


def _migrate_upload_configs():
    """数据架构迁移：停用重复上传配置，新增预算上传入口"""
    from models import UploadConfig

    # 1. 停用 generate_data A/B/C/D（台账/报表a/报表b/映射表 不再需要重复上传）
    deprecated_codes = [
        'generate_data_A', 'generate_data_B', 'generate_data_C', 'generate_data_D',
        'contract_trade_data_2025', 'contract_shipment_2025',
    ]
    for code in deprecated_codes:
        cfg = UploadConfig.query.filter_by(code=code).first()
        if cfg and cfg.is_active:
            cfg.is_active = False
            print(f'[Seed] 已停用上传配置: {code}')

    # 2. 停用 schedule_dashboard 下的 mapping_data
    schedule_mapping = UploadConfig.query.filter_by(code='mapping_data').first()
    if schedule_mapping and schedule_mapping.is_active:
        # 确认它是 schedule_dashboard 的子项
        parent = schedule_mapping.parent
        if parent and parent.code == 'schedule_dashboard':
            schedule_mapping.is_active = False
            print(f'[Seed] 已停用上传配置: mapping_data (schedule_dashboard)')

    # 3. 新增 generate_data_budget（月度预算，只存文件不解析）
    generate_data_parent = UploadConfig.query.filter_by(code='generate_data').first()
    if generate_data_parent:
        existing = UploadConfig.query.filter_by(code='generate_data_budget').first()
        if not existing:
            budget = UploadConfig(
                parent_id=generate_data_parent.id,
                code='generate_data_budget',
                name='月度预算表',
                permission=generate_data_parent.permission,
                is_active=True,
                sort_order=50,
            )
            db.session.add(budget)
            print(f'[Seed] 已新增上传配置: generate_data_budget (月度预算表)')

    # 4. 商贸 2026/2027 入口；2025 独立发货上传已停用
    cc_parent = UploadConfig.query.filter_by(code='contract_completion').first()
    if cc_parent:
        trade_2026 = UploadConfig.query.filter_by(code='contract_trade_data').first()
        if trade_2026:
            trade_2026.name = '商贸1 2 3数据（2026）'
            trade_2026.is_active = True
        if not UploadConfig.query.filter_by(code='contract_trade_data_2027').first():
            trade_2027 = UploadConfig(
                parent_id=cc_parent.id,
                code='contract_trade_data_2027',
                name='商贸1 2 3数据（2027）',
                permission=cc_parent.permission,
                file_types='.xlsx,.xls',
                is_active=True,
                sort_order=1,
            )
            db.session.add(trade_2027)
            print('[Seed] 已新增上传配置: contract_trade_data_2027 (商贸数据2027)')
        accessories = UploadConfig.query.filter_by(code='contract_accessories_payment').first()
        if accessories:
            accessories.name = '配件回款（2026/2027）'
            accessories.is_active = True

    # 5. 新增 contract_trade_company_summary（商贸公司合同统计）
    if cc_parent and not UploadConfig.query.filter_by(code='contract_trade_company_summary').first():
        trade_company = UploadConfig(
            parent_id=cc_parent.id,
            code='contract_trade_company_summary',
            name='商贸公司合同统计',
            permission=cc_parent.permission,
            file_types='.xlsx,.xls',
            is_active=True,
            sort_order=61,
        )
        db.session.add(trade_company)
        print('[Seed] 已新增上传配置: contract_trade_company_summary (商贸公司合同统计)')

    # 6. 新增 contract_install_ledger（安装台账）
    if cc_parent and not UploadConfig.query.filter_by(code='contract_install_ledger').first():
        install_ledger = UploadConfig(
            parent_id=cc_parent.id,
            code='contract_install_ledger',
            name='安装台账',
            permission=cc_parent.permission,
            file_types='.xlsx',
            is_active=True,
            sort_order=62,
        )
        db.session.add(install_ledger)
        print('[Seed] 已新增上传配置: contract_install_ledger (安装台账)')

    db.session.commit()
