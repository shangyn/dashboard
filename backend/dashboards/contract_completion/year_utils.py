"""合同完成情况相关模块的年份口径工具。"""
from datetime import date


def current_data_year():
    """当前数据年份，按自然年切换。"""
    return date.today().year
