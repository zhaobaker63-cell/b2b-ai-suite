"""Offline reader for SSMS CREATE TABLE batches. Never opens a SQL connection."""
import argparse
import codecs
import json
import re
from pathlib import Path

IDENT = r"\[((?:[^\]]|\]\])+)\]"
TABLE = re.compile(r"^CREATE TABLE\s+" + IDENT + r"\." + IDENT + r"\s*\(", re.I)
COLUMN = re.compile(IDENT + r"\s+(?P<type>\[[^\]]+\](?:\.\[[^\]]+\])?(?:\([^)]*\))?)\s+(?P<attrs>.*)", re.I)


def parse(path):
    raw = path.read_bytes()
    encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    ddl = raw.decode(encoding)
    catalog = {}
    for batch in re.split(r"(?im)^GO[ \t]*\r?$", ddl):
        batch = batch.strip()
        table = TABLE.match(batch)
        if not table:
            if re.search(r"(?im)^CREATE TABLE\b", batch):
                raise ValueError("Unsupported CREATE TABLE header")
            continue
        name = ".".join(table.groups())
        columns = {}
        head = re.split(r"(?im)^\s*(?:CONSTRAINT\b|PRIMARY KEY\b|UNIQUE\b|\))", batch[table.end():], 1)[0]
        for line in head.strip().splitlines():
            field = COLUMN.fullmatch(line.strip())
            if not field:
                raise ValueError(f"Unsupported column in {name}: {line}")
            key = field[1].replace("]]", "]")
            if key in columns:
                raise ValueError(f"Duplicate column in {name}: {key}")
            attrs = field["attrs"]
            columns[key] = dict(type=field["type"].replace("[", "").replace("]", ""),
                                nullable="NOT NULL" not in attrs.upper(),
                                identity="IDENTITY(" in attrs.upper())
        pk = re.search(r"PRIMARY KEY(?:\s+(?:NON)?CLUSTERED)?\s*\(([^)]*)\)", batch, re.I)
        if name in catalog or not columns:
            raise ValueError(f"Duplicate or empty table: {name}")
        catalog[name] = dict(columns=columns, primary_key=re.findall(IDENT, pk[1]) if pk else [])
    if not catalog:
        raise ValueError("No SSMS tables found")
    return catalog


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schema", type=Path, nargs="?",
                        default=root / "private/schema/FTTXRUN_Schema_20261104.sql")
    args = parser.parse_args()
    catalog = parse(args.schema)
    output = root / "private/analysis/catalog.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{len(catalog)} tables, {sum(len(t['columns']) for t in catalog.values())} columns; {output}")


if __name__ == "__main__":
    main()
