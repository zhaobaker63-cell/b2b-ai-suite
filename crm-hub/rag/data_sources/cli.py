"""Explicit local synchronization, maintenance and audit commands."""
import argparse
import asyncio
import json
import re
from pathlib import Path
from data_sources.engine import SyncEngine
from data_sources.crm_mcp import CRMMCPSource
from data_sources.index_builder import ExistingIndexBuilder
from data_sources.knowledge import KnowledgeManager
from data_sources.storage import GenerationStore, product_with_manual_knowledge, read_manual_knowledge
from knowledge_document import read_document
from profiles.profile_loader import load_default_product_profile


def enter_knowledge(manager, source_id):
    print("手动补充产品知识")
    while True:
        sku = input("CRM 产品编号（回车退出）> ").strip()
        if not sku:
            return {"status": "CANCELLED"}
        matches = manager.find(sku, source_id)
        if matches:
            break
        print("当前产品库未查到该编号，请核对后再输入。")

    for i, product in enumerate(matches, start=1):
        external_id = (product.get("CRM_Source") or {}).get("external_id", "")
        print(f"{i}. {product.get('SKU_ID')}  {product.get('Product_Name') or ''}  CRM ID {external_id}")
    if len(matches) > 1:
        selection = input("有重复编号。请输入上方的序号，或回车退出 > ").strip()
        if selection not in {str(i) for i in range(1, len(matches) + 1)}:
            return {"status": "CANCELLED"}
        product = matches[int(selection) - 1]
    else:
        product = matches[0]

    note = input("补充说明（卖点、脚感或使用场景）> ").strip()
    if not note:
        return {"status": "CANCELLED"}
    evidence = input("依据（如样品试穿日期、规格号或报告；可留空）> ").strip()
    attributes = {}
    if evidence:
        profile = load_default_product_profile()
        for field, label, tag_type in (("Function_Tags", "功能", "function"), ("Scenario_Tags", "场景", "scenario")):
            choices = profile["tags"][tag_type]
            print(f"{label}标签可选  " + "、".join(choices))
            entered = input(f"{label}标签（可留空，多个标签用逗号分隔）> ").strip()
            if not entered:
                continue
            tags = list(dict.fromkeys(tag.strip() for tag in re.split("[,，、]", entered) if tag.strip()))
            if any(tag not in choices for tag in tags):
                raise ValueError(f"请填写上方已有的{label}标签。自由描述填在补充说明里。")
            attributes[field] = tags
    actor = input("填写人 > ").strip()
    if not actor or input("确认发布请输入 Y，其余输入退出 > ").strip().casefold() != "y":
        return {"status": "CANCELLED"}
    print("正在保存资料并更新检索索引。", flush=True)
    item = {"sku": sku, "product_id": product["ProductID"], "text": note}
    if evidence:
        item["evidence"] = evidence
    if attributes:
        item["attributes"] = attributes
    source = product.get("CRM_Source") or {}
    item.update({key: source[key] for key in ("source_id", "external_id") if source.get(key)})
    return manager.submit([item], actor=actor, review_status="approved")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sync = sub.add_parser("sync")
    sync.add_argument("--source-config", type=Path, required=True)
    enter = sub.add_parser("enter")
    enter.add_argument("--source-id")
    upload = sub.add_parser("import-workbook")
    upload.add_argument("--file", type=Path, required=True)
    upload.add_argument("--source-id", required=True)
    knowledge = sub.add_parser("knowledge")
    knowledge.add_argument("--product-id")
    knowledge.add_argument("--action", choices=["add", "edit", "delete", "approve", "body"], default="add")
    knowledge.add_argument("--entry-id")
    content = knowledge.add_mutually_exclusive_group()
    content.add_argument("--text")
    content.add_argument("--file", type=Path, help="UTF-8 JSON entries with sku or product_id, text, attributes, evidence or a reviewed offer")
    knowledge.add_argument("--actor", required=True)
    knowledge.add_argument("--origin", choices=["human", "ai"], default="human")
    knowledge.add_argument("--review-status", choices=["pending", "approved", "rejected"], default="pending")
    sub.add_parser("verify")
    export = sub.add_parser("export")
    export.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    if args.root.resolve().is_relative_to(repo):
        raise ValueError("Keep real Product_Data outside the source repository")
    builder = ExistingIndexBuilder(args.model_dir)
    if args.command == "sync":
        batch = asyncio.run(CRMMCPSource(args.source_config).fetch())
        result = SyncEngine(args.root, builder).synchronize(batch)
    elif args.command == "enter":
        try:
            result = enter_knowledge(KnowledgeManager(args.root, builder), args.source_id)
        except (EOFError, KeyboardInterrupt):
            result = {"status": "CANCELLED"}
        except (ValueError, OSError, RuntimeError) as exc:
            parser.exit(1, f"保存失败 {exc}\n")
        status = result["status"]
        if status == "PUBLISHED":
            print("已保存并发布。Agent 现在可以按产品编号查到这条补充说明。")
        elif status == "NO_CHANGE":
            print("已存在相同资料，Agent 可以按产品编号查到。")
        else:
            print("已退出产品知识填写。")
        return
    elif args.command == "import-workbook":
        from zipfile import BadZipFile
        from openpyxl.utils.exceptions import InvalidFileException
        from data_sources.workbook_intake import workbook_entries
        from data_sources.inventory_intake import inventory_entries
        try:
            # 优先尝试读取盘点清单表（多品类Sheet），若缺少品类则降级读取旧填写区
            try:
                actor, entries, locations = inventory_entries(args.file, args.source_id)
            except Exception:
                actor, entries, locations = workbook_entries(args.file, args.source_id)
            if not entries:
                # 检查是否是旧版工作簿
                actor, entries, locations = workbook_entries(args.file, args.source_id)
                
            print(f"读取到 {len(entries)} 条填报记录，正在按产品编号核对并更新知识库。", flush=True)
            result = KnowledgeManager(args.root, builder).submit(entries, actor=actor, review_status="approved",
                                                                locations=locations)
        except (BadZipFile, InvalidFileException):
            parser.exit(1, "读取失败，请在 Excel 中另存为 .xlsx 后再导入。\n")
        except (ValueError, OSError, RuntimeError) as exc:
            parser.exit(1, f"导入失败  {exc}\n")
        if result["status"] == "PUBLISHED":
            print("导入完成。现在可以按产品编号查询这次发布的资料。")
        else:
            print("表中的资料已存在。")
        return
    elif args.command == "knowledge":
        manager = KnowledgeManager(args.root, builder)
        author = {"actor": args.actor, "origin": args.origin, "review_status": args.review_status}
        if args.file is not None:
            if args.product_id or args.entry_id or args.action != "add":
                parser.error("Use product_id, action and entry_id inside --file")
            entries = json.loads(args.file.read_text(encoding="utf-8-sig"))
            result = manager.submit([entries] if isinstance(entries, dict) else entries, **author)
        else:
            if args.product_id is None:
                parser.error("knowledge requires --product-id or --file")
            result = manager.change(args.product_id, action=args.action, entry_id=args.entry_id, text=args.text, **author)
    elif args.command == "verify":
        manifest = GenerationStore(args.root).verify()
        result = {"status": "PASS", "generation_id": manifest["generation_id"], "files": len(manifest["files"])}
    else:
        current = GenerationStore(args.root).current()
        manual = read_manual_knowledge(current)
        documents = (product_with_manual_knowledge(read_document(path), manual)
                     for path in (current / "Product_KB").rglob("product.md"))
        output = {"products": [{"frontmatter": dict(doc), "body": doc.body} for doc in documents]}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(output, stream, ensure_ascii=False, indent=2, default=str)
        result = {"status": "EXPORTED", "products": len(output["products"])}
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
