#!py -3.11
"""
generate_report.py - 台账统计报表生成 (模板填充版)
============================================================
用法: py -3.11 generate_report.py --month 2026-05

读取"签单排产发货_模板.xlsx"作为输出模板，
将台账/映射/同期对比数据填充进去，生成最终报表。

Python 3.11 + openpyxl
============================================================
"""
import openpyxl
from openpyxl.utils import get_column_letter, column_index_from_string
import argparse
import os
import sys
import re
import datetime
from collections import defaultdict, OrderedDict

# 保证以脚本方式运行（py generate_report.py）时也能 import 到 dashboards.*
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from dashboards.contract_completion import master_data as md  # noqa: E402

# ============================================================
# 配置 (可按需修改)
# ============================================================
# ---- 文件匹配关键词 ----
LEDGER_KW = ["台账", "合同标的"]
MAPPING_KW = ["国家", "市场", "业务员"]
FORECAST_KW = ["同期对比", "预计签排发", "签排发"]
TEMPLATE_NAME = "签单排产发货_模板.xlsx"

# ---- Sheet名 ----
MAPPING_SHEET = "Sheet3"
FORECAST_SHEET = "上半年单月明细"

# ---- 台账排除规则 ----
EXCLUDE_PRODUCT_STATUS = "已作废"
EXCLUDE_ELEVATOR_TYPE = "改造梯"

# ---- 商贸配件识别 ----
TRADE_PARTS_KW = ["商贸", "配件", "重锅", "改造"]

# ---- 数字格式 ----
FMT_UNITS = "0"                          # 台数: 0→0, 5→5
FMT_AMOUNT = "#,##0.##;-#,##0.##;0"      # 合同额: 0→0, 5230→5,230, 5.5→5.5
FMT_RATIO = "0.00%;-0.00%;0"             # 完成比: 0→0, 0.05→5.00%


# ============================================================
# 工具函数
# ============================================================
def find_file(directory, keywords):
    """在目录中找包含任意关键词的xlsx文件（排除临时文件）；多个命中取最新"""
    matched = []
    for f in os.listdir(directory):
        if f.startswith("~$") or not f.endswith(".xlsx"):
            continue
        if not any(kw in f for kw in keywords):
            continue
        path = os.path.join(directory, f)
        try:
            matched.append((os.path.getmtime(path), path))
        except OSError:
            continue
    if not matched:
        return None
    return max(matched)[1]


def find_mapping_file(directory):
    """在当前目录中选择当前主数据版本的「国家-市场-业务员」映射表"""
    from dashboards.contract_completion.mapping_files import select_mapping_file

    candidates = []
    for f in os.listdir(directory):
        if f.startswith("~$") or not f.lower().endswith((".xlsx", ".xls")):
            continue
        if not all(kw in f for kw in MAPPING_KW):
            continue
        candidates.append(os.path.join(directory, f))
    return select_mapping_file(candidates)


def find_columns_by_header(ws, header_map, search_rows=5):
    """按表头关键词搜索列位置，返回 {别名: 列号(1-based)}"""
    candidates = {}
    for r, row in enumerate(ws.iter_rows(min_row=1, max_row=search_rows, values_only=True), start=1):
        for c, cell_val in enumerate(row, start=1):
            val = str(cell_val or "").strip()
            if not val:
                continue
            for alias, keywords in header_map.items():
                for kw in keywords:
                    if kw in val:
                        is_exact = (val == kw)
                        score = (is_exact, len(kw))
                        candidates.setdefault(alias, []).append((score, r, c))
                        break
    best = {}
    for alias in header_map:
        if alias not in candidates:
            continue
        top = max(candidates[alias], key=lambda x: (x[0][0], x[0][1], -x[1], -x[2]))
        best[alias] = top[2]
    # 去重：同列冲突选高分
    col_assign = {}
    for alias, col in best.items():
        if col not in col_assign or candidates[alias][0] > candidates[col_assign[col]][0]:
            col_assign[col] = alias
    return {alias: col for col, alias in col_assign.items()}


def safe_float(v):
    """安全转换为float，处理 #DIV/0! 等错误值"""
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if s in ("", "#DIV/0!", "#N/A", "#REF!", "#VALUE!", "#NAME?", "#NULL!", "#NUM!"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _is_trade_module(mod_name):
    name = str(mod_name or '').strip()
    return md.is_trade_like_module(name) or ('重锅' in name)


def _resolve_module_name(raw):
    text = str(raw or '').strip()
    if not text:
        return ''
    return md.resolve_active_module_name(text) or text


def _add_forecast(forecast, mod_name, values):
    entry = forecast.setdefault(mod_name, {
        "sign_units": 0.0, "sign_amount": 0.0,
        "prod_units": 0.0, "prod_amount": 0.0,
        "ship_units": 0.0, "ship_amount": 0.0,
    })
    for field, value in values.items():
        entry[field] = entry.get(field, 0.0) + safe_float(value)


# ============================================================
# 数据处理
# ============================================================
def build_mapping(wb):
    """从映射文件读取 国家→模块→大区

    大区和模块名均按当前动态主数据归一；主数据启用后，已删除/未知模块不会进入报表布局。
    """
    ws = wb[MAPPING_SHEET]
    print(f"[映射] Sheet: {MAPPING_SHEET}")

    header_map = {
        "country": ["国家"],
        "module": ["2026年八大区模块", "2026年对应模块", "对应模块"],
        "region": ["2026八大区", "2026对应大区", "2026九大区"],
    }
    cols = find_columns_by_header(ws, header_map)
    print(f"[映射] 列定位: country={cols.get('country')}, module={cols.get('module')}, region={cols.get('region')}")

    country_to_module = {}
    country_to_region = {}
    mapping_modules = {}  # {大区: [模块]} 来自映射表，用于兜底
    skipped_modules = set()
    has_master = md.has_module_master()

    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, values_only=True):
        country = str(row[cols["country"] - 1]).strip() if row[cols["country"] - 1] else ""
        module = str(row[cols["module"] - 1]).strip() if row[cols["module"] - 1] else ""
        region = str(row[cols["region"] - 1]).strip() if row[cols["region"] - 1] else ""
        region = md.normalize_region(region)

        if not country or not module or not region:
            continue
        if region in ("#N/A", "0", "None", ""):
            continue
        if module in ("#N/A", "0", "None", ""):
            continue

        resolved_module = md.resolve_active_module_name(module)
        if has_master and not resolved_module:
            skipped_modules.add(module)
            continue
        module = resolved_module or module

        country_to_module[country] = module
        country_to_region[country] = region
        mapping_modules.setdefault(region, [])
        if module not in mapping_modules[region]:
            mapping_modules[region].append(module)

    # 主数据为准：按大区顺序输出活跃模块，商贸/配件/改造排在各自大区末尾
    region_order = list(md.get_region_order())
    active_modules = md.get_active_modules()
    trade_order = list(md.get_trade_modules_order())
    trade_index = {name: index for index, name in enumerate(trade_order)}
    by_region_normal = OrderedDict((region, []) for region in region_order)
    by_region_trade = OrderedDict((region, []) for region in region_order)

    def ensure_region(region):
        if region not in by_region_normal:
            by_region_normal[region] = []
            by_region_trade[region] = []
        return region

    for item in active_modules:
        module = item.get('module_name') or ''
        if not module:
            continue
        region = md.normalize_region(
            item.get('region') or md.get_module_region(module)
        ) or '未分类'
        region = ensure_region(region)
        bucket = by_region_trade if (module in trade_index or _is_trade_module(module)) else by_region_normal
        if module not in bucket[region]:
            bucket[region].append(module)

    if not has_master:
        covered = {m for mods in by_region_normal.values() for m in mods}
        covered.update(m for mods in by_region_trade.values() for m in mods)
        for region, modules in mapping_modules.items():
            region = ensure_region(region)
            for module in modules:
                if module in covered:
                    continue
                bucket = by_region_trade if _is_trade_module(module) else by_region_normal
                bucket[region].append(module)
                covered.add(module)

    region_modules = OrderedDict()
    for region in by_region_normal:
        normal = by_region_normal.get(region, [])
        trade = sorted(
            by_region_trade.get(region, []),
            key=lambda m: (trade_index.get(m, 999), m),
        )
        modules = normal + trade
        if modules or (has_master and region in region_order):
            region_modules[region] = modules

    if skipped_modules:
        print(f"[映射] 已忽略不在当前模块主数据的模块: {', '.join(sorted(skipped_modules))}")
    print(f"[映射] 有效国家: {len(country_to_module)}, 大区: {len(region_modules)}")
    return country_to_module, country_to_region, region_modules


def build_forecast_data(wb, target_month):
    """从同期对比文件提取各模块预测值"""
    month_num = int(target_month.split("-")[1])
    chinese = ["", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二"]
    month_cn = chinese[month_num]

    ws = wb[FORECAST_SHEET]
    print(f"[同期对比] Sheet: {FORECAST_SHEET}, 目标: {month_num}月")

    header_map = {
        "seq": ["序号"],
        "module": ["模块"],
        "sign_fc": [f"预计{month_num}月签单", f"预计{month_cn}月签单"],
        "prod_fc": [f"预计{month_num}月排产", f"预计{month_cn}月排产"],
        "ship_fc": [f"预计{month_num}月发货", f"预计{month_cn}月发货"],
    }
    cols = find_columns_by_header(ws, header_map, search_rows=8)
    print(f"[同期对比] 列定位: sign={cols.get('sign_fc')}, prod={cols.get('prod_fc')}, ship={cols.get('ship_fc')}")

    forecast = {}
    trade_parts = []
    in_trade = False

    for row in ws.iter_rows(min_row=5, max_row=ws.max_row, values_only=True):
        mod_val = row[cols["module"] - 1] if "module" in cols else None
        if not mod_val or "合计" in str(mod_val):
            continue
        mod_name = _resolve_module_name(str(mod_val).strip())

        sc = cols.get("sign_fc", 0)
        pc = cols.get("prod_fc", 0)
        shc = cols.get("ship_fc", 0)

        _add_forecast(forecast, mod_name, {
            "sign_units": safe_float(row[sc - 1]) if sc else 0,
            "sign_amount": safe_float(row[sc + 4]) if sc and len(row) > sc + 4 else 0,
            "prod_units": safe_float(row[pc - 1]) if pc else 0,
            "prod_amount": safe_float(row[pc + 4]) if pc and len(row) > pc + 4 else 0,
            "ship_units": safe_float(row[shc - 1]) if shc else 0,
            "ship_amount": safe_float(row[shc + 4]) if shc and len(row) > shc + 4 else 0,
        })

        if _is_trade_module(mod_name):
            in_trade = True
        if in_trade:
            trade_parts.append(mod_name)

    print(f"[同期对比] 模块: {len(forecast)}, 商贸配件: {len(trade_parts)}")
    return forecast


def process_ledger(wb, country_to_module, target_month):
    """处理台账数据"""
    ws = wb.active
    print(f"[台账] Sheet: {ws.title}, 行数: {ws.max_row}")

    header_map = {
        "country": ["国家"],
        "units": ["台数"],
        "contract_amt": ["合同额（人民币）", "合同额"],
        "elevator_type": ["产品型号"],
        "product_status": ["产品状态"],
        "sign_date": ["签订日期"],
        "prod_date": ["排产日期"],
        "ship_date": ["组A日期"],
    }
    cols = find_columns_by_header(ws, header_map, search_rows=3)
    print(f"[台账] 列定位: sign_date={cols.get('sign_date')}, prod_date={cols.get('prod_date')}, ship_date={cols.get('ship_date')}")

    stats = defaultdict(lambda: {
        "sign_units": 0.0, "sign_amount": 0.0,
        "prod_units": 0.0, "prod_amount": 0.0,
        "ship_units": 0.0, "ship_amount": 0.0,
    })
    unmatched = set()
    excl_ba = 0

    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, values_only=True):
        ps = str(row[cols["product_status"] - 1]).strip() if row[cols["product_status"] - 1] else ""
        et = str(row[cols["elevator_type"] - 1]).strip() if row[cols["elevator_type"] - 1] else ""

        if ps == EXCLUDE_PRODUCT_STATUS:
            excl_ba += 1
            continue

        country = str(row[cols["country"] - 1]).strip() if row[cols["country"] - 1] else ""
        units = safe_float(row[cols["units"] - 1])
        contract_amt = safe_float(row[cols["contract_amt"] - 1]) / 10000  # 元→万元

        sign_date = str(row[cols["sign_date"] - 1]).strip() if row[cols["sign_date"] - 1] else ""
        prod_date = str(row[cols["prod_date"] - 1]).strip() if row[cols["prod_date"] - 1] else ""
        ship_date = str(row[cols["ship_date"] - 1]).strip() if row[cols["ship_date"] - 1] else ""

        # 先确认国家在新映射中，再处理产品型号含“改造”的归属
        module = country_to_module.get(country)
        if not module:
            unmatched.add(country)
            continue
        renovation = md.get_renovation_module()
        if renovation and "改造" in et:
            module = renovation
        module = _resolve_module_name(module)

        if sign_date.startswith(target_month):
            stats[module]["sign_units"] += units
            stats[module]["sign_amount"] += contract_amt
        if prod_date.startswith(target_month):
            stats[module]["prod_units"] += units
            stats[module]["prod_amount"] += contract_amt
        if ship_date.startswith(target_month):
            stats[module]["ship_units"] += units
            stats[module]["ship_amount"] += contract_amt

    print(f"[台账] 排除(已作废:{excl_ba}), 未匹配:{len(unmatched)}")
    return stats, unmatched


# ============================================================
# 模板填充
# ============================================================
def _build_region_modules():
    """按当前动态主数据构建 {大区: [模块]}，商贸/配件/改造排在各自大区末尾。"""
    region_order = list(md.get_region_order())
    has_master = md.has_module_master()
    trade_order = list(md.get_trade_modules_order())
    trade_index = {name: index for index, name in enumerate(trade_order)}
    normal = OrderedDict((region, []) for region in region_order)
    trade = OrderedDict((region, []) for region in region_order)

    for item in md.get_active_modules():
        module = item.get('module_name') or ''
        if not module:
            continue
        region = md.normalize_region(
            item.get('region') or md.get_module_region(module)
        ) or '未分类'
        if region not in normal:
            normal[region] = []
            trade[region] = []
        bucket = trade if (module in trade_index or _is_trade_module(module)) else normal
        if module not in bucket[region]:
            bucket[region].append(module)

    result = OrderedDict()
    for region in normal:
        modules = normal.get(region, []) + sorted(
            trade.get(region, []),
            key=lambda name: (trade_index.get(name, 999), name),
        )
        if modules or (has_master and region in region_order):
            result[region] = modules
    return result


def fill_template(template_path, forecast, stats, target_month, output_path):
    """按动态主数据重建模块行并填充模板。"""
    from generate_report_june import fill_template_dynamic

    fill_template_dynamic(
        template_path,
        forecast,
        stats,
        _build_region_modules(),
        target_month,
        output_path,
    )


# ---- 列映射辅助 ----
# 金额列（使用金额格式）
_AMOUNT_COLS = {"F", "G", "L", "M", "R", "S"}

# 列 → 数据分组
def _col_group(col):
    if col in "CDEFGH":
        return "sign"
    if col in "IJKLMN":
        return "prod"
    return "ship"


def _normal_col_rules():
    """普通模块：每列的数据来源类型"""
    rules = {}
    for col in "CDEFGHIJKLMNOPQRST":
        if col in "CDFGIJLMOPRS":  # 非完成比列
            if col in "CFILOR":    # 预测列
                rules[col] = ("forecast", _col_group(col))
            else:                  # 实际列 DGJMPS
                rules[col] = ("actual", _col_group(col))
        else:                      # 完成比列 EHK NQT
            rules[col] = ("ratio", _col_group(col))
    return rules


def _ratio_pair(col):
    """完成比列 → (预测列, 实际列)"""
    pairs = {
        "E": ("C", "D"), "H": ("F", "G"),
        "K": ("I", "J"), "N": ("L", "M"),
        "Q": ("O", "P"), "T": ("R", "S"),
    }
    return pairs.get(col, ("C", "D"))


def _trade_col_rules():
    """商贸配件：每列的填充规则 (dash/zero/import/formula)"""
    return {
        "C": "dash", "D": "dash", "E": "dash",
        "F": "import",
        "G": "zero", "H": "formula",
        "I": "dash", "J": "dash", "K": "dash",
        "L": "import",
        "M": "zero", "N": "formula",
        "O": "dash", "P": "dash", "Q": "dash",
        "R": "import",
        "S": "zero", "T": "formula",
    }


def _col_to_field(col):
    """列 → forecast/stats 数据字段名"""
    mapping = {
        "F": "sign_amount", "L": "prod_amount", "R": "ship_amount",
        "G": "sign_amount", "M": "prod_amount", "S": "ship_amount",
    }
    return mapping.get(col)


# ============================================================
# Excel COM 重算（确保公式缓存值正确，兼容手机端）
# ============================================================
def recalc_with_excel(filepath):
    """用Excel打开文件重算并保存，写入公式缓存值"""
    try:
        import win32com.client
    except ImportError:
        print("[警告] 未安装 pywin32，跳过Excel重算。安装: pip install pywin32")
        return

    abs_path = os.path.abspath(filepath)
    excel = None
    wb = None
    try:
        excel = win32com.client.Dispatch("Excel.Application")
        excel.Visible = False
        excel.DisplayAlerts = False
        excel.EnableEvents = False
        excel.ScreenUpdating = False
        wb = excel.Workbooks.Open(abs_path)
        wb.Save()
        wb.Close()
        wb = None
        print(f"[重算] Excel公式缓存已更新")
    except Exception as e:
        print(f"[警告] Excel重算失败: {e}")
    finally:
        if wb is not None:
            try:
                wb.Close(SaveChanges=False)
            except Exception:
                pass
        if excel is not None:
            try:
                excel.Quit()
            except Exception:
                pass


# ============================================================
# 主入口
# ============================================================
def main():
    parser = argparse.ArgumentParser(description="台账统计报表生成 (模板填充版)")
    parser.add_argument("--month", default=None, help="统计月份, 如 2026-05")
    parser.add_argument("--dir", default=os.getcwd(), help="文件所在目录")
    parser.add_argument("--source", default="数据源excel", help="数据源Excel子目录（相对于--dir）")
    parser.add_argument("--ledger", default=None, help="台账Excel路径")
    parser.add_argument("--mapping", default=None, help="映射Excel路径")
    parser.add_argument("--forecast", default=None, help="同期对比Excel路径")
    parser.add_argument("--template", default=None, help="输出模板Excel路径")
    parser.add_argument("--output", default=None, help="输出文件路径")
    args = parser.parse_args()

    work_dir = args.dir
    source_dir = os.path.join(work_dir, args.source)

    # 月份
    if args.month:
        target_month = args.month
    else:
        today = datetime.date.today()
        target_month = f"{today.year}-{today.month:02d}"

    print(f"{'=' * 60}")
    print(f"  台账统计报表生成")
    print(f"  月份: {target_month}")
    print(f"{'=' * 60}\n")

    # 匹配文件
    ledger_path = args.ledger or find_file(source_dir, LEDGER_KW)
    mapping_path = args.mapping or find_mapping_file(source_dir)
    forecast_path = args.forecast or find_file(source_dir, FORECAST_KW)
    template_path = args.template or os.path.join(source_dir, TEMPLATE_NAME)

    # 输出文件名
    today_str = datetime.date.today().strftime("%m-%d")
    output_path = args.output or os.path.join(work_dir, f"签单排产发货_{today_str}.xlsx")

    # 检查文件
    for name, path in [("台账", ledger_path), ("映射", mapping_path),
                        ("同期对比", forecast_path), ("模板", template_path)]:
        if not path or not os.path.exists(path):
            print(f"[错误] 未找到{name}文件: {path}")
            sys.exit(1)

    print(f"[文件] 台账: {os.path.basename(ledger_path)}")
    print(f"[文件] 映射: {os.path.basename(mapping_path)}")
    print(f"[文件] 同期对比: {os.path.basename(forecast_path)}")
    print(f"[文件] 模板: {os.path.basename(template_path)}")
    print(f"[文件] 输出: {os.path.basename(output_path)}\n")

    # 加载数据文件 (data_only=True 读取计算值)
    wb_map = openpyxl.load_workbook(mapping_path, data_only=True)
    wb_fc = openpyxl.load_workbook(forecast_path, data_only=True)
    wb_ledger = openpyxl.load_workbook(ledger_path, data_only=True)

    try:
        # 1. 映射
        country_to_module, _, _ = build_mapping(wb_map)

        # 2. 同期对比
        forecast = build_forecast_data(wb_fc, target_month)

        # 3. 台账
        stats, unmatched = process_ledger(wb_ledger, country_to_module, target_month)

        # 4. 填充
        fill_template(template_path, forecast, stats, target_month, output_path)
    finally:
        for wb in [wb_map, wb_fc, wb_ledger]:
            try:
                wb.close()
            except Exception:
                pass

    # 5. 未匹配国家
    if unmatched:
        unmatched_path = os.path.join(work_dir, f"未匹配国家_{target_month}.txt")
        with open(unmatched_path, "w", encoding="utf-8") as f:
            for c in sorted(unmatched):
                f.write(f"{c}\n")
        print(f"[信息] 未匹配国家: {unmatched_path}")

    # 6. Excel重算（确保手机端公式缓存值正确）
    recalc_with_excel(output_path)

    print(f"\n{'=' * 60}")
    print(f"  完成! {os.path.basename(output_path)}")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
