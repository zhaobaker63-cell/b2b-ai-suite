import argparse
import os
import re
import subprocess
from pathlib import Path
from uuid import uuid4


def literal(value):
    return "N'" + str(value).replace("'", "''") + "'"


def sql(statement, db="master"):
    subprocess.run(["sqlcmd", "-S", r"localhost\SQLEXPRESS", "-E", "-C", "-b",
                    "-x", "-X", "-f", "65001", "-d", db, "-Q",
                    "SET NOCOUNT ON; SET XACT_ABORT ON; " + statement], check=True)


def name(value):
    if not re.fullmatch(r"CRM_AI_Demo_[0-9a-f]{32}", value):
        raise ValueError("Expected a database name printed by init or restore")
    return value


def new_name():
    return "CRM_AI_Demo_" + uuid4().hex


def guard(db):
    return (f"IF NOT EXISTS (SELECT 1 FROM [{db}].dbo.DemoIdentity "
            "WHERE tag='CRM-AI-Bridge-fixture-v1') THROW 51000,'Unknown fixture',1; ")


def create(root):
    db = new_name()
    sql(f"CREATE DATABASE [{db}] ON (NAME=DemoData,FILENAME={literal(root / (db+'.mdf'))}) "
        f"LOG ON (NAME=DemoLog,FILENAME={literal(root / (db+'.ldf'))})")
    sql(Path(__file__).with_name("fixture.sql").read_text(encoding="utf-8"), db)
    return db


def backup(root, db):
    file = root / (new_name() + ".bak")
    with file.open("xb"):
        pass
    sql(guard(db) + f"BACKUP DATABASE [{db}] TO DISK={literal(file)} WITH COPY_ONLY,CHECKSUM")
    return file


def restore(root, filename):
    file = Path(filename).resolve(strict=True)
    if file.parent != root or file.suffix.lower() != ".bak":
        raise ValueError("Choose a demo .bak from the configured directory")
    name(file.stem)
    db = new_name()
    moves = (f"MOVE 'DemoData' TO {literal(root / (db+'.mdf'))}, "
             f"MOVE 'DemoLog' TO {literal(root / (db+'.ldf'))}")
    sql(f"RESTORE VERIFYONLY FROM DISK={literal(file)} WITH CHECKSUM,{moves}")
    sql(f"IF DB_ID('{db}') IS NOT NULL THROW 51001,'Destination exists',1; "
        f"RESTORE DATABASE [{db}] FROM DISK={literal(file)} WITH CHECKSUM,{moves}")
    sql(guard(db))
    return db


def verify(a, b):
    if a == b:
        raise ValueError("Choose distinct databases")
    query = guard(a) + guard(b)
    for table in ["Customers", "Products", "Quotes", "Contracts", "DemoIdentity"]:
        for left, right in [(a, b), (b, a)]:
            query += (f"IF EXISTS (SELECT * FROM [{left}].dbo.{table} EXCEPT "
                      f"SELECT * FROM [{right}].dbo.{table}) THROW 51002,'Mismatch: {table}',1; ")
    sql(query)
    print("PASS: all five tables match")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=os.getenv("CRM_DATA_DIR", r"D:\CRM-AI-Bridge"))
    subs = parser.add_subparsers(dest="cmd", required=True)
    subs.add_parser("init")
    subs.add_parser("backup").add_argument("database", type=name)
    subs.add_parser("restore").add_argument("file")
    check = subs.add_parser("verify")
    check.add_argument("source", type=name)
    check.add_argument("restored", type=name)
    subs.add_parser("selftest")
    args = parser.parse_args()
    root = Path(args.data_dir).resolve()
    if root.drive.upper() != "D:" or any(c in str(root) for c in "\r\n"):
        parser.error("Choose a local directory on D:")
    if args.cmd == "verify":
        return verify(args.source, args.restored)
    root.mkdir(parents=True, exist_ok=True)
    if args.cmd == "backup":
        print(backup(root, args.database))
    elif args.cmd == "restore":
        print(restore(root, args.file))
    else:
        db = create(root)
        print(db, flush=True)
        if args.cmd == "selftest":
            file = backup(root, db)
            print(file, flush=True)
            restored = restore(root, file)
            print(restored, flush=True)
            verify(db, restored)


if __name__ == "__main__":
    main()
