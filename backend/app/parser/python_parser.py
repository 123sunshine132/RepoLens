"""Tree-sitter symbol extraction with byte-exact locations and partial recovery."""

from dataclasses import dataclass
from hashlib import sha256

import tree_sitter_python
from tree_sitter import Language, Node, Parser

from app.ingestion.github_loader import module_name


@dataclass
class ParsedSymbol:
    kind: str
    name: str
    qualified_name: str
    signature: str
    docstring: str | None
    node: Node
    declaration: Node
    parent: int | None


def parse(source: bytes, path: str) -> tuple[list[ParsedSymbol], str, str | None]:
    tree = Parser(Language(tree_sitter_python.language())).parse(source)
    root = tree.root_node
    module = module_name(path)
    symbols = [ParsedSymbol("module", module.split(".")[-1], module, "", None, root, root, None)]

    def visit(node: Node, parent: int) -> None:
        decorated = node.type == "decorated_definition"
        declaration = node.child_by_field_name("definition") if decorated else node
        if declaration is None:
            return
        if declaration.type in {"function_definition", "class_definition"}:
            name_node = declaration.child_by_field_name("name")
            body = declaration.child_by_field_name("body")
            if name_node is None or body is None:
                return
            name = source[name_node.start_byte : name_node.end_byte].decode()
            kind = (
                "class"
                if declaration.type == "class_definition"
                else ("method" if symbols[parent].kind == "class" else "function")
            )
            signature = source[declaration.start_byte : body.start_byte].decode().rstrip()
            doc = None
            if body.named_children:
                first = body.named_children[0]
                if (
                    first.type == "expression_statement"
                    and first.named_children
                    and first.named_children[0].type == "string"
                ):
                    doc = source[first.start_byte : first.end_byte].decode()
            index = len(symbols)
            symbols.append(
                ParsedSymbol(
                    kind,
                    name,
                    f"{symbols[parent].qualified_name}.{name}",
                    signature,
                    doc,
                    node,
                    declaration,
                    parent,
                )
            )
            for child in body.named_children:
                visit(child, index)
        else:
            for child in declaration.named_children:
                visit(child, parent)

    for child in root.named_children:
        visit(child, 0)
    if root.named_children:
        first = root.named_children[0]
        if (
            first.type == "expression_statement"
            and first.named_children
            and first.named_children[0].type == "string"
        ):
            symbols[0].docstring = source[first.start_byte : first.end_byte].decode()
    errors = []

    def collect(node: Node) -> None:
        if node.type == "ERROR" or node.is_missing:
            errors.append(f"{node.type} at line {node.start_point.row + 1}")
        if node.has_error:
            for child in node.children:
                collect(child)

    collect(root)
    return (
        symbols,
        "PARTIAL_ERROR" if root.has_error else "SUCCESS",
        "; ".join(errors)[:2000] or None,
    )


def digest(source: bytes) -> str:
    return sha256(source).hexdigest()
