import html
import json
import math
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.settings import format_mmex_date


def format_currency(
    value: float,
    currency: Optional[Dict[str, Any]] = None,
    with_symbol: bool = False,
) -> str:
    """Format a number using MMEX CURRENCYFORMATS_V1 DECIMAL_POINT, GROUP_SEPARATOR, and SCALE."""
    cur = currency or {}
    scale = cur.get("SCALE")
    try:
        scale_int = int(scale) if scale is not None else 100
    except (ValueError, TypeError):
        scale_int = 100
    decimals = 2 if scale_int <= 0 else max(0, min(4, round(math.log10(scale_int))))

    dec_pt = cur.get("DECIMAL_POINT") if cur.get("DECIMAL_POINT") not in (None, "") else "."
    grp_sep = cur.get("GROUP_SEPARATOR") if cur.get("GROUP_SEPARATOR") is not None else " "

    formatted = f"{value:,.{decimals}f}"
    # Replace Python's ',' group sep and '.' decimal point with MMEX DB settings
    int_part, _, frac_part = formatted.partition(".")
    int_part = int_part.replace(",", grp_sep)
    num_str = f"{int_part}{dec_pt}{frac_part}" if frac_part else int_part

    if with_symbol:
        pfx = str(cur.get("PFX_SYMBOL") or "")
        sfx = str(cur.get("SFX_SYMBOL") or "")
        return f"{pfx}{num_str}{sfx}".strip()
    return num_str


def render_table(headers: List[str], rows_html: str, footer_html: str = "", right_cols: Optional[set] = None) -> str:
    """Render an MMEX .table.table-bordered.report-table grid inside a .shadow card."""
    right_set = right_cols or {
        "Total", "Difference", "Cumulative Difference", "Amount", "Income", "Expenses",
        "Net", "Balance", "Budget", "Actual", "Value", "Shares", "Count",
    }
    ths = "".join(
        f'<th class="text-right">{html.escape(h)}</th>' if h in right_set else f"<th>{html.escape(h)}</th>"
        for h in headers
    )
    return (
        '<div class="shadow">'
        '<table class="sortable table table-bordered report-table">'
        f"<thead><tr>{ths}</tr></thead>"
        f"<tbody>{rows_html}</tbody>"
        f"{footer_html}"
        "</table></div>"
    )


def render_report_document(
    title: str,
    subtitle: str,
    body_html: str,
    settings: Dict[str, Any],
    chart_config: Optional[Dict[str, Any]] = None,
    show_chart: bool = True,
) -> str:
    """Render a full MMEX HTML report using official master.css, .shadowTitle, .shadowGraph, and ApexCharts."""
    date_fmt = settings.get("date_format", "%Y-%m-%d")
    username = settings.get("username", "")
    base_cur = settings.get("base_currency") or {}
    cur_symbol = str(base_cur.get("CURRENCY_SYMBOL") or base_cur.get("PFX_SYMBOL") or "")
    html_scale = settings.get("html_scale", 100)

    now = datetime.now()
    gen_date = format_mmex_date(now.date().isoformat(), date_fmt)
    gen_time = now.strftime("%H:%M:%S")

    user_html = f"<h2>{html.escape(username)}</h2>" if username else ""
    cur_html = f"Currency: {html.escape(cur_symbol)}<br>" if cur_symbol else ""
    sub_html = f"<footer>{html.escape(subtitle)}</footer>" if subtitle else ""

    chart_block = ""
    chart_script = ""
    if show_chart and chart_config:
        chart_block = '<div class="shadowGraph"><div id="mmex-chart" style="min-height:320px;"></div></div>'
        chart_json = json.dumps(chart_config)
        chart_script = f"""
<script>
(function() {{
  if (typeof ApexCharts !== 'undefined') {{
    var el = document.querySelector('#mmex-chart');
    if (el) {{
      var chart = new ApexCharts(el, {chart_json});
      chart.render();
    }}
  }}
}})();
</script>"""

    return f"""<!DOCTYPE html>
<html>
<head>
  <meta http-equiv="Content-Type" content="text/html; charset=UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)} - Report</title>
  <link href="/static/master.css" rel="stylesheet">
  <script src="/static/apexcharts.min.js"></script>
  <script src="/static/sorttable.js"></script>
  <script src="/static/jquery.min.js"></script>
  <style>
    html, body {{ overflow-x: auto; -webkit-overflow-scrolling: touch; }}
    table.sortable thead {{ cursor: default; }}
    body {{ font-size: {html_scale}%; margin: 8px; }}
    .container-fluid {{ min-width: 100%; width: max-content; }}
    .shadowTitle header h2 {{ margin-top: 4px; }}
    .shadowTitle aside {{ text-align: right; font-size: 13px; }}
    .shadowTitle aside h2 {{ margin: 4px 0 6px; font-size: 18px; }}
    .shadowTitle footer {{ font-size: 13px; margin-top: 12px; }}
    .report-table th {{ background-color: #d9e8e1; }}
    table th, table td {{ white-space: nowrap; }}
    .money {{ text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }}
    .neg-money {{ color: #ff0000; }}
  </style>
</head>
<body>
  <div class="container-fluid">
    <div class="shadowTitle">
      <header>
        <h2>{html.escape(title)}</h2>
        {sub_html}
      </header>
      <aside>
        {user_html}
        {cur_html}Report Generated {html.escape(gen_date)} {html.escape(gen_time)}
      </aside>
    </div>
    {chart_block}
    {body_html}
  </div>
  {chart_script}
  <script>
    var elements = document.getElementsByClassName('money');
    for (var i = 0; i < elements.length; i++) {{
      elements[i].style.textAlign = 'right';
      if (elements[i].innerHTML.indexOf('-') > -1) {{
        elements[i].style.color = '#ff0000';
      }}
    }}
  </script>
</body>
</html>"""
