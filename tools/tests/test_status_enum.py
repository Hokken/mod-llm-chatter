#!/usr/bin/env python3
"""Every status literal in SQL is a value of its table's ENUM.

MySQL runs strict, so one value outside the ENUM fails the
whole statement with error 1265.
"""

import ast
import re
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parents[2]
SCHEMA = (
    MODULE_DIR / 'data/sql/characters/base/00000000_llm_chatter_tables.sql'
)

# Adjacent "..." pieces make one statement.
_CPP_LITERAL = re.compile(r'(?:"(?:[^"\\\n]|\\.)*"\s*)+')
_COMPARISON = re.compile(
    r"\bstatus\s*(?:=|!=|<>)\s*'(\w+)'"
    r"|\bstatus\s+(?:NOT\s+)?IN\s*\(([^)]*)\)"
)


def _status_enums():
    enums = {}
    for block in SCHEMA.read_text(encoding='utf-8').split('CREATE TABLE')[1:]:
        table = re.search(r'`(\w+)`', block).group(1)
        column = re.search(r'`status`\s+ENUM\(([^)]*)\)', block)
        if column:
            enums[table] = set(re.findall(r"'(\w+)'", column.group(1)))
    return enums


def _cpp_strings(source):
    for match in _CPP_LITERAL.finditer(source):
        yield re.sub(r'"\s*"', '', match.group(0))


def _python_strings(source):
    nodes = list(ast.walk(ast.parse(source)))
    in_fstring = {
        id(part)
        for node in nodes if isinstance(node, ast.JoinedStr)
        for part in node.values
    }
    for node in nodes:
        if isinstance(node, ast.JoinedStr):
            yield ''.join(
                part.value if isinstance(part, ast.Constant) else '?'
                for part in node.values
            )
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in in_fstring):
            yield node.value


def _status_statements(enums):
    sources = [(p, _cpp_strings) for p in sorted(MODULE_DIR.glob('src/*.cpp'))]
    sources += [(p, _python_strings)
                for p in sorted(MODULE_DIR.glob('tools/*.py'))]
    for path, strings in sources:
        for sql in strings(path.read_text(encoding='utf-8')):
            tables = [t for t in enums if re.search(rf'\b{t}\b', sql)]
            values = [
                value
                for single, listed in _COMPARISON.findall(sql)
                for value in ([single] if single
                              else re.findall(r"'(\w+)'", listed))
            ]
            if tables and values:
                yield path.name, sql, tables, values


def test_status_literals_are_in_the_table_enum():
    enums = _status_enums()
    statements = list(_status_statements(enums))
    # Both group cancels were parsed, each as its own statement.
    cancels = {
        name for name, sql, tables, _ in statements
        if tables == ['llm_chatter_events']
        and "status = 'pending'" in sql and 'group_id' in sql
    }
    assert {'LLMChatterGroupLootRoll.cpp', 'chatter_db.py'} <= cancels

    invalid = [
        (name, tables, value)
        for name, _, tables, values in statements
        for value in values
        if not all(value in enums[table] for table in tables)
    ]
    assert invalid == []


if __name__ == '__main__':
    test_status_literals_are_in_the_table_enum()
    print('OK')
