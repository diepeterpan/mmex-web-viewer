import html
import os
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus
from lupa import LuaRuntime

from app.settings import format_mmex_date, load_db_settings


_TAG_RE = re.compile(
    r"(?:<!--\s*|<\s*)(/?)\s*(TMPL_VAR|TMPL_LOOP|TMPL_IF|TMPL_UNLESS|TMPL_ELSE)\b([^>]*?)(?:\s*-->|>)",
    re.IGNORECASE,
)
_ATTR_RE = re.compile(r"""(\w+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")


def _parse_attrs(attr_str: str) -> Dict[str, str]:
    attrs: Dict[str, str] = {}
    s = attr_str.strip()
    for m in _ATTR_RE.finditer(s):
        key = m.group(1).upper()
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
        attrs[key] = val
    if "NAME" not in attrs and s:
        # Handle bare <TMPL_VAR foo> or <TMPL_LOOP CONTENTS>
        first_token = s.split()[0].strip("\"'")
        if first_token and "=" not in first_token:
            attrs["NAME"] = first_token
    return attrs


def _lookup(ctx_stack: List[Dict[str, Any]], name: str) -> Any:
    for ctx in reversed(ctx_stack):
        if name in ctx:
            return ctx[name]
        upper_name = name.upper()
        for k, v in ctx.items():
            if str(k).upper() == upper_name:
                return v
    return None


def _is_truthy(val: Any) -> bool:
    if val is None or val is False or val == "" or val == 0 or val == "0":
        return False
    if isinstance(val, (list, dict)) and len(val) == 0:
        return False
    return True


def _render_tokens(
    template: str,
    start: int,
    ctx_stack: List[Dict[str, Any]],
    stop_tags: Tuple[str, ...] = (),
) -> Tuple[str, int, Optional[str]]:
    out: List[str] = []
    pos = start

    while pos < len(template):
        m = _TAG_RE.search(template, pos)
        if not m:
            out.append(template[pos:])
            return "".join(out), len(template), None

        out.append(template[pos:m.start()])
        is_close = bool(m.group(1))
        tag = m.group(2).upper()
        attrs = _parse_attrs(m.group(3))
        pos = m.end()

        if is_close:
            if tag in stop_tags:
                return "".join(out), pos, f"/{tag}"
            continue

        if tag == "TMPL_ELSE":
            if "TMPL_ELSE" in stop_tags:
                return "".join(out), pos, "TMPL_ELSE"
            continue

        if tag == "TMPL_VAR":
            name = attrs.get("NAME", "")
            val = _lookup(ctx_stack, name)
            if val is None or val == "":
                text = attrs.get("DEFAULT", "")
            else:
                text = str(val)
            esc = attrs.get("ESCAPE", "NONE").upper()
            if esc in ("HTML", "1", "TRUE"):
                text = html.escape(text, quote=True)
            elif esc == "URL":
                text = quote_plus(text)
            out.append(text)

        elif tag == "TMPL_LOOP":
            name = attrs.get("NAME", "")
            body_start = pos
            depth = 1
            scan = pos
            body_end = len(template)
            while depth > 0:
                nm = _TAG_RE.search(template, scan)
                if not nm:
                    body_end = len(template)
                    pos = len(template)
                    break
                ntag = nm.group(2).upper()
                nclose = bool(nm.group(1))
                if ntag == "TMPL_LOOP":
                    depth += -1 if nclose else 1
                if depth == 0:
                    body_end = nm.start()
                    pos = nm.end()
                    break
                scan = nm.end()

            items = _lookup(ctx_stack, name)
            if isinstance(items, list):
                body = template[body_start:body_end]
                for item in items:
                    item_ctx = item if isinstance(item, dict) else {"VALUE": item}
                    rendered, _, _ = _render_tokens(body, 0, ctx_stack + [item_ctx])
                    out.append(rendered)

        elif tag in ("TMPL_IF", "TMPL_UNLESS"):
            name = attrs.get("NAME", "")
            cond = _is_truthy(_lookup(ctx_stack, name))
            if tag == "TMPL_UNLESS":
                cond = not cond

            true_branch, pos, stopped = _render_tokens(
                template, pos, ctx_stack, stop_tags=("TMPL_ELSE", tag)
            )
            false_branch = ""
            if stopped == "TMPL_ELSE":
                false_branch, pos, _ = _render_tokens(
                    template, pos, ctx_stack, stop_tags=(tag,)
                )

            out.append(true_branch if cond else false_branch)

    return "".join(out), pos, None


def render_htmltmpl(template_content: str, context: Dict[str, Any]) -> str:
    """Render an htmltmpl/HTML::Template string with TMPL_VAR, TMPL_LOOP, TMPL_IF, TMPL_UNLESS."""
    rendered, _, _ = _render_tokens(template_content, 0, [context])
    return rendered


def _lua_to_python(obj: Any) -> Any:
    if hasattr(obj, "keys"):
        keys = list(obj.keys())
        if keys and all(isinstance(k, int) for k in keys) and sorted(keys) == list(range(1, len(keys) + 1)):
            return [_lua_to_python(obj[k]) for k in range(1, len(keys) + 1)]
        return {str(k): _lua_to_python(obj[k]) for k in keys}
    return obj


def _show_lua_errors() -> bool:
    return os.getenv("REPORT_SHOW_LUA_ERRORS", "false").strip().lower() in ("1", "true", "yes")


def _custom_table_nowrap() -> bool:
    return os.getenv("REPORT_TABLE_NOWRAP", "false").strip().lower() in ("1", "true", "yes")


def _inject_mobile_viewport(
    rendered_html: str,
    banner_errors: Optional[List[Dict[str, str]]] = None,
    table_nowrap: Optional[bool] = None,
) -> str:
    # Rewrite desktop wxWebView virtual memory: assets to locally served /static/ files
    for asset in ("ChartNew.js", "sorttable.js", "master.css", "apexcharts.min.js", "jquery.min.js"):
        rendered_html = re.sub(
            rf"memory:{re.escape(asset)}",
            f"/static/{asset}",
            rendered_html,
            flags=re.IGNORECASE,
        )

    use_nowrap = _custom_table_nowrap() if table_nowrap is None else table_nowrap
    # Match MMEX Desktop ReportModel.cpp: custom GRM reports only receive HTMLSCALE via
    # <TMPL_VAR HTMLSCALE>; never force body { zoom: ... } (avoids scaling opt-out reports
    # like Fixed vs Variable Trends and avoids double-scaling opt-in templates).
    table_nowrap_style = " table th, table td { white-space: nowrap; }" if use_nowrap else ""
    report_layout_style = (
        "    <style>"
        "html, body { overflow-x: auto; -webkit-overflow-scrolling: touch; }"
        f"{table_nowrap_style}"
        "</style>\n"
    )
    mobile_shim = (
        '\n    <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '    <link rel="stylesheet" href="/static/master.css">\n'
        '    <script src="/static/report_snapshot.js"></script>\n'
        f"{report_layout_style}"
    )
    if "<head>" in rendered_html.lower():
        rendered_html = re.sub(r"(?i)<head>", f"<head>{mobile_shim}", rendered_html, count=1)
    else:
        rendered_html = mobile_shim + rendered_html

    if banner_errors:
        msgs = "\n\n".join(e.get("ERROR", "") for e in banner_errors if e.get("ERROR"))
        banner = (
            '<div id="mmex-lua-errors" style="background:#fef2f2;color:#991b1b;border:1px solid #fca5a5;'
            'padding:10px 14px;margin:8px;border-radius:6px;font-size:12px;display:flex;'
            'justify-content:space-between;align-items:flex-start;gap:10px;">'
            '<div><strong>Lua Report Error:</strong>'
            f'<pre style="white-space:pre-wrap;margin:4px 0 0;font-size:12px;color:#7f1d1d;">{html.escape(msgs)}</pre></div>'
            '<button type="button" onclick="this.parentElement.remove()" '
            'style="background:transparent;border:none;color:#991b1b;cursor:pointer;font-weight:700;">✕</button>'
            '</div>'
        )
        if re.search(r"<body[^>]*>", rendered_html, re.IGNORECASE):
            rendered_html = re.sub(r"(<body[^>]*>)", rf"\1{banner}", rendered_html, count=1, flags=re.IGNORECASE)
        else:
            rendered_html = banner + rendered_html

    return rendered_html


def _sanitize_iso_date(value: Optional[str], fallback: str) -> str:
    if value and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        return value.strip()
    return fallback


def _substitute_grm_params(sql_content: str, begin_date: Optional[str], end_date: Optional[str]) -> Tuple[str, str, str, str]:
    resolved_begin = _sanitize_iso_date(begin_date, "1900-01-01")
    resolved_end = _sanitize_iso_date(end_date, "2999-12-31")
    single_date = resolved_end if end_date else date.today().isoformat()
    only_year = single_date[:4]

    sql = sql_content.replace("&begin_date", resolved_begin)
    sql = sql.replace("&end_date", resolved_end)
    sql = sql.replace("&single_date", single_date)
    sql = sql.replace("&only_years", only_year)
    return sql, (begin_date or ""), (end_date or ""), single_date


def render_grm_report(
    conn,
    sql_content: str,
    lua_content: str,
    template_content: str,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
    report_name: str = "",
    table_nowrap: Optional[bool] = None,
) -> str:
    """Execute a REPORT_V1 SQL query, process rows via sandboxed Lua, and render the HTML template."""
    sql_to_run, disp_begin, disp_end, single_date = _substitute_grm_params(sql_content, begin_date, end_date)
    rows: List[Dict[str, Any]] = []
    columns_loop: List[Dict[str, str]] = []
    if sql_to_run and sql_to_run.strip():
        cur = conn.cursor()
        cur.execute(sql_to_run)
        if cur.description:
            columns_loop = [{"COLUMN": col[0]} for col in cur.description]
        rows = [dict(r) for r in cur.fetchall()]

    lua = LuaRuntime(unpack_returned_tuples=True)
    # Sandbox dangerous OS/filesystem primitives while keeping safe read-only time helpers
    lua.execute("""
        os = { date = os.date, time = os.time, clock = os.clock, difftime = os.difftime }
        io = nil
        package = nil
        require = nil
        dofile = nil
        loadfile = nil

        local _mmex_mt = {
            __index = {
                get = function(self, k)
                    local v = rawget(self, k)
                    if v == nil then return "" end
                    return v
                end,
                set = function(self, k, v)
                    if v == nil then v = "" end
                    rawset(self, k, v)
                end,
            }
        }
        function _mmex_wrap(t)
            return setmetatable(t, _mmex_mt)
        end
    """)

    contents: List[Dict[str, Any]] = []
    compile_errors: List[Dict[str, str]] = []
    runtime_errors: List[Dict[str, str]] = []
    g = lua.globals()
    wrap_fn = g._mmex_wrap
    result_table = wrap_fn(lua.table())

    if lua_content and lua_content.strip():
        lua_ok = True
        try:
            lua.execute(lua_content)
        except Exception as exc:
            lua_ok = False
            compile_errors.append({"ERROR": f"failed to doString: {exc}"})

        handle_record = g.handle_record if lua_ok else None
        complete = g.complete if lua_ok else None

        for row in rows:
            # Match MMEX ReportModel.cpp (q.GetAsString): NULL -> "" and values as strings
            str_row = {k: ("" if v is None else str(v)) for k, v in row.items()}
            lua_rec = wrap_fn(lua.table_from(str_row))
            if lua_ok and handle_record:
                try:
                    handle_record(lua_rec)
                except Exception as exc:
                    runtime_errors.append({"ERROR": f"failed to call handle_record: {exc}"})
            contents.append(_lua_to_python(lua_rec))

        if lua_ok and complete:
            try:
                complete(result_table)
            except Exception as exc:
                runtime_errors.append({"ERROR": f"failed to call complete: {exc}"})
    else:
        contents = [{k: ("" if v is None else v) for k, v in r.items()} for r in rows]

    show_errors = _show_lua_errors()
    template_errors = [] if show_errors else compile_errors
    banner_errors = (compile_errors + runtime_errors) if show_errors else []

    db_settings = load_db_settings(conn)
    date_fmt = db_settings["date_format"]

    # Match MMEX mm_html_template::load_context() & ReportModel.cpp root variables
    context: Dict[str, Any] = {}
    context.update(db_settings["infotable"])
    for k, v in db_settings["base_currency"].items():
        if v is not None:
            context[k] = v
    context["INFOTABLE"] = db_settings["infotable_loop"]
    context.update(
        {
            "CONTENTS": contents,
            "COLUMNS": columns_loop,
            "ERRORS": template_errors,
            "REPORTNAME": report_name,
            "TODAY": format_mmex_date(date.today().isoformat(), date_fmt),
            "BEGIN_DATE": format_mmex_date(disp_begin, date_fmt) if disp_begin else "",
            "END_DATE": format_mmex_date(disp_end, date_fmt) if disp_end else "",
            "SINGLE_DATE": format_mmex_date(single_date, date_fmt),
            "SINGLE_TIME": datetime.now().strftime("%H:%M:%S"),
            "ONLY_YEARS": single_date[:4],
            "HTMLSCALE": str(db_settings["html_scale"]),
            "LANGUAGE": str(db_settings["infotable"].get("LANGUAGE", "english")),
            "FILESEPARATOR": os.sep.replace("\\", "\\\\"),
            "ATTACHMENTSFOLDER": "",
        }
    )
    for k, v in _lua_to_python(result_table).items():
        context[k] = v

    rendered_html = render_htmltmpl(template_content, context)
    return _inject_mobile_viewport(
        rendered_html,
        banner_errors=banner_errors,
        table_nowrap=table_nowrap,
    )
