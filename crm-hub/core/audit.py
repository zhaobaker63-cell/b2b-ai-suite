"""Local catalog and aggregate-only relationship audit. Never exports business rows."""
import json
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import shutil

import pyodbc
from localdb import CONNECTION, ROOT, ident
from src.schema_parser import parse

DB = "FTTXRUN_REAL_TEST_20261104"
DOC = ROOT / "docs"
PRIVATE = ROOT / "private/analysis"
META = {
    "columns": """SELECT s.name sch,t.name tbl,c.name col,y.name typ,c.max_length bytes,
        c.precision prec,c.scale scale,c.is_nullable nullable,OBJECT_DEFINITION(c.default_object_id) defval
        FROM sys.tables t JOIN sys.schemas s ON s.schema_id=t.schema_id JOIN sys.columns c ON c.object_id=t.object_id
        JOIN sys.types y ON y.user_type_id=c.user_type_id WHERE t.is_ms_shipped=0""",
    "indexes": """SELECT s.name sch,t.name tbl,i.name idx,i.is_primary_key pk,i.is_unique uniq,
        c.name col,ic.key_ordinal ordinal,ic.is_included_column included FROM sys.tables t
        JOIN sys.schemas s ON s.schema_id=t.schema_id JOIN sys.indexes i ON i.object_id=t.object_id
        JOIN sys.index_columns ic ON ic.object_id=i.object_id AND ic.index_id=i.index_id
        JOIN sys.columns c ON c.object_id=t.object_id AND c.column_id=ic.column_id WHERE t.is_ms_shipped=0""",
    "foreign_keys": """SELECT fk.name fk,OBJECT_SCHEMA_NAME(f.parent_object_id) child_schema,
        OBJECT_NAME(f.parent_object_id) child,COL_NAME(f.parent_object_id,f.parent_column_id) child_key,
        OBJECT_SCHEMA_NAME(f.referenced_object_id) parent_schema,OBJECT_NAME(f.referenced_object_id) parent,
        COL_NAME(f.referenced_object_id,f.referenced_column_id) parent_key FROM sys.foreign_key_columns f
        JOIN sys.foreign_keys fk ON fk.object_id=f.constraint_object_id""",
    "modules":"SELECT SCHEMA_NAME(schema_id) sch,name,type FROM sys.objects WHERE type IN ('V','P','PC') AND is_ms_shipped=0",
}
EDGES = [
    ("contact_customer","Cust_Linker","CustID","Cust_Info","ID"),
    ("quote_customer","Quoted_Info","CustID","Cust_Info","ID"),
    ("contract_customer","Contract_Info","CustID","Cust_Info","ID"),
    ("contract_quote","Contract_Info","QuotedID","Quoted_Info","ID"),
    ("contract_lines","Contract_Product_Info","ContractID","Contract_Info","ID"),
    ("quote_lines","Quoted_Product_Info","QuotedID","Quoted_Info","ID"),
    ("contract_product","Contract_Product_Info","ProductID","Product_Info","ProductID"),
    ("quote_product","Quoted_Product_Info","ProductID","Product_Info","ProductID"),
    ("product_specs","Product_Spec","ProductID","Product_Info","ProductID"),
    ("attachment_mail","Email_Atta","MailID","Email_Info","ID"),
    ("contract_spec","Contract_Product_Info","SpecID","Product_Spec","ProductSpecID"),
    ("quote_spec","Quoted_Product_Info","SpecID","Product_Spec","ProductSpecID"),
]


def rows(cur, query):
    cur.execute(query + " OPTION (LOOP JOIN, MAXDOP 1, MAX_GRANT_PERCENT=1)")
    return [dict(zip([d[0] for d in cur.description], r)) for r in cur]


def dump(path, data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2,default=str),encoding="utf-8")


def main():
    with closing(pyodbc.connect(CONNECTION+"DATABASE="+DB,autocommit=True,timeout=5)) as db:
        db.timeout=240
        cur=db.cursor()
        assert cur.execute("SELECT CASE WHEN DB_NAME()=? AND SERVERPROPERTY('InstanceName')='SQLEXPRESS' AND DATABASEPROPERTYEX(DB_NAME(),'Updateability')='READ_ONLY' THEN 1 ELSE 0 END",DB).fetchval()==1
        tables={r[0]:(r[1],r[2]) for r in cur.execute("SELECT object_id,SCHEMA_NAME(schema_id),name FROM sys.tables WHERE is_ms_shipped=0")}
        types=dict((r[0],r[1]) for r in cur.execute("SELECT user_type_id,name FROM sys.types"))
        defaults={}
        data={"columns":[], "indexes":[], "modules":rows(cur,META["modules"]), "foreign_keys":rows(cur,META["foreign_keys"])}
        names={}
        for r in cur.execute("SELECT object_id,column_id,name,user_type_id,max_length,precision,scale,is_nullable,default_object_id FROM sys.columns"):
            if r[0] in tables:
                sch,tbl=tables[r[0]]
                names[r[0],r[1]]=r[2]
                data["columns"].append(dict(sch=sch,tbl=tbl,col=r[2],typ=types[r[3]],bytes=r[4],prec=r[5],scale=r[6],nullable=r[7],default_id=r[8],defval=None))
        indexes={(r[0],r[1]):tuple(r[2:]) for r in cur.execute("SELECT object_id,index_id,name,is_primary_key,is_unique FROM sys.indexes") if r[0] in tables}
        for obj,idx,col,ordinal,included in cur.execute("SELECT object_id,index_id,column_id,key_ordinal,is_included_column FROM sys.index_columns"):
            if (obj,idx) in indexes:
                sch,tbl=tables[obj]
                name,pk,uniq=indexes[obj,idx]
                data["indexes"].append(dict(sch=sch,tbl=tbl,idx=name,pk=pk,uniq=uniq,col=names.get((obj,col)),ordinal=ordinal,included=included))
        cols=defaultdict(dict)
        for r in data["columns"]:
            cols[r["sch"]+"."+r["tbl"]][r["col"]]=r
        dump(PRIVATE/"live-catalog.json",data)
        print("Catalog extracted", flush=True)
        offline=parse(next((ROOT/"private/schema").glob("*20261104.sql")))
        live_keys={(t,k) for t,v in cols.items() for k in v}
        old_keys={(t,k) for t,v in offline.items() for k in v["columns"]}
        keys={(r["sch"],r["tbl"],r["idx"],r["pk"],r["uniq"]) for r in data["indexes"]}
        files=rows(cur,"SELECT type_desc,physical_name FROM sys.database_files")
        audit=f"""# 本地恢复副本审计

{DB}，ONLINE、READ_ONLY；实例 SQLEXPRESS（本地共享内存）。D 盘可用 {shutil.disk_usage('D:/').free//1024**3} GiB。
实际文件 {files}

用户表 {len(cols)}，字段 {len(live_keys)}。离线 {len(offline)} 表、{len(old_keys)} 字段，独有字段（在线/离线）{len(live_keys-old_keys)}/{len(old_keys-live_keys)}。
实际主键 {sum(k[3] for k in keys)}，唯一索引（含主键）{sum(k[4] for k in keys)}，普通索引 {sum(not k[4] for k in keys)}，外键 {len(set(r['fk'] for r in data['foreign_keys']))}，
视图 {sum(r['type'].strip()=='V' for r in data['modules'])}，存储过程 {sum(r['type'].strip()!='V' for r in data['modules'])}。
完整字段元数据、默认表达式、索引列、外键及对象目录见本机 private/analysis/live-catalog.json。
"""
        (DOC/"database-audit.md").write_text(audit,encoding="utf-8")
        core={t:cols["csidbo."+t] for t in sorted({e[i] for e in EDGES for i in (1,3)}|{"Email_Relation"})}
        dump(DOC/"core-tables.json",core)
        lines=["# 核心字段字典","物理声明可信度高。业务释义为候选，需结合界面或业务人员确认。"]
        meanings={"CustID":"客户标识候选","ProductID":"产品标识候选","QuotedID":"报价标识候选","ContractID":"合同标识候选","ID":"行标识候选","SpecID":"规格标识候选","CustName":"客户名称候选","GoodsCName":"产品中文名称候选","MailID":"邮件标识候选"}
        for t,fields in core.items():
            lines.extend(["","## "+t,"|字段|类型|最大字节|精度/小数位|允许空|业务释义及可信度|","|---|---|---|---|---|---|"])
            for k,r in fields.items():
                lines.append(f"|{k}|{r['typ']}|{r['bytes']}|{r['prec']}/{r['scale']}|{r['nullable']}|{meanings.get(k,'待确认')}（待确认）|")
        (DOC/"data-dictionary.md").write_text("\n".join(lines),encoding="utf-8")
        report=["# 当前快照关联验证","父键非空唯一、类型一致、子键全量匹配且业务方向一致才列为已验证（技术关联）；零样本不可验证。NULL 和零占位均计入分母。重复匹配指一条子记录命中多个父记录。",
                "|候选(子→父)|子行|NULL 比例|匹配率|孤儿(非空)|多匹配子行|父键重复额外行|基数(观测)|结论|","|---|---:|---:|---:|---:|---:|---:|---|---|"]
        evidence={}
        graph=["# 快照已验证技术关系","\n```mermaid","flowchart LR"]
        for code,c,ck,p,pk in EDGES:
            child="csidbo."+ident(c); parent="csidbo."+ident(p)
            compatible=core[c][ck]["typ"]==core[p][pk]["typ"]
            n,pn,distinct=cur.execute(f"SELECT COUNT_BIG(*),COUNT_BIG({pk}),COUNT_BIG(DISTINCT {pk}) FROM {parent}").fetchone()
            total,nulls,matches,ambiguous,distinct_child=cur.execute(f"""SELECT COUNT_BIG(*),COUNT_BIG(*)-COUNT_BIG(c.{ck}),
                COUNT_BIG(CASE WHEN p.n>0 THEN 1 END),COUNT_BIG(CASE WHEN p.n>1 THEN 1 END),COUNT_BIG(DISTINCT c.{ck})
                FROM {child} c LEFT JOIN (SELECT {pk},COUNT_BIG(*) n FROM {parent} GROUP BY {pk}) p ON c.{ck}=p.{pk}""").fetchone()
            print(code,total,matches,flush=True)
            verdict="待验证"
            if compatible and total and n==pn==distinct and matches==total and not ambiguous:
                verdict="已验证"
            elif total and not matches: verdict="不成立"
            elif total and matches/total>=0.95 and not ambiguous: verdict="高可信候选"
            if code in ("contract_spec","quote_spec","contract_quote") and verdict=="已验证":
                # Cross-check the second business key for aliases / source-document links.
                extra="ProductID" if code.endswith("spec") else "CustID"
                if cur.execute(f"SELECT COUNT_BIG(*) FROM {child} c JOIN {parent} p ON c.{ck}=p.{pk} WHERE c.{extra}<>p.{extra} OR c.{extra} IS NULL OR p.{extra} IS NULL").fetchval():
                    verdict="待验证"
            cardinal="无样本" if not matches else ("多重父匹配" if ambiguous else ("多对一" if total-nulls>distinct_child else "一对一"))
            rate=lambda v: f"{v/total:.2%}" if total else "—"
            report.append(f"|{c}.{ck} → {p}.{pk}|{total}|{rate(nulls)}|{rate(matches)}|{total-nulls-matches}|{ambiguous}|{pn-distinct}|{cardinal}|{verdict}|")
            evidence[code]=dict(status=verdict,compatible=compatible,parent_rows=n,parent_null=n-pn,child_rows=total,matched=matches)
            if verdict=="已验证": graph.append(f"  {c} -->|{ck}| {p}")
        report.append("\n邮件与客户：Email_Relation.RecordID 依赖 ModuleID；没有客户模块判别依据，待验证，禁止查询。")
        graph.append("```")
        for file,content in [("relationship-validation",report),("er-model",graph),("candidate-relationships",["# 候选映射","依据为物理类型、字段上下文与独立聚合匹配，详见 relationship-validation.md。"]+[f"- {c}.{ck} → {p}.{pk}" for _,c,ck,p,pk in EDGES]+["- 邮件 → 客户依赖模块判别，待验证。"])]:
            (DOC/(file+".md")).write_text("\n".join(content),encoding="utf-8")
        from crm_service import snapshot
        dump(PRIVATE/"relationships-live.json",dict(snapshot=snapshot(cur),edges=evidence))
        # Resolve definitions after the independent relationship report has been saved.
        cur.execute("SELECT object_id, OBJECT_DEFINITION(object_id) FROM sys.objects WHERE type='D' OPTION (MAXDOP 1)")
        defaults=dict((r[0],r[1]) for r in cur)
        for r in data["columns"]:
            r["defval"]=defaults.get(r["default_id"])
        dump(PRIVATE/"live-catalog.json",data)
        dump(DOC/"core-tables.json",core)
        print(audit.split("实际文件")[0],len(cols),len(live_keys))
        print({k:v["status"] for k,v in evidence.items()})

if __name__=="__main__":
    main()



