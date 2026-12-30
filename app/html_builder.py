import html
import json
import math
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.settings import format_mmex_date

COLOR_CREDIT = "#50B381"
COLOR_DEBIT = "#f12121"
COLOR_DELTA = "#008FFB"
COLOR_PERF = "#FF6307"
COLOR_FORECOLOR = "#373D3F"
COLOR_PALETTE = [
    "#008FFB", "#00E396", "#FEB019", "#FF4560", "#775DD0", "#3F51B5", "#03A9F4",
    "#4CAF50", "#F9CE1D", "#FF9800", "#33B2DF", "#546E7A", "#D4526E", "#13D8AA",
    "#A5978B", "#4ECDC4", "#81D4FA", "#546E7A", "#FD6A6A", "#2B908F", "#F9A3A4",
    "#90EE7E", "#FA4443", "#69D2E7", "#449DD1", "#F86624",
]


def _currency_precision(currency: Optional[Dict[str, Any]]) -> int:
    scale = (currency or {}).get("SCALE")
    try:
        scale_int = int(scale) if scale is not None else 100
    except (ValueError, TypeError):
        scale_int = 100
    return 2 if scale_int <= 0 else max(0, min(4, round(math.log10(scale_int))))


def format_currency(
    value: float,
    currency: Optional[Dict[str, Any]] = None,
    with_symbol: bool = False,
) -> str:
    """Format a number using MMEX CURRENCYFORMATS_V1 DECIMAL_POINT, GROUP_SEPARATOR, and SCALE."""
    cur = currency or {}
    decimals = _currency_precision(cur)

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


def format_date_heading(
    begin_date: Optional[str],
    end_date: Optional[str],
    date_format: str = "%Y-%m-%d",
) -> str:
    """Format MMEX mmHTMLBuilder::displayDateHeading() string."""
    b = (begin_date or "").strip()
    e = (end_date or "").strip()
    if not b and not e:
        return "Over Time"
    b_disp = format_mmex_date(b, date_format) if b else "Past"
    e_disp = format_mmex_date(e, date_format) if e else "Future"
    return f"From {b_disp} till {e_disp}"


def money_cell(
    value: float,
    currency: Optional[Dict[str, Any]] = None,
    with_symbol: bool = False,
    bold: bool = False,
) -> str:
    """Render a right-aligned money <td> with MMEX sorttable_customkey."""
    formatted = html.escape(format_currency(value, currency, with_symbol=with_symbol))
    inner = f"<strong>{formatted}</strong>" if bold else formatted
    return f"<td class='money' sorttable_customkey='{value:.6f}'>{inner}</td>"


def date_cell(iso_date: str, date_format: str = "%Y-%m-%d") -> str:
    """Render a date <td> with ISO sorttable_customkey."""
    disp = html.escape(format_mmex_date(iso_date, date_format))
    key = html.escape((iso_date or "")[:10])
    return f"<td class='text-left' sorttable_customkey='{key}'>{disp}</td>"


def month_cell(year: int, month: int) -> str:
    """Render a 'YYYY Month' <td> with YYYYMM sorttable_customkey matching mmHTMLBuilder::addTableCellMonth."""
    import calendar as _cal
    m_name = _cal.month_name[month] if 1 <= month <= 12 else ""
    key = year * 100 + (month - 1)
    return f"<td sorttable_customkey='{key}'>{year} {html.escape(m_name)}</td>"


def build_mmex_chart(
    chart_type: str,
    series: List[Any],
    labels: Optional[List[str]] = None,
    title: str = "",
    colors: Optional[List[str]] = None,
    currency: Optional[Dict[str, Any]] = None,
    precision: Optional[int] = None,
) -> Dict[str, Any]:
    """Build an MMEX mmHTMLBuilder::addChart()-compatible ApexCharts specification."""
    ctype = chart_type.upper()
    prec = _currency_precision(currency) if precision is None else max(0, int(precision))
    lbls = list(labels or [])
    palette = list(colors) if colors else list(COLOR_PALETTE)

    gtype = "line"
    gseries_type = "category"
    stacked = False
    chart_width = "95%"
    if ctype == "PIE":
        gtype = "pie"
        chart_width = "100%"
    elif ctype == "DONUT":
        gtype = "donut"
        if len(lbls) < 5:
            chart_width = "70%"
    elif ctype == "BAR":
        gtype = "bar"
        if len(lbls) < 5:
            chart_width = "70%"
    elif ctype == "LINE_DATETIME":
        gtype = "line"
        gseries_type = "datetime"
    elif ctype == "STACKEDAREA":
        gtype = "area"
        stacked = True
        if len(lbls) < 5:
            chart_width = "70%"
    elif ctype == "STACKEDBARLINE":
        gtype = "line"
        stacked = True
        if len(lbls) < 5:
            chart_width = "70%"
    elif ctype == "BARLINE":
        gtype = "line"
        if len(lbls) < 5:
            chart_width = "70%"
    elif ctype == "RADAR":
        gtype = "radar"
        if len(lbls) < 5:
            chart_width = "70%"

    chart_obj: Dict[str, Any] = {
        "animations": {"enabled": False},
        "type": gtype,
        "width": chart_width,
        "foreColor": COLOR_FORECOLOR,
        "toolbar": {"tools": {"download": False}},
    }
    if ctype in ("PIE", "DONUT"):
        chart_obj["height"] = 460
    else:
        chart_obj["height"] = "auto"
    if stacked:
        chart_obj["stacked"] = True

    cfg: Dict[str, Any] = {
        "chart": chart_obj,
        "colors": palette,
        "legend": {"show": True, "position": "right"} if ctype in ("PIE", "DONUT") else {"show": True},
        "_mmex_precision": prec,
        "_mmex_ctype": ctype,
    }
    if title:
        cfg["title"] = {"text": title}

    if ctype in ("PIE", "DONUT"):
        raw_vals = [round(float(v), prec) for v in series]
        abs_vals = [abs(v) for v in raw_vals]
        cfg["series"] = abs_vals
        cfg["labels"] = lbls
        cfg["plotOptions"] = {"pie": {"customScale": 0.85}}
        cfg["dataLabels"] = {
            "enabled": True,
            "style": {"fontSize": "14px"},
            "dropShadow": {"enabled": False},
        }
        cfg["_mmex_pie_values"] = raw_vals
    else:
        cfg["series"] = series
        if ctype in ("BARLINE", "STACKEDBARLINE"):
            cfg["labels"] = lbls
            cfg["xaxis"] = {"type": "category", "labels": {"hideOverlappingLabels": True}}
            line_indices = [
                idx for idx, s in enumerate(series) if isinstance(s, dict) and s.get("type") == "line"
            ]
            if line_indices:
                cfg["dataLabels"] = {"enabled": True, "enabledOnSeries": line_indices}
            else:
                cfg["dataLabels"] = {"enabled": False}
            cfg["stroke"] = {"width": [3 if isinstance(s, dict) and s.get("type") == "line" else 0 for s in series]}
        else:
            cfg["xaxis"] = {
                "type": gseries_type,
                "categories": lbls,
                "labels": {"hideOverlappingLabels": True},
            }
            if ctype == "BAR" and len(lbls) > 10:
                cfg["dataLabels"] = {"enabled": False}
            elif ctype in ("LINE", "LINE_DATETIME"):
                cfg["stroke"] = {"curve": "straight", "width": 3}

    return cfg


def render_table(
    headers: List[str],
    rows_html: str,
    footer_html: str = "",
    right_cols: Optional[set] = None,
    sortable: bool = True,
) -> str:
    """Render an MMEX .table.table-bordered.report-table grid inside a .shadow card."""
    right_set = right_cols or {
        "Total", "Overall", "Difference", "Cumulative", "Cumulative Difference",
        "Amount", "Income", "Incomes", "Expenses", "Net", "Net flow",
        "Balance", "Budget", "Actual", "Value", "Shares", "Count",
    }
    ths = "".join(
        f'<th class="text-right">{h}</th>' if h in right_set else f"<th>{h}</th>"
        for h in headers
    )
    cls = "sortable table table-bordered report-table" if sortable else "table table-bordered report-table"
    return (
        '<div class="shadow">'
        f'<table class="{cls}">'
        f"<thead><tr>{ths}</tr></thead>"
        f"<tbody>{rows_html}</tbody>"
        f"{footer_html}"
        "</table></div>"
    )


def _render_chart_script(div_id: str, cfg: Dict[str, Any]) -> str:
    precision = int(cfg.get("_mmex_precision", 2))
    ctype = str(cfg.get("_mmex_ctype", ""))
    pie_vals = cfg.get("_mmex_pie_values")
    clean_cfg = {k: v for k, v in cfg.items() if not k.startswith("_mmex_")}
    chart_json = json.dumps(clean_cfg)
    pie_json = json.dumps(pie_vals) if pie_vals is not None else "null"

    return f"""
<script>
(function() {{
  if (typeof ApexCharts === 'undefined') return;
  var el = document.querySelector('#{div_id}');
  if (!el) return;
  var opts = {chart_json};
  var pieRaw = {pie_json};
  var prec = {precision};
  opts.tooltip = Object.assign({{}}, opts.tooltip || {{}}, {{
    theme: 'dark',
    y: {{
      formatter: function(value) {{
        if (typeof value !== 'number') return value;
        return value.toLocaleString(undefined, {{ minimumFractionDigits: prec, maximumFractionDigits: prec }});
      }}
    }}
  }});
  if ({json.dumps(ctype in ("PIE", "DONUT"))} && pieRaw) {{
    opts.legend = Object.assign({{}}, opts.legend || {{}}, {{
      show: true,
      formatter: function(seriesName, o) {{
        var pct = (+o.w.globals.seriesPercent[o.seriesIndex]).toFixed(1);
        var val = Number(pieRaw[o.seriesIndex] || 0).toLocaleString(undefined, {{
          minimumFractionDigits: prec, maximumFractionDigits: prec
        }});
        return ['<strong>' + pct + '%&nbsp;' + val + '&nbsp;</strong>', seriesName];
      }}
    }});
  }}
  if ({json.dumps(ctype in ("BARLINE", "STACKEDBARLINE"))} && opts.dataLabels && opts.dataLabels.enabled) {{
    opts.dataLabels.formatter = function(value) {{
      if (typeof value !== 'number') return value;
      return value.toLocaleString(undefined, {{ minimumFractionDigits: prec, maximumFractionDigits: prec }});
    }};
  }}
  var chart = new ApexCharts(el, opts);
  chart.render();
}})();
</script>"""


def render_report_document(
    title: str,
    subtitle: str,
    body_html: str,
    settings: Dict[str, Any],
    chart_config: Optional[Dict[str, Any]] = None,
    show_chart: bool = True,
    charts: Optional[List[Dict[str, Any]]] = None,
    date_heading: str = "",
    start_day: int = 1,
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
    date_head_html = f"<h4>{html.escape(date_heading)}</h4>" if date_heading else ""
    start_day_html = f"<h5>User specified start day: {int(start_day)}</h5>" if start_day and int(start_day) > 1 else ""
    cur_html = f"<h5>Currency: {html.escape(cur_symbol)}</h5>" if cur_symbol else ""
    sub_html = f"<footer>{html.escape(subtitle)}</footer>" if subtitle else ""

    chart_list: List[Dict[str, Any]] = []
    if show_chart:
        if charts:
            chart_list.extend(charts)
        elif chart_config:
            chart_list.append(chart_config)

    chart_blocks = []
    chart_scripts = []
    for idx, cfg in enumerate(chart_list):
        div_id = "mmex-chart" if idx == 0 else f"mmex-chart-{idx}"
        ctype = str(cfg.get("_mmex_ctype") or "").upper()
        if ctype in ("PIE", "DONUT"):
            chart_blocks.append(f'<div class="shadowGraph"><div id="{div_id}" class="chart-pie"></div></div>')
        else:
            chart_blocks.append(f'<div class="shadowGraph"><div id="{div_id}" class="chart-wrap"></div></div>')
        chart_scripts.append(_render_chart_script(div_id, cfg))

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
  <script src="/static/report_snapshot.js"></script>
  <style>
    table.sortable thead {{ cursor: default; }}
    body {{ font-size: {html_scale}%; margin: 8px; }}
    .container-fluid {{ width: 100%; }}
    .shadow {{ overflow-x: auto; -webkit-overflow-scrolling: touch; }}
    .shadowGraph .apexcharts-legend {{ overflow-y: auto !important; max-height: 420px !important; }}
    .chart-wrap {{ max-width: 1100px; margin: 0 auto; }}
    .chart-pie {{ max-width: 800px; min-height: 460px; margin: 0 auto; }}
    @media (max-width: 768px) {{
      .chart-wrap, .chart-pie {{ max-width: 100%; }}
    }}
    .shadowTitle header h2 {{ margin-top: 4px; }}
    .shadowTitle aside {{ text-align: right; font-size: 13px; }}
    .shadowTitle aside h2 {{ margin: 4px 0 6px; font-size: 18px; }}
    .shadowTitle aside h4 {{ margin: 2px 0 4px; font-size: 14px; font-weight: 600; }}
    .shadowTitle aside h5 {{ margin: 2px 0; font-size: 12px; font-weight: 400; color: #475569; }}
    .shadowTitle footer {{ font-size: 13px; margin-top: 12px; }}
    .report-table th {{ background-color: #d9e8e1; }}
    table th, table td {{ white-space: nowrap; }}
    .money {{ text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }}
    .neg-money {{ color: #ff0000; }}
    .toggle-bar {{ display: flex; gap: 8px; margin: 4px 0 10px; align-items: center; }}
    .toggle-bar button, .back-link {{
      background: #449d44; color: #fff; border: 1px solid #398439;
      border-radius: 4px; padding: 4px 10px; font-size: 12px; cursor: pointer; text-decoration: none;
    }}
    .toggle-bar button:hover, .back-link:hover {{ background: #398439; color: #fff; text-decoration: none; }}
    tr.toggle td a {{ cursor: pointer; color: #428bca; text-decoration: none; }}
    tr.toggle td a:hover {{ color: #2a6496; text-decoration: underline; }}
    .report-table td a.drill-link {{ color: #428bca; text-decoration: none; }}
    .report-table td a.drill-link:hover {{ color: #2a6496; text-decoration: underline; }}
    .detail-card {{ padding: 12px 16px; }}
    .detail-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px 18px; font-size: 13px; }}
    .detail-item label {{ display: block; font-size: 11px; color: #64748b; text-transform: uppercase; letter-spacing: 0.03em; }}
    .detail-item span {{ font-weight: 600; color: #0f172a; }}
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
        {date_head_html}
        {start_day_html}
        {cur_html}
        <h5>Report Generated {html.escape(gen_date)} {html.escape(gen_time)}</h5>
      </aside>
    </div>
    {"".join(chart_blocks)}
    {body_html}
  </div>
  {"".join(chart_scripts)}
  <script>
    function expandAllToggles() {{
      if (typeof jQuery === 'undefined') return;
      jQuery('tr.toggle td a').each(function() {{
        var t = jQuery(this).text();
        if (t) jQuery(this).text('\u2212' + t.slice(1));
      }});
      jQuery('tr.toggle, tr.xtoggle').show();
    }}

    function collapseAllToggles() {{
      if (typeof jQuery === 'undefined') return;
      jQuery('tr.toggle td a').each(function() {{
        var t = jQuery(this).text();
        if (t) jQuery(this).text('+' + t.slice(1));
      }});
      jQuery("tr.toggle[data-row-pid!='0.']").hide();
      jQuery('tr.xtoggle').hide();
    }}

    if (typeof jQuery !== 'undefined' && jQuery('tr.toggle').length) {{
      jQuery('tr.toggle').on('click', function() {{
        var link = jQuery('td a', this);
        var text = link.text();
        var rowId = jQuery(this).data('row-id');
        if (jQuery("tr[data-row-pid='" + rowId + "']").is(':hidden')) {{
          jQuery("tr[data-row-pid='" + rowId + "']").show();
          if (text) link.text('\u2212' + text.slice(1));
        }} else {{
          if (text) link.text('+' + text.slice(1));
          jQuery("tr[data-row-pid^='" + rowId + "']").each(function() {{
            if (jQuery(this).hasClass('toggle')) {{
              var sub = jQuery('td a', this);
              var st = sub.text();
              if (st) sub.text('+' + st.slice(1));
            }}
            jQuery(this).hide();
          }});
        }}
      }});
      collapseAllToggles();
    }}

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
