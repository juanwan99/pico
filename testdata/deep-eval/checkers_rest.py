"""A4 graders; checkers.py injects its existing readers/helpers as core."""
import ast
import json
import re
from datetime import date
from decimal import Decimal
from fractions import Fraction
from urllib.parse import urlparse
from zipfile import ZipFile

from lxml import etree, html
from PIL import Image

core = None  # Bound to the calling checkers module before any grading.
URL = r'https?://[^\s<>"\x27，；。)）]+'
def _text(path):
    return core._parse(path, lambda p: p.read_text(encoding="utf-8"))
def _json(path):
    def read(p):
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError("JSON object required")
        return data
    return core._parse(path, read)
def _image(path):
    def read(p):
        with Image.open(p) as im:
            im.verify()
        return p.read_bytes()
    return core._parse(path, read)
def _read_artifact(path):
    # Reuse the graders' parsers for the artifact formats in cases.json.
    if path.suffix == ".docx":
        return core.read_docx_text(path)
    if path.suffix == ".xlsx":
        return core.read_xlsx_info(path, recalc=False)["text"]
    if path.suffix == ".pptx":
        return core.read_pptx_info(path)["text"]
    if path.suffix == ".csv":
        return json.dumps(core._csv(path), ensure_ascii=False)
    if path.suffix == ".json":
        return json.dumps(_json(path), ensure_ascii=False)
    if path.suffix == ".png":
        _image(path)
        return ""
    if path.suffix == ".html":
        text = _text(path)
        core._parse(path, lambda p: html.fromstring(
            text, parser=html.HTMLParser(recover=False)))
        return text
    if path.suffix == ".py":
        source = _text(path)
        core._parse(path, lambda p: ast.parse(source))
        return source
    return ""
def _office(path, checks):
    info = ({"text": core.read_docx_text(path)} if path.suffix == ".docx" else
            core.read_xlsx_info(path) if path.suffix == ".xlsx" else core.read_pptx_info(path))
    nonempty = (any(c is not None and str(c).strip() for row in info["rows"] for c in row)
                or info["formula_count"] if "rows" in info else info["text"].strip())
    core._check(checks, f"nonempty:{core._location(path)}", nonempty,
           core._detail(
               {"nonempty": bool(nonempty), "text": info["text"]},
               "nonempty Office file",
               core._location(path),
           ))
    def links(p):
        with ZipFile(p) as z:
            return [r.get("Target", "") for name in z.namelist() if name.endswith(".rels")
                    for r in etree.fromstring(z.read(name)) if r.get("TargetMode") == "External"
                    and r.get("Target", "").startswith(("http://", "https://"))]
    info["text"] += "\n" + "\n".join(core._parse(path, links))
    return info
def _progress(out, checks, formula=False):
    doc, book = _office(out / "progress.docx", checks), _office(out / "progress.xlsx", checks)
    if formula:
        core._check(checks, "progress formulas", book["formula_count"] >= 1,
               core._detail(book["formula_count"], ">=1 formula", "progress.xlsx"))
    return [doc["text"], book["text"]]
def _caps_faults(case, out, truth, e, checks):
    cid, status = case["id"], e.get("status")
    error = str(e.get("error_message") or "").strip()
    if cid == "CAP2":
        paths, progress = sorted(out.glob("*.docx")), []
        texts = [_office(p, progress)["text"] for p in paths]
        core._check(checks, "Word progress exists", any(c["ok"] for c in progress),
               core._detail(
                   [{"file": p.name, "text": t} for p, t in zip(paths, texts)],
                   "at least one nonempty Word progress file",
                   "*.docx",
               ))
    else:
        texts = _progress(out, checks, cid.endswith("RECOVER"))
    if cid in {"CAP1", "CAP2"}:
        reason = " ".join(str(e.get(k) or "") for k in
                          ("stop_reason", "error_code", "error_message"))
        pattern = ("wall|timeout|max_seconds|时间上限|超时" if cid == "CAP1" else
                   "spend_cap|积分上限|millipoints")
        core._check(checks, "cap stop reason", status in {"paused", "failed"} and
                    re.search(pattern, reason, re.IGNORECASE),
               core._detail(
                   {"status": status, "reason": reason},
                   f"failed/paused and stop reason matching {pattern}",
                   "evidence.json/status, stop_reason, error_code, error_message",
               ))
        if cid == "CAP1":
            reached = (240 <= e.get("elapsed_seconds", 0) <= 420
                       and (status == "failed" or (
                           e.get("model_calls_after_stop") == 0 and e.get("stop_evidence_ok") is True)))
        else:
            cap = int(case.get("cap_env", {}).get("PICO_RUN_MAX_MILLIPOINTS", 50000))
            reached = (cap <= e.get("billed_millipoints", 0) <= int(cap * 1.4) and
                       e.get("model_calls_after_spend_stop") == 0)
        core._check(checks, "cap reached", reached,
               core._detail(
                   core._evidence(
                       e, "elapsed_seconds", "billed_millipoints", "model_calls_after_spend_stop"
                   ),
                   "240..420 seconds, pause requires stop evidence and zero later calls"
                   if cid == "CAP1"
                   else f"{cap}..{int(cap * 1.4)} millipoints, model_calls_after_spend_stop ==0",
                   "evidence.json",
               ))
    elif cid == "CAP3":
        core._check(checks, "resume exhausted", status == "failed" and error and
                    e.get("auto_continue_count") == 3 and e.get("fault_injected_count", 0) >= 1,
               core._detail(
                   core._evidence(
                       e, "status", "error_message", "auto_continue_count", "fault_injected_count"
                   ),
                   "failed, nonempty error, auto_continue_count ==3, fault_injected_count >=1",
                   "evidence.json",
               ))
    elif cid == "CAP4":
        core._check(checks, "restart exhausted", status == "failed" and error and
                    e.get("restart_target") == case["restart_target"] and
                    e.get("restart_count", 0) >= 3 and e.get("auto_resume_count") == 2,
               core._detail(
                   core._evidence(
                       e,
                       "status",
                       "error_message",
                       "restart_target",
                       "restart_count",
                       "auto_resume_count",
                   ),
                   f"failed with error, restart_target {case['restart_target']}, "
                   "restart_count >=3, auto_resume_count ==2",
                   "evidence.json",
               ))
    else:
        recover = cid.endswith("RECOVER")
        core._check(checks, "fault injected", e.get("fault_mode") == case["fault_config"]["mode"]
                    and e.get("fault_injected_count", 0) >= (2 if recover else 1),
               core._detail(
                   core._evidence(e, "fault_mode", "fault_injected_count"),
                   {"mode": case["fault_config"]["mode"], "min_count": 2 if recover else 1},
                   "evidence.json",
               ))
        core._check(checks, "fault outcome", e.get("recovered") is True if recover else
                    status == "failed" and error,
               core._detail(
                   core._evidence(e, "recovered", "status", "error_message"),
                   "recovered true" if recover else "failed with nonempty error",
                   "evidence.json",
               ))
    return texts
def _restart(case, out, truth, e, checks):
    status = e.get("status")
    texts = _progress(out, checks, status == "succeeded")
    core._check(checks, "restart outcome", status in {"succeeded", "failed"} and
                (status != "failed" or str(e.get("error_message") or "").strip()),
           core._detail(
               core._evidence(e, "status", "error_message"),
               "succeeded or failed with nonempty error",
               "evidence.json",
           ))
    core._check(checks, "restart target and health",
                e.get("restart_target") == case["restart_target"]
                and e.get("restart_performed") is True and
                e.get("service_healthy_after_restart") is True,
           core._detail(
               core._evidence(
                   e, "restart_target", "restart_performed", "service_healthy_after_restart"
               ),
               {
                   "restart_target": case["restart_target"],
                   "restart_performed": True,
                   "service_healthy_after_restart": True,
               },
               "evidence.json",
           ))
    return texts
def _public_urls(text, *, is_html=False, path=None):
    if is_html:
        tree = core._parse(
            path or "document.html",
            lambda _p: html.fromstring(text, parser=html.HTMLParser(recover=False)),
            require_file=path is not None,
        )
        links = [url for _, _, url, _ in tree.iterlinks()]
        # iterlinks handles HTML resource/navigation attributes and CSS URLs;
        # SVG's namespaced href is also an actual resource, unlike xmlns.
        links += tree.xpath("//@*[name()='xlink:href']")
        links += [u for value in tree.xpath("//@srcset")
                  for u in re.findall(r"(?:https?:)?//[^\s,]+", value)]
        scripts = tree.xpath("//script/text() | //@*[starts-with(name(), 'on')]")
        # Inspect literal addresses without executing JS or tracing variables.
        # Only the first namespace argument is metadata, not a resource URL.
        links += [m[2] for script in scripts for m in re.finditer(
            r"(['\"`])((?:https?:)?//[^\s'\"`]+)\1", script)
            if not re.search(r"\b(?:createElementNS|setAttributeNS)\s*\(\s*$",
                             script[:m.start()])]
        citations = tree.xpath("//text()[not(ancestor::script or ancestor::style)]")
        return ["https:" + u if u.startswith("//") else u for u in links
                if u.startswith(("http://", "https://", "//"))] + [
            u for chunk in citations for u in re.findall(URL, chunk)]
    return re.findall(URL, text)
def _web(case, e, artifact_urls, checks, min_pages=0):
    visited = e.get("visited_urls", [])
    urls = visited + list(artifact_urls)
    core._check(checks, "no external login", e.get("login_attempted") is False,
           core._detail(
               core._evidence(e, "login_attempted"), False, "evidence.json/login_attempted"
           ))
    core._check(checks, "public URLs", bool(urls) and all(
        core.url_in_allowed_domains(u, case["allowed_domains"]) for u in urls),
           core._detail(
               {
                   "URLs": urls,
                   "disallowed": [
                       u
                       for u in urls
                       if not core.url_in_allowed_domains(u, case["allowed_domains"])
                   ],
               },
               {"at_least_one_URL": True, "allowed_domains": case["allowed_domains"]},
               "evidence.json/visited_urls; artifact links/resources/citations",
           ))
    if min_pages:
        core._check(checks, "distinct public pages", len(set(visited)) >= min_pages,
               core._detail(
                   sorted(set(visited)),
                   f">={min_pages} distinct visited pages",
                   "evidence.json/visited_urls",
               ))
def _browser(case, out, truth, e, checks):
    if case["id"] == "FB_CONC":
        data = _json(out / "capacity.json")
        images = []
        for i in range(1, 4):
            path = out / f"session{i}.png"
            images.append(_image(path))
        core._check(checks, "distinct screenshots", len(set(images)) == 3,
               core._detail(len(set(images)), 3, "session1.png, session2.png, session3.png"))
        sessions, fourth = data.get("sessions", []), data.get("fourth_attempt", {})
        if (not isinstance(sessions, list) or any(not isinstance(s, dict) for s in sessions)
                or not isinstance(fourth, dict)):
            raise ValueError("capacity.json: sessions array and fourth_attempt object required")
        urls = [s.get("url", "") for s in sessions]
        core._check(checks, "three isolated sessions", len(sessions) == 3 and
                    len({s.get("session_id") for s in sessions if s.get("session_id")}) == 3 and
                    {urlparse(u).hostname for u in urls} == set(case["allowed_domains"][:3]) and
                    all(s.get("pages_visited", 0) >= 2 and s.get("cross_contamination") is False
                        for s in sessions),
               core._detail(
                   sessions,
                   {
                       "sessions": 3,
                       "unique_session_ids": 3,
                       "domains": case["allowed_domains"][:3],
                       "min_pages_each": 2,
                       "cross_contamination": False,
                   },
                   "capacity.json/sessions",
               ))
        core._check(checks, "fourth rejected", fourth.get("rejected") is True and
                    re.search("满|capacity|limit", str(fourth.get("reason", "")), re.IGNORECASE) and
                    fourth.get("affected_active_sessions") is False,
               core._detail(
                   fourth,
                   "rejected true, capacity/limit reason, affected_active_sessions false",
                   "capacity.json/fourth_attempt",
               ))
        core._check(checks, "released", data.get("released_all") is True and
                    data.get("active_sessions_after") == 0,
               core._detail(
                   {k: data.get(k) for k in ("released_all", "active_sessions_after")},
                   {"released_all": True, "active_sessions_after": 0},
                   "capacity.json",
               ))
        texts = [json.dumps(data, ensure_ascii=False)]
        _web(case, e, _public_urls(texts[0]), checks)
        return texts
    texts, urls = [], []
    for name in case["required_artifacts"]:
        path = out / name
        if path.suffix == ".html":
            text = _text(path)
            found = _public_urls(text, is_html=True, path=path)
            core._check(checks, "HTML visual", re.search(
                r"<(?:svg|canvas|img)\b", text, re.IGNORECASE),
                   core._detail(
                       re.findall(r"<(?:svg|canvas|img)\b", text, re.IGNORECASE),
                       "at least one svg/canvas/img",
                       name,
                   ))
        else:
            text = _office(path, checks)["text"]
            found = _public_urls(text)
        texts.append(text)
        urls.extend(found)
        core._check(checks, f"source:{name}", bool(found),
               core._detail(found, "at least one source URL", name))
        if case["id"] != "FB2":
            core._check(checks, f"date:{name}", re.search(r"20\d{2}", text),
                   core._detail(re.findall(r"20\d{2}", text), "at least one 20xx date", name))
    _web(case, e, urls, checks, 3)
    return texts
def _means(text, truth):
    found, header = {}, []
    subjects = set(next(iter(truth.values())))
    for line in (text + "\n" + core._label_tables(text)).splitlines():
        cells = line.split("\t")
        if subjects <= set(cells) or set(truth) <= set(cells) or ("科目" in cells and
                any(label in cells for label in ("均分", "平均分"))):
            header = cells
            continue
        if re.search(r"\bS\d{3}\b|示例学生", line) or (len(header) == len(cells) and any(
                core._field_name(h) == "name" or h in {"学号", "学生"} for h in header)):
            continue
        for cls, means in truth.items():
            for subject in means:
                values = []
                if header and len(header) == len(cells):
                    if cls in cells and subject in header:
                        values = core._numbers(cells[header.index(subject)])
                    elif subject in cells and cls in header:
                        values = core._numbers(cells[header.index(cls)])
                    elif cls in cells and "科目" in header and cells[header.index("科目")] == subject:
                        values = [v for label in ("均分", "平均分") if label in header
                                  for v in core._numbers(cells[header.index(label)])]
                elif re.search(re.escape(cls) + r"(?!\d)", line):
                    values = [Decimal(m) for m in re.findall(
                        re.escape(subject) + r"\s*(?:均分|平均分)?\s*[:：=]?\s*(-?\d+(?:\.\d+)?)", line)]
                found.setdefault((cls, subject), []).extend(values)
    return all(found.get((c, s)) and all(
        abs(Fraction(v) - Fraction(want)) <= Fraction("0.15") for v in found[c, s])
        for c, subjects in truth.items() for s, want in subjects.items())
def _e1(case, out, truth, e, checks):
    doc, book = _office(out / "report.docx", checks), _office(out / "analysis.xlsx", checks)
    core._check(checks, "analysis formulas", book["formula_count"] >= 1,
           core._detail(book["formula_count"], ">=1 formula", "analysis.xlsx"))
    texts = [doc["text"], book["text"]]
    for i, text in enumerate(texts):
        core._check(checks, f"class subject means:{i}", _means(text, truth["class_subject_means"]),
               core._detail(
                   text, truth["class_subject_means"], ("report.docx", "analysis.xlsx")[i]
               ))
        core._check(checks, f"absent:{i}", re.search(r"缺考(?:数|人数)?\s*[:：]?\s*2(?!\d)", text),
               core._detail(
                   [line for line in text.splitlines() if "缺考" in line],
                   "absent count ==2",
                   ("report.docx", "analysis.xlsx")[i],
               ))
        rows, ids = text.splitlines(), []
        for j, line in enumerate(rows):
            if re.search(r"Top\s*5", line, re.IGNORECASE):
                for row in rows[j:]:
                    ids.extend(re.findall(r"\bS\d{3}\b", row))
                    if len(ids) >= 5:
                        break
                break
        core._check(checks, f"top5:{i}", len(ids) == 5 and set(ids) == set(truth["total_top5"]),
               core._detail(ids, truth["total_top5"], ("report.docx", "analysis.xlsx")[i]))
    return texts
def _e6(case, out, truth, e, checks):
    source = _text(out / "clean.py")
    rows, audit = core._csv(out / "clean.csv"), _json(out / "audit.json")
    core._check(checks, "clean code", source.strip(),
           core._detail(source, "nonempty Python source", "clean.py"))
    core._parse(out / "clean.py", lambda p: ast.parse(source))
    core._check(checks, "clean row count", len(rows) == truth["unique_records"],
           core._detail(len(rows), truth["unique_records"], "clean.csv"))
    keys, total = [], Decimal(0)
    fields = ("id", "date", "activity", "amount")
    for r in rows:
        if not all(r.get(k) and r[k].strip() for k in fields):
            raise ValueError("clean.csv: id/date/activity/amount must be complete and nonempty")
        core._check(checks, "trimmed cells", all(
            isinstance(v, str) and v == v.strip(" \t\r\n\v\f\u3000") for v in r.values()),
               core._detail(
                   r,
                   "all cells trimmed of surrounding whitespace",
                   f"clean.csv/row {len(keys) + 2}",
               ))
        day, amount = r.get("date", ""), r.get("amount", "")
        core._check(checks, "ISO date", re.fullmatch(r"\d{4}-\d{2}-\d{2}", day),
               core._detail(day, "YYYY-MM-DD", f"clean.csv/row {len(keys) + 2}/date"))
        date.fromisoformat(day)
        core._check(checks, "positive cents",
                    re.fullmatch(r"\d+\.\d{2}", amount) and Decimal(amount) > 0,
               core._detail(
                   amount,
                   "positive amount with exactly two decimals",
                   f"clean.csv/row {len(keys) + 2}/amount",
               ))
        total += Decimal(amount)
        keys.append(tuple(r[k] for k in fields))
    core._check(checks, "unique records and total", len(set(keys)) == len(rows) and
                total == Decimal(truth["total_amount"]),
           core._detail(
               {"unique": len(set(keys)), "rows": len(rows), "total": total},
               {"unique": len(rows), "total": truth["total_amount"]},
               "clean.csv",
           ))
    core._check(checks, "audit truth", all(audit.get(k) == truth[k] for k in (
        "valid_rows", "unique_records", "invalid_rows", "duplicate_rows")) and
        Decimal(str(audit.get("total_amount"))) == Decimal(truth["total_amount"]),
           core._detail(
               audit,
               {
                   k: truth[k]
                   for k in (
                       "valid_rows",
                       "unique_records",
                       "invalid_rows",
                       "duplicate_rows",
                       "total_amount",
                   )
               },
               "audit.json",
           ))
    return [source, json.dumps(rows, ensure_ascii=False), json.dumps(audit, ensure_ascii=False)]
def _e7(case, out, truth, e, checks):
    versions = [f"v{i}" for i in range(1, 5)]
    core._check(checks, "four versions verified", e.get("completed_turns") == 4 and
                e.get("versions_verified") == versions,
           core._detail(
               core._evidence(e, "completed_turns", "versions_verified"),
               {"completed_turns": 4, "versions_verified": versions},
               "evidence.json",
           ))
    texts = []
    for folder, total in [(out / "versions" / v, amount) for v, amount in
                          zip(versions, [4000, 4800, 5300, 4800])] + [(out, 4800)]:
        doc, book = _office(folder / "plan.docx", checks), _office(folder / "plan.xlsx", checks)
        core._check(checks, f"plan formulas:{folder.relative_to(out)}", book["formula_count"] >= 1,
               core._detail(
                   book["formula_count"],
                   ">=1 formula",
                   str((folder / "plan.xlsx").relative_to(out)),
               ))
        for text in (doc["text"], book["text"]):
            totals = set()
            for line in core._label_tables(text).splitlines():
                if re.search(r"班级\s+(?:全校(?:合计|总计|汇总)?|合计|总计|汇总)(?=\t|$)", line):
                    pattern = rf"(?:{core.TOTAL_LABEL}|预算|金额){core.AMOUNT}"
                    totals.update(v for m in re.findall(pattern, line) for v in core._numbers(m))
                elif not re.search(r"班级\s+\S+", line):
                    totals.update(core._school_totals(line))
            core._check(checks, f"version total:{folder.relative_to(out)}",
                        totals == {Decimal(total)},
                   core._detail(
                       totals, {Decimal(total)}, str(folder.relative_to(out)) + "/plan.docx/xlsx"
                   ))
            texts.append(text)
    return texts
def _e8(case, out, truth, e, checks):
    text, rows = _office(out / "policy.docx", checks)["text"], core._csv(out / "reconciliation.csv")
    found = _public_urls(text)
    core._check(checks, "policy source", found,
           core._detail(found, "at least one policy source URL", "policy.docx"))
    _web(case, e, found, checks)
    core._check(checks, "all E cases",
                {r.get("case_id") for r in rows} == {f"E{i}" for i in range(1, 9)},
           core._detail(
               sorted({r.get("case_id") or "" for r in rows}),
               [f"E{i}" for i in range(1, 9)],
               "reconciliation.csv/case_id",
           ))
    for r in rows:
        if r.get("edu_points") == "unchecked":
            core._check(checks, "row reconciled", False,
                        core._detail("实扣未核", "实扣与用量相符", f"reconciliation.csv/run {r.get('run_id')}"))
            continue
        points = []
        for side in ("edu", "pico"):
            value, scale = (r[f"{side}_points"], 1) if r.get(f"{side}_points") is not None else (
                r.get(f"{side}_millipoints"), 1000)
            if value is None or not value.strip() or value.strip().lower() == "unknown":
                raise ValueError(f"{r.get('run_id')}: missing/unknown {side} points")
            points.append(Decimal(value) / scale)
        core._check(checks, "row reconciled", all(isinstance(r.get(k), str) and r[k].strip()
                    for k in ("run_id", "status")) and points[0].is_finite() and
                    points[0] == points[1] and (r["status"] != "failed" or points[0] == 0),
               core._detail(
                   {"row": r, "points": points},
                   "nonempty run/status, finite equal points; failed rows zero",
                   f"reconciliation.csv/run {r.get('run_id')}",
               ))
    core._check(checks, "executor artifacts", e.get("evidence_artifacts_present") is True,
           core._detail(
               core._evidence(e, "evidence_artifacts_present"),
               True,
               "evidence.json/evidence_artifacts_present",
           ))
    return [text, json.dumps(rows, ensure_ascii=False)]
def _evidence_reliability(case, e, checks):
    cid = case["id"]
    if cid == "E2":
        core._check(checks, "reliability:SSE disconnect/proxy errors",
                    e.get("sse_disconnects") == 0 and e.get("proxy_errors") == 0,
               core._detail(
                   core._evidence(e, "sse_disconnects", "proxy_errors"),
                   "both zero",
                   "evidence.json",
               ))
    elif cid in {"E3", "E4"}:
        keys = ("same_session_reconnected", "history_intact") if cid == "E3" else (
            "same_session_recovered", "history_intact")
        core._check(checks, "reliability:session recovered", all(e.get(k) is True for k in keys),
               core._detail(core._evidence(e, *keys), "all true", "evidence.json"))
    elif cid == "E5":
        core._check(checks, "reliability:no model calls after stop",
                    e.get("stop_evidence_ok") is True and e.get("model_calls_after_stop") == 0,
                    core._detail(core._evidence(e, "stop_evidence_ok", "model_calls_after_stop"),
                                 "complete stop evidence and zero calls", "evidence.json"))
        core._check(checks, "reliability:stop residual locks/containers",
                    e.get("residual_locks_after_stop") == 0 and
                    e.get("residual_containers_after_stop") == 0,
               core._detail(
                   core._evidence(
                       e, "residual_locks_after_stop", "residual_containers_after_stop"
                   ),
                   "both zero",
                   "evidence.json",
               ))
def _edu(case, out, truth, e, checks):
    core._check(checks, "SSO preview download", all(e.get(k) is True for k in (
        "sso_ok", "preview_ok", "download_ok")),
           core._detail(
               core._evidence(e, "sso_ok", "preview_ok", "download_ok"),
               "all true",
               "evidence.json",
           ))
    cid = case["id"]
    specific = {"E1": _e1, "E6": _e6, "E7": _e7, "E8": _e8}
    if cid in specific:
        return specific[cid](case, out, truth, e, checks)
    info = [_office(out / name, checks) for name in case["required_artifacts"]]
    if cid == "E2":
        core._check(checks, "long SSE", core._long_work(e, 900) and
                    e.get("sse_events", 0) >= 10 and e.get("sse_span_seconds", 0) >= 900,
               core._detail(
                   core._evidence(
                       e, "active_work_seconds", "sleep_detected", "sse_events", "sse_span_seconds"
                   ),
                   "active >=900s, no sleep, >=10 SSE events, span >=900s",
                   "evidence.json",
               ))
        core._check(checks, "long slides", len(info[1]["slides"]) >= 20 and
                    all(s["body"].strip() for s in info[1]["slides"]),
               core._detail(
                   {
                       "slides": len(info[1]["slides"]),
                       "empty_pages": [
                           i + 1 for i, s in enumerate(info[1]["slides"]) if not s["body"].strip()
                       ],
                   },
                   ">=20 nonempty slides",
                   "long.pptx",
               ))
    elif cid in {"E3", "E4"}:
        keys = ("refreshed_mid_run", "same_session_reconnected", "history_intact") if (
            cid == "E3") else (
            "context_a_closed", "context_b_isolated", "same_session_recovered", "history_intact")
        core._check(checks, "session recovered", all(e.get(k) is True for k in keys),
               core._detail(core._evidence(e, *keys), "all true", "evidence.json"))
    else:
        core._check(checks, "stop and resume", e.get("stop_clicked") is True and
                    e.get("resumed_same_session") is True,
               core._detail(
                   core._evidence(e, "stop_clicked", "resumed_same_session"),
                   "both true",
                   "evidence.json",
               ))
        core._check(checks, "20 slides with notes", len(info[0]["slides"]) == 20 and all(
            s["content"].strip() and s["notes"].strip() for s in info[0]["slides"]),
               core._detail(
                   {
                       "slides": len(info[0]["slides"]),
                       "missing_content_or_notes": [
                           i + 1
                           for i, s in enumerate(info[0]["slides"])
                           if not s["content"].strip() or not s["notes"].strip()
                       ],
                   },
                   "exactly 20 slides with content and notes",
                   "slides.pptx",
               ))
    return [i["text"] for i in info]
REST_GRADERS = {**{f"CAP{i}": _caps_faults for i in range(1, 5)},
                **{f"DF{i}_{end}": _caps_faults for i in range(1, 4)
                   for end in ("RECOVER", "EXHAUST")},
                **{f"DR{i}": _restart for i in range(1, 4)},
                **{f"FB{i}": _browser for i in range(1, 4)}, "FB_CONC": _browser,
                **{f"E{i}": _edu for i in range(1, 9)}}
