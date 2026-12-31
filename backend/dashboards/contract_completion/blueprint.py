"""
合同完成情况表 — API Blueprint
"""
from datetime import date, datetime

from flask import Blueprint, current_app, request, jsonify, send_file
from flask_jwt_extended import jwt_required
from dashboards.contract_completion.services import (
    get_region_summary,
    get_module_detail,
    get_salesperson_comparison,
    get_data_status,
    get_unmatched_contracts,
    get_regions,
    get_two_year_comparison,
    export_two_year_comparison_xlsx,
    export_two_year_comparison_detail_xlsx,
    get_annual_completion,
    export_annual_completion_xlsx,
)
from dashboards.contract_completion.year_utils import current_data_year

cc_bp = Blueprint('contract_completion', __name__)


def _fixed_cutoff_date():
    return current_app.config.get('CONTRACT_COMPLETION_FIXED_CUTOFF') or None


def _year_from_cutoff(value):
    if isinstance(value, datetime):
        return value.year
    if isinstance(value, date):
        return value.year
    text = str(value or '').strip()
    if text:
        try:
            return date.fromisoformat(text[:10]).year
        except ValueError:
            pass
    return current_data_year()


@cc_bp.route('/api/contract-completion/region-summary', methods=['GET'])
@jwt_required()
def api_region_summary():
    """Sheet 1: 大区汇总"""
    year = request.args.get('year', None, type=int) or current_data_year()
    region = request.args.get('region', None)
    try:
        data = get_region_summary(year=year, region_filter=region)
        return jsonify(code=200, msg='success', data=data), 200
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/api/contract-completion/module-detail', methods=['GET'])
@jwt_required()
def api_module_detail():
    """Sheet 2: 模块明细"""
    year = request.args.get('year', None, type=int) or current_data_year()
    region = request.args.get('region', None)
    try:
        data = get_module_detail(year=year, region_filter=region)
        return jsonify(code=200, msg='success', data=data), 200
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/api/contract-completion/salesperson', methods=['GET'])
@jwt_required()
def api_salesperson():
    """Sheet 3: 业务员表"""
    year = request.args.get('year', None, type=int) or current_data_year()
    region = request.args.get('region', None)
    try:
        data = get_salesperson_comparison(year=year, region_filter=region)
        return jsonify(code=200, msg='success', data=data), 200
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/api/contract-completion/data-status', methods=['GET'])
@jwt_required()
def api_data_status():
    """数据状态"""
    try:
        data = get_data_status()
        return jsonify(code=200, msg='success', data=data), 200
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/api/contract-completion/unmatched-contracts', methods=['GET'])
@jwt_required()
def api_unmatched():
    """未匹配合同列表"""
    try:
        data = get_unmatched_contracts()
        return jsonify(code=200, msg='success', data=data), 200
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/api/contract-completion/regions', methods=['GET'])
@jwt_required()
def api_regions():
    """可用大区列表"""
    try:
        data = get_regions()
        return jsonify(code=200, msg='success', data=data), 200
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/api/contract-completion/two-year-comparison', methods=['GET'])
@jwt_required()
def api_two_year_comparison():
    """两年对比表；?include_personal=1 额外计入报表a个人业绩"""
    try:
        include_personal = request.args.get('include_personal', '0') == '1'
        data = get_two_year_comparison(
            include_personal=include_personal,
            fixed_cutoff_date=_fixed_cutoff_date(),
        )
        return jsonify(code=200, msg='success', data=data), 200
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/api/contract-completion/two-year-comparison/export', methods=['GET'])
@jwt_required()
def api_export_two_year():
    """导出两年对比表Excel（带公式），支持 ?hidden=sign_amount&hidden=overseas_diff 隐藏列"""
    try:
        hidden = request.args.getlist('hidden') or None
        include_personal = request.args.get('include_personal', '0') == '1'
        filepath = export_two_year_comparison_xlsx(
            hidden_metric_ids=hidden,
            include_personal=include_personal,
            fixed_cutoff_date=_fixed_cutoff_date(),
        )
        return send_file(filepath, as_attachment=True,
                         download_name='两年对比表.xlsx',
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/api/contract-completion/two-year-comparison/export-detail', methods=['GET'])
@jwt_required()
def api_export_two_year_detail():
    """导出含配件模块级金额拆分明细 Excel"""
    try:
        filepath = export_two_year_comparison_detail_xlsx(
            include_personal=True,
            fixed_cutoff_date=_fixed_cutoff_date(),
        )
        return send_file(filepath, as_attachment=True,
                         download_name='含配件模块金额拆分明细.xlsx',
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/api/contract-completion/annual-completion', methods=['GET'])
@jwt_required()
def api_annual_completion():
    """年度合同完成情况表；?include_personal=1 额外计入报表a个人业绩"""
    try:
        include_personal = request.args.get('include_personal', '0') == '1'
        data = get_annual_completion(
            include_personal=include_personal,
            fixed_cutoff_date=_fixed_cutoff_date(),
        )
        return jsonify(code=200, msg='success', data=data), 200
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/api/contract-completion/annual-completion/export', methods=['GET'])
@jwt_required()
def api_export_annual_completion():
    """导出年度完成情况表Excel，支持 ?hide_extra=1 隐藏后8列"""
    try:
        hide_extra = request.args.get('hide_extra') == '1'
        include_personal = request.args.get('include_personal', '0') == '1'
        fixed_cutoff = _fixed_cutoff_date()
        filepath = export_annual_completion_xlsx(
            hide_extra=hide_extra,
            include_personal=include_personal,
            fixed_cutoff_date=fixed_cutoff,
        )
        year = _year_from_cutoff(fixed_cutoff)
        return send_file(filepath, as_attachment=True,
                         download_name=f'{year}年合同完成情况表.xlsx',
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    except Exception as e:
        return jsonify(code=500, msg=str(e), data=None), 500


@cc_bp.route('/uploads/unmatched_contracts.txt', methods=['GET'])
def download_unmatched():
    """下载未匹配合同TXT"""
    import os
    base = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    filepath = os.path.join(base, 'uploads', 'unmatched_contracts.txt')
    if os.path.isfile(filepath):
        return send_file(filepath, as_attachment=True, download_name='unmatched_contracts.txt')
    return jsonify(code=404, msg='文件不存在', data=None), 404
