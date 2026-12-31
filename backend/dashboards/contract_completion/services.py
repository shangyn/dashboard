"""
合同完成情况表 — 业务逻辑服务层

指标计算、数据聚合、未匹配检测
"""
import os
from collections import OrderedDict
from datetime import date, datetime, timedelta
from flask import current_app
from sqlalchemy import func, or_
from models import db
from dashboards.contract_completion.models import (
    LedgerContract, CountryMapping, PaymentCollection, AnnualTarget,
    TradeModuleData, TradeCompanySummary, InstallModuleData, OverseasDiff, ShipmentData,
    ModuleMaster, ModuleAlias,
)
from dashboards.contract_completion import master_data as md
from dashboards.contract_completion.year_utils import current_data_year

# ── 缓存 ──────────────────────────────────────────────────

_two_year_cache = None          # 两年对比表缓存结果
_two_year_fingerprint = None    # 缓存时的数据指纹

# 2025 年改造发货仅有模块级汇总，没有国家明细，不参与国家拆分
_RENOVATION_SHIP_SPLIT_MIN_YEAR = 2026


def _normalize_fixed_cutoff(value):
    """将配置值归一化为 date；空值/off 返回 None（动态取昨天）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.lower() in ('off', 'none', 'dynamic'):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError('CONTRACT_COMPLETION_FIXED_CUTOFF 必须是 YYYY-MM-DD 格式日期') from exc


def _resolve_two_year_dates(fixed_cutoff_date=None):
    """解析两年对比的起止日期；固定模式与默认动态模式共用同一套区间算法。"""
    fixed_cutoff = _normalize_fixed_cutoff(fixed_cutoff_date)
    today = date.today()
    year_curr = fixed_cutoff.year if fixed_cutoff else current_data_year()
    cutoff = fixed_cutoff or max(today - timedelta(days=1), date(year_curr, 1, 1))
    year_prev = year_curr - 1
    return {
        'cutoff': cutoff,
        'year_curr': year_curr,
        'year_prev': year_prev,
        'curr_start': date(year_curr, 1, 1),
        'curr_end': cutoff,
        'prev_start': date(year_prev, 1, 1),
        'prev_end': date(year_prev, cutoff.month, cutoff.day),
        'is_fixed': fixed_cutoff is not None,
    }


def _get_data_fingerprint(cutoff_date=None):
    """快速生成数据指纹（行数 + 最近上传时间），用于判断缓存是否失效。

    注意：必须包含「最近上传时间」。海外差额/商贸数据等上传是"同规模全量替换"
    （先删该年再插回同样多的行），只比较行数时指纹不变，其它 worker 的进程内缓存
    就永远不失效 → 刷新页面会回退到旧数据。加上 MAX(uploaded_at) 后，每次上传
    都会改变指纹，所有 worker 都会重算。
    （本函数在多 worker 下是唯一的跨进程失效手段，勿删。）
    """

    def _sig(model, *filters, time_col=None):
        """返回 "行数@最近上传时间" """
        stamp = getattr(model, time_col) if time_col else model.uploaded_at
        q = db.session.query(func.count(model.id), func.max(stamp))
        if filters:
            q = q.filter(*filters)
        count, latest = q.one()
        return "%s@%s" % (count, latest.isoformat() if latest else "-")

    ledger_sig = _sig(
        LedgerContract,
        LedgerContract.source.in_(['ledger', 'report_a', 'report_b']),
        or_(LedgerContract.product_status == None, LedgerContract.product_status != '已作废'),
    )
    parts = [
        ledger_sig,
        _sig(CountryMapping),
        _sig(PaymentCollection),
        _sig(TradeModuleData),
        _sig(TradeCompanySummary),
        _sig(InstallModuleData),
        _sig(OverseasDiff),
        _sig(ShipmentData),
        (cutoff_date or (date.today() - timedelta(days=1))).isoformat(),
    ]
    for model, column in (
        (ModuleMaster, 'updated_at'),
        (ModuleAlias, 'created_at'),
        (AnnualTarget, 'created_at'),
    ):
        try:
            parts.append(_sig(model, time_col=column))
        except Exception:
            db.session.rollback()
            parts.append('%s@unavailable' % model.__tablename__)
    return "|".join(parts)


def invalidate_two_year_cache():
    """手动清除两年对比缓存（数据上传后可由外部调用）"""
    global _two_year_cache, _two_year_fingerprint
    _two_year_cache = None
    _two_year_fingerprint = None


# ── 常量 ──────────────────────────────────────────────────
# 运行期大区 / 模块 / 类别 / 年度指标统一来自 master_data（数据库优先）

METRIC_CONFIG = [
    {"id": "sign_units",      "name": "年签单台",   "unit": "台",   "type": "count"},
    {"id": "sign_amount",     "name": "年签单额",   "unit": "万元", "type": "amount"},
    {"id": "payment_amount",  "name": "回款",       "unit": "万元", "type": "amount"},
    {"id": "ship_units",      "name": "发货台",     "unit": "台",   "type": "count"},
    {"id": "ship_amount",     "name": "发货额",     "unit": "万元", "type": "amount"},
    {"id": "schedule_units",  "name": "排产台",     "unit": "台",   "type": "count"},
    {"id": "schedule_amount", "name": "排产额",     "unit": "万元", "type": "amount"},
]

RATIO_CONFIG = {
    "sign_units":      "sign_units",
    "sign_amount":     "sign_amount",
    "payment_amount":  "payment_amount",
    "ship_units":      "ship_units",
    "ship_amount":     "ship_amount",
    "schedule_units":  "schedule_units",
    "schedule_amount": "schedule_amount",
}


# ── 工具函数 ──────────────────────────────────────────────

def _to_wan(val):
    """元 → 万元（保留2位小数）"""
    if val is None:
        return 0.0
    return round(float(val) / 10000, 2)


def _norm_target(val, metric_type):
    """年度指标展示值：金额(万元)保留2位，台数取整"""
    if val is None:
        return 0
    val = float(val)
    return round(val, 2) if metric_type == 'amount' else round(val, 0)


def _safe_ratio(numerator, denominator):
    """安全除法"""
    if not denominator or abs(denominator) < 0.001:
        return 0.0 if (not numerator or abs(numerator) < 0.001) else 1.0
    return round(float(numerator) / float(denominator), 4)


def _normalize_region(region, module):
    """大区名归一化：源表写法/历史口径统一按动态主数据回落。"""
    resolved_module = md.resolve_active_module_name(module) or module or ''
    normalized = md.normalize_region(region)
    if normalized and normalized in md.get_region_order():
        return normalized
    module_region = md.get_module_region(resolved_module)
    return module_region or normalized or ''


def _is_active_summary_module(module_name):
    """主数据启用后，汇总只统计当前活跃模块；未启用主数据时保持兼容。"""
    if not module_name:
        return False
    if md.has_module_master():
        return bool(md.resolve_active_module_name(module_name))
    return True


def _load_mapping():
    """加载国家映射表 → {country: {region, module, manager, salesperson}}"""
    mappings = CountryMapping.query.all()
    result = {}
    for m in mappings:
        raw_module = m.module_name or ''
        module = md.resolve_active_module_name(raw_module) or raw_module
        result[m.country] = {
            'region': _normalize_region(m.region or '', module),
            'module': module,
            'manager': m.module_manager,
            'salesperson': m.salesperson,
        }
    return result


def _load_targets(year, region_only=True):
    """加载年度指标 → {(region, module, metric): value}"""
    query = AnnualTarget.query.filter_by(target_year=year)
    if region_only:
        query = query.filter(AnnualTarget.module_name == '')
    targets = query.all()
    result = {}
    for t in targets:
        key = (t.region, t.module_name, t.metric_key)
        result[key] = t.target_value
    metric_map = {
        'sign_units': 'sign_units', 'sign_amount': 'sign_amount',
        'schedule_units': 'schedule_units', 'schedule_amount': 'schedule_amount',
        'ship_units': 'ship_units', 'ship_amount': 'ship_amount',
        'payment': 'payment_amount', 'payment_amount': 'payment_amount',
    }
    dynamic = md.get_annual_targets(year)
    if region_only:
        if not result:
            for (region, _module), values in dynamic.items():
                for field, metric_key in metric_map.items():
                    if field in values:
                        key = (region, '', metric_key)
                        result[key] = result.get(key, 0) + (values.get(field) or 0)
    else:
        for (region, module), values in dynamic.items():
            for field, metric_key in metric_map.items():
                key = (region, module, metric_key)
                if key not in result and field in values:
                    result[key] = values.get(field) or 0
    return result


def _resolve_contract(c, mapping, unmatched_list):
    """解析合同 → (region, module, manager, salesperson) 或加入unmatched"""
    # 报表a/b 的行在上传时已写入 mapped_region/mapped_module，直接使用
    if c.source in ('report_a', 'report_b'):
        raw_module = c.mapped_module or ''
        module = md.resolve_active_module_name(raw_module) or raw_module
        region = _normalize_region(c.mapped_region or '', module)
        return (region, module, '', '')

    country = c.country
    if not country:
        unmatched_list.append({'contract_no': c.contract_no, 'country': '(空)',
                               'project_name': c.project_name or ''})
        return None

    cm = mapping.get(country)
    if cm is None:
        unmatched_list.append({'contract_no': c.contract_no, 'country': country,
                               'project_name': c.project_name or ''})
        return None

    region = cm['region']
    module = md.resolve_active_module_name(cm['module']) or cm['module']
    # 产品型号含"改造" → 归入动态改造模块，大区取改造模块所属大区
    if c.product_type and '改造' in str(c.product_type):
        renovation = md.get_renovation_module()
        if renovation:
            module = renovation
            region = _normalize_region('', renovation) or region

    return (region, module, cm['manager'], cm['salesperson'])


# ── 核心计算 ──────────────────────────────────────────────

def _compute_aggregations(year, mapping, unmatched_list):
    """
    遍历台账合同，按大区和模块聚合指标。
    返回: (region_data, module_data, salesperson_data)
    """
    year_start = date(year, 1, 1)
    year_end = date(year, 12, 31)

    # region_data: {region: {metric_key: value}}
    region_data = {}
    # module_data: {(region, module_name): {metrics...}}
    module_data = {}
    # sp_data: {salesperson: {metrics...}}
    sp_data = {}

    def _init_metrics():
        return {m['id']: 0.0 for m in METRIC_CONFIG}

    # 预填充当前活跃模块，保证无合同/无国家绑定的模块也能展示，但不产生统计值
    for item in md.get_active_modules():
        module = item.get('module_name') or ''
        if not module or not _is_active_summary_module(module):
            continue
        region = _normalize_region(item.get('region') or '', module)
        if not region:
            continue
        module_data.setdefault((region, module), {
            'region': region, 'module': module,
            'manager': item.get('owner') or '',
            'prev_schedule_not_shipped': 0, **_init_metrics(),
        })

    contracts = LedgerContract.query.filter(
        or_(LedgerContract.product_status == None, LedgerContract.product_status != '已作废')
    ).all()

    for c in contracts:
        resolved = _resolve_contract(c, mapping, unmatched_list)
        if resolved is None:
            continue
        region, module, manager, sp = resolved
        if not _is_active_summary_module(module):
            continue

        # 初始化
        if region not in region_data:
            region_data[region] = _init_metrics()
        mod_key = (region, module)
        if mod_key not in module_data:
            module_data[mod_key] = {
                'region': region, 'module': module, 'manager': manager,
                'prev_schedule_not_shipped': 0, **_init_metrics(),
            }

        # 大区级累加
        rd = region_data[region]
        mod_entry = module_data[mod_key]

        # 签单：按签订日期
        if c.sign_date and year_start <= c.sign_date <= year_end:
            rd['sign_units'] += c.unit_count or 0
            rd['sign_amount'] += c.contract_amount_rmb or 0
            mod_entry['sign_units'] += c.unit_count or 0
            mod_entry['sign_amount'] += c.contract_amount_rmb or 0

        # 排产：按排产日期
        if c.schedule_date and year_start <= c.schedule_date <= year_end:
            rd['schedule_units'] += c.unit_count or 0
            rd['schedule_amount'] += c.contract_amount_rmb or 0
            mod_entry['schedule_units'] += c.unit_count or 0
            mod_entry['schedule_amount'] += c.contract_amount_rmb or 0

        # 发货：按发货日期
        if c.delivery_date and year_start <= c.delivery_date <= year_end:
            rd['ship_units'] += c.unit_count or 0
            rd['ship_amount'] += c.contract_amount_rmb or 0
            mod_entry['ship_units'] += c.unit_count or 0
            mod_entry['ship_amount'] += c.contract_amount_rmb or 0

        # 2021年前排产未发货（排产<2022 且 未发货）
        if c.schedule_date and c.schedule_date < date(2022, 1, 1):
            if not c.delivery_date or c.delivery_date > date.today():
                mod_entry['prev_schedule_not_shipped'] += c.unit_count or 0

        # 业务员维度
        if sp:
            if sp not in sp_data:
                sp_data[sp] = {
                    'salesperson': sp, 'region': region, 'module': module,
                    **_init_metrics(),
                    'prev_sign_units': 0, 'prev_sign_amount': 0,
                    'prev_ship_units': 0, 'prev_ship_amount': 0,
                    'prev_schedule_units': 0, 'prev_schedule_amount': 0,
                    'prev_payment_amount': 0,
                }
            sd = sp_data[sp]
            if c.sign_date and year_start <= c.sign_date <= year_end:
                sd['sign_units'] += c.unit_count or 0
                sd['sign_amount'] += c.contract_amount_rmb or 0
            if c.schedule_date and year_start <= c.schedule_date <= year_end:
                sd['schedule_units'] += c.unit_count or 0
                sd['schedule_amount'] += c.contract_amount_rmb or 0
            if c.delivery_date and year_start <= c.delivery_date <= year_end:
                sd['ship_units'] += c.unit_count or 0
                sd['ship_amount'] += c.contract_amount_rmb or 0
            # 去年同期：上年数据
            prev_year_start = date(year - 1, 1, 1)
            prev_year_end = date(year - 1, 12, 31)
            if c.sign_date and prev_year_start <= c.sign_date <= prev_year_end:
                sd['prev_sign_units'] += c.unit_count or 0
                sd['prev_sign_amount'] += c.contract_amount_rmb or 0
            if c.schedule_date and prev_year_start <= c.schedule_date <= prev_year_end:
                sd['prev_schedule_units'] += c.unit_count or 0
                sd['prev_schedule_amount'] += c.contract_amount_rmb or 0
            if c.delivery_date and prev_year_start <= c.delivery_date <= prev_year_end:
                sd['prev_ship_units'] += c.unit_count or 0
                sd['prev_ship_amount'] += c.contract_amount_rmb or 0

    # 回款聚合：回款通过合同号匹配台账 → 映射 → 大区/模块
    payments = PaymentCollection.query.filter(
        PaymentCollection.payment_date >= year_start,
        PaymentCollection.payment_date <= year_end,
        ~PaymentCollection.node_type.in_(['抵佣金', '手续费']),
        PaymentCollection.agent_name != '新加坡分公司(关联方)',
        ~PaymentCollection.contract_no.like('DHN%'),
        ~PaymentCollection.contract_no.like('YBN%'),
    ).all()

    # 建立合同号→(region,module,sp)的快速查找
    contract_lookup = {}
    for c in contracts:
        if not c.contract_no or c.contract_no in contract_lookup:
            continue
        resolved = _resolve_contract(c, mapping, [])
        if not resolved:
            continue
        pregion, pmodule, _manager, psp = resolved
        if not _is_active_summary_module(pmodule):
            continue
        contract_lookup[c.contract_no] = (pregion, pmodule, psp)

    for p in payments:
        info = contract_lookup.get(p.contract_no)
        if not info:
            continue
        pregion, pmodule, psp = info
        amt = p.payment_amount_rmb or 0

        if pregion not in region_data:
            region_data[pregion] = _init_metrics()
        region_data[pregion]['payment_amount'] += amt

        mod_key = (pregion, pmodule)
        if mod_key in module_data:
            module_data[mod_key]['payment_amount'] += amt

        if psp and psp in sp_data:
            sp_data[psp]['payment_amount'] += amt
            # 去年同期回款
            if p.payment_date and date(year-1,1,1) <= p.payment_date <= date(year-1,12,31):
                sp_data[psp]['prev_payment_amount'] += amt

    return region_data, module_data, sp_data


# ── 输出构建函数 ───────────────────────────────────────────

def _build_region_summary(region_data, targets, year):
    """构建大区汇总数据"""
    result = []
    grand = {m['id']: {'target': 0.0, 'actual': 0.0} for m in METRIC_CONFIG}

    for region in md.get_region_order():
        rd = region_data.get(region, {})
        entry = {'region': region, 'metrics': {}}
        for m in METRIC_CONFIG:
            mk = m['id']
            # 指标（cc_annual_target）金额单位即为万元；实际值由元转万元
            t_val = _norm_target(targets.get((region, '', mk), 0), m['type'])
            a_val = rd.get(mk, 0)
            if m['type'] == 'amount':
                a_val = _to_wan(a_val)
            else:
                a_val = round(a_val, 0)
            ratio = _safe_ratio(a_val, t_val)
            entry['metrics'][mk] = {'target': t_val, 'actual': a_val, 'ratio': ratio}
            grand[mk]['target'] += t_val
            grand[mk]['actual'] += a_val
        result.append(entry)

    grand_row = {'region': '合计', 'metrics': {}, 'is_total': True}
    for m in METRIC_CONFIG:
        mk = m['id']
        g = grand[mk]
        grand_row['metrics'][mk] = {
            'target': round(g['target'], 2),
            'actual': round(g['actual'], 2),
            'ratio': _safe_ratio(g['actual'], g['target']),
        }

    return result, grand_row


def _build_module_detail(module_data, targets, region_filter):
    """构建模块明细数据（按大区分组，含小计行）"""
    result = []
    region_order = md.get_region_order()
    module_order = md.get_module_sort_order()
    modules_by_region = {}
    for item in module_data.values():
        if not _is_active_summary_module(item['module']):
            continue
        if not item.get('region'):
            continue
        if region_filter and item['region'] != region_filter:
            continue
        modules_by_region.setdefault(item['region'], []).append(item)

    ordered_regions = [
        region for region in region_order
        if not region_filter or region == region_filter
    ]
    for region in sorted(modules_by_region):
        if region not in ordered_regions:
            ordered_regions.append(region)

    for region in ordered_regions:
        items = sorted(modules_by_region.get(region, []), key=lambda x: (
            module_order.get(x['module'], 9999),
            x['module'],
        ))
        subtotal = {m['id']: {'target': 0.0, 'actual': 0.0} for m in METRIC_CONFIG}
        prev_shipped_total = 0

        for item in items:
            entry = {
                'type': 'module', 'row_type': 'data',
                'region': region, 'module_name': item['module'],
                'module_manager': item.get('manager', ''),
                'prev_schedule_not_shipped': item.get('prev_schedule_not_shipped', 0),
                'metrics': {},
            }
            for m in METRIC_CONFIG:
                mk = m['id']
                # 指标（cc_annual_target）金额单位即为万元；实际值由元转万元
                t_val = _norm_target(targets.get((region, item['module'], mk), 0), m['type'])
                a_val = item.get(mk, 0)
                if m['type'] == 'amount':
                    a_val = _to_wan(a_val)
                else:
                    a_val = round(a_val, 0)
                ratio = _safe_ratio(a_val, t_val)
                entry['metrics'][mk] = {'target': t_val, 'actual': a_val, 'ratio': ratio}
                subtotal[mk]['target'] += t_val
                subtotal[mk]['actual'] += a_val
            prev_shipped_total += item.get('prev_schedule_not_shipped', 0)
            result.append(entry)

        # 无模块的合法大区也输出 0 值小计行，保证八大区顺序完整
        st_entry = {
            'type': 'subtotal', 'row_type': 'subtotal',
            'region': region, 'module_name': f'{region}合计',
            'metrics': {}, 'prev_schedule_not_shipped': prev_shipped_total,
        }
        for m in METRIC_CONFIG:
            mk = m['id']
            st = subtotal[mk]
            st_entry['metrics'][mk] = {
                'target': round(st['target'], 2),
                'actual': round(st['actual'], 2),
                'ratio': _safe_ratio(st['actual'], st['target']),
            }
        result.append(st_entry)

    return result


def _build_salesperson_data(sp_data, region_filter):
    """构建业务员表数据"""
    result = []
    for name, sd in sorted(sp_data.items()):
        if region_filter and sd.get('region') != region_filter:
            continue

        entry = {
            'salesperson': name,
            'module': sd.get('module', ''),
            'region': sd.get('region', ''),
            'metrics_prev': {},   # 去年同期
            'metrics_curr': {},   # 今年
            'yoy_change': {},     # 同比增减%
        }

        metric_pairs = [
            ('sign_units', 'sign_units', 'count'),
            ('sign_amount', 'sign_amount', 'amount'),
            ('schedule_units', 'schedule_units', 'count'),
            ('schedule_amount', 'schedule_amount', 'amount'),
            ('ship_units', 'ship_units', 'count'),
            ('ship_amount', 'ship_amount', 'amount'),
            ('payment_amount', 'prev_payment_amount', 'amount'),
        ]

        for mk, prev_key, mtype in metric_pairs:
            v_prev = sd.get(f'prev_{mk}', 0)
            v_curr = sd.get(mk, 0)
            if mtype == 'amount':
                v_prev = _to_wan(v_prev)
                v_curr = _to_wan(v_curr)
            else:
                v_prev = round(v_prev, 0)
                v_curr = round(v_curr, 0)
            change = round((v_curr - v_prev) / v_prev * 100, 1) if v_prev != 0 else (0 if v_curr == 0 else 100)

            entry['metrics_prev'][mk] = v_prev
            entry['metrics_curr'][mk] = v_curr
            entry['yoy_change'][mk] = change

        result.append(entry)
    return result


def _write_unmatched_file(unmatched_list):
    """输出未匹配合同TXT"""
    uploads_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        'uploads'
    )
    os.makedirs(uploads_dir, exist_ok=True)
    filepath = os.path.join(uploads_dir, 'unmatched_contracts.txt')

    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M')
    lines = [f"未匹配合同清单 - 生成时间: {timestamp}"]
    lines.append(f"{'合同号':<25} {'国家':<20} {'项目名称'}")
    lines.append("-" * 80)

    # 去重
    seen = set()
    for item in unmatched_list:
        key = item['contract_no']
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"{item['contract_no']:<25} {item['country']:<20} {item['project_name']}")

    lines.append("-" * 80)
    lines.append(f"共 {len(seen)} 条未匹配记录")

    with open(filepath, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))

    return filepath, len(seen)


# ── 公开API ───────────────────────────────────────────────

def get_region_summary(year=None, region_filter=None):
    """大区汇总 (Sheet 1)"""
    year = year or current_data_year()
    mapping = _load_mapping()
    targets = _load_targets(year, region_only=True)
    unmatched = []
    region_data, _, _ = _compute_aggregations(year, mapping, unmatched)
    regions, grand = _build_region_summary(region_data, targets, year)

    if region_filter:
        regions = [r for r in regions if r['region'] == region_filter]

    return {
        'year': year,
        'regions': regions,
        'grand_total': grand,
        'metric_config': METRIC_CONFIG,
        'region_order': md.get_region_order(),
        'unmatched_count': len(unmatched),
    }


def get_module_detail(year=None, region_filter=None):
    """模块明细 (Sheet 2)"""
    year = year or current_data_year()
    mapping = _load_mapping()
    targets = _load_targets(year, region_only=False)
    unmatched = []
    _, module_data, _ = _compute_aggregations(year, mapping, unmatched)
    modules = _build_module_detail(module_data, targets, region_filter)

    return {
        'year': year,
        'modules': modules,
        'metric_config': METRIC_CONFIG,
        'region_order': md.get_region_order(),
        'unmatched_count': len(unmatched),
    }


def get_salesperson_comparison(year=None, region_filter=None):
    """业务员表 (Sheet 3)"""
    year = year or current_data_year()
    mapping = _load_mapping()
    unmatched = []
    _, _, sp_data = _compute_aggregations(year, mapping, unmatched)
    salespersons = _build_salesperson_data(sp_data, region_filter)

    return {
        'year': year,
        'year_prev': year - 1,
        'year_curr': year,
        'salespersons': salespersons,
        'unmatched_count': len(unmatched),
    }


def get_data_status():
    """数据状态"""
    from models import FileUpload, UploadConfig

    counts = {
        'ledger_count': LedgerContract.query.filter(or_(LedgerContract.product_status == None, LedgerContract.product_status != '已作废')).count(),
        'mapping_count': CountryMapping.query.count(),
        'payment_count': PaymentCollection.query.count(),
    }

    def _last_upload(code):
        cfg = UploadConfig.query.filter_by(code=code).first()
        if not cfg:
            return None
        fu = FileUpload.query.filter_by(upload_config_id=cfg.id)\
            .order_by(FileUpload.uploaded_at.desc()).first()
        return fu.uploaded_at.strftime('%Y-%m-%d %H:%M:%S') if fu else None

    # 触发未匹配检测（排除已作废）
    mapping = _load_mapping()
    contracts = LedgerContract.query.filter(
        LedgerContract.source == 'ledger',
        or_(LedgerContract.product_status == None, LedgerContract.product_status != '已作废')
    ).all()
    unmatched = []
    seen = set()
    for c in contracts:
        if not c.country:
            unmatched.append({'contract_no': c.contract_no, 'country': '(空)',
                              'project_name': c.project_name or ''})
        elif c.country not in mapping:
            key = c.contract_no
            if key not in seen:
                seen.add(key)
                unmatched.append({'contract_no': c.contract_no, 'country': c.country,
                                  'project_name': c.project_name or ''})

    # 写文件
    filepath, ucount = _write_unmatched_file(unmatched) if unmatched else (None, 0)

    return {
        **counts,
        'last_ledger_upload': _last_upload('contract_ledger'),
        'last_mapping_upload': _last_upload('contract_mapping'),
        'last_payment_upload': _last_upload('contract_payment'),
        'last_report_a_upload': _last_upload('contract_report_a'),
        'last_report_b_upload': _last_upload('contract_report_b'),
        'unmatched_count': ucount,
        'unmatched_file': '/uploads/unmatched_contracts.txt' if filepath else None,
    }


def get_unmatched_contracts():
    """返回未匹配合同列表（排除已作废）"""
    mapping = _load_mapping()
    contracts = LedgerContract.query.filter(
        LedgerContract.source == 'ledger',
        or_(LedgerContract.product_status == None, LedgerContract.product_status != '已作废')
    ).all()
    unmatched = []
    seen = set()
    for c in contracts:
        if not c.country:
            unmatched.append({'contract_no': c.contract_no, 'country': '(空)',
                              'project_name': c.project_name or ''})
        elif c.country not in mapping:
            key = c.contract_no
            if key not in seen:
                seen.add(key)
                unmatched.append({'contract_no': c.contract_no, 'country': c.country,
                                  'project_name': c.project_name or ''})

    filepath, ucount = _write_unmatched_file(unmatched) if unmatched else (None, 0)
    return {
        'count': ucount,
        'file_url': '/uploads/unmatched_contracts.txt' if filepath else None,
        'items': unmatched[:100],  # 最多返回前100条
    }


def get_regions():
    """可用大区列表"""
    return {'regions': md.get_region_order()}


# ── 两年对比表 (核心新功能) ──────────────────────────────

# 指标组定义（严格按照模板列顺序）
TWO_YEAR_GROUPS = [
    {"id": "sign_units",      "name": "签订台数",       "has_growth": True},
    {"id": "sign_amount",     "name": "签订额\n（万元）","has_growth": True},
    {"id": "overseas_diff",   "name": "海外差额",       "has_growth": False},
    {"id": "sign_total",      "name": "签订额合计",     "has_growth": True},
    {"id": "schedule_units",  "name": "排产台数",       "has_growth": True},
    {"id": "schedule_amount",       "name": "排产额",         "has_growth": True},
    {"id": "schedule_overseas_diff","name": "排产海外差额",   "has_growth": False},
    {"id": "schedule_total",        "name": "排产额合计",     "has_growth": True},
    {"id": "ship_units",            "name": "发货台数",       "has_growth": True},
    {"id": "ship_amount",           "name": "发货额",         "has_growth": True},
    {"id": "ship_overseas_diff",    "name": "发货海外差额",   "has_growth": False},
    {"id": "ship_total",            "name": "发货额合计",     "has_growth": True},
    {"id": "payment",               "name": "回款",           "has_growth": False},
    {"id": "overseas_payment","name": "海外回款及其他", "has_growth": False},
    {"id": "payment_total",   "name": "回款额",         "has_growth": True},
]

def _get_category(module_name):
    """获取模块的市场类别，优先精确匹配，其次模板映射"""
    return md.get_category(module_name)


def get_two_year_comparison(include_personal=False, fixed_cutoff_date=None,
                            collect_breakdown=False):
    """
    两年对比表 — 严格按照模板 Sheet 3 格式
    include_personal: 为 True 时（含配件视图），额外把报表a/b个人业绩、改造国家映射业绩、
                      商贸公司合同统计、安装台账签排发及回款追加到各大区模块
    日期口径：默认当年1月1日~昨天、去年1月1日~去年同日；传入 fixed_cutoff_date 时
    当年截至固定日期，去年截至上年同月同日。
    行结构：以国家映射表为准，按大区→模块分组，含小计行、商贸行、国际总计

    缓存策略：基于数据指纹（表行数+日期），数据未变时直接返回缓存。
    collect_breakdown: 为 True 时额外返回模块级金额拆分，不写入页面缓存。
    """
    global _two_year_cache, _two_year_fingerprint

    dates = _resolve_two_year_dates(fixed_cutoff_date)

    # 检查缓存（fingerprint + include_personal 区分两套缓存）
    fp = _get_data_fingerprint(dates['cutoff'])
    cache_key = (fp, include_personal)
    if (not collect_breakdown
            and _two_year_fingerprint == cache_key
            and _two_year_cache is not None):
        return _two_year_cache

    # 数据截止日期：默认昨天（当天数据通常尚未入库），或固定日期
    cutoff = dates['cutoff']
    year_curr = dates['year_curr']
    year_prev = dates['year_prev']

    # 今年范围：1月1日 ~ 截止日
    curr_start = dates['curr_start']
    curr_end = dates['curr_end']
    # 去年范围：1月1日 ~ 去年同日
    prev_start = dates['prev_start']
    prev_end = dates['prev_end']

    # 加载国家映射表
    mapping = _load_mapping()
    contract_map = {}  # contract_no → (region, module)
    renovation_module = md.get_renovation_module()
    renovation_target_by_country = {}
    renovation_target_by_contract = {}
    renovation_extra_agg = {}
    personal_extra_agg = {}
    if include_personal and renovation_module:
        for country, cm in mapping.items():
            target_module = cm.get('module') or ''
            if not target_module or target_module == renovation_module:
                continue
            if '改造' in target_module and not md.is_renovation_module(target_module):
                continue
            if not _is_active_summary_module(target_module):
                continue
            target_region = _normalize_region(cm.get('region') or '', target_module)
            if target_region:
                renovation_target_by_country[country] = (target_region, target_module)

    for contract_no, country, product_type in LedgerContract.query.filter(
        LedgerContract.source == 'ledger'
    ).with_entities(
        LedgerContract.contract_no, LedgerContract.country, LedgerContract.product_type
    ).all():
        if contract_no and country:
            cm = mapping.get(country)
            if not cm:
                continue
            # 先确认国家在新映射中，再让真实改造梯回款归入「改造」模块
            if product_type and '改造' in str(product_type) and renovation_module:
                renovation_region = _normalize_region('', renovation_module)
                if renovation_region:
                    contract_map[contract_no] = (renovation_region, renovation_module)
                if include_personal:
                    target = renovation_target_by_country.get(country)
                    if target:
                        renovation_target_by_contract[contract_no] = target
            else:
                if cm['region'] and _is_active_summary_module(cm['module']):
                    contract_map[contract_no] = (cm['region'], cm['module'])

    # ── 聚合：按 (region, module) 分组 ──
    agg = {}
    # 单独追踪真正改造梯（product_type含"改造"）的台数，用于国际总计排除
    gaizao_true_units = {
        'sign_units_prev': 0, 'sign_units_curr': 0,
        'schedule_units_prev': 0, 'schedule_units_curr': 0,
        'ship_units_prev': 0, 'ship_units_curr': 0,
    }
    personal_ship_agg = {}

    def _new_entry(region, module):
        return {
            'region': region, 'module': module,
            'sign_units_prev': 0, 'sign_units_curr': 0,
            'sign_amount_prev': 0.0, 'sign_amount_curr': 0.0,
            'schedule_units_prev': 0, 'schedule_units_curr': 0,
            'schedule_amount_prev': 0.0, 'schedule_amount_curr': 0.0,
            'schedule_overseas_diff_prev': 0.0, 'schedule_overseas_diff_curr': 0.0,
            'ship_units_prev': 0, 'ship_units_curr': 0,
            'ship_amount_prev': 0.0, 'ship_amount_curr': 0.0,
            'ship_overseas_diff_prev': 0.0, 'ship_overseas_diff_curr': 0.0,
            'payment_prev': 0.0, 'payment_curr': 0.0,
        }

    # 预填充：映射表中的所有模块（即使无数据也展示）
    seen_modules = set()
    for item in md.get_active_modules():
        module = item.get('module_name') or ''
        if not module or not _is_active_summary_module(module):
            continue
        region = _normalize_region(item.get('region') or '', module)
        if not region:
            continue
        key = (region, module)
        if key not in seen_modules:
            seen_modules.add(key)
            agg[key] = _new_entry(region, module)
    for cm in mapping.values():
        r, m = cm['region'], cm['module']
        if not r or not m or not _is_active_summary_module(m):
            continue
        key = (r, m)
        if key not in seen_modules:
            seen_modules.add(key)
            agg[key] = _new_entry(r, m)
    # 年度指标中的全部模块预填充（含无国家绑定的商贸/配件/新模块），确保即使无合同数据也展示
    for (region, module) in md.get_annual_targets(year_curr):
        module = md.resolve_active_module_name(module) or module
        if not module or not _is_active_summary_module(module):
            continue
        region = _normalize_region(region, module)
        if not region:
            continue
        key = (region, module)
        if key not in seen_modules:
            seen_modules.add(key)
            agg[key] = _new_entry(region, module)

    def _ensure(region, module):
        key = (region, module)
        if key not in agg:
            agg[key] = _new_entry(region, module)
        return agg[key]

    def _ensure_renovation_extra(target):
        return renovation_extra_agg.setdefault(target, {
            'sign_amount_prev': 0.0, 'sign_amount_curr': 0.0,
            'schedule_amount_prev': 0.0, 'schedule_amount_curr': 0.0,
            'ship_amount_prev': 0.0, 'ship_amount_curr': 0.0,
            'payment_prev': 0.0, 'payment_curr': 0.0,
        })

    breakdown = {}

    def _bd_entry(region, module, suffix, metric):
        key = (region, module, suffix, metric)
        entry = breakdown.get(key)
        if entry is None:
            entry = {
                'base_raw': 0.0,
                'trade_module_override': 0.0,
                'shipment_override': 0.0,
                'base_adopted': 0.0,
                'renovation': 0.0,
                'personal': 0.0,
                'trade_company': 0.0,
                'install': 0.0,
            }
            breakdown[key] = entry
        return entry

    def _bd_add(region, module, suffix, metric, component, amount):
        if not collect_breakdown or not amount:
            return
        _bd_entry(region, module, suffix, metric)[component] += amount

    def _bd_set(region, module, suffix, metric, component, amount):
        if not collect_breakdown:
            return
        _bd_entry(region, module, suffix, metric)[component] = amount

    def _bd_field(region, module, field, component, amount):
        if not collect_breakdown or not amount:
            return
        for _metric in ('sign_amount', 'schedule_amount', 'ship_amount', 'payment'):
            prefix = _metric + '_'
            if field.startswith(prefix):
                _bd_add(region, module, field[len(prefix):], _metric, component, amount)
                return

    # 遍历台账（排除已作废）
    ledger_rows = LedgerContract.query.filter(
        LedgerContract.source.in_(['ledger', 'report_a', 'report_b']),
        or_(LedgerContract.product_status == None, LedgerContract.product_status != '已作废')
    ).with_entities(
        LedgerContract.source,
        LedgerContract.mapped_module,
        LedgerContract.mapped_region,
        LedgerContract.product_type,
        LedgerContract.country,
        LedgerContract.sign_date,
        LedgerContract.schedule_date,
        LedgerContract.delivery_date,
        LedgerContract.unit_count,
        LedgerContract.contract_amount_rmb,
        LedgerContract.personal_module,
    ).all()
    for (source, mapped_module, mapped_region, product_type, country,
         sign_date, schedule_date, delivery_date, unit_count,
         contract_amount_rmb, personal_module_raw) in ledger_rows:
        # 确定 region / module
        if source in ('report_a', 'report_b'):
            raw_module = mapped_module or ''
            module = md.resolve_active_module_name(raw_module) or raw_module
            if not _is_active_summary_module(module):
                continue
            region = _normalize_region(mapped_region or '', module)
        else:
            if not country or country not in mapping:
                continue
            cm = mapping[country]
            if product_type and '改造' in str(product_type) and renovation_module:
                # 真实改造梯按产品型号归入「改造」，但国家必须先命中映射
                module = renovation_module
                region = _normalize_region('', module)
            else:
                region = cm['region']
                module = cm['module']
                if not _is_active_summary_module(module):
                    continue

        if not region or not module:
            continue

        d = _ensure(region, module)
        # 判断是否为真正改造梯（product_type含"改造"），其台数需从国际总计中排除
        is_true_gaizao = bool(product_type and '改造' in str(product_type))
        base_amt = contract_amount_rmb or 0

        # 签订
        if sign_date:
            if prev_start <= sign_date <= prev_end:
                d['sign_units_prev'] += unit_count or 0
                d['sign_amount_prev'] += contract_amount_rmb or 0
                _bd_add(region, module, 'prev', 'sign_amount', 'base_raw', base_amt)
                if is_true_gaizao:
                    gaizao_true_units['sign_units_prev'] += unit_count or 0
            if curr_start <= sign_date <= curr_end:
                d['sign_units_curr'] += unit_count or 0
                d['sign_amount_curr'] += contract_amount_rmb or 0
                _bd_add(region, module, 'curr', 'sign_amount', 'base_raw', base_amt)
                if is_true_gaizao:
                    gaizao_true_units['sign_units_curr'] += unit_count or 0

        # 排产
        if schedule_date:
            if prev_start <= schedule_date <= prev_end:
                d['schedule_units_prev'] += unit_count or 0
                d['schedule_amount_prev'] += contract_amount_rmb or 0
                _bd_add(region, module, 'prev', 'schedule_amount', 'base_raw', base_amt)
                if is_true_gaizao:
                    gaizao_true_units['schedule_units_prev'] += unit_count or 0
            if curr_start <= schedule_date <= curr_end:
                d['schedule_units_curr'] += unit_count or 0
                d['schedule_amount_curr'] += contract_amount_rmb or 0
                _bd_add(region, module, 'curr', 'schedule_amount', 'base_raw', base_amt)
                if is_true_gaizao:
                    gaizao_true_units['schedule_units_curr'] += unit_count or 0

        # 发货
        if delivery_date:
            if prev_start <= delivery_date <= prev_end:
                d['ship_units_prev'] += unit_count or 0
                d['ship_amount_prev'] += contract_amount_rmb or 0
                _bd_add(region, module, 'prev', 'ship_amount', 'base_raw', base_amt)
                if is_true_gaizao:
                    gaizao_true_units['ship_units_prev'] += unit_count or 0
            if curr_start <= delivery_date <= curr_end:
                d['ship_units_curr'] += unit_count or 0
                d['ship_amount_curr'] += contract_amount_rmb or 0
                _bd_add(region, module, 'curr', 'ship_amount', 'base_raw', base_amt)
                if is_true_gaizao:
                    gaizao_true_units['ship_units_curr'] += unit_count or 0

        # 改造额外业绩：原改造模块保留原值，再按国家映射追加到目标模块（不加台数）
        if include_personal and source == 'ledger' and is_true_gaizao and country:
            target = renovation_target_by_country.get(country)
            if target:
                rd = _ensure_renovation_extra(target)
                amt = contract_amount_rmb or 0
                if sign_date:
                    if prev_start <= sign_date <= prev_end:
                        rd['sign_amount_prev'] += amt
                    if curr_start <= sign_date <= curr_end:
                        rd['sign_amount_curr'] += amt
                if schedule_date:
                    if prev_start <= schedule_date <= prev_end:
                        rd['schedule_amount_prev'] += amt
                    if curr_start <= schedule_date <= curr_end:
                        rd['schedule_amount_curr'] += amt
                if delivery_date:
                    if delivery_date.year >= _RENOVATION_SHIP_SPLIT_MIN_YEAR and prev_start <= delivery_date <= prev_end:
                        rd['ship_amount_prev'] += amt
                    if curr_start <= delivery_date <= curr_end:
                        rd['ship_amount_curr'] += amt

        # 报表a/b个人业绩：额外按人名归属到大区模块
        # 只认新模块体系：旧模块名/旧大区名的历史行跳过（重传报表后即为新名）
        if include_personal and source in ('report_a', 'report_b'):
            personal_module = md.resolve_active_module_name(personal_module_raw or '')
            personal_region = _normalize_region('', personal_module) if personal_module else ''
        else:
            personal_module = ''
            personal_region = ''
        if personal_region and personal_module:
            if source == 'report_a':
                pe = personal_extra_agg.setdefault(
                    (personal_region, personal_module),
                    {
                        'sign_amount_prev': 0.0, 'sign_amount_curr': 0.0,
                        'schedule_amount_prev': 0.0, 'schedule_amount_curr': 0.0,
                    },
                )
                # 签订（只加金额，不加台数）
                if sign_date:
                    if prev_start <= sign_date <= prev_end:
                        pe['sign_amount_prev'] += contract_amount_rmb or 0
                    if curr_start <= sign_date <= curr_end:
                        pe['sign_amount_curr'] += contract_amount_rmb or 0
                # 排产
                if schedule_date:
                    if prev_start <= schedule_date <= prev_end:
                        pe['schedule_amount_prev'] += contract_amount_rmb or 0
                    if curr_start <= schedule_date <= curr_end:
                        pe['schedule_amount_curr'] += contract_amount_rmb or 0
            elif source == 'report_b':
                _ensure(personal_region, personal_module)
                if delivery_date:
                    personal_ship = personal_ship_agg.setdefault(
                        (personal_region, personal_module), {'prev': 0.0, 'curr': 0.0})
                    if prev_start <= delivery_date <= prev_end:
                        personal_ship['prev'] += contract_amount_rmb or 0
                    if curr_start <= delivery_date <= curr_end:
                        personal_ship['curr'] += contract_amount_rmb or 0

    # 回款聚合（排除：抵佣金/手续费、新加坡分公司关联方、DHN/YBN合同）
    payments = PaymentCollection.query.filter(
        ~PaymentCollection.node_type.in_(['抵佣金', '手续费']),
        PaymentCollection.agent_name != '新加坡分公司(关联方)',
        ~PaymentCollection.contract_no.like('DHN%'),
        ~PaymentCollection.contract_no.like('YBN%'),
    ).with_entities(
        PaymentCollection.contract_no,
        PaymentCollection.payment_date,
        PaymentCollection.payment_amount_rmb,
    ).all()
    for contract_no, payment_date, payment_amount_rmb in payments:
        info = contract_map.get(contract_no)
        if not info:
            continue
        pregion, pmodule = info
        amt = payment_amount_rmb or 0
        d = _ensure(pregion, pmodule)
        if payment_date:
            if prev_start <= payment_date <= prev_end:
                d['payment_prev'] += amt
                _bd_add(pregion, pmodule, 'prev', 'payment', 'base_raw', amt)
            if curr_start <= payment_date <= curr_end:
                d['payment_curr'] += amt
                _bd_add(pregion, pmodule, 'curr', 'payment', 'base_raw', amt)
        if include_personal and payment_date and pmodule == renovation_module:
            target = renovation_target_by_contract.get(contract_no)
            if target:
                rd = _ensure_renovation_extra(target)
                if prev_start <= payment_date <= prev_end:
                    rd['payment_prev'] += amt
                if curr_start <= payment_date <= curr_end:
                    rd['payment_curr'] += amt

    # ── 构建行列表 ──
    rows = []

    # 金额转万元（取整）
    def _wan(v):
        return round(v / 10000)

    def _growth(prev, curr):
        if prev == 0:
            return None  # 显示 '-'
        return round((curr - prev) / prev * 100)  # 整数百分比

    def _make_row(typ, region, module, d):
        cat = _get_category(module) if typ == 'data' else ''

        # 海外差值：万元单位，直接从 d 取（None → 显示为 '-'）
        od_sign_c = d.get('overseas_diff_curr') or 0
        od_schedule_c = d.get('schedule_overseas_diff_curr') or 0
        od_ship_c = d.get('ship_overseas_diff_curr') or 0
        od_payment_c = d.get('overseas_payment_curr') or 0
        # 历史缺失上年海外差值时为 None
        od_sign_p = d.get('overseas_diff_prev')
        od_schedule_p = d.get('schedule_overseas_diff_prev')
        od_ship_p = d.get('ship_overseas_diff_prev')
        od_payment_p = d.get('overseas_payment_prev')

        # 合计 = 国内额（元→万元）+ 海外差额（万元）
        st_p = _wan(d['sign_amount_prev']) + (od_sign_p or 0)
        st_c = _wan(d['sign_amount_curr']) + od_sign_c
        sc_p = _wan(d['schedule_amount_prev']) + (od_schedule_p or 0)
        sc_c = _wan(d['schedule_amount_curr']) + od_schedule_c
        sh_p = _wan(d['ship_amount_prev']) + (od_ship_p or 0)
        sh_c = _wan(d['ship_amount_curr']) + od_ship_c
        pt_p = _wan(d['payment_prev']) + (od_payment_p or 0)
        pt_c = _wan(d['payment_curr']) + od_payment_c

        # 合计增长率基于合计值计算
        def _total_growth(tp, tc):
            if tp == 0:
                return None
            return round((tc - tp) / tp * 100)

        return {
            'type': typ,
            'region': region,
            'module': module,
            'category': cat,
            'sign_units_prev': d['sign_units_prev'],
            'sign_units_curr': d['sign_units_curr'],
            'sign_units_growth': _growth(d['sign_units_prev'], d['sign_units_curr']),
            'sign_amount_prev': _wan(d['sign_amount_prev']),
            'sign_amount_curr': _wan(d['sign_amount_curr']),
            'sign_amount_growth': _growth(d['sign_amount_prev'], d['sign_amount_curr']),
            'overseas_diff_prev': od_sign_p, 'overseas_diff_curr': d.get('overseas_diff_curr'),
            'sign_total_prev': st_p,
            'sign_total_curr': st_c,
            'sign_total_growth': _total_growth(st_p, st_c),
            'schedule_units_prev': d['schedule_units_prev'],
            'schedule_units_curr': d['schedule_units_curr'],
            'schedule_units_growth': _growth(d['schedule_units_prev'], d['schedule_units_curr']),
            'schedule_amount_prev': _wan(d['schedule_amount_prev']),
            'schedule_amount_curr': _wan(d['schedule_amount_curr']),
            'schedule_amount_growth': _growth(d['schedule_amount_prev'], d['schedule_amount_curr']),
            'schedule_overseas_diff_prev': od_schedule_p, 'schedule_overseas_diff_curr': d.get('schedule_overseas_diff_curr'),
            'schedule_total_prev': sc_p,
            'schedule_total_curr': sc_c,
            'schedule_total_growth': _total_growth(sc_p, sc_c),
            'ship_units_prev': d['ship_units_prev'],
            'ship_units_curr': d['ship_units_curr'],
            'ship_units_growth': _growth(d['ship_units_prev'], d['ship_units_curr']),
            'ship_amount_prev': _wan(d['ship_amount_prev']),
            'ship_amount_curr': _wan(d['ship_amount_curr']),
            'ship_amount_growth': _growth(d['ship_amount_prev'], d['ship_amount_curr']),
            'ship_overseas_diff_prev': od_ship_p, 'ship_overseas_diff_curr': d.get('ship_overseas_diff_curr'),
            'ship_total_prev': sh_p,
            'ship_total_curr': sh_c,
            'ship_total_growth': _total_growth(sh_p, sh_c),
            'payment_prev': _wan(d['payment_prev']),
            'payment_curr': _wan(d['payment_curr']),
            'overseas_payment_prev': od_payment_p, 'overseas_payment_curr': d.get('overseas_payment_curr'),
            'payment_total_prev': pt_p,
            'payment_total_curr': pt_c,
            'payment_total_growth': _total_growth(pt_p, pt_c),
        }

    # ── 加载海外差值数据（两年）并注入聚合 ──
    from dashboards.contract_completion.models import OverseasDiff

    def _load_overseas_lookup(year):
        """加载指定年份的海外差值 {module_name: {sign_diff, schedule_diff, ship_diff, payment_diff}}"""
        lookup = {}
        for od in OverseasDiff.query.filter_by(data_year=year).all():
            raw_module = od.module_name or ''
            if raw_module == '印度':
                raw_module = '印度公建'
            module = md.resolve_active_module_name(raw_module) or raw_module
            if not _is_active_summary_module(module):
                continue
            values = {
                'sign_diff': od.sign_diff,
                'schedule_diff': od.schedule_diff,
                'ship_diff': od.ship_diff,
                'payment_diff': od.payment_diff,
            }
            if module in lookup:
                existing = lookup[module]
                for key, value in values.items():
                    if value is not None:
                        existing[key] = (existing.get(key) or 0) + value
            else:
                lookup[module] = values
        return lookup

    overseas_prev = _load_overseas_lookup(year_prev)
    overseas_curr = _load_overseas_lookup(year_curr)

    def _round_wan(v):
        """万元值取整（海外差值已是万元，直接 round）"""
        if v is None:
            return None
        return round(v)

    # 注入到聚合条目中（万元单位，不经过 _wan 转换；取整存储）
    for key, d in agg.items():
        region, module = key
        od_p = overseas_prev.get(module, {})
        od_c = overseas_curr.get(module, {})
        d['overseas_diff_prev'] = _round_wan(od_p.get('sign_diff'))
        d['overseas_diff_curr'] = _round_wan(od_c.get('sign_diff'))
        d['schedule_overseas_diff_prev'] = _round_wan(od_p.get('schedule_diff'))
        d['schedule_overseas_diff_curr'] = _round_wan(od_c.get('schedule_diff'))
        d['ship_overseas_diff_prev'] = _round_wan(od_p.get('ship_diff'))
        d['ship_overseas_diff_curr'] = _round_wan(od_c.get('ship_diff'))
        d['overseas_payment_prev'] = _round_wan(od_p.get('payment_diff'))
        d['overseas_payment_curr'] = _round_wan(od_c.get('payment_diff'))

    # ── 仅保留 2025 历史发货额覆盖，保护现有 2026 vs 2025 对比结果 ──
    # 2026 之后各年份发货均从台账及对应年度汇总获取，不再使用 2025 独立上传口径。
    from dashboards.contract_completion.models import ShipmentData
    renovation_module = md.get_renovation_module()
    if year_prev == 2025:
        _shipment_by_module = {}
        for (_sk_r, _sk_m), _sk_d in agg.items():
            _shipment_by_module.setdefault(_sk_m, (_sk_r, _sk_d))  # 重复模块取第一个
        for _sd in ShipmentData.query.filter_by(data_year=2025).all():
            raw_module = _sd.module_name or ''
            if raw_module == '印度':
                raw_module = '印度公建'
            resolved_module = md.resolve_active_module_name(raw_module) or raw_module
            if not _is_active_summary_module(resolved_module):
                continue
            _shipment_entry = _shipment_by_module.get(resolved_module)
            if _shipment_entry is None:
                continue  # Excel 有、但当前映射/指标里没有的模块，安全跳过
            _sk_r, _entry = _shipment_entry
            _entry['ship_units_prev'] = int(_sd.ship_units or 0)
            _entry['ship_amount_prev'] = float(_sd.ship_amount or 0)  # 元；_make_row 内 _wan 会 /10000 取整
            _bd_set(_sk_r, resolved_module, 'prev', 'ship_amount', 'shipment_override',
                    float(_sd.ship_amount or 0))
            # 改造模块的台数需从「国际总计」发货台数中排除（与签订/排产台数口径一致）
            if renovation_module and resolved_module == renovation_module:
                gaizao_true_units['ship_units_prev'] += int(_sd.ship_units or 0)

    # ── 注入商贸模块汇总数据（从商贸数据.xlsx上传，两年） ──
    from dashboards.contract_completion.models import TradeModuleData

    def _inject_trade_data(year, suffix):
        """注入指定年份的商贸模块数据到聚合表。
        商贸模块保持原覆盖逻辑；配件模块的签单、排产、发货仅在基础值为 0 时兜底，
        回款字段仍按原逻辑覆盖。
        """
        for td in TradeModuleData.query.filter_by(data_year=year).all():
            tmod = md.resolve_active_module_name(td.module_name or '') or (td.module_name or '')
            if not tmod or not _is_active_summary_module(tmod):
                continue
            tregion = md.get_module_region(tmod) or _normalize_region('', tmod)
            if not tregion:
                continue
            d = _ensure(tregion, tmod)
            is_accessory = md.is_accessory_module(tmod)
            for attr, field, metric in (
                ('sign_amount', f'sign_amount_{suffix}', 'sign_amount'),
                ('schedule_amount', f'schedule_amount_{suffix}', 'schedule_amount'),
                ('ship_amount', f'ship_amount_{suffix}', 'ship_amount'),
            ):
                value = getattr(td, attr)
                if not value:
                    continue
                if is_accessory and d.get(field):
                    continue
                d[field] = value
                _bd_set(tregion, tmod, suffix, metric, 'trade_module_override', value)
            if td.payment_amount:
                d[f'payment_{suffix}'] = td.payment_amount
                _bd_set(tregion, tmod, suffix, 'payment', 'trade_module_override',
                        td.payment_amount)

    _inject_trade_data(year_prev, 'prev')
    _inject_trade_data(year_curr, 'curr')

    if collect_breakdown:
        for (region, module), d in agg.items():
            for suffix in ('prev', 'curr'):
                for metric, field in (
                    ('sign_amount', f'sign_amount_{suffix}'),
                    ('schedule_amount', f'schedule_amount_{suffix}'),
                    ('ship_amount', f'ship_amount_{suffix}'),
                    ('payment', f'payment_{suffix}'),
                ):
                    _bd_set(region, module, suffix, metric, 'base_adopted',
                            d.get(field) or 0.0)

    def _sum_entries(entries):
        total = {}
        for d in entries:
            if not total:
                total = {k: 0 for k in d}
            for k, v in d.items():
                if isinstance(v, (int, float)):
                    total[k] = total.get(k, 0) + v
        return total

    base_grand_raw = _sum_entries(agg.values()) if include_personal else None
    install_grand_raw = {
        'sign_amount_prev': 0.0, 'sign_amount_curr': 0.0,
        'schedule_amount_prev': 0.0, 'schedule_amount_curr': 0.0,
        'ship_amount_prev': 0.0, 'ship_amount_curr': 0.0,
        'payment_prev': 0.0, 'payment_curr': 0.0,
    }

    # 报表b个人业绩发货额：在历史发货额/商贸汇总注入后追加，避免被模块级覆盖冲掉
    for (pregion, pmodule), amounts in personal_ship_agg.items():
        if not amounts['prev'] and not amounts['curr']:
            continue
        pd = _ensure(pregion, pmodule)
        pd['ship_amount_prev'] += amounts['prev']
        pd['ship_amount_curr'] += amounts['curr']
        _bd_add(pregion, pmodule, 'prev', 'ship_amount', 'personal', amounts['prev'])
        _bd_add(pregion, pmodule, 'curr', 'ship_amount', 'personal', amounts['curr'])

    if include_personal:
        for target, amounts in personal_extra_agg.items():
            pd = _ensure(*target)
            region, module = target
            for field, value in amounts.items():
                if value:
                    pd[field] += value
                    _bd_field(region, module, field, 'personal', value)

        # 改造额外业绩：在发货/商贸模块级覆盖之后追加，确保不会被冲掉
        for target, amounts in renovation_extra_agg.items():
            rd = _ensure(*target)
            region, module = target
            for field, value in amounts.items():
                if value:
                    rd[field] += value
                    _bd_field(region, module, field, 'renovation', value)

        # 商贸公司合同统计：按模块追加签订/排产/发货/回款，不覆盖现有数据
        def _inject_trade_company_summary(year, suffix):
            for ts in TradeCompanySummary.query.filter_by(data_year=year).all():
                tmod = md.resolve_active_module_name(ts.module_name or '') or (ts.module_name or '')
                if not tmod or not _is_active_summary_module(tmod):
                    continue
                tregion = md.get_module_region(tmod) or _normalize_region('', tmod)
                if not tregion:
                    continue
                d = _ensure(tregion, tmod)
                if ts.sign_amount:
                    d[f'sign_amount_{suffix}'] += float(ts.sign_amount or 0)
                    _bd_add(tregion, tmod, suffix, 'sign_amount', 'trade_company',
                            float(ts.sign_amount or 0))
                if ts.schedule_amount:
                    d[f'schedule_amount_{suffix}'] += float(ts.schedule_amount or 0)
                    _bd_add(tregion, tmod, suffix, 'schedule_amount', 'trade_company',
                            float(ts.schedule_amount or 0))
                if ts.ship_amount:
                    d[f'ship_amount_{suffix}'] += float(ts.ship_amount or 0)
                    _bd_add(tregion, tmod, suffix, 'ship_amount', 'trade_company',
                            float(ts.ship_amount or 0))
                if ts.payment_amount:
                    d[f'payment_{suffix}'] += float(ts.payment_amount or 0)
                    _bd_add(tregion, tmod, suffix, 'payment', 'trade_company',
                            float(ts.payment_amount or 0))

        _inject_trade_company_summary(year_prev, 'prev')
        _inject_trade_company_summary(year_curr, 'curr')

        def _inject_install_module_data(year, suffix):
            for row in InstallModuleData.query.filter_by(data_year=year).all():
                tmod = md.resolve_active_module_name(row.module_name or '') or (row.module_name or '')
                if not tmod or not _is_active_summary_module(tmod):
                    continue
                tregion = md.get_module_region(tmod) or _normalize_region('', tmod)
                if not tregion:
                    continue
                d = _ensure(tregion, tmod)
                if row.sign_amount:
                    amount = float(row.sign_amount or 0)
                    d[f'sign_amount_{suffix}'] += amount
                    install_grand_raw[f'sign_amount_{suffix}'] += amount
                    _bd_add(tregion, tmod, suffix, 'sign_amount', 'install', amount)
                if row.schedule_amount:
                    amount = float(row.schedule_amount or 0)
                    d[f'schedule_amount_{suffix}'] += amount
                    install_grand_raw[f'schedule_amount_{suffix}'] += amount
                    _bd_add(tregion, tmod, suffix, 'schedule_amount', 'install', amount)
                if row.ship_amount:
                    amount = float(row.ship_amount or 0)
                    d[f'ship_amount_{suffix}'] += amount
                    install_grand_raw[f'ship_amount_{suffix}'] += amount
                    _bd_add(tregion, tmod, suffix, 'ship_amount', 'install', amount)
                if row.payment_amount:
                    amount = float(row.payment_amount or 0)
                    d[f'payment_{suffix}'] += amount
                    install_grand_raw[f'payment_{suffix}'] += amount
                    _bd_add(tregion, tmod, suffix, 'payment', 'install', amount)

        _inject_install_module_data(year_prev, 'prev')
        _inject_install_module_data(year_curr, 'curr')

    # 大区排序
    region_order = list(md.get_region_order())
    module_order = md.get_module_sort_order()

    # 收集所有模块并按大区排序（商贸/配件已并入大区，不再单列）
    normal_entries = list(agg.items())
    normal_entries.sort(key=lambda x: (
        region_order.index(x[1]['region']) if x[1]['region'] in region_order else 99,
        module_order.get(x[1]['module'], 9999),
        x[1]['module']
    ))

    # 按大区分组构建行；合法的空大区也保留 0 值小计行
    entries_by_region = OrderedDict()
    for key, d in normal_entries:
        region, module = key
        entries_by_region.setdefault(region, []).append((key, d))

    ordered_regions = list(region_order)
    for region in entries_by_region:
        if region not in ordered_regions:
            ordered_regions.append(region)

    for region in ordered_regions:
        region_entries = entries_by_region.get(region, [])
        if not region_entries:
            rows.append(_make_row('subtotal', region, f'{region}合计',
                                  _new_entry(region, '')))
            continue

        subtotal = {k: 0 for k in region_entries[0][1]}
        for (r, module), d in region_entries:
            for k in d:
                if isinstance(d[k], (int, float)):
                    subtotal[k] += d[k]
            rows.append(_make_row('data', r, module, d))
        rows.append(_make_row('subtotal', region, f'{region}合计', subtotal))


    # ── 国际总计（聚合原始数据，避免万元重复转换） ──
    grand_raw = base_grand_raw if base_grand_raw is not None else _sum_entries(agg.values())
    if base_grand_raw is not None:
        for field, value in install_grand_raw.items():
            if value:
                grand_raw[field] = grand_raw.get(field, 0) + value
    # 国际总计的台数不包含真正改造梯（product_type含"改造"的合同台数）
    for field in ['sign_units_prev', 'sign_units_curr',
                  'schedule_units_prev', 'schedule_units_curr',
                  'ship_units_prev', 'ship_units_curr']:
        grand_raw[field] = grand_raw.get(field, 0) - gaizao_true_units.get(field, 0)
    if grand_raw:
        rows.append(_make_row('grand_total', '', '国际总计', grand_raw))

    breakdown_rows = []
    if collect_breakdown:
        metric_specs = (
            ('sign_amount', '签订', 'sign_amount', 'sign_total', 'overseas_diff'),
            ('schedule_amount', '排产', 'schedule_amount', 'schedule_total',
             'schedule_overseas_diff'),
            ('ship_amount', '发货', 'ship_amount', 'ship_total', 'ship_overseas_diff'),
            ('payment', '回款', 'payment', 'payment_total', 'overseas_payment'),
        )

        def _to_wan(value):
            return (value or 0.0) / 10000.0

        for row in rows:
            if row.get('type') != 'data':
                continue
            for metric, metric_label, dom_prefix, total_prefix, od_prefix in metric_specs:
                for suffix, year_value in (('prev', year_prev), ('curr', year_curr)):
                    bd = breakdown.get(
                        (row.get('region') or '', row.get('module') or '', suffix, metric)
                    ) or {}
                    base_raw = _to_wan(bd.get('base_raw'))
                    trade_override = _to_wan(bd.get('trade_module_override'))
                    shipment_override = _to_wan(bd.get('shipment_override'))
                    base_adopted = _to_wan(bd.get('base_adopted'))
                    renovation = _to_wan(bd.get('renovation'))
                    personal = _to_wan(bd.get('personal'))
                    trade_company = _to_wan(bd.get('trade_company'))
                    install = _to_wan(bd.get('install'))
                    overseas = row.get(f'{od_prefix}_{suffix}') or 0
                    detail_total = (
                        base_adopted + renovation + personal + trade_company
                        + install + overseas
                    )
                    page_domestic = row.get(f'{dom_prefix}_{suffix}') or 0
                    page_total = row.get(f'{total_prefix}_{suffix}') or 0
                    breakdown_rows.append({
                        'year': year_value,
                        'region': row.get('region') or '',
                        'module': row.get('module') or '',
                        'metric': metric_label,
                        'base_raw': base_raw,
                        'trade_module_override': trade_override,
                        'shipment_override': shipment_override,
                        'base_adopted': base_adopted,
                        'renovation': renovation,
                        'personal': personal,
                        'trade_company': trade_company,
                        'install': install,
                        'overseas_diff': overseas,
                        'detail_total': detail_total,
                        'page_domestic': page_domestic,
                        'page_total': page_total,
                        'difference': page_total - detail_total,
                        'included_grand': base_adopted + overseas + install,
                        'excluded_extra': renovation + personal + trade_company,
                    })

    result = {
        'title': '国贸签订、排产、发货两年对比',
        'date_prev_end': prev_end.strftime('%Y-%m-%d'),
        'date_curr_end': curr_end.strftime('%Y-%m-%d'),
        'year_prev': year_prev,
        'year_curr': year_curr,
        'metric_groups': TWO_YEAR_GROUPS,
        'region_order': region_order,
        'rows': rows,
    }

    if collect_breakdown:
        result['breakdown'] = breakdown_rows
    else:
        # 存入缓存（明细导出不覆盖页面缓存）
        _two_year_cache = result
        _two_year_fingerprint = cache_key

    return result



# ── 年度完成情况 ──────────────────────────────────────

# 指标ID → 实际值字段映射 (金额用_total, 台数用原始)
_ACTUAL_FIELD = {
    'sign_units': 'sign_units_curr',
    'sign_amount': 'sign_total_curr',
    'payment': 'payment_total_curr',
    'ship_units': 'ship_units_curr',
    'ship_amount': 'ship_total_curr',
    'schedule_units': 'schedule_units_curr',
    'schedule_amount': 'schedule_total_curr',
}

_METRIC_KEYS = ['sign_units', 'sign_amount', 'schedule_units', 'schedule_amount', 'ship_units', 'ship_amount', 'payment']


def get_annual_completion(include_personal=False, fixed_cutoff_date=None):
    """
    年度合同完成情况表
    复用两年对比的聚合结果，合并硬编码年度指标，计算完成全年比。
    金额指标使用 _total 字段（含海外差额）。
    """
    base = get_two_year_comparison(
        include_personal=include_personal,
        fixed_cutoff_date=fixed_cutoff_date,
    )
    rows = base['rows']
    target_year = base['year_curr']
    data_date = date.fromisoformat(base['date_curr_end'])

    def _ratio(actual, target):
        if target == 0 or target is None:
            return None
        return round(actual / target, 4)

    annual_targets = md.get_annual_targets(target_year)
    person_map = md.get_person_map()

    # 预计算各区域的子模块指标合计，用于 subtotal 行
    region_targets = {}
    for (r, m), t in annual_targets.items():
        if not _is_active_summary_module(m):
            continue
        if r not in region_targets:
            region_targets[r] = {k: 0 for k in _METRIC_KEYS}
            region_targets[r]['_person'] = ''
            region_targets[r]['_backlog'] = 0
        for k in _METRIC_KEYS:
            region_targets[r][k] += t.get(k, 0)
        region_targets[r]['_backlog'] += t.get('backlog_units', 0)

    # 大区排序
    region_order = list(md.get_region_order())

    result_rows = []
    seq = 0

    for row in rows:
        typ = row['type']
        region = row.get('region', '')
        module = row.get('module', '')

        entry = {
            'type': typ,
            'region': region,
            'module': module if typ in ('data', 'trade') else (module or region),
            'category': row.get('category', ''),
        }

        # 取模块年度指标
        target = annual_targets.get((region, module), {})

        if typ in ('data', 'trade'):
            seq += 1
            entry['seq'] = seq
            for mk in _METRIC_KEYS:
                af = _ACTUAL_FIELD[mk]
                actual = row.get(af, 0) or 0
                tgt = target.get(mk, 0) if target else 0
                entry[mk + '_target'] = tgt
                entry[mk + '_actual'] = actual
                entry[mk + '_ratio'] = _ratio(actual, tgt)
            entry['person'] = person_map.get(module, '')
            entry['backlog_units'] = 0

        elif typ == 'subtotal':
            # Subtota: actual from row, target from sum of children
            for mk in _METRIC_KEYS:
                af = _ACTUAL_FIELD[mk]
                actual = row.get(af, 0) or 0
                tgt = region_targets.get(region, {}).get(mk, 0)
                entry[mk + '_target'] = tgt
                entry[mk + '_actual'] = actual
                entry[mk + '_ratio'] = _ratio(actual, tgt)
            entry['person'] = ''
            entry['backlog_units'] = region_targets.get(region, {}).get('_backlog', 0)

        elif typ == 'grand_total':
            # Grand total: actual from row, target from sum of all
            all_target = {k: 0 for k in _METRIC_KEYS}
            all_backlog = 0
            for t in annual_targets.values():
                for k in _METRIC_KEYS:
                    all_target[k] += t.get(k, 0)
                all_backlog += t.get('backlog_units', 0)
            for mk in _METRIC_KEYS:
                af = _ACTUAL_FIELD[mk]
                actual = row.get(af, 0) or 0
                tgt = all_target.get(mk, 0)
                entry[mk + '_target'] = tgt
                entry[mk + '_actual'] = actual
                entry[mk + '_ratio'] = _ratio(actual, tgt)
            entry['person'] = ''
            entry['backlog_units'] = all_backlog

        # 改造 columns (暂空)
        for gk in ['gaizao_sign_units', 'gaizao_sign_amount',
                    'gaizao_schedule_units', 'gaizao_schedule_amount',
                    'gaizao_ship_units', 'gaizao_ship_amount']:
            entry[gk] = 0

        result_rows.append(entry)

    return {
        'title': f'{target_year}年海外市场经营系统合同完成情况',
        'data_date': data_date.strftime('%Y-%m-%d'),
        'year': target_year,
        'metric_keys': _METRIC_KEYS,
        'region_order': region_order,
        'rows': result_rows,
    }



# ── Excel 导出 ──────────────────────────────────────────

def export_two_year_comparison_xlsx(hidden_metric_ids=None, include_personal=False,
                                     fixed_cutoff_date=None):
    """生成两年对比表 Excel 文件（所有数值为硬编码，与页面显示一致），返回文件路径
    hidden_metric_ids: 要隐藏的指标ID列表，如 ['sign_amount', 'overseas_diff']
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side, numbers
    from openpyxl.utils import get_column_letter

    data = get_two_year_comparison(
        include_personal=include_personal,
        fixed_cutoff_date=fixed_cutoff_date,
    )
    rows = data['rows']
    groups = data['metric_groups']
    year_prev = data['year_prev']
    year_curr = data['year_curr']

    # Filter out hidden metric columns
    if hidden_metric_ids:
        hidden_set = set(hidden_metric_ids)
        groups = [g for g in groups if g['id'] not in hidden_set]

    wb = Workbook()
    ws = wb.active
    ws.title = '两年对比'

    # 样式
    header_font = Font(name='微软雅黑', bold=True, size=10)
    header_fill = PatternFill('solid', fgColor='EEF2F7')
    data_font = Font(name='微软雅黑', size=10)
    subtotal_fill = PatternFill('solid', fgColor='D6E4F0')
    grand_fill = PatternFill('solid', fgColor='B4C6E7')
    bold_font = Font(name='微软雅黑', bold=True, size=10)
    center_align = Alignment(horizontal='center', vertical='center', wrap_text=True)
    thin_border = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'), bottom=Side(style='thin')
    )

    # 列宽：A=18, B=8, 每个指标组3列×12
    col_widths = [20, 8]
    for g in groups:
        n = 3 if g['has_growth'] else 2
        for _ in range(n):
            col_widths.append(12)

    for i, w in enumerate(col_widths):
        ws.column_dimensions[get_column_letter(i+1)].width = w

    # Row 1: 标题
    total_cols = 2 + sum(3 if g['has_growth'] else 2 for g in groups)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
    c = ws.cell(row=1, column=1, value=data['title'])
    c.font = Font(name='微软雅黑', bold=True, size=14)
    c.alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 30

    # Row 2: 表头第一层（组名）
    col = 1
    ws.cell(row=2, column=1, value='模块').font = header_font
    ws.cell(row=2, column=2, value='市场类别').font = header_font
    ws.merge_cells(start_row=2, start_column=1, end_row=3, end_column=1)
    ws.merge_cells(start_row=2, start_column=2, end_row=3, end_column=2)
    col = 3
    for g in groups:
        n = 3 if g['has_growth'] else 2
        ws.merge_cells(start_row=2, start_column=col, end_row=2, end_column=col+n-1)
        c = ws.cell(row=2, column=col, value=g['name'].replace('\n', ''))
        c.font = header_font
        c.alignment = center_align
        col += n

    # Row 3: 表头第二层（年份子列）
    col = 3
    for g in groups:
        ws.cell(row=3, column=col, value=str(year_prev)).font = header_font
        ws.cell(row=3, column=col+1, value=str(year_curr)).font = header_font
        if g['has_growth']:
            ws.cell(row=3, column=col+2, value='增长比例').font = header_font
            col += 3
        else:
            col += 2
    ws.row_dimensions[3].height = 20

    # 数据行（从 row 4 开始）
    excel_row = 4

    # 预先计算每个 group 对应的列号
    group_cols = {}  # gid -> (col_prev, col_curr, col_growth)
    col = 3
    for g in groups:
        if g['has_growth']:
            group_cols[g['id']] = (col, col+1, col+2)
            col += 3
        else:
            group_cols[g['id']] = (col, col+1, None)
            col += 2

    for row_data in rows:
        r = excel_row
        typ = row_data['type']

        # 模块名和类别
        cell_a = ws.cell(row=r, column=1, value=row_data['module'])
        if typ in ('data', 'trade'):
            ws.cell(row=r, column=2, value=row_data.get('category', ''))
        elif typ in ('subtotal', 'grand_total'):
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=2)

        # 写各组数据 — 全部使用硬编码值（数据源已预计算所有合计/增长率）
        for g in groups:
            gid = g['id']
            cp, cc, cg = group_cols[gid]
            prev_key = f'{gid}_prev'
            curr_key = f'{gid}_curr'
            growth_key = f'{gid}_growth'

            pv = row_data.get(prev_key)
            cv = row_data.get(curr_key)
            if pv is not None:
                ws.cell(row=r, column=cp, value=pv)
            if cv is not None:
                ws.cell(row=r, column=cc, value=cv)
            if cg:
                gv = row_data.get(growth_key)
                if gv is not None:
                    ws.cell(row=r, column=cg, value=gv / 100)
                    ws.cell(row=r, column=cg).number_format = '0%'

        # 行样式
        for c in range(1, total_cols + 1):
            cell = ws.cell(row=r, column=c)
            cell.font = data_font
            cell.alignment = center_align
            cell.border = thin_border

        if typ == 'subtotal':
            for c in range(1, total_cols + 1):
                ws.cell(row=r, column=c).fill = subtotal_fill
                ws.cell(row=r, column=c).font = bold_font
        elif typ == 'grand_total':
            for c in range(1, total_cols + 1):
                ws.cell(row=r, column=c).fill = grand_fill
                ws.cell(row=r, column=c).font = bold_font

        excel_row += 1

    # 表头样式
    for r in range(2, 4):
        for c in range(1, total_cols + 1):
            cell = ws.cell(row=r, column=c)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = center_align
            cell.border = thin_border

    # 冻结表头
    ws.freeze_panes = 'A4'

    # 保存
    import os, tempfile
    tmp = os.path.join(tempfile.gettempdir(), 'two_year_comparison.xlsx')
    wb.save(tmp)
    return tmp


def export_two_year_comparison_detail_xlsx(include_personal=True, fixed_cutoff_date=None):
    """导出含配件模块级金额拆分 Excel（签排发回款按列展示），返回文件路径。"""
    import os
    import tempfile
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    data = get_two_year_comparison(
        include_personal=include_personal,
        fixed_cutoff_date=fixed_cutoff_date,
        collect_breakdown=True,
    )
    breakdown_rows = data.get('breakdown') or []

    pivoted = {}
    for item in breakdown_rows:
        key = (int(item['year']), item['region'], item['module'])
        pivoted.setdefault(key, {})[item['metric']] = item

    metric_names = ('签订', '排产', '发货', '回款')
    main_fields = (
        ('base_adopted', '基础采用值'),
        ('renovation', '改造追加'),
        ('personal', '配件追加'),
        ('trade_company', '商贸追加'),
        ('install', '安装追加'),
        ('overseas_diff', '海外差额'),
        ('detail_total', '明细合计'),
        ('page_domestic', '页面国内额'),
        ('page_total', '页面合计'),
        ('difference', '差异'),
    )
    check_fields = (
        ('base_raw', '基础台账'),
        ('trade_module_override', '商贸/配件基础汇总覆盖'),
        ('shipment_override', '历史发货额覆盖'),
        ('included_grand', '计入国际总计'),
        ('excluded_extra', '不计入国际总计追加'),
    )

    header_font = Font(name='微软雅黑', bold=True, size=10)
    header_fill = PatternFill('solid', fgColor='EEF2F7')
    data_font = Font(name='微软雅黑', size=10)
    center_align = Alignment(horizontal='center', vertical='center', wrap_text=True)
    left_align = Alignment(horizontal='left', vertical='center')
    thin_border = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'), bottom=Side(style='thin')
    )
    diff_fill = PatternFill('solid', fgColor='FCE4D6')

    def _write_grouped_sheet(sheet, fields, field_widths, highlight_field=None):
        total_cols = 3 + len(metric_names) * len(fields)

        sheet.cell(row=1, column=1, value='基础信息')
        sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=3)
        for col_index, label in enumerate(('年份', '大区', '模块'), start=1):
            sheet.cell(row=2, column=col_index, value=label)

        for metric_index, metric_name in enumerate(metric_names):
            start_col = 4 + metric_index * len(fields)
            end_col = start_col + len(fields) - 1
            sheet.cell(row=1, column=start_col, value=f'{metric_name}(万元)')
            sheet.merge_cells(
                start_row=1, start_column=start_col, end_row=1, end_column=end_col
            )
            for field_offset, (_, label) in enumerate(fields):
                sheet.cell(row=2, column=start_col + field_offset, value=label)

        col_widths = [8, 12, 26] + list(field_widths) * len(metric_names)
        for index, width in enumerate(col_widths, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width

        for row_index in (1, 2):
            for col_index in range(1, total_cols + 1):
                cell = sheet.cell(row=row_index, column=col_index)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = center_align
                cell.border = thin_border
        sheet.row_dimensions[1].height = 24
        sheet.row_dimensions[2].height = 30

        highlight_index = None
        if highlight_field:
            highlight_index = next(
                (idx for idx, (field, _) in enumerate(fields) if field == highlight_field),
                None,
            )

        for (year, region, module), metrics in sorted(pivoted.items(), key=lambda entry: entry[0]):
            values = [year, region, module]
            for metric_name in metric_names:
                item = metrics.get(metric_name) or {}
                for field, _ in fields:
                    values.append(round(float(item.get(field) or 0), 2))
            sheet.append(values)
            current_row = sheet.max_row
            for col_index in range(1, total_cols + 1):
                cell = sheet.cell(row=current_row, column=col_index)
                cell.font = data_font
                cell.border = thin_border
                cell.alignment = left_align if col_index in (2, 3) else center_align
                if col_index >= 4:
                    cell.number_format = '0.00'
            if highlight_index is not None:
                for metric_index in range(len(metric_names)):
                    col_index = 4 + metric_index * len(fields) + highlight_index
                    if abs(values[col_index - 1]) > 0.51:
                        sheet.cell(row=current_row, column=col_index).fill = diff_fill

        sheet.freeze_panes = 'D3'
        sheet.auto_filter.ref = f'A2:{get_column_letter(total_cols)}{sheet.max_row}'

    wb = Workbook()
    ws = wb.active
    ws.title = '模块金额拆分'
    _write_grouped_sheet(
        ws,
        main_fields,
        (13, 12, 12, 12, 12, 11, 13, 13, 12, 10),
        highlight_field='difference',
    )

    check_ws = wb.create_sheet('覆盖与总计核对')
    _write_grouped_sheet(
        check_ws,
        check_fields,
        (14, 24, 18, 15, 20),
    )

    note_ws = wb.create_sheet('口径说明')
    note_ws.column_dimensions['A'].width = 130
    note_lines = [
        ('含配件模块金额拆分明细（签排发回款宽表）', True),
        ('适用页面：增长看板（含配件）、两年对比（含配件）、年度完成比（含配件）。', False),
        (f'统计区间：{data["year_prev"]}-01-01 ~ {data["date_prev_end"]}；'
         f'{data["year_curr"]}-01-01 ~ {data["date_curr_end"]}。', False),
        ('', False),
        ('《模块金额拆分》口径：', True),
        ('每一行为一个年份 + 大区 + 模块；“签订、排产、发货、回款”各占一组列，金额单位均为万元。', False),
        ('基础采用值：基础台账（ledger）及报表a/b原始基础金额；商贸模块使用商贸汇总覆盖，配件模块仅在基础值为0时用配件汇总兜底；历史发货额按原口径覆盖。', False),
        ('改造追加：改造合同按国家映射追加到目标模块的对应指标金额；不计入国际总计，不加台数。', False),
        ('配件追加：报表a/b个人业绩按个人模块追加的对应指标金额；不计入国际总计；报表a/b基础行已在配件模块。', False),
        ('商贸追加：cc_trade_company_summary 模块汇总追加的对应指标金额；不计入国际总计。', False),
        ('安装追加：cc_install_module_data 模块汇总追加的对应指标金额；计入国际总计。', False),
        ('海外差额：cc_overseas_diff 对应指标差额。', False),
        ('明细合计 = 基础采用值 + 改造追加 + 配件追加 + 商贸追加 + 安装追加 + 海外差额。', False),
        ('页面国内额、页面合计：页面最终显示值，页面按模块逐项取整到万元。', False),
        ('差异 = 页面合计 - 明细合计；标色表示绝对差异超过 0.51 万元，正常取整误差不会标色。', False),
        ('', False),
        ('《覆盖与总计核对》口径：', True),
        ('基础台账：台账合同（ledger）及报表a/b原始基础金额，元÷10000，未取整。', False),
        ('商贸/配件基础汇总覆盖、历史发货额覆盖：仅记录实际生效的覆盖值；覆盖不是追加。', False),
        ('计入国际总计 = 基础采用值 + 海外差额 + 安装追加。', False),
        ('不计入国际总计追加 = 改造追加 + 配件追加 + 商贸追加。', False),
        ('', False),
        ('排除/边界：', True),
        ('已作废合同不参与；回款排除抵佣金、手续费、新加坡分公司(关联方)、DHN/YBN合同。', False),
        ('改造原有基础值仍在改造模块，追加到目标模块属于模块级分配，国际总计不重复计入。', False),
        ('页面金额按万元整数显示；明细列保留两位小数，便于核对。', False),
    ]
    for line_index, (line_text, is_bold) in enumerate(note_lines, start=1):
        cell = note_ws.cell(row=line_index, column=1, value=line_text)
        cell.font = Font(name='微软雅黑', bold=is_bold, size=10)
        cell.alignment = Alignment(vertical='top', wrap_text=True)

    tmp = os.path.join(tempfile.gettempdir(), 'two_year_comparison_detail.xlsx')
    wb.save(tmp)
    return tmp



def export_annual_completion_xlsx(hide_extra=False, include_personal=False,
                                   fixed_cutoff_date=None):
    """导出年度完成情况表 Excel（双行表头、居中、整数、硬编码值）"""
    import os
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    data = get_annual_completion(
        include_personal=include_personal,
        fixed_cutoff_date=fixed_cutoff_date,
    )
    rows = data['rows']
    metric_keys = data['metric_keys']

    wb = Workbook()
    ws = wb.active
    ws.title = '完成表'

    # Styles
    hdr_font = Font(name='微软雅黑', bold=True, size=10)
    hdr_fill = PatternFill('solid', fgColor='EEF2F7')
    data_font = Font(name='微软雅黑', size=10)
    subtotal_fill = PatternFill('solid', fgColor='D6E4F0')
    grand_fill = PatternFill('solid', fgColor='B4C6E7')
    bold_font = Font(name='微软雅黑', bold=True, size=10)
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    pct_fmt = '0.0%'
    int_fmt = '#,##0'
    thin_border = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'), bottom=Side(style='thin'))

    # ── Row 1: Group headers ──
    # Columns: 1:序号 2:类别 3:模块 | 4-24: 7 metrics x 3 | 25-30:改造 x 6 | 31:积压台数 | 32:负责人
    metric_labels = ['签订台数', '签订额', '排产台数', '排产额', '发货台数', '发货额', '回款']

    # Fixed headers
    for c, label in [(1, '序号'), (2, '类别'), (3, '模块')]:
        cell = ws.cell(row=1, column=c, value=label)
        cell.font = hdr_font; cell.fill = hdr_fill; cell.alignment = center; cell.border = thin_border
        ws.merge_cells(start_row=1, start_column=c, end_row=2, end_column=c)

    # Metric group headers (row 1, colspan=3)
    for i, ml in enumerate(metric_labels):
        c = 4 + i * 3
        cell = ws.cell(row=1, column=c, value=ml)
        cell.font = hdr_font; cell.fill = hdr_fill; cell.alignment = center; cell.border = thin_border
        ws.merge_cells(start_row=1, start_column=c, end_row=1, end_column=c+2)

    # Gaizao group header (row 1, colspan=6) — only if not hiding extra
    gaizao_start = 4 + 7 * 3  # = 25
    if not hide_extra:
        cell = ws.cell(row=1, column=gaizao_start, value='改造')
        cell.font = hdr_font; cell.fill = hdr_fill; cell.alignment = center; cell.border = thin_border
        ws.merge_cells(start_row=1, start_column=gaizao_start, end_row=1, end_column=gaizao_start+5)

        # Backlog + Person headers
        cell = ws.cell(row=1, column=gaizao_start+6, value='积压台数')
        cell.font = hdr_font; cell.fill = hdr_fill; cell.alignment = center; cell.border = thin_border
        ws.merge_cells(start_row=1, start_column=gaizao_start+6, end_row=2, end_column=gaizao_start+6)
        cell = ws.cell(row=1, column=gaizao_start+7, value='负责人')
        cell.font = hdr_font; cell.fill = hdr_fill; cell.alignment = center; cell.border = thin_border
        ws.merge_cells(start_row=1, start_column=gaizao_start+7, end_row=2, end_column=gaizao_start+7)

    # ── Row 2: Sub-headers ──
    for c in [1, 2, 3]:
        cell = ws.cell(row=2, column=c)
        cell.font = hdr_font; cell.fill = hdr_fill; cell.border = thin_border
    for i in range(7):
        c = 4 + i * 3
        for j, label in enumerate(['指标', '实际完成', '完成全年比']):
            cell = ws.cell(row=2, column=c+j, value=label)
            cell.font = hdr_font; cell.fill = hdr_fill; cell.alignment = center; cell.border = thin_border
    if not hide_extra:
        gaizao_subs = ['签单台数','签单额','排产台数','排产额','发货台数','发货额']
        for j, label in enumerate(gaizao_subs):
            cell = ws.cell(row=2, column=gaizao_start+j, value=label)
            cell.font = hdr_font; cell.fill = hdr_fill; cell.alignment = center; cell.border = thin_border

    # Freeze header rows
    ws.freeze_panes = 'A3'

    # ── Data rows ──
    excel_row = 3  # data starts at row 3 (rows 1-2 are headers)

    for row in rows:
        typ = row['type']
        region = row.get('region', '')
        module = row.get('module', '')
        is_merged = typ in ('subtotal', 'grand_total')

        # Columns 1-3: merge for subtotal/grand_total
        if is_merged:
            cell = ws.cell(row=excel_row, column=1, value=module)
            cell.font = bold_font; cell.alignment = center; cell.border = thin_border
            ws.merge_cells(start_row=excel_row, start_column=1, end_row=excel_row, end_column=3)
            # Fill merged cells
            for c in range(1, 4):
                ws.cell(row=excel_row, column=c).border = thin_border
        else:
            ws.cell(row=excel_row, column=1, value=row.get('seq', ''))
            ws.cell(row=excel_row, column=2, value=row.get('category', ''))

        if not is_merged:
            ws.cell(row=excel_row, column=3, value=module)

        # Metric values — 全部使用硬编码值（数据源已预计算所有合计/比率）
        for i, mk in enumerate(metric_keys):
            col = 4 + i * 3
            tgt = row.get(mk + '_target')
            act = row.get(mk + '_actual')
            rat = row.get(mk + '_ratio')

            if tgt is not None:
                ws.cell(row=excel_row, column=col, value=tgt).number_format = int_fmt
            if act is not None:
                ws.cell(row=excel_row, column=col+1, value=act).number_format = int_fmt
            if rat is not None:
                ws.cell(row=excel_row, column=col+2, value=rat).number_format = pct_fmt

        # Gaizao columns + backlog + person (only if not hiding extra)
        col = gaizao_start
        if not hide_extra:
            for gk in ['gaizao_sign_units','gaizao_sign_amount','gaizao_schedule_units',
                        'gaizao_schedule_amount','gaizao_ship_units','gaizao_ship_amount']:
                ws.cell(row=excel_row, column=col, value=row.get(gk, 0) or 0)
                col += 1
            # Backlog
            c = ws.cell(row=excel_row, column=col, value=row.get('backlog_units', 0))
            c.number_format = int_fmt; col += 1
            # Person
            ws.cell(row=excel_row, column=col, value=row.get('person', ''))
        else:
            col = gaizao_start  # no extra columns

        # Style all cells in this row
        last_col = col
        for c in range(1, last_col + 1):
            cell = ws.cell(row=excel_row, column=c)
            cell.font = bold_font if is_merged else data_font
            cell.border = thin_border
            cell.alignment = center
            if typ == 'subtotal':
                cell.fill = subtotal_fill
            elif typ == 'grand_total':
                cell.fill = grand_fill

        excel_row += 1

    # Column widths
    ws.column_dimensions['A'].width = 6
    ws.column_dimensions['B'].width = 5
    ws.column_dimensions['C'].width = 14
    for i in range(7):
        c_base = 4 + i * 3
        ws.column_dimensions[get_column_letter(c_base)].width = 11
        ws.column_dimensions[get_column_letter(c_base+1)].width = 11
        ws.column_dimensions[get_column_letter(c_base+2)].width = 9

    ws.row_dimensions[1].height = 22
    ws.row_dimensions[2].height = 18

    tmpdir = os.path.join(os.path.dirname(__file__), '..', '..', 'uploads')
    os.makedirs(tmpdir, exist_ok=True)
    filepath = os.path.join(tmpdir, 'annual_completion_export.xlsx')
    wb.save(filepath)
    return filepath
