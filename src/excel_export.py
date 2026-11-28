"""零依赖纯 Python Excel (.xlsx) 导出模块。
优先使用 openpyxl（若已安装）；未安装时使用内置标准库生成完全符合 OpenXML 规范的 .xlsx 文件，
支持多工作表、冻结首行、表头底色加粗、自适应列宽，可直接用 Excel / Numbers / WPS 打开。
"""
from __future__ import annotations

import logging
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import pandas as pd

from src.us_observations import atomic_output, read_recent_rows

log = logging.getLogger(__name__)


def _col_letter(idx_1based: int) -> str:
    res = ""
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


def _build_sheet_xml(df: pd.DataFrame) -> str:
    cols = list(df.columns)
    nrows = len(df)
    ncols = len(cols)

    # 估算自适应列宽（中文字符按 2 宽计算）
    col_widths = []
    for c_idx, col_name in enumerate(cols, start=1):
        max_len = sum(2 if ord(ch) > 127 else 1 for ch in str(col_name))
        sample = df.iloc[:200, c_idx - 1] if nrows > 0 else []
        for val in sample:
            if pd.isna(val):
                continue
            s = f"{val:.4f}" if isinstance(val, float) else str(val)
            w = sum(2 if ord(ch) > 127 else 1 for ch in s)
            if w > max_len:
                max_len = w
        col_widths.append(min(max(max_len + 3, 10), 42))

    cols_xml = "".join(
        f'<col min="{i}" max="{i}" width="{w:.1f}" customWidth="1"/>'
        for i, w in enumerate(col_widths, start=1)
    )

    rows_xml = []
    # Header row (style s="1": bold + light blue-gray fill)
    hdr_cells = []
    for c_idx, col_name in enumerate(cols, start=1):
        ref = f"{_col_letter(c_idx)}1"
        hdr_cells.append(
            f'<c r="{ref}" t="inlineStr" s="1"><is><t>{escape(str(col_name))}</t></is></c>'
        )
    rows_xml.append(f'<row r="1" ht="22" customHeight="1">{"".join(hdr_cells)}</row>')

    # Data rows
    for r_idx, row in enumerate(df.itertuples(index=False, name=None), start=2):
        cells = []
        for c_idx, val in enumerate(row, start=1):
            if pd.isna(val):
                continue
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if isinstance(val, bool):
                cells.append(f'<c r="{ref}" t="inlineStr" s="0"><is><t>{"TRUE" if val else "FALSE"}</t></is></c>')
            elif isinstance(val, (int, float)):
                cells.append(f'<c r="{ref}" s="0"><v>{val}</v></c>')
            else:
                cells.append(
                    f'<c r="{ref}" t="inlineStr" s="0"><is><t>{escape(str(val))}</t></is></c>'
                )
        rows_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    last_ref = f"{_col_letter(max(ncols, 1))}{max(nrows + 1, 1)}"
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<dimension ref="A1:{last_ref}"/>'
        '<sheetViews>'
        '<sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '</sheetView>'
        '</sheetViews>'
        '<sheetFormatPr defaultRowHeight="18"/>'
        f'<cols>{cols_xml}</cols>'
        f'<sheetData>{"".join(rows_xml)}</sheetData>'
        '</worksheet>'
    )


def _write_xlsx_stdlib(sheets: list[tuple[str, pd.DataFrame]], out_path: Path) -> None:
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="PingFang SC"/></font>'
        '<font><b/><sz val="11"/><color rgb="FF1F2937"/><name val="PingFang SC"/></font>'
        '</fonts>'
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFE5EEF9"/><bgColor indexed="64"/></patternFill></fill>'
        '</fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
        '</cellXfs>'
        '</styleSheet>'
    )

    sheet_entries = []
    wb_rels = []
    ct_overrides = [
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]

    for idx, (title, _) in enumerate(sheets, start=1):
        safe_title = escape(title[:31])
        sheet_entries.append(f'<sheet name="{safe_title}" sheetId="{idx}" r:id="rId{idx}"/>')
        wb_rels.append(
            f'<Relationship Id="rId{idx}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        ct_overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )

    style_rid = len(sheets) + 1
    wb_rels.append(
        f'<Relationship Id="rId{style_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(sheet_entries)}</sheets>'
        '</workbook>'
    )

    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'{"".join(wb_rels)}'
        '</Relationships>'
    )

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        '</Relationships>'
    )

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'{"".join(ct_overrides)}'
        '</Types>'
    )

    with atomic_output(out_path) as tmp_path:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types_xml)
            zf.writestr("_rels/.rels", root_rels_xml)
            zf.writestr("xl/workbook.xml", workbook_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
            zf.writestr("xl/styles.xml", styles_xml)
            for idx, (_, df) in enumerate(sheets, start=1):
                zf.writestr(f"xl/worksheets/sheet{idx}.xml", _build_sheet_xml(df))


def export_monitor_excel(
    excel_path: Path,
    daily_csv: Path,
    intraday_csv: Path,
    max_intraday_rows: int = 2000,
) -> bool:
    """将日线与盘中 CSV 同步导出为格式化 Excel 工作簿（盘中表自动截断最新 max_intraday_rows 行防膨胀）。"""
    sheets: list[tuple[str, pd.DataFrame]] = []
    is_cn = "cn_" in excel_path.name.lower()
    intraday_title = "盘中实时记录(近2000条)" if is_cn else "盘中采样记录"

    if intraday_csv.exists():
        idf = read_recent_rows(intraday_csv, max_intraday_rows) if not is_cn and max_intraday_rows > 0 else pd.read_csv(intraday_csv)
        idf = idf.drop(columns=["observation_json"], errors="ignore")
        if not idf.empty:
            if max_intraday_rows > 0 and len(idf) > max_intraday_rows:
                idf = idf.tail(max_intraday_rows)
            idf = idf.iloc[::-1].reset_index(drop=True)  # 最新记录在最上面，打开即看
        sheets.append((intraday_title, idf))
    else:
        sheets.append((intraday_title, pd.DataFrame(columns=[
            "ts_et", "ts_local", "market_date", "total", "level", "regime",
            "calm_pct", "warning_pct", "panic_pct", "extreme_pct",
            "panic_confidence", "vix", "vix_term_ratio", "vvix",
            "drawdown_pct", "tech_drawdown_pct", "hy_spread", "fear_greed", "degraded",
        ])))

    if daily_csv.exists():
        ddf = pd.read_csv(daily_csv).drop(columns=["observation_json"], errors="ignore")
        if not ddf.empty:
            ddf = ddf.sort_values("date", ascending=False).reset_index(drop=True)
        sheets.append(("日线历史汇总", ddf))

    try:
        excel_path.parent.mkdir(exist_ok=True)
        _write_xlsx_stdlib(sheets, excel_path)
        return True
    except Exception as e:
        log.warning("导出 Excel 失败（可能文件正被占用）: %s", e)
        return False
