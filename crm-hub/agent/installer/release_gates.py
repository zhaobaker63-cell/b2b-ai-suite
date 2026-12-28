"""G1-G7 release gates for the CRM/RAG expert candidate.

Writes one machine-readable result under private/analysis. It never updates CRM,
RAG, product knowledge, MCP registration, credentials, or Agent configuration.
"""
import argparse
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PKG = Path(__file__).resolve().parent.parent
ROOT = PKG.parent
MANIFEST = PKG / "AGENT_MANIFEST.json"
CAPABILITIES = PKG / "CAPABILITY_MANIFEST.json"
CRM_PY = ROOT / "04-运行环境/runtime/crm-venv/Scripts/python.exe"
RAG_PY = ROOT / "04-运行环境/runtime/rag-venv/Scripts/python.exe"
CRM_ENTRY = ROOT / "07-脚本与测试/scripts/sqlite_mcp_entry.py"
RAG_LAUNCHER = ROOT / "03-MCP接入配置/accio/stdio_launcher.py"
CRM_ACTIVE = ROOT / "private/sqlite-v1/active.json"
RAG_ACTIVE = ROOT / "private/product-rag-v2/Product_Data/active.json"
MANUAL_TRUTH = ROOT / "private/product-rag-v2/Product_Data/Manual_Knowledge/entries.json"
WORKBOOK = ROOT / "02-产品信息补充/产品盘点与补录清单表.xlsx"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def audit_operator_workbook(path):
    """Require all operator-owned columns to remain blank without openpyxl."""
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    relns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ns = {"m": main, "r": relns}
    columns = {"F": "核心材质", "G": "功能倾向", "H": "自由非标卖点",
               "J": "补充核准报价", "K": "补充人"}
    counts = {name: 0 for name in columns.values()}
    sheets = 0
    with ZipFile(path) as archive:
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root.findall("m:si", ns):
                shared.append("".join(node.text or "" for node in item.iter(f"{{{main}}}t")))
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        relationships = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        links = {item.attrib["Id"]: item.attrib["Target"] for item in relationships}
        for sheet in workbook.find("m:sheets", ns):
            sheets += 1
            target = links[sheet.attrib[f"{{{relns}}}id"]].lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target
            root = ET.fromstring(archive.read(target))
            for cell in root.findall(".//m:c", ns):
                match = re.match(r"([A-Z]+)(\d+)", cell.attrib.get("r", ""))
                if not match or int(match.group(2)) < 3 or match.group(1) not in columns:
                    continue
                value = ""
                raw = cell.find("m:v", ns)
                inline = cell.find("m:is", ns)
                if raw is not None and raw.text is not None:
                    value = shared[int(raw.text)] if cell.attrib.get("t") == "s" else raw.text
                elif inline is not None:
                    value = "".join(node.text or "" for node in inline.iter(f"{{{main}}}t"))
                if str(value).strip():
                    counts[columns[match.group(1)]] += 1
    nonempty = {name: count for name, count in counts.items() if count}
    if nonempty:
        raise AssertionError(f"Operator-owned workbook columns are not blank: {nonempty}")
    return {"sheet_count": sheets, "operator_columns_blank": True, "nonempty_counts": counts}


def run(command, *, timeout=240, env=None):
    started = time.perf_counter()
    completed = subprocess.run(command, cwd=ROOT, env=env, text=True, encoding="utf-8",
                               capture_output=True, timeout=timeout)
    return {
        "returncode": completed.returncode,
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        "stdout_tail": completed.stdout[-1200:],
        "stderr_tail": completed.stderr[-1200:],
    }


async def mcp_session(server):
    if server == "crm":
        return StdioServerParameters(command=str(CRM_PY), args=[str(CRM_ENTRY)], cwd=str(ROOT))
    return StdioServerParameters(command=str(RAG_PY), args=[str(RAG_LAUNCHER), "rag"], cwd=str(ROOT))


async def live_mcp_gate(manifest):
    result = {}
    for server, declared in (("crm", 24), ("rag", 2)):
        params = await mcp_session(server)
        started = time.perf_counter()
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            names = [tool.name for tool in tools]
            item = {
                "count": len(names),
                "names": names,
                "all_read_only": all(tool.annotations and tool.annotations.readOnlyHint
                                      and not tool.annotations.destructiveHint for tool in tools),
                "startup_and_list_ms": round((time.perf_counter() - started) * 1000, 2),
            }
            if len(names) != declared or not item["all_read_only"]:
                raise AssertionError(f"{server} MCP tool contract differs")
            if server == "crm":
                expected = {"describe_dynamic_analysis", "run_dynamic_analysis", "query_business_history"}
                if not expected <= set(names):
                    raise AssertionError("CRM dynamic/history tools missing")
                status = await session.call_tool("get_database_status", {"task_id": "release-gates"})
                data = status.structuredContent or {}
                if status.isError or data.get("access_mode") != "READ_ONLY":
                    raise AssertionError("CRM status is not read-only")
                item["snapshot_id"] = data.get("snapshot_id")
            result[server] = item
    return result


async def dynamic_gate():
    params = await mcp_session("crm")
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        request = {
            "request": {
                "dimensions": ["currency"],
                "metrics": ["sum_sales_amount", "order_count"],
                "filters": [
                    {"field": "purchase_date", "op": "gte", "value": "2026-01-01"},
                    {"field": "purchase_date", "op": "lt", "value": "2027-01-01"}
                ],
                "limit": 10
            },
            "task_id": "release-gates-dynamic"
        }
        first = await session.call_tool("run_dynamic_analysis", request)
        second = await session.call_tool("run_dynamic_analysis", request)
        rejected = await session.call_tool("run_dynamic_analysis", {
            "request": {"metrics": ["line_count"], "sql": "DELETE FROM business_history"},
            "task_id": "release-gates-dynamic"
        })
        a, b = first.structuredContent or {}, second.structuredContent or {}
        first_data, second_data = a.get("data", {}), b.get("data", {})
        passed = (not first.isError and not second.isError and rejected.isError
                  and first_data.get("plan_hash") == second_data.get("plan_hash")
                  and a.get("snapshot_id") == b.get("snapshot_id"))
        if not passed:
            raise AssertionError("Dynamic analysis safety or reproducibility failed")
        return {
            "returned_groups": first_data.get("returned_groups"),
            "plan_hash": first_data.get("plan_hash"),
            "snapshot_id": a.get("snapshot_id"),
            "arbitrary_sql_rejected": True,
            "auto_added_dimensions": first_data.get("auto_added_dimensions"),
        }


def gate(gate_id, title, fn):
    started = time.perf_counter()
    try:
        evidence = fn()
        return {"gate_id": gate_id, "title": title, "status": "PASS",
                "duration_ms": round((time.perf_counter() - started) * 1000, 2), "evidence": evidence}
    except Exception as exc:
        return {"gate_id": gate_id, "title": title, "status": "FAIL",
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "error": f"{type(exc).__name__}: {exc}"[:600]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="Skip the full project and RAG unit suites")
    args = parser.parse_args()
    stamp = datetime.now(timezone.utc).isoformat()
    manifest = read_json(MANIFEST)
    capabilities = read_json(CAPABILITIES)

    def g1():
        if capabilities["agent_version"] != manifest["version"]:
            raise AssertionError("Manifest versions differ")
        skills = manifest.get("private_skills", [])
        if len(skills) != 5:
            raise AssertionError(f"Expected five private skills, found {len(skills)}")
        for skill in skills:
            if not (PKG / skill["path"] / "SKILL.md").is_file():
                raise FileNotFoundError(skill["path"])
        return {"version": manifest["version"], "private_skills": [s["id"] for s in skills],
                "capability_manifest_sha256": digest(CAPABILITIES)}

    def g2():
        crm = read_json(CRM_ACTIVE)["snapshot_id"]
        rag = read_json(RAG_ACTIVE)["generation_id"]
        if crm != manifest["data_bindings"]["crm_snapshot"]:
            raise AssertionError("CRM snapshot differs from manifest")
        if rag != manifest["data_bindings"]["rag_generation"]:
            raise AssertionError("RAG generation differs from manifest")
        entries = read_json(MANUAL_TRUTH)
        if not isinstance(entries, dict):
            raise AssertionError("Manual knowledge truth is not an object")
        if not WORKBOOK.is_file():
            raise FileNotFoundError("Operator workbook missing")
        workbook_audit = audit_operator_workbook(WORKBOOK)
        return {"crm_snapshot": crm, "rag_generation": rag,
                "manual_knowledge_records": len(entries), "operator_workbook": WORKBOOK.name,
                "operator_workbook_sha256": digest(WORKBOOK), "operator_workbook_audit": workbook_audit}

    def g3():
        return asyncio.run(live_mcp_gate(manifest))

    def g4():
        return asyncio.run(dynamic_gate())

    def g5():
        code = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0,{str(ROOT / '01-核心代码')!r}); "
            "from sqlite_backend.repository import SQLiteCatalog,SQLiteRepository,readonly; "
            f"c=SQLiteCatalog(Path({str(ROOT / 'private/sqlite-v1')!r})); r=SQLiteRepository(c.root,c.active()); "
            "dbctx=readonly(r.path); db=dbctx.__enter__(); ok=0; "
            "\ntry:\n db.execute('DELETE FROM business_history')\nexcept Exception:\n ok=1\nfinally:\n dbctx.__exit__(None,None,None)\n" 
            "raise SystemExit(0 if ok else 1)"
        )
        check = run([str(CRM_PY), "-c", code], timeout=60)
        if check["returncode"]:
            raise AssertionError("SQLite physical read-only probe failed")
        return check

    def g6():
        if args.quick:
            return {"status": "SKIPPED_QUICK"}
        env = dict(__import__("os").environ)
        env["PYTHONPATH"] = str(ROOT / "01-核心代码") + ";" + str(ROOT / "06-桌面助手")
        crm = run([str(CRM_PY), "-m", "unittest", "discover", "-s",
                   str(ROOT / "07-脚本与测试/tests"), "-p", "test_*.py"], timeout=300, env=env)
        rag = run([str(RAG_PY), "-m", "unittest", "discover", "-s",
                   str(ROOT / "private/worktrees/product-rag-v2/07-tests/runtime"), "-p", "test_*.py"], timeout=300)
        if crm["returncode"] or rag["returncode"]:
            raise AssertionError("Project or RAG regression failed")
        return {"crm_project_suite": crm, "rag_runtime_suite": rag}

    def g7():
        required = [
            ROOT / "private/analysis/dynamic-analysis-acceptance-20261120.json",
            ROOT / "private/analysis/accio-agent-acceptance-20261119/acceptance.json",
            ROOT / "private/analysis/crm-full-history/full-reconciliation.json",
            ROOT / "private/analysis/manual-knowledge-storage.json",
        ]
        present = {}
        for path in required:
            if not path.is_file():
                raise FileNotFoundError(path)
            present[path.relative_to(ROOT).as_posix()] = digest(path)
        return present

    results = [
        gate("G1", "封装清单与私有技能", g1),
        gate("G2", "活动数据绑定与人工补录入口", g2),
        gate("G3", "CRM/RAG 活体 MCP 契约", g3),
        gate("G4", "动态分析安全与复现", g4),
        gate("G5", "SQLite 物理只读", g5),
        gate("G6", "项目与 RAG 回归", g6),
        gate("G7", "证据完整性与哈希", g7),
    ]
    status = "PASS" if all(item["status"] == "PASS" for item in results) else "FAIL"
    output = {"status": status, "generated_at": stamp, "agent_version": manifest["version"],
              "quick": args.quick, "gates": results}
    evidence_dir = ROOT / "private/analysis/agent-release-gates"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    target = evidence_dir / "latest.json"
    target.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
