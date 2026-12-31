"""
Excel解析处理器 — 合同完成情况表

每个 handler 函数签名: handler(file_path: str) -> dict
返回: {"success": True/False, "message": "...", "rows": 0}
"""
import os
import re
from datetime import datetime, date
import xlrd
import openpyxl
from models import db
from dashboards.contract_completion.models import (
    LedgerContract, CountryMapping, PaymentCollection, ScheduleTracking
)
from dashboards.contract_completion import master_data as md
from dashboards.contract_completion.mapping_files import (
    load_person_module_map_from_file,
    select_mapping_file,
    split_person_names,
)


# ── 工具函数 ──────────────────────────────────────────────

def _safe_str(v):
    if v is None:
        return ''
    return str(v).strip()


def _safe_float(v):
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if s in ('', '-', '#DIV/0!', '#N/A', '#REF!', '#VALUE!'):
        return 0.0
    try:
        return float(s.replace(',', ''))
    except ValueError:
        return 0.0


def _safe_int(v):
    val = _safe_float(v)
    return int(round(val))


def _safe_date_xlrd(book, value):
    """xlrd 日期转换"""
    if value is None:
        return None
    if isinstance(value, float) and value > 0:
        try:
            dt = xlrd.xldate_as_datetime(value, book.datemode)
            return dt.date()
        except Exception:
            pass
    s = str(value).strip()
    if not s or s == '-':
        return None
    for fmt in ['%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d', '%m/%d/%Y', '%d/%m/%Y']:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _safe_date_openpyxl(value):
    """openpyxl 日期转换"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s or s == '-':
        return None
    for fmt in ['%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d', '%m/%d/%Y', '%d/%m/%Y']:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


# ── Handler 1: 台账合同 ───────────────────────────────────

def parse_ledger_contracts(file_path: str) -> dict:
    """解析国贸合同标的台账.xlsx → cc_ledger_contract（全量替换）
    只导入2025年及之后的合同（用于当年统计+去年同期对比）
    """
    try:
        # read_only=True 流式读取：该台账约 8 万行 × 91 列，全量载入内存峰值约 3GB，
        # 内存不足时进程会被 OOM 杀掉（前端表现为 fail to post /api/upload/contract_ledger 0）
        # 注意：此文件 XML 维度标记有误(A1:A1)，read_only 下必须 reset_dimensions() 才能读到全部行
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        ws = wb.active
        ws.reset_dimensions()

        # 读取表头 → 1-indexed 列号映射
        header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True))
        header_map = {}
        for c, v in enumerate(header_row, start=1):
            v = _safe_str(v)
            if v:
                header_map[v] = c  # 1-indexed column number
        ncols = len(header_row)

        # 多表头名查找辅助（支持不同版本台账的列名差异）
        def _h(*names):
            """在 header_map 中按优先级查找列号"""
            for n in names:
                col = header_map.get(n)
                if col is not None:
                    return col
            return None

        # 关键列索引
        col_contract_no = _h('合同编号', '合同号')
        col_sign_date = header_map.get('签订日期')
        col_schedule_date = header_map.get('排产日期')
        col_schedule_finish_date = header_map.get('排产完工日期')
        col_delivery_date = _h('组A日期', '实际发货日期', '实际发运日期')
        col_whole_ship_date = _h('整梯发货日期')
        col_price_term = _h('价格条款')
        # 业务明确按台账 AA 列取价格条款；表头缺失时按第 27 列（AA）兜底。
        if col_price_term is None and len(header_row) >= 27:
            col_price_term = 27
        col_payment_ratio = _h(
            '已回款比例（原币）', '已回款比例(原币)', '回款比例（原币）', '回款比例(原币)',
        )
        # 业务明确按台账 BN 列取回款比例；当前 91 列模板的 BN 列是「已回款比例（原币）」。
        if col_payment_ratio is None and len(header_row) >= 66:
            col_payment_ratio = 66

        # 所有需要读取的列 → (Excel列号, 模型字段, 类型)
        # 支持两种表头命名（不同版本台账可能不同）
        col_field_map = [
            (_h('合同编号', '合同号'),            'contract_no',           'str'),
            (_h('标的编号', '梯号'),               'ladder_no',             'str'),
            (header_map.get('项目名称'),            'project_name',          'str'),
            (header_map.get('币种'),                'currency',              'str'),
            (header_map.get('合同额（原币）'),      'contract_amount_orig',   'float'),
            (header_map.get('台数'),                'unit_count',            'int'),
            (header_map.get('汇率'),                'exchange_rate',         'float'),
            (header_map.get('合同额（人民币）'),    'contract_amount_rmb',   'float'),
            (col_price_term,                         'price_term',            'str'),
            (col_payment_ratio,                      'payment_ratio',         'float'),
            (header_map.get('梯种'),                'elevator_type',         'str'),
            (_h('梯型', '类型'),                    'elevator_class',        'str'),
            (header_map.get('产品型号'),            'product_type',          'str'),
            (header_map.get('载重'),                'capacity',              'float'),
            (header_map.get('速度'),                'speed',                 'float'),
            (header_map.get('代理商'),              'agent',                 'str'),
            (header_map.get('产品状态'),            'product_status',        'str'),
            (header_map.get('业务员'),              'salesperson',           'str'),
            (header_map.get('国家'),                'country',               'str'),
            (_h('大区域', '大区'),                   'business_region',       'str'),
            (header_map.get('小区域'),              'sub_region',            'str'),
        ]
        # 日期列
        date_cols = [
            ('sign_date',      header_map.get('签订日期')),
            ('schedule_date',  header_map.get('排产日期')),
            ('schedule_finish_date', header_map.get('排产完工日期')),
            ('delivery_date',  _h('组A日期', '实际发货日期', '实际发运日期')),
        ]
        # 层站门
        floor_cols = [(header_map.get(h), h) for h in ['层数', '站数', '门数']]

        # 快速清空旧数据（只删台账来源，保留报表a/b）
        from sqlalchemy import delete as sa_delete
        db.session.execute(sa_delete(LedgerContract).where(LedgerContract.source == 'ledger'))
        db.session.commit()

        CUTOFF_DATE = date(2013, 1, 1)
        batch = []
        total = 0
        skipped_old = 0

        # iter_rows(values_only=True) 返回 tuple，避免逐个 Cell 对象创建
        # read_only 下短行按最后一个非空单元格截断，补 None 保证列索引安全
        for raw_row in ws.iter_rows(min_row=2, max_col=ncols, values_only=True):
            row = raw_row if len(raw_row) >= ncols else tuple(raw_row) + (None,) * (ncols - len(raw_row))
            # 快速日期预检
            sd = _safe_date_openpyxl(row[col_sign_date - 1]) if col_sign_date else None
            scd = _safe_date_openpyxl(row[col_schedule_date - 1]) if col_schedule_date else None
            sfd = _safe_date_openpyxl(row[col_schedule_finish_date - 1]) if col_schedule_finish_date else None
            dd = _safe_date_openpyxl(row[col_delivery_date - 1]) if col_delivery_date else None
            wd = _safe_date_openpyxl(row[col_whole_ship_date - 1]) if col_whole_ship_date else None

            # 三个日期都 < 2025 则跳过
            if not ((sd and sd >= CUTOFF_DATE) or (scd and scd >= CUTOFF_DATE) or (dd and dd >= CUTOFF_DATE)):
                skipped_old += 1
                continue

            # 合同号
            cn = _safe_str(row[col_contract_no - 1]) if col_contract_no else ''
            if not cn:
                continue

            row_data = {'source': 'ledger', 'sign_date': sd, 'schedule_date': scd, 'delivery_date': dd,
                        'whole_ship_date': wd, 'schedule_finish_date': sfd}

            for col_idx, field_name, ftype in col_field_map:
                if col_idx is None:
                    continue
                val = row[col_idx - 1]
                if ftype == 'int':
                    row_data[field_name] = _safe_int(val)
                elif ftype == 'float':
                    row_data[field_name] = _safe_float(val)
                else:
                    row_data[field_name] = _safe_str(val)

            # 层站门
            floor_parts = []
            for ci, _ in floor_cols:
                if ci:
                    fv = _safe_str(row[ci - 1])
                    if fv and fv != '0':
                        floor_parts.append(fv)
            if floor_parts:
                row_data['floors'] = '/'.join(floor_parts)

            batch.append(LedgerContract(**row_data))

            if len(batch) >= 2000:
                db.session.bulk_save_objects(batch)
                db.session.commit()
                total += len(batch)
                batch = []

        if batch:
            db.session.bulk_save_objects(batch)
            db.session.commit()
            total += len(batch)

        wb.close()
        msg = f"台账导入 {total} 条 (跳过 {skipped_old} 条2025年前旧合同)"
        return {"success": True, "message": msg, "rows": total}

    except Exception as e:
        db.session.rollback()
        return {"success": False, "message": f"台账解析失败: {str(e)}", "rows": 0}


# ── Handler 2: 国家映射表 ─────────────────────────────────

def _is_invalid(v):
    """判断单元格值是否为无效映射（#N/A / 0 / None / 空）"""
    if v is None:
        return True
    if v == 0:
        return True
    s = str(v).strip()
    return s in ('#N/A', '')


def parse_country_mapping(file_path: str) -> dict:
    """导入国家-市场-业务员表，刷新模块主数据并迁移历史数据。"""
    from dashboards.contract_completion import mapping_import
    return mapping_import.parse_country_mapping(file_path)


# ── Handler 3: 回款明细 ───────────────────────────────────

def parse_payment_collections(file_path: str) -> dict:
    """解析 gm_ht_hthkmx.xls → cc_payment_collection（全量替换）"""
    try:
        wb = xlrd.open_workbook(file_path)
        ws = wb.sheet_by_index(0)

        # 列位置映射（基于实际文件结构，0-indexed）
        # col0=合同编号, col1=梯号, col2=项目名称, col3=签订日期
        # col4=合同类型, col5=产品状态, col6=大区, col7=小区域
        # col8=节点类型, col9=付款方式, col10=回款额(原币), col11=型号
        # col12=代理商, col13=回款额(人民币), col14=回款日期, col15=币种, col16=备注

        from sqlalchemy import delete as sa_delete
        db.session.execute(sa_delete(PaymentCollection))
        db.session.commit()

        batch = []
        total = 0
        skipped_agent = 0
        skipped_node_type = 0
        for r in range(1, ws.nrows):  # 跳过第0行（标题行）
            contract_no = _safe_str(ws.cell_value(r, 0))
            if not contract_no:
                # 可能是表头行（"合同编号"）
                if '合同' in str(ws.cell_value(r, 0)):
                    continue
                continue

            # 过滤1：合同编号以DHN或YBN开头的跳过
            if contract_no.startswith('DHN') or contract_no.startswith('YBN'):
                continue

            # 过滤2：代理商为"新加坡分公司(关联方)"的行不参与匹配
            agent = _safe_str(ws.cell_value(r, 12))
            if agent == '新加坡分公司(关联方)':
                skipped_agent += 1
                continue

            # 过滤3：款项类型(I列)为"低佣金"或"手续费"的跳过
            node_type = _safe_str(ws.cell_value(r, 8))
            if node_type in ('抵佣金', '手续费'):
                skipped_node_type += 1
                continue

            pc = PaymentCollection(
                contract_no=contract_no,
                ladder_no=_safe_str(ws.cell_value(r, 1)),
                project_name=_safe_str(ws.cell_value(r, 2)),
                sign_date=_safe_date_xlrd(wb, ws.cell_value(r, 3)),
                contract_type=_safe_str(ws.cell_value(r, 4)),
                product_status=_safe_str(ws.cell_value(r, 5)),
                region=_safe_str(ws.cell_value(r, 6)),
                sub_region=_safe_str(ws.cell_value(r, 7)),
                node_type=_safe_str(ws.cell_value(r, 8)),
                payment_method=_safe_str(ws.cell_value(r, 9)),
                payment_amount_orig=_safe_float(ws.cell_value(r, 10)),
                product_model=_safe_str(ws.cell_value(r, 11)),
                agent_name=_safe_str(ws.cell_value(r, 12)),
                payment_amount_rmb=_safe_float(ws.cell_value(r, 13)),
                payment_date=_safe_date_xlrd(wb, ws.cell_value(r, 14)),
                currency=_safe_str(ws.cell_value(r, 15)),
                remark=_safe_str(ws.cell_value(r, 16)),
            )
            batch.append(pc)

            if len(batch) >= 500:
                db.session.bulk_save_objects(batch)
                db.session.commit()
                total += len(batch)
                batch = []

        if batch:
            db.session.bulk_save_objects(batch)
            db.session.commit()
            total += len(batch)

        wb.release_resources()
        msg = f"回款导入 {total} 条记录"
        parts = []
        if skipped_agent:
            parts.append(f"新加坡关联方 {skipped_agent} 条")
        if skipped_node_type:
            parts.append(f"低佣金/手续费 {skipped_node_type} 条")
        if parts:
            msg += "（跳过：" + "，".join(parts) + "）"
        return {"success": True, "message": msg, "rows": total}

    except Exception as e:
        db.session.rollback()
        # 尝试用 openpyxl 回退
        try:
            return _parse_payment_openpyxl(file_path)
        except Exception as e2:
            return {"success": False, "message": f"回款解析失败: {str(e)}", "rows": 0}


def _parse_payment_openpyxl(file_path: str) -> dict:
    """回退：尝试以 .xlsx 格式解析回款文件"""
    wb = openpyxl.load_workbook(file_path, data_only=True)
    ws = wb.active

    from sqlalchemy import delete as sa_delete
    db.session.execute(sa_delete(PaymentCollection))
    db.session.commit()

    batch = []
    total = 0
    skipped_agent = 0
    skipped_node_type = 0
    for r in range(2, ws.max_row + 1):
        contract_no = _safe_str(ws.cell(row=r, column=1).value)
        if not contract_no:
            continue

        # 过滤1：合同编号以DHN或YBN开头的跳过
        if contract_no.startswith('DHN') or contract_no.startswith('YBN'):
            continue

        # 过滤2：代理商为"新加坡分公司(关联方)"的行不参与匹配
        agent = _safe_str(ws.cell(row=r, column=13).value)
        if agent == '新加坡分公司(关联方)':
            skipped_agent += 1
            continue

        # 过滤3：款项类型(I列=column9)为"低佣金"或"手续费"的跳过
        node_type = _safe_str(ws.cell(row=r, column=9).value)
        if node_type in ('低佣金', '手续费'):
            skipped_node_type += 1
            continue

        pc = PaymentCollection(
            contract_no=contract_no,
            ladder_no=_safe_str(ws.cell(row=r, column=2).value),
            project_name=_safe_str(ws.cell(row=r, column=3).value),
            sign_date=_safe_date_openpyxl(ws.cell(row=r, column=4).value),
            contract_type=_safe_str(ws.cell(row=r, column=5).value),
            product_status=_safe_str(ws.cell(row=r, column=6).value),
            region=_safe_str(ws.cell(row=r, column=7).value),
            sub_region=_safe_str(ws.cell(row=r, column=8).value),
            node_type=_safe_str(ws.cell(row=r, column=9).value),
            payment_method=_safe_str(ws.cell(row=r, column=10).value),
            payment_amount_orig=_safe_float(ws.cell(row=r, column=11).value),
            product_model=_safe_str(ws.cell(row=r, column=12).value),
            agent_name=_safe_str(ws.cell(row=r, column=13).value),
            payment_amount_rmb=_safe_float(ws.cell(row=r, column=14).value),
            payment_date=_safe_date_openpyxl(ws.cell(row=r, column=15).value),
            currency=_safe_str(ws.cell(row=r, column=16).value),
            remark=_safe_str(ws.cell(row=r, column=17).value),
        )
        batch.append(pc)
        if len(batch) >= 500:
            db.session.bulk_save_objects(batch)
            db.session.commit()
            total += len(batch)
            batch = []

    if batch:
        db.session.bulk_save_objects(batch)
        db.session.commit()
        total += len(batch)

    wb.close()
    msg = f"回款导入 {total} 条记录 (xlsx)"
    parts = []
    if skipped_agent:
        parts.append(f"新加坡关联方 {skipped_agent} 条")
    if skipped_node_type:
        parts.append(f"低佣金/手续费 {skipped_node_type} 条")
    if parts:
        msg += "（跳过：" + "，".join(parts) + "）"
    return {"success": True, "message": msg, "rows": total}


# ── Handler 4: 报表a（配件签单+排产） ──────────────

def _normalize_accessory(name):
    """配件模块名归一化：兼容旧名、别名并映射到当前活跃模块。"""
    raw = _safe_str(name)
    if not raw:
        return ''
    accessories = md.get_accessory_modules()
    resolved = md.resolve_active_module_name(raw, active_names=accessories)
    return resolved or md.resolve_active_module_name(raw) or raw


def _build_module_region_map():
    """模块 -> 大区（动态主数据）。"""
    return md.get_module_region_map()


def _is_trade_skip_module(module_name):
    """商贸/配件/改造模块（个人业绩跳过），支持改名和历史别名。"""
    raw = _safe_str(module_name)
    if not raw:
        return False
    resolved = md.resolve_active_module_name(raw) or raw
    return md.is_trade_like_module(resolved) or md.is_trade_like_module(raw)


def _person_dirs():
    """业务员表所在目录：上传目录与 数据源/（未上传新表时可直接用源表）"""
    here = os.path.abspath(os.path.dirname(__file__))                  # backend/dashboards/contract_completion
    root = os.path.dirname(os.path.dirname(os.path.dirname(here)))     # 项目根
    return (
        os.path.join(root, 'backend', 'uploads', 'contract_completion', 'contract_mapping'),
        os.path.join(root, '数据源'),
    )


def _latest_person_file():
    """当前版本的「国家-市场-业务员」表路径；找不到返回 None"""
    paths = []
    for directory in _person_dirs():
        if not os.path.isdir(directory):
            continue
        for name in os.listdir(directory):
            if not name.startswith('国家-市场-业务员'):
                continue
            if not name.lower().endswith(('.xlsx', '.xls')):
                continue
            path = os.path.join(directory, name)
            try:
                os.path.getmtime(path)
            except OSError:
                continue
            paths.append(path)
    return select_mapping_file(paths)


def _load_person_module_map():
    """加载人名 -> 模块映射，统一读取上传表中的「所有人员对模块」sheet。"""
    path = _latest_person_file()
    if not path:
        raise ValueError('未找到「国家-市场-业务员」表，请先上传')
    return load_person_module_map_from_file(path)


def _resolve_personal_target(person2mod, mod2region, person_name):
    """根据报表订单备注人名，返回 (module, region)；商贸/配件/改造/无法判定时返回 (None, None)"""
    for name in split_person_names(person_name):
        target_mod = md.resolve_active_module_name(person2mod.get(name, '')) or ''
        if not target_mod or _is_trade_skip_module(target_mod):
            continue
        region = mod2region.get(target_mod)
        if region:
            return target_mod, region
    return None, None


def parse_report_a(file_path: str) -> dict:
    """解析报表a.xls → 提取配件模块（配件-1/2/3/4）的签单额、排产额 → 写入ledger表"""
    try:
        wb = xlrd.open_workbook(file_path)
        ws = wb.sheet_by_index(0)

        # 列映射（0-indexed）:
        # G(col6): 合同额（人民币）
        # K(col10): 签订日期
        # P(col15): 排产日期
        # BC(col54): 模块

        # 个人业绩归属：加载 姓名->模块 与 模块->大区 映射
        person2mod = _load_person_module_map()
        mod2region = _build_module_region_map()
        accessory_modules = set(md.get_accessory_modules())

        trade_rows = []
        for r in range(1, ws.nrows):
            module_name = _normalize_accessory(_safe_str(ws.cell_value(r, 54)))
            if module_name not in accessory_modules:
                continue

            sign_date = _safe_date_xlrd(wb, ws.cell_value(r, 10))
            prod_date = _safe_date_xlrd(wb, ws.cell_value(r, 15))
            amount_rmb = _safe_float(ws.cell_value(r, 6))  # 合同额（人民币），单位：元

            project_name = _safe_str(ws.cell_value(r, 2)) if ws.ncols > 2 else ''
            contract_no = _safe_str(ws.cell_value(r, 0))

            # 个人业绩归属：col56 订单备注（人名）→ 目标模块/大区
            person_name = _safe_str(ws.cell_value(r, 56))
            personal_module, personal_region = _resolve_personal_target(
                person2mod, mod2region, person_name)

            trade_rows.append({
                'contract_no': contract_no or f'REPORT_A_{r}',
                'project_name': project_name,
                'module_name': module_name,
                'sign_date': sign_date,
                'schedule_date': prod_date,
                'contract_amount_rmb': amount_rmb,
                'personal_module': personal_module,
                'personal_region': personal_region,
            })

        # 删除之前的报表a来源数据
        from sqlalchemy import delete as sa_delete
        db.session.execute(sa_delete(LedgerContract).where(LedgerContract.source == 'report_a'))

        # 写入ledger表（保留2025+，不做年份过滤，查询时按年筛选）
        total = 0
        batch = []
        for tr in trade_rows:
            # 签单行
            if tr['sign_date'] and tr['sign_date'] >= date(2025, 1, 1):
                lc = LedgerContract(
                    source='report_a',
                    contract_no=tr['contract_no'],
                    project_name=tr['project_name'],
                    mapped_module=tr['module_name'],
                    mapped_region=md.get_module_region(tr['module_name']),
                    product_status='',
                    sign_date=tr['sign_date'],
                    contract_amount_rmb=tr['contract_amount_rmb'],
                    unit_count=0,
                    personal_module=tr['personal_module'],
                    personal_region=tr['personal_region'],
                )
                batch.append(lc)
                total += 1

            # 排产行
            if tr['schedule_date'] and tr['schedule_date'] >= date(2025, 1, 1):
                lc = LedgerContract(
                    source='report_a',
                    contract_no=tr['contract_no'],
                    project_name=tr['project_name'],
                    mapped_module=tr['module_name'],
                    mapped_region=md.get_module_region(tr['module_name']),
                    product_status='',
                    schedule_date=tr['schedule_date'],
                    contract_amount_rmb=tr['contract_amount_rmb'],
                    unit_count=0,
                    personal_module=tr['personal_module'],
                    personal_region=tr['personal_region'],
                )
                batch.append(lc)
                total += 1

            if len(batch) >= 500:
                db.session.bulk_save_objects(batch)
                db.session.flush()
                batch = []

        if batch:
            db.session.bulk_save_objects(batch)

        db.session.commit()
        wb.release_resources()
        return {"success": True, "message": f"报表a导入 {total} 条配件记录", "rows": total}

    except Exception as e:
        db.session.rollback()
        return {"success": False, "message": f"报表a解析失败: {str(e)}", "rows": 0}


# ── Handler 5: 报表b（配件发货） ──────────────

def parse_report_b(file_path: str) -> dict:
    """解析报表b.xls → 提取配件模块（配件-1/2/3/4）的发货额 → 写入ledger表"""
    try:
        wb = xlrd.open_workbook(file_path)
        ws = wb.sheet_by_index(0)

        # 列映射（0-indexed）:
        # G(col6): 实际发运时间
        # M(col12): 总金额（人民币）
        # P(col15): 模块
        # Q(col16): 订单备注（人名）

        # 个人业绩归属：加载 姓名->模块 与 模块->大区 映射
        person2mod = _load_person_module_map()
        mod2region = _build_module_region_map()

        accessory_modules = set(md.get_accessory_modules())
        trade_rows = []
        for r in range(1, ws.nrows):
            module_name = _normalize_accessory(_safe_str(ws.cell_value(r, 15)))
            if module_name not in accessory_modules:
                continue

            ship_date = _safe_date_xlrd(wb, ws.cell_value(r, 6))
            amount_rmb = _safe_float(ws.cell_value(r, 12))  # 总金额（人民币），单位：元

            project_name = _safe_str(ws.cell_value(r, 2)) if ws.ncols > 2 else ''
            contract_no = _safe_str(ws.cell_value(r, 0))

            # 个人业绩归属：col16 订单备注（人名）→ 目标模块/大区
            person_name = _safe_str(ws.cell_value(r, 16)) if ws.ncols > 16 else ''
            personal_module, personal_region = _resolve_personal_target(
                person2mod, mod2region, person_name)

            trade_rows.append({
                'contract_no': contract_no or f'REPORT_B_{r}',
                'project_name': project_name,
                'module_name': module_name,
                'delivery_date': ship_date,
                'contract_amount_rmb': amount_rmb,
                'personal_module': personal_module,
                'personal_region': personal_region,
            })

        # 删除之前的报表b来源数据
        from sqlalchemy import delete as sa_delete
        db.session.execute(sa_delete(LedgerContract).where(LedgerContract.source == 'report_b'))

        total = 0
        batch = []
        for tr in trade_rows:
            if tr['delivery_date'] and tr['delivery_date'] >= date(2025, 1, 1):
                lc = LedgerContract(
                    source='report_b',
                    contract_no=tr['contract_no'],
                    project_name=tr['project_name'],
                    mapped_module=tr['module_name'],
                    mapped_region=md.get_module_region(tr['module_name']),
                    product_status='',
                    delivery_date=tr['delivery_date'],
                    contract_amount_rmb=tr['contract_amount_rmb'],
                    unit_count=0,
                    personal_module=tr['personal_module'],
                    personal_region=tr['personal_region'],
                )
                batch.append(lc)
                total += 1

            if len(batch) >= 500:
                db.session.bulk_save_objects(batch)
                db.session.flush()
                batch = []

        if batch:
            db.session.bulk_save_objects(batch)

        db.session.commit()
        wb.release_resources()
        return {"success": True, "message": f"报表b导入 {total} 条配件发货记录", "rows": total}

    except Exception as e:
        db.session.rollback()
        return {"success": False, "message": f"报表b解析失败: {str(e)}", "rows": 0}


# ── Handler 6: 海外差值 ─────────────────────────────────

def parse_overseas_diff(file_path: str) -> dict:
    """解析海外差值.xlsx → cc_overseas_diff（按年份全量替换）

    Excel 结构（Sheet1），支持多年份：
      Row 1: [空, 空, 模块1, 模块2, ..., 总]
      后续按年分块，每块4行：
        [2026.7, 签订, val1, val2, ..., total]
        [空,    排产, val1, val2, ..., total]
        [空,    发货, val1, val2, ..., total]
        [空,    回款, val1, val2, ..., total]
        [2025.7, 签订, val1, val2, ..., total]
        ...

    年份从 Col A 提取（如 "2026.7" → 2026），Col B 标识指标类型。
    指标 → 模型字段: 签订→sign_diff, 排产→schedule_diff, 发货→ship_diff, 回款→payment_diff
    单位：万元（Excel值直接使用）。跳过"总"列。
    """
    from dashboards.contract_completion.models import OverseasDiff
    import re

    try:
        wb = openpyxl.load_workbook(file_path, data_only=True)
        ws = wb.active  # Sheet1

        # ── Row 1: 模块名列表（Col C 起，跳过"总"） ──
        modules = []
        for c in range(3, ws.max_column + 1):
            v = _safe_str(ws.cell(row=1, column=c).value)
            if v and v != '总':
                modules.append((c, md.resolve_active_module_name(v) or v))

        if not modules:
            wb.close()
            return {"success": False, "message": "未找到模块列（Row1, Col C+）", "rows": 0}

        # 指标标识映射（Col B）
        metric_label_map = {
            '签订': 'sign_diff',
            '排产': 'schedule_diff',
            '发货': 'ship_diff',
            '回款': 'payment_diff',
        }

        # ── 按年分块扫描 ──
        # data_by_year: {2026: {module_name: {sign_diff, schedule_diff, ship_diff, payment_diff}}}
        data_by_year = {}
        current_year = None

        for r in range(2, ws.max_row + 1):
            # 检测 Col A 是否为年份标记（如 "2026.7"）
            raw_a = ws.cell(row=r, column=1).value
            if raw_a is not None and str(raw_a).strip():
                # 提取年份数字
                year_match = re.search(r'(\d{4})', str(raw_a))
                if year_match:
                    current_year = int(year_match.group(1))
                    if current_year not in data_by_year:
                        data_by_year[current_year] = {
                            m[1]: {'sign_diff': None, 'schedule_diff': None,
                                   'ship_diff': None, 'payment_diff': None}
                            for m in modules
                        }

            if current_year is None:
                continue

            # 读取 Col B 确认指标类型
            label = _safe_str(ws.cell(row=r, column=2).value)
            field = metric_label_map.get(label)
            if not field:
                continue

            # 读取各模块的值
            for col, module_name in modules:
                val = ws.cell(row=r, column=col).value
                if val is not None and str(val).strip() not in ('', '-'):
                    try:
                        number = round(float(val), 4)
                        old = data_by_year[current_year][module_name][field]
                        data_by_year[current_year][module_name][field] = (
                            number if old is None else round(old + number, 4)
                        )
                    except (ValueError, TypeError):
                        pass

        wb.close()

        # ── 按年份全量替换并写入 ──
        total = 0
        messages = []
        for year, module_data in sorted(data_by_year.items()):
            # 删除该年份旧数据
            from sqlalchemy import delete as sa_delete
            db.session.execute(sa_delete(OverseasDiff).where(OverseasDiff.data_year == year))

            year_total = 0
            for module_name, fields in module_data.items():
                # 如果所有指标都为空则跳过
                if all(v is None for v in fields.values()):
                    continue
                od = OverseasDiff(
                    data_year=year,
                    module_name=module_name,
                    sign_diff=fields['sign_diff'],
                    schedule_diff=fields['schedule_diff'],
                    ship_diff=fields['ship_diff'],
                    payment_diff=fields['payment_diff'],
                )
                db.session.add(od)
                year_total += 1

            total += year_total
            messages.append(f"{year}年{year_total}条")

        db.session.commit()
        return {
            "success": True,
            "message": f"海外差值导入 {total} 条（{', '.join(messages)}）",
            "rows": total,
        }

    except Exception as e:
        db.session.rollback()
        return {"success": False, "message": f"海外差值解析失败: {str(e)}", "rows": 0}


# ── Handler 7: 商贸模块汇总数据 ─────────────────────────

def _parse_trade_data_impl(file_path: str, data_year: int) -> dict:
    """解析商贸数据.xlsx → cc_trade_module_data（全量替换指定年份）

    Excel结构（Sheet1）:
      A=模块, B=签订额(万元), C=回款额(万元), D=排产额(万元), E=发货额(万元)
    """
    from dashboards.contract_completion.models import TradeModuleData

    try:
        wb = openpyxl.load_workbook(file_path, data_only=True)
        ws = wb.active  # Sheet1

        # 读取表头（行1）定位列
        col_map = {}
        for c in range(1, ws.max_column + 1):
            v = _safe_str(ws.cell(row=1, column=c).value)
            if '模块' in v:
                col_map['module'] = c
            elif '签订' in v:
                col_map['sign'] = c
            elif '回款' in v:
                col_map['payment'] = c
            elif '排产' in v:
                col_map['schedule'] = c
            elif '发货' in v:
                col_map['ship'] = c

        # 先扫描 Excel 收集模块名，避免误删其他来源的同年数据（如配件回款）
        module_names_in_file = set()
        raw_module_names_in_file = set()
        for r in range(2, ws.max_row + 1):
            raw_mn = _safe_str(ws.cell(row=r, column=col_map.get('module', 1)).value)
            if not raw_mn:
                continue
            mn = md.resolve_active_module_name(raw_mn) or raw_mn
            if md.is_trade_like_module(mn) or md.is_trade_like_module(raw_mn):
                module_names_in_file.add(mn)
                raw_module_names_in_file.add(raw_mn)

        # 只删除本文件涉及的模块（不影响配件回款等其他来源）
        from sqlalchemy import delete as sa_delete
        for mn in (module_names_in_file | raw_module_names_in_file):
            db.session.execute(
                sa_delete(TradeModuleData).where(
                    TradeModuleData.data_year == data_year,
                    TradeModuleData.module_name == mn
                )
            )
        # 不 commit — 与后续插入在同一事务中

        total = 0
        for r in range(2, ws.max_row + 1):
            raw_module_name = _safe_str(ws.cell(row=r, column=col_map.get('module', 1)).value)
            if not raw_module_name:
                continue
            module_name = md.resolve_active_module_name(raw_module_name) or raw_module_name
            # 处理商贸/配件模块
            if not (md.is_trade_like_module(module_name) or md.is_trade_like_module(raw_module_name)):
                continue

            def _get(col_key):
                c = col_map.get(col_key)
                return _safe_float(ws.cell(row=r, column=c).value) if c else 0.0

            # Excel值(万元) × 10000 → 元（与台账数据单位一致）
            td = TradeModuleData(
                data_year=data_year,
                module_name=module_name,
                sign_amount=_get('sign') * 10000,
                payment_amount=_get('payment') * 10000,
                schedule_amount=_get('schedule') * 10000,
                ship_amount=_get('ship') * 10000,
            )
            db.session.add(td)
            total += 1

        db.session.commit()
        wb.close()
        return {"success": True, "message": f"商贸数据导入 {total} 条（{data_year}年）", "rows": total}

    except Exception as e:
        db.session.rollback()
        return {"success": False, "message": f"商贸数据解析失败: {str(e)}", "rows": 0}


def parse_trade_data(file_path: str) -> dict:
    """解析商贸数据.xlsx → 2026年"""
    return _parse_trade_data_impl(file_path, 2026)


def parse_trade_data_2025(file_path: str) -> dict:
    """解析商贸数据.xlsx → 2025年"""
    return _parse_trade_data_impl(file_path, 2025)


def parse_trade_data_2027(file_path: str) -> dict:
    """解析商贸数据.xlsx → 2027年"""
    return _parse_trade_data_impl(file_path, 2027)


def parse_trade_company_summary(file_path: str) -> dict:
    """解析「商贸公司合同统计」的「模块汇总」sheet → cc_trade_company_summary。

    Excel 结构：
      A1: 数据年份（如 2026）
      表头行: 模块 / 签订 / 回款 / 已排产 / 已发货
    模块汇总中的金额单位为万元，入库时转换为元。
    """
    from dashboards.contract_completion.models import TradeCompanySummary
    from sqlalchemy import delete as sa_delete

    wb = None
    wb_formula = None
    try:
        wb = openpyxl.load_workbook(file_path, data_only=True)
        sheet_name = next(
            (name for name in wb.sheetnames if _safe_str(name) == '模块汇总'),
            None,
        )
        if not sheet_name:
            return {"success": False, "message": "未找到「模块汇总」工作表", "rows": 0}

        ws = wb[sheet_name]
        wb_formula = openpyxl.load_workbook(file_path, data_only=False)
        ws_formula = wb_formula[sheet_name]

        year_match = re.search(r'(\d{4})', _safe_str(ws.cell(row=1, column=1).value))
        if not year_match:
            return {"success": False, "message": "「模块汇总」A1 未找到四位年份", "rows": 0}
        data_year = int(year_match.group(1))

        col_map = {}
        header_row = None
        for r in range(1, min(ws.max_row, 10) + 1):
            row_cols = {}
            for c in range(1, ws.max_column + 1):
                v = _safe_str(ws.cell(row=r, column=c).value)
                if '模块' in v:
                    row_cols.setdefault('module', c)
                elif '签订' in v:
                    row_cols.setdefault('sign', c)
                elif '回款' in v:
                    row_cols.setdefault('payment', c)
                elif '排产' in v:
                    row_cols.setdefault('schedule', c)
                elif '发货' in v:
                    row_cols.setdefault('ship', c)
            if all(k in row_cols for k in ('module', 'sign', 'payment', 'schedule', 'ship')):
                col_map = row_cols
                header_row = r
                break

        required = (
            ('module', '模块'), ('sign', '签订'), ('payment', '回款'),
            ('schedule', '排产'), ('ship', '发货'),
        )
        missing = [label for key, label in required if key not in col_map]
        if missing:
            return {
                "success": False,
                "message": "「模块汇总」缺少列: " + "、".join(missing),
                "rows": 0,
            }

        agg = {}
        skipped = []
        missing_cache = False
        for r in range(header_row + 1, ws.max_row + 1):
            raw_module_name = _safe_str(ws.cell(row=r, column=col_map['module']).value)
            if not raw_module_name:
                continue

            values = {}
            for key in ('sign', 'payment', 'schedule', 'ship'):
                c = col_map[key]
                raw_val = ws.cell(row=r, column=c).value
                formula_val = ws_formula.cell(row=r, column=c).value
                if raw_val is None and isinstance(formula_val, str) and formula_val.startswith('='):
                    missing_cache = True
                    break
                values[key] = _safe_float(raw_val) * 10000
            if missing_cache:
                break

            module_name = md.resolve_active_module_name(raw_module_name) or raw_module_name
            if not md.is_active_module(module_name):
                skipped.append(raw_module_name)
                continue
            if not any(values.values()):
                continue

            cur = agg.setdefault(
                module_name,
                {'sign': 0.0, 'payment': 0.0, 'schedule': 0.0, 'ship': 0.0},
            )
            for key, value in values.items():
                cur[key] += value

        if missing_cache:
            return {
                "success": False,
                "message": "「模块汇总」存在未缓存的公式值，请先用 Excel/WPS 打开并保存后再上传",
                "rows": 0,
            }

        db.session.execute(
            sa_delete(TradeCompanySummary).where(TradeCompanySummary.data_year == data_year)
        )

        for module_name, values in sorted(agg.items()):
            db.session.add(TradeCompanySummary(
                data_year=data_year,
                module_name=module_name,
                sign_amount=values['sign'],
                payment_amount=values['payment'],
                schedule_amount=values['schedule'],
                ship_amount=values['ship'],
            ))

        db.session.commit()
        msg = f"商贸公司合同统计导入 {len(agg)} 条（{data_year}年）"
        if skipped:
            skipped_names = sorted(set(skipped))
            msg += f"，跳过未匹配模块 {len(skipped_names)} 个：{'、'.join(skipped_names[:10])}"
            if len(skipped_names) > 10:
                msg += '等'
        return {"success": True, "message": msg, "rows": len(agg)}

    except Exception as e:
        db.session.rollback()
        return {"success": False, "message": f"商贸公司合同统计解析失败: {str(e)}", "rows": 0}
    finally:
        if wb is not None:
            wb.close()
        if wb_formula is not None:
            wb_formula.close()


# ── Handler 7b: 安装台账模块汇总 ─────────────────────────

_INSTALL_METRICS = tuple(
    (year, key, label)
    for year in (2026, 2027)
    for key, label in (
        ('sign', '签订'),
        ('schedule', '排产'),
        ('ship', '发货'),
        ('payment', '回款'),
    )
)
_INSTALL_METRIC_KEYS = {
    '签订': ('sign',),
    '排产': ('schedule',),
    '发货': ('ship',),
    '回款': ('payment',),
}
_INSTALL_METRIC_LABELS = ('签订', '排产', '发货', '回款')


def _parse_install_module_rows(file_path: str):
    """解析安装台账「模块汇总」：按表头识别 2026/2027 年签排发回款（万元转元）。"""
    wb = openpyxl.load_workbook(file_path, data_only=True)
    wb_formula = None
    try:
        sheet_name = next(
            (name for name in wb.sheetnames if _safe_str(name) == '模块汇总'),
            None,
        )
        if not sheet_name:
            raise ValueError('未找到「模块汇总」工作表')

        ws = wb[sheet_name]
        metric_row = None
        for r in range(1, min(ws.max_row, 10) + 1):
            row_values = [_safe_str(ws.cell(row=r, column=c).value)
                          for c in range(1, ws.max_column + 1)]
            if all(label in row_values for label in _INSTALL_METRIC_LABELS):
                metric_row = r
                break
        if metric_row is None:
            raise ValueError('「模块汇总」未找到签订/排产/发货/回款表头')

        desired = {(year, key) for year, key, _label in _INSTALL_METRICS}
        col_map = {}
        for c in range(1, ws.max_column + 1):
            metric = _safe_str(ws.cell(row=metric_row, column=c).value)
            metric_keys = _INSTALL_METRIC_KEYS.get(metric)
            if not metric_keys:
                continue
            year = None
            for y in range(metric_row - 1, 0, -1):
                match = re.search(r'(?<!\d)(20\d{2})(?!\d)', _safe_str(ws.cell(row=y, column=c).value))
                if match:
                    year = int(match.group(1))
                    break
            if year is None:
                continue
            for key in metric_keys:
                if (year, key) in desired and (year, key) not in col_map:
                    col_map[(year, key)] = c

        missing = [
            f'{year}年{label}'
            for year, key, label in _INSTALL_METRICS
            if (year, key) not in col_map
        ]
        if missing:
            raise ValueError('「模块汇总」未找到列: ' + '、'.join(missing))

        module_col = None
        for r in range(1, metric_row + 1):
            for c in range(1, ws.max_column + 1):
                if _safe_str(ws.cell(row=r, column=c).value) in ('模块', '模块名称'):
                    module_col = c
                    break
            if module_col:
                break
        if module_col is None:
            module_col = 1

        wb_formula = openpyxl.load_workbook(file_path, data_only=False)
        ws_formula = wb_formula[sheet_name]
        years = sorted({year for year, _key, _label in _INSTALL_METRICS})
        agg = {year: {} for year in years}
        skipped = []
        for r in range(metric_row + 1, ws.max_row + 1):
            raw_module_name = _safe_str(ws.cell(row=r, column=module_col).value)
            if not raw_module_name or raw_module_name in ('模块', '模块名称'):
                continue
            if any(part in raw_module_name for part in ('合计', '小计')):
                continue

            values = {}
            for (year, key), c in col_map.items():
                raw_val = ws.cell(row=r, column=c).value
                formula_val = ws_formula.cell(row=r, column=c).value
                if raw_val is None and isinstance(formula_val, str) and formula_val.startswith('='):
                    raise ValueError('「模块汇总」存在未缓存的公式值，请先用 Excel/WPS 打开并保存后再上传')
                values[(year, key)] = _safe_float(raw_val) * 10000

            module_name = md.resolve_active_module_name(raw_module_name) or raw_module_name
            if not md.is_active_module(module_name):
                skipped.append(raw_module_name)
                continue
            for year in years:
                year_values = {
                    'sign': values.get((year, 'sign'), 0.0),
                    'schedule': values.get((year, 'schedule'), 0.0),
                    'ship': values.get((year, 'ship'), 0.0),
                    'payment': values.get((year, 'payment'), 0.0),
                }
                if not any(year_values.values()):
                    continue
                cur = agg[year].setdefault(
                    module_name,
                    {'sign': 0.0, 'schedule': 0.0, 'ship': 0.0, 'payment': 0.0},
                )
                for metric_key, value in year_values.items():
                    cur[metric_key] += value
        return agg, skipped
    finally:
        wb.close()
        if wb_formula is not None:
            wb_formula.close()


def parse_install_ledger(file_path: str) -> dict:
    """解析安装台账.xlsx「模块汇总」→ cc_install_module_data（2026/2027年口径）。"""
    from dashboards.contract_completion.models import InstallModuleData
    from sqlalchemy import delete as sa_delete

    try:
        agg, skipped = _parse_install_module_rows(file_path)
        years = sorted(agg)
        db.session.execute(
            sa_delete(InstallModuleData).where(InstallModuleData.data_year.in_(years))
        )
        counts = {}
        for year in years:
            counts[year] = len(agg[year])
            for module_name, values in sorted(agg[year].items()):
                db.session.add(InstallModuleData(
                    data_year=year,
                    module_name=module_name,
                    sign_amount=values.get('sign', 0.0),
                    schedule_amount=values.get('schedule', 0.0),
                    ship_amount=values.get('ship', 0.0),
                    payment_amount=values.get('payment', 0.0),
                ))
        db.session.commit()
        detail = '、'.join(f'{year}年{counts[year]}条' for year in years)
        msg = f"安装台账导入 {sum(counts.values())} 条（{detail}）"
        if skipped:
            skipped_names = sorted(set(skipped))
            msg += f"，跳过未匹配模块 {len(skipped_names)} 个：{'、'.join(skipped_names[:10])}"
            if len(skipped_names) > 10:
                msg += '等'
        return {"success": True, "message": msg, "rows": sum(counts.values())}
    except ValueError as e:
        db.session.rollback()
        return {"success": False, "message": str(e), "rows": 0}
    except Exception as e:
        db.session.rollback()
        return {"success": False, "message": f"安装台账解析失败: {str(e)}", "rows": 0}


# ── Handler 7c: 2025发货额 ──────────────────────────────

def parse_shipment_data_2025(file_path: str) -> dict:
    """解析 2025发货额.xlsx → cc_shipment_data（全量替换 2025 年）

    Excel结构（Sheet1）:
      E=模块, G=台数, I=合同额（人民币，元）
    只取 模块/台数/合同额 三列，不读日期列，按模块聚合。
    """
    from dashboards.contract_completion.models import ShipmentData

    try:
        wb = openpyxl.load_workbook(file_path, data_only=True)
        ws = wb.active  # Sheet1

        # 按表头关键字定位列（不依赖列位置写死）
        col_map = {}
        for c in range(1, ws.max_column + 1):
            v = _safe_str(ws.cell(row=1, column=c).value)
            if v and '模块' in v:
                col_map['module'] = c
            elif v and '台数' in v:
                col_map['units'] = c
            elif v and '人民币' in v:
                # 「合同额（人民币）」精确匹配 I 列，避免误取 F 列「合同额（原币）」
                col_map['amount_rmb'] = c

        if 'module' not in col_map:
            return {"success": False, "message": "未找到「模块」列", "rows": 0}
        if 'units' not in col_map:
            return {"success": False, "message": "未找到「台数」列", "rows": 0}
        if 'amount_rmb' not in col_map:
            return {"success": False, "message": "未找到「合同额（人民币）」列", "rows": 0}

        # 按模块聚合：module_name -> [台数, 合同额(元)]
        agg = {}
        for r in range(2, ws.max_row + 1):
            raw_module_name = _safe_str(ws.cell(row=r, column=col_map['module']).value)
            if not raw_module_name:
                continue
            module_name = md.resolve_active_module_name(raw_module_name) or raw_module_name
            units = _safe_float(ws.cell(row=r, column=col_map['units']).value)
            amount = _safe_float(ws.cell(row=r, column=col_map['amount_rmb']).value)
            cur = agg.setdefault(module_name, [0, 0.0])
            cur[0] += int(units)
            cur[1] += amount

        # 全量替换 2025 年数据（仅本表，不影响其他表）
        from sqlalchemy import delete as sa_delete
        db.session.execute(
            sa_delete(ShipmentData).where(ShipmentData.data_year == 2025)
        )

        total = 0
        for module_name, (units, amount) in agg.items():
            db.session.add(ShipmentData(
                data_year=2025,
                module_name=module_name,
                ship_units=units,
                ship_amount=amount,
            ))
            total += 1

        db.session.commit()
        wb.close()
        return {"success": True, "message": f"2025发货额导入 {total} 个模块", "rows": total}

    except Exception as e:
        db.session.rollback()
        return {"success": False, "message": f"2025发货额解析失败: {str(e)}", "rows": 0}


# ── Handler 8: 配件回款 ─────────────────────────────────

def parse_accessories_payment(file_path: str) -> dict:
    """解析配件回款.xls → 按回款日期分析 2026、2027 年活跃配件模块回款。

    按模块汇总G列(回款额人民币,元)，写入 TradeModuleData（仅payment字段）。
    """
    from dashboards.contract_completion.models import TradeModuleData

    try:
        wb = xlrd.open_workbook(file_path)
        ws = wb.sheet_by_index(0)

        accessory_modules = md.get_accessory_modules()
        years = (2026, 2027)
        totals = {year: {name: 0.0 for name in accessory_modules} for year in years}

        for r in range(3, ws.nrows):  # 跳过标题行
            raw_module = _safe_str(ws.cell_value(r, 8))  # I列：模块
            module = md.resolve_active_module_name(raw_module, active_names=accessory_modules)
            if not module:
                continue

            pay_date = _safe_date_xlrd(wb, ws.cell_value(r, 7))  # H列：回款日期
            if not pay_date or pay_date.year not in years:
                continue

            amount = _safe_float(ws.cell_value(r, 6))  # G列：回款额(人民币) 元
            if amount:
                totals[pay_date.year][module] += amount

        wb.release_resources()

        # 仅删除当前活跃配件模块的 2026/2027 年记录（不影响商贸模块）
        from sqlalchemy import delete as sa_delete
        accessory_set = set(accessory_modules)
        legacy_names = set()
        for alias_name, target_name in md.get_alias_map().items():
            if target_name in accessory_set:
                legacy_names.add(alias_name)
        delete_names = accessory_set | legacy_names
        db.session.execute(
            sa_delete(TradeModuleData).where(
                TradeModuleData.data_year.in_(years),
                TradeModuleData.module_name.in_(delete_names)
            )
        )
        # 不 commit — 与后续插入在同一事务中

        total = 0
        for year in years:
            for module_name, amount_yuan in totals[year].items():
                if amount_yuan > 0:
                    td = TradeModuleData(
                        data_year=year,
                        module_name=module_name,
                        sign_amount=0,
                        schedule_amount=0,
                        ship_amount=0,
                        payment_amount=amount_yuan,  # 单位：元
                    )
                    db.session.add(td)
                    total += 1

        db.session.commit()

        detail_parts = []
        for year in years:
            year_detail = '，'.join(
                f"{name}={round(amount / 10000)}万元"
                for name, amount in totals[year].items() if amount > 0
            )
            if year_detail:
                detail_parts.append(f"{year}年：{year_detail}")
        msg = f"配件回款导入 {total} 条（2026/2027年）"
        if detail_parts:
            msg += '；' + '；'.join(detail_parts)
        return {"success": True, "message": msg, "rows": total}

    except Exception as e:
        db.session.rollback()
        return {"success": False, "message": f"配件回款解析失败: {str(e)}", "rows": 0}


# ── Handler 9: 工期统计 ─────────────────────────────────

# 梯种分类边界: row < BOUNDARY → 直梯/扶梯, row >= BOUNDARY → 改造/外购
_SCHEDULE_CATEGORY_BOUNDARY = 609


def _classify_delay(days):
    """延期分类: early / ontime / minor / major / pending"""
    if days is None:
        return "pending"
    if days < 0:
        return "early"
    if days == 0:
        return "ontime"
    if days <= 5:
        return "minor"
    return "major"


def _is_overdue_warehouse_text(s):
    """判断 K/M 单元格文本是否为「超期未入库」：
    包含「未入库」，且不包含「未到入库时间」（等待入库）、「已暂停」（暂停）与「变更」（变更）。
    """
    if not s:
        return False
    return '未入库' in s and '未到入库时间' not in s and '已暂停' not in s and '变更' not in s


def _determine_stage(i_date, j_date, k_date, k_raw, m_date, m_raw, o_date, is_rejected):
    """判断合同当前所处阶段（移植自 process_data.py）"""
    if is_rejected:
        return "rejected"

    has_k = k_date is not None
    has_m = m_date is not None

    if has_k and has_m:
        if o_date:
            return "completed"
        return "warehoused"
    elif _is_overdue_warehouse_text(k_raw) or _is_overdue_warehouse_text(m_raw):
        return "overdue_warehouse"
    elif has_k or has_m:
        return "partial_warehouse"
    elif k_raw == "未到入库时间" or m_raw == "未到入库时间":
        return "waiting_warehouse"
    else:
        if j_date:
            return "design_done"
        if i_date:
            return "order_done"
        return "pending"


def parse_schedule_tracking(file_path: str) -> dict:
    """解析工期统计表 Excel → cc_schedule_tracking（全量替换）
    移植自 Project_Schedule/scripts/process_data.py
    """
    try:
        wb = openpyxl.load_workbook(file_path, data_only=True)
        ws = wb[wb.sheetnames[0]]

        # 从文件名提取日期（如 20260804）
        date_match = re.search(r'(\d{8})', os.path.basename(file_path))
        file_date = datetime.strptime(date_match.group(1), '%Y%m%d').date() if date_match else None

        # 预加载国家映射表
        mappings = {m.country: m for m in CountryMapping.query.all()}

        # 全量替换
        from sqlalchemy import delete as sa_delete
        db.session.execute(sa_delete(ScheduleTracking))
        db.session.commit()

        total = 0
        skipped = 0
        unmatched_projects = []
        unmatched_seen = set()

        for r, row in enumerate(ws.iter_rows(min_row=3, values_only=True), start=3):
            contract_no = _safe_str(row[1])
            if not contract_no:
                skipped += 1
                continue

            # ── 梯种分类 ──
            elevator_type = _safe_str(row[4])
            if r < _SCHEDULE_CATEGORY_BOUNDARY:
                category = elevator_type if elevator_type else "直梯/扶梯"
            else:
                category = "改造/外购"

            # ── 日期列 ──
            i_date = _safe_date_openpyxl(row[8])
            j_date = _safe_date_openpyxl(row[9])
            k_raw = row[10]
            m_raw = row[12]
            o_date = _safe_date_openpyxl(row[14])

            # K/M 日期处理（"未到入库时间"/"未入库" → None）
            k_raw_str = _safe_str(k_raw) if k_raw else None
            m_raw_str = _safe_str(m_raw) if m_raw else None
            _k_is_text = k_raw_str and ('未到入库时间' in k_raw_str or '未入库' in k_raw_str)
            _m_is_text = m_raw_str and ('未到入库时间' in m_raw_str or '未入库' in m_raw_str)
            k_date = _safe_date_openpyxl(k_raw) if k_raw and not _k_is_text else None
            m_date = _safe_date_openpyxl(m_raw) if m_raw and not _m_is_text else None

            # 延期天数
            l_val = row[11]
            n_val = row[13]
            try:
                l_days = int(l_val) if l_val is not None else None
            except (ValueError, TypeError):
                l_days = None
            try:
                n_days = int(n_val) if n_val is not None else None
            except (ValueError, TypeError):
                n_days = None

            # 未入库延期天数计算：L/N为空 + K/M为"超期未入库"文本 → 文件名日期 - J日期
            # 注意："未到入库时间"（等待入库）、"已暂停"（暂停）与"变更"（变更）都不算"未入库"，必须排除
            if l_days is None and j_date and _is_overdue_warehouse_text(k_raw_str) and file_date:
                l_days = (file_date - j_date).days
            if n_days is None and j_date and _is_overdue_warehouse_text(m_raw_str) and file_date:
                n_days = (file_date - j_date).days

            # 驳回
            is_rejected = _safe_str(row[26]) == "是"

            # 项目名 → 映射
            project_name = _safe_str(row[6])
            mapped_region = ""
            mapped_module = ""
            if project_name and project_name in mappings:
                mapping_row = mappings[project_name]
                raw_module = mapping_row.module_name or ""
                mapped_module = md.resolve_active_module_name(raw_module) or raw_module
                mapped_region = md.resolve_region(mapping_row.region or "", mapped_module)
            if not mapped_region or not mapped_module:
                mapped_region = ""
                mapped_module = ""
                if project_name and project_name not in unmatched_seen:
                    unmatched_seen.add(project_name)
                    unmatched_projects.append(project_name)

            # 阶段 & 延期分类
            stage = _determine_stage(i_date, j_date, k_date, k_raw_str, m_date, m_raw_str, o_date, is_rejected)
            l_class = _classify_delay(l_days)
            n_class = _classify_delay(n_days)

            st = ScheduleTracking(
                contract_no=contract_no,
                elevator_no=_safe_str(row[2]),
                project_name=project_name,
                elevator_type=elevator_type,
                elevator_model=_safe_str(row[5]),
                quantity=_safe_int(row[3]),
                person=_safe_str(row[7]),
                order_end_date=i_date,
                design_done_date=j_date,
                mech_warehouse_date=k_date,
                mech_warehouse_raw=k_raw_str if _is_overdue_warehouse_text(k_raw_str) else None,
                mech_delay_days=l_days,
                elec_warehouse_date=m_date,
                elec_warehouse_raw=m_raw_str if _is_overdue_warehouse_text(m_raw_str) else None,
                elec_delay_days=n_days,
                audit_done_date=o_date,
                designer_mech=_safe_str(row[19]),
                designer_elec=_safe_str(row[20]),
                design_cycle=_safe_int(row[21]),
                production_cycle=_safe_int(row[23]),
                total_cycle=_safe_int(row[25]),
                is_rejected=is_rejected,
                reject_node=_safe_str(row[27]),
                reject_reason=_safe_str(row[28]),
                scheduled_finish=_safe_date_openpyxl(row[29]),
                delivery_finish=_safe_date_openpyxl(row[30]),
                remark=_safe_str(row[31]),
                mapped_region=mapped_region,
                mapped_module=mapped_module,
                stage=stage,
                category=category,
                l_class=l_class,
                n_class=n_class,
                data_date=file_date,
            )
            db.session.add(st)
            total += 1

        db.session.commit()
        wb.close()
        message = f"工期统计导入 {total} 条（跳过 {skipped} 空行）"
        if unmatched_projects:
            message += f"，未匹配项目 {len(unmatched_projects)} 个"
        return {
            "success": True,
            "message": message,
            "rows": total,
            "unmatched_projects": unmatched_projects,
        }

    except Exception as e:
        db.session.rollback()
        return {"success": False, "message": f"工期统计解析失败: {str(e)}", "rows": 0}
