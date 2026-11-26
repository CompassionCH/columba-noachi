"""Static multi-company review hints, anchored to changed lines."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable, Iterator
from pathlib import PurePosixPath

Hint = tuple[int, str]
Sources = Callable[[], Iterable[bytes]]
_COMPANY = re.compile(r"\bcompany_id\b|\benv\.(?:company|companies)\b")
_RULE = re.compile(
    r"""<record\b(?=[^>]*\bmodel\s*=\s*['"]ir\.rule['"])[^>]*?(?:/>|>.*?</record\s*>)""",
    re.DOTALL,
)
_XML_DOMAIN = re.compile(
    r"""<field\s+name=['"]domain(?:_force)?['"][^>]*>.*?</field\s*>"""
    r"""|<attribute\s+name\s*=\s*['"]domain['"][^>]*>.*?</attribute\s*>"""
    r"""|\bdomain\s*=\s*(["']).*?\1""",
    re.DOTALL,
)
_SEARCHES = {
    "search",
    "_search",
    "search_count",
    "search_read",
    "search_fetch",
    "name_search",
    "_name_search",
    "read_group",
    "_read_group",
    "filtered_domain",
}


def xml_hints(path: str, data: bytes, changed: set[int]) -> Iterator[Hint]:
    if not data:
        return
    if PurePosixPath(path).parent.name == "security":
        yield min(changed), "security_xml"
    text = data.decode("utf-8", "replace")
    for pattern, kind in ((_RULE, "record_rule"), (_XML_DOMAIN, "company_domain")):
        for match in pattern.finditer(text):
            if kind == "company_domain" and not _COMPANY.search(match[0]):
                continue
            start = text.count("\n", 0, match.start()) + 1
            end = start + match[0].count("\n")
            if (line := _changed(changed, start, end)) is not None:
                yield line, kind


def _parse(data: bytes) -> ast.Module | None:
    try:
        return ast.parse(data)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _changed(lines: set[int], start: int, end: int) -> int | None:
    return min((line for line in lines if start <= line <= end), default=None)


def _anchor(lines: set[int], node: ast.expr | ast.stmt | ast.keyword) -> int | None:
    return _changed(lines, node.lineno, node.end_lineno or node.lineno)


def _attr(node: ast.expr) -> str | None:
    return node.attr if isinstance(node, ast.Attribute) else None


def _string(node: ast.expr) -> str:
    return (
        node.value
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        else ""
    )


def _assignments(statements: Iterable[ast.stmt]) -> Iterator[tuple[str, ast.expr]]:
    for statement in statements:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    yield target.id, statement.value
        elif (
            isinstance(statement, ast.AnnAssign)
            and statement.value is not None
            and isinstance(statement.target, ast.Name)
        ):
            yield statement.target.id, statement.value


def _field(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "fields"
    )


def _dependent(node: ast.expr) -> Iterator[ast.keyword]:
    if isinstance(node, ast.Call) and _field(node):
        for keyword in node.keywords:
            if (
                keyword.arg == "company_dependent"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True
            ):
                yield keyword


def _company_reference(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return _COMPANY.search(_string(node)) is not None
    if isinstance(node, ast.Attribute):
        return node.attr == "company_id" or (
            node.attr in ("company", "companies")
            and (
                isinstance(node.value, ast.Name)
                and node.value.id == "env"
                or _attr(node.value) == "env"
            )
        )
    return False


def _domain_parts(node: ast.AST) -> Iterator[ast.expr]:
    if isinstance(node, ast.Call) and _attr(node.func) in _SEARCHES:
        yield from node.args[:1]
    elif isinstance(node, ast.keyword) and node.arg == "domain":
        yield node.value
    elif isinstance(node, ast.Tuple) and len(node.elts) == 3 and _string(node.elts[1]):
        # A domain leaf may be assigned to a local variable before a search.
        operator = _string(node.elts[1])
        if operator in (
            "=",
            "!=",
            "=?",
            "in",
            "not in",
            "child_of",
            "parent_of",
            "<",
            "<=",
            ">",
            ">=",
            "like",
            "ilike",
            "any",
            "not any",
        ):
            yield node
    elif isinstance(node, ast.Assign | ast.AnnAssign):
        yield from (value for name, value in _assignments([node]) if name == "domain")


def _company_domains(domain: ast.expr, lines: set[int]) -> Iterator[int]:
    if isinstance(domain, ast.List):
        for part in domain.elts:
            yield from _company_domains(part, lines)
    elif (line := _anchor(lines, domain)) is not None and any(
        _company_reference(node) for node in ast.walk(domain)
    ):
        yield line


def _classes(tree: ast.Module) -> Iterator[dict[str, ast.expr]]:
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            yield dict(_assignments(node.body))


def _models(sources: Iterable[bytes]) -> Iterator[dict[str, ast.expr]]:
    for source in sources:
        if (tree := _parse(source)) is not None:
            yield from _classes(tree)


def _new_models(
    tree: ast.Module, changed: set[int], peers: Sources, before: Sources
) -> Iterator[Hint]:
    candidates = {}
    for model in _classes(tree):
        name = model.get("_name")
        if name is None or not _string(name) or "company_id" in model:
            continue
        if (line := _anchor(changed, name)) is not None:
            candidates[_string(name)] = line
    if not candidates:
        return
    if not any(
        ("_name" in peer or "_inherit" in peer)
        and "company_id" in peer
        and _field(peer["company_id"])
        for peer in _models(peers())
    ):
        return
    for model in _models(before()):
        if "_name" in model:
            candidates.pop(_string(model["_name"]), None)
    for line in candidates.values():
        yield line, "model_without_company"


def _sudo_hints(
    tree: ast.Module, changed: set[int], sudo: list[int], peers: Sources
) -> Iterator[Hint]:
    near = {line for line in changed if any(abs(line - call) <= 2 for call in sudo)}
    if not near:
        return
    fields = {
        name
        for model in _models(peers())
        for name, value in model.items()
        if any(_dependent(value))
    }
    reads = {
        (node.end_lineno or node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in fields
        and isinstance(node.ctx, ast.Load)
    }
    for call in sudo:
        for read in reads:
            if abs(call - read) <= 2:
                if call in near:
                    yield call, "sudo_company_dependent"
                elif read in near:
                    yield read, "sudo_company_dependent"


def python_hints(
    data: bytes, changed: set[int], peers: Sources, before: Sources | None
) -> Iterator[Hint]:
    tree = _parse(data)
    if tree is None:
        return
    sudo = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            attr = _attr(node.func)
            if attr == "with_company" and (line := _anchor(changed, node)) is not None:
                yield line, "with_company"
            elif attr == "sudo":
                sudo.append(node.func.end_lineno or node.lineno)
            for keyword in _dependent(node):
                if (line := _anchor(changed, keyword)) is not None:
                    yield line, "company_dependent"
        for domain in _domain_parts(node):
            yield from (
                (line, "company_domain") for line in _company_domains(domain, changed)
            )
    yield from _sudo_hints(tree, changed, sudo, peers)
    if before is not None:
        yield from _new_models(tree, changed, peers, before)
