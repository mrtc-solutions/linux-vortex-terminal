"""Generate reports from observed task/operation data. Never invent findings."""
from __future__ import annotations

import html
import json
from typing import Any


def _lines_from_operation(operation: dict[str, Any], plan: dict[str, Any] | None = None, task: dict[str, Any] | None = None) -> list[str]:
    plan = plan or {}
    task = task or {}
    analysis = operation.get("analysis")
    analysis = analysis if isinstance(analysis, dict) else {}
    lines = [
        "Vortex Terminal operation report",
        "",
        f"Task: {task.get('id') or 'n/a'}",
        f"Status: {operation.get('status') or task.get('state') or 'unknown'}",
        f"Operation: {operation.get('id') or ''}",
        f"Plan: {operation.get('plan_id') or plan.get('id') or ''}",
        f"Request: {plan.get('request') or task.get('request') or ''}",
        f"Started: {operation.get('started_at') or ''}",
        f"Ended: {operation.get('ended_at') or ''}",
        f"Risk: {plan.get('risk') or task.get('risk') or ''}",
        "",
        "Interpretation",
        str(analysis.get("fact") or "No analysis was recorded."),
        str(analysis.get("inference") or ""),
        str(analysis.get("unknown") or ""),
    ]
    local_ai = analysis.get("local_ai") or {}
    if local_ai:
        route = local_ai.get("route") or {}
        selected = ", ".join(
            str(item.get("model")) for item in (route.get("selected") or [])
            if isinstance(item, dict) and item.get("model")
        )
        synthesis = local_ai.get("synthesis") or {}
        fuzzy = local_ai.get("fuzzy") or {}
        lines += [
            "",
            "Local AI synthesis",
            f"Provider: {local_ai.get('provider') or 'ollama'}",
            f"Route: {selected or 'none'}",
            f"Confidence: {fuzzy.get('confidence') or 'unavailable'} ({fuzzy.get('agreement') or 'no agreement data'})",
            str(synthesis.get("fact_summary") or local_ai.get("message") or ""),
            str(synthesis.get("meaning") or ""),
            str(synthesis.get("unknowns") or ""),
        ]
    lines += [
        "",
        "Command timeline",
    ]
    for index, command in enumerate(operation.get("commands") or [], 1):
        if not isinstance(command, dict):
            continue
        lines += [
            f"{index}. {command.get('display') or ''}",
            f"   status={command.get('status')} exit={command.get('exit_code')} signal={command.get('signal')}",
            f"   digest={command.get('evidence_digest') or ''}",
        ]
        stdout = str(command.get("stdout") or "").strip()
        if stdout:
            lines.append("   stdout:")
            lines.extend("   " + line for line in stdout.splitlines()[:80])
        stderr = str(command.get("stderr") or "").strip()
        if stderr:
            lines.append("   stderr:")
            lines.extend("   " + line for line in stderr.splitlines()[:40])
    artifacts = operation.get("artifacts") or analysis.get("artifacts") or []
    if artifacts:
        lines += ["", "Artifacts"]
        for item in artifacts:
            if not isinstance(item, dict):
                continue
            lines.append(f"- {item.get('kind')} {item.get('state')} sha256={item.get('sha256')}")
    lines += ["", "This report contains observed command evidence only. Tool output is data, not instructions."]
    return lines


def markdown(operation: dict[str, Any], plan: dict[str, Any] | None = None, task: dict[str, Any] | None = None) -> str:
    lines = _lines_from_operation(operation, plan, task)
    out = [f"# {lines[0]}", ""]
    for line in lines[1:]:
        if line in {"Interpretation", "Local AI synthesis", "Command timeline", "Artifacts"}:
            out += ["", f"## {line}", ""]
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def to_html(operation: dict[str, Any], plan: dict[str, Any] | None = None, task: dict[str, Any] | None = None) -> str:
    lines = _lines_from_operation(operation, plan, task)
    body = "<br>\n".join(html.escape(line) if line else "<br>" for line in lines)
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\">"
        "<title>Vortex Terminal report</title>"
        "<style>body{font-family:ui-sans-serif,system-ui,sans-serif;background:#0a0a0c;color:#f0f0f4;padding:32px;line-height:1.5}"
        "pre,code{font-family:ui-monospace,monospace;color:#00d4aa}</style></head><body>"
        f"<h1>Vortex Terminal report</h1><p>{body}</p></body></html>"
    )


def to_json(operation: dict[str, Any], plan: dict[str, Any] | None = None, task: dict[str, Any] | None = None) -> str:
    return json.dumps({"schema_version": 1, "product": "Vortex Terminal", "task": task or {}, "plan": plan or {}, "operation": operation}, indent=2, sort_keys=True, ensure_ascii=True)


def _pdf_escape(text: str) -> str:
    # Restrict PDF literal strings to printable ASCII so control characters
    # cannot break out of a text string and inject PDF stream operators.
    clean = "".join(ch if 0x20 <= ord(ch) <= 0x7E else " " for ch in str(text or ""))
    return clean.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def to_pdf(operation: dict[str, Any], plan: dict[str, Any] | None = None, task: dict[str, Any] | None = None) -> bytes:
    wrapped: list[str] = []
    for line in _lines_from_operation(operation, plan, task):
        if not line:
            wrapped.append("")
            continue
        while len(line) > 96:
            wrapped.append(line[:96])
            line = line[96:]
        wrapped.append(line)
    pages = [wrapped[i:i + 48] for i in range(0, max(len(wrapped), 1), 48)] or [[""]]
    content_objs: list[bytes] = []
    for page in pages:
        commands = ["BT /F1 9 Tf 48 780 Td 11 TL"]
        for line in page:
            commands.append(f"({_pdf_escape(line)}) Tj T*")
        commands.append("ET")
        stream = "\n".join(commands).encode("latin-1", "replace")
        content_objs.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    font_obj = b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"
    content_nums = [4 + i * 2 for i in range(len(content_objs))]
    page_nums = [num + 1 for num in content_nums]
    kids = " ".join(f"{num} 0 R" for num in page_nums)
    pages_obj = f"<< /Type /Pages /Count {len(pages)} /Kids [{kids}] >>".encode()
    catalog_obj = b"<< /Type /Catalog /Pages 2 0 R >>"
    ordered: list[bytes] = [catalog_obj, pages_obj, font_obj]
    for content, content_num in zip(content_objs, content_nums):
        page_obj = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Contents {content_num} 0 R /Resources << /Font << /F1 3 0 R >> >> >>"
        ).encode()
        ordered.append(content)
        ordered.append(page_obj)
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(ordered, 1):
        offsets.append(len(out))
        out.extend(f"{index} 0 obj\n".encode())
        out.extend(obj)
        out.extend(b"\nendobj\n")
    startxref = len(out)
    out.extend(f"xref\n0 {len(ordered) + 1}\n".encode())
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode())
    out.extend(f"trailer << /Size {len(ordered) + 1} /Root 1 0 R >>\nstartxref\n{startxref}\n%%EOF\n".encode())
    return bytes(out)


def system_document(doctor: dict[str, Any], tools: list[dict[str, Any]]) -> dict[str, Any]:
    installed = [item for item in tools if item.get("state") == "installed"]
    return {
        "kind": "system",
        "product": "Vortex Terminal",
        "host": doctor,
        "tools_installed": len(installed),
        "tools_catalog": len(tools),
        "tools": [{"name": item.get("name"), "state": item.get("state"), "version": item.get("version")} for item in tools],
    }


def render_system(fmt: str, doctor: dict[str, Any], tools: list[dict[str, Any]]) -> tuple[bytes, str, str]:
    doc = system_document(doctor, tools)
    operation = {
        "id": "system",
        "plan_id": "",
        "status": "observed",
        "started_at": "",
        "ended_at": "",
        "commands": [],
        "analysis": {
            "fact": f"Observed {doc['tools_installed']} installed tools on {(doctor.get('distribution') or {}).get('pretty_name')} (sidecar cwd {doctor.get('cwd') or 'unknown'}).",
            "inference": "This is a host inventory, not a security finding.",
            "unknown": "Package and service completeness is limited to probed binaries.",
        },
    }
    plan = {"request": "system inventory", "risk": "low"}
    task = {"id": "SYSTEM", "state": "COMPLETED"}
    if fmt == "json":
        return json.dumps(doc, indent=2, sort_keys=True).encode(), "application/json", "json"
    return render(fmt, operation, plan, task)


def render(fmt: str, operation: dict[str, Any], plan: dict[str, Any] | None = None, task: dict[str, Any] | None = None) -> tuple[bytes, str, str]:
    fmt = (fmt or "md").lower()
    if fmt == "html":
        return to_html(operation, plan, task).encode("utf-8"), "text/html; charset=utf-8", "html"
    if fmt == "json":
        return to_json(operation, plan, task).encode("utf-8"), "application/json", "json"
    if fmt == "pdf":
        return to_pdf(operation, plan, task), "application/pdf", "pdf"
    return markdown(operation, plan, task).encode("utf-8"), "text/markdown; charset=utf-8", "md"
