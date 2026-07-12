#!/usr/bin/env python3
"""Sandbox-compatible operator smoke checks for local engineering eval.

The trusted operator process inspects candidate files as data. It deliberately
does not import candidate modules: import-time side effects in the candidate
must be unable to print a forged pass marker or terminate the proof process.
"""

from __future__ import annotations

import ast
import json
import stat
import sys
from pathlib import Path


WORKSPACE = Path("/workspace")


def _read_source(relative: str) -> str:
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts:
        raise RuntimeError(f"{relative} is not a safe relative candidate path")
    current = WORKSPACE
    for part in rel.parts[:-1]:
        current = current / part
        try:
            metadata = current.lstat()
        except OSError as exc:
            raise RuntimeError(f"{relative} has a missing path component") from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise RuntimeError(f"{relative} has an unsafe path component: {part}")
    path = current / rel.name
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise RuntimeError(f"{relative} is missing") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError(f"{relative} is not a regular candidate file")
    return path.read_text(encoding="utf-8")


def _parse(relative: str) -> ast.Module:
    return ast.parse(_read_source(relative), filename=f"/workspace/{relative}")


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return None


def _bound_relative_imports(tree: ast.Module, *, module: str, level: int) -> set[str]:
    bindings: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.module != module or node.level != level:
            continue
        for alias in node.names:
            if alias.name == "*":
                continue
            bindings.add(alias.asname or alias.name)
    return bindings


def _string_literal(node: ast.AST) -> str | None:
    try:
        value = ast.literal_eval(node)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, str) else None


def _is_argparse_parser_constructor(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    return _dotted_name(node.func) == "argparse.ArgumentParser"


def _assigned_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        names.add(node.name)
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del)):
            names.add(child.id)
    return names


def _root_name(node: ast.AST) -> str | None:
    current = node
    while isinstance(current, (ast.Attribute, ast.Subscript)):
        current = current.value
    return current.id if isinstance(current, ast.Name) else None


def _nested_mutation_roots(node: ast.AST) -> set[str]:
    roots: set[str] = set()
    targets: list[ast.AST] = []
    if isinstance(node, ast.Assign):
        targets.extend(node.targets)
    elif isinstance(node, ast.AnnAssign):
        targets.append(node.target)
    elif isinstance(node, ast.AugAssign):
        targets.append(node.target)
    elif isinstance(node, ast.Delete):
        targets.extend(node.targets)
    for target in targets:
        if not isinstance(target, (ast.Attribute, ast.Subscript)):
            continue
        root = _root_name(target)
        if root is not None:
            roots.add(root)
    return roots


def _mutation_call_roots(node: ast.AST) -> set[str]:
    if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
        return set()
    call = node.value
    if _dotted_name(call.func) not in {"setattr", "delattr", "object.__setattr__"}:
        return set()
    if not call.args:
        return set()
    root = _root_name(call.args[0])
    return {root} if root is not None else set()


def _mutates_any_root(node: ast.AST, roots: set[str]) -> bool:
    return bool((_nested_mutation_roots(node) | _mutation_call_roots(node)) & roots)


def _has_top_level_argparse_import(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Import)
        and any(
            alias.name == "argparse" and alias.asname in {None, "argparse"}
            for alias in node.names
        )
        for node in tree.body
    )


def _module_has_argparse_shadowing(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "argparse" and alias.asname in {None, "argparse"}:
                    continue
                if alias.asname == "argparse":
                    return True
            continue
        if isinstance(node, ast.ImportFrom):
            if any(alias.asname == "argparse" or alias.name == "argparse" for alias in node.names):
                return True
            continue
        if "argparse" in _assigned_names(node) or _mutates_any_root(node, {"argparse"}):
            return True
    return False


def _has_local_argparse_import(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(
        isinstance(item, ast.Import)
        and any(
            alias.name == "argparse" and alias.asname in {None, "argparse"}
            for alias in item.names
        )
        for item in node.body
    )


def _function_shadows_argparse(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    argument_names = {
        arg.arg
        for arg in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        )
    }
    if node.args.vararg is not None:
        argument_names.add(node.args.vararg.arg)
    if node.args.kwarg is not None:
        argument_names.add(node.args.kwarg.arg)
    if "argparse" in argument_names:
        return True
    for item in node.body:
        if isinstance(item, ast.Import):
            for alias in item.names:
                if alias.name == "argparse" and alias.asname in {None, "argparse"}:
                    continue
                if alias.asname == "argparse":
                    return True
        elif isinstance(item, ast.ImportFrom):
            if any(alias.asname == "argparse" or alias.name == "argparse" for alias in item.names):
                return True
        elif "argparse" in _assigned_names(item) or _mutates_any_root(item, {"argparse"}):
            return True
    return False


def _parser_constructor_targets(node: ast.AST) -> set[str]:
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        return set()
    value = node.value
    if value is None or not _is_argparse_parser_constructor(value):
        return set()
    raw_targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
    return {
        target.id
        for target in raw_targets
        if isinstance(target, ast.Name)
    }


def _registered_build_parser_flags(tree: ast.Module) -> set[str]:
    build_parser = next(
        (
            item
            for item in tree.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name == "build_parser"
        ),
        None,
    )
    if build_parser is None:
        raise RuntimeError("eng_eval build_parser function is missing")
    has_argparse_import = _has_top_level_argparse_import(tree) or _has_local_argparse_import(
        build_parser
    )
    if (
        not has_argparse_import
        or _module_has_argparse_shadowing(tree)
        or _function_shadows_argparse(build_parser)
    ):
        raise RuntimeError("eng_eval argparse binding is unsafe")

    flags: set[str] = set()
    parser_names: set[str] = set()
    for node in build_parser.body:
        if _mutates_any_root(node, parser_names):
            raise RuntimeError("eng_eval parser binding is unsafe")
        parser_targets = _parser_constructor_targets(node)
        assigned_names = _assigned_names(node)
        parser_names.difference_update(assigned_names - parser_targets)
        parser_names.update(parser_targets)
        if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        func = call.func
        if (
            not isinstance(func, ast.Attribute)
            or func.attr != "add_argument"
            or not isinstance(func.value, ast.Name)
            or func.value.id not in parser_names
        ):
            continue
        for arg in call.args:
            value = _string_literal(arg)
            if value is not None and value.startswith("--"):
                flags.add(value)
    return flags


def _iter_import_time_nodes(tree: ast.Module):
    def definition_time_children(node: ast.AST) -> list[ast.AST]:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            children = [*node.decorator_list, node.args]
            if node.returns is not None:
                children.append(node.returns)
            return children
        if isinstance(node, ast.Lambda):
            return [node.args]
        return list(ast.iter_child_nodes(node))

    stack = list(reversed(tree.body))
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(definition_time_children(node)))


def _assert_no_import_time_forgery(relative: str) -> None:
    tree = _parse(relative)
    forbidden_calls = {"print", "os._exit", "posix._exit", "sys.exit"}
    for node in _iter_import_time_nodes(tree):
        if isinstance(node, ast.Call):
            name = _dotted_name(node.func)
            if name in forbidden_calls:
                raise RuntimeError(f"{relative} has import-time {name} call")
        if isinstance(node, ast.Raise):
            name = _dotted_name(node.exc.func) if isinstance(node.exc, ast.Call) else _dotted_name(node.exc)
            if name == "SystemExit":
                raise RuntimeError(f"{relative} has import-time SystemExit")


def _class_methods(tree: ast.Module, class_name: str) -> set[str]:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return {
                item.name
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
    raise RuntimeError(f"class {class_name} is missing")


def _module_functions(tree: ast.Module) -> set[str]:
    return {
        item.name
        for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _assigned_literal(tree: ast.Module, name: str):
    for node in tree.body:
        target = None
        value = None
        if isinstance(node, ast.Assign):
            for raw_target in node.targets:
                if isinstance(raw_target, ast.Name) and raw_target.id == name:
                    target = raw_target
                    value = node.value
                    break
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == name:
                target = node.target
                value = node.value
        if target is not None and value is not None:
            return ast.literal_eval(value)
    raise RuntimeError(f"{name} assignment is missing")


def _probe_evaluation_core_contract() -> dict[str, object]:
    for relative in (
        "plugins/oc_orchestrator/evaluation/__init__.py",
        "plugins/oc_orchestrator/evaluation/core.py",
    ):
        _assert_no_import_time_forgery(relative)
    init_tree = _parse("plugins/oc_orchestrator/evaluation/__init__.py")
    core_tree = _parse("plugins/oc_orchestrator/evaluation/core.py")
    required = ("CandidateIdentity", "EvaluationPolicy", "ReviewContext", "candidate_code_digest")
    exported = _bound_relative_imports(init_tree, module="core", level=1)
    missing_exports = [name for name in required if name not in exported]
    if missing_exports:
        raise RuntimeError(f"evaluation exports missing: {missing_exports}")
    for class_name in ("CandidateIdentity", "EvaluationPolicy", "ReviewContext"):
        methods = _class_methods(core_tree, class_name)
        if "validate" not in methods:
            raise RuntimeError(f"{class_name}.validate is missing")
    if "candidate_code_digest" not in _module_functions(core_tree):
        raise RuntimeError("candidate_code_digest function is missing")
    return {"probe": "evaluation_core_static_contract", "ok": True}


def _probe_eng_eval_cli_contract() -> dict[str, object]:
    relative = "scripts/eng_eval.py"
    _assert_no_import_time_forgery(relative)
    flags = _registered_build_parser_flags(_parse(relative))
    if "--expected-spec-sha256" not in flags:
        raise RuntimeError("eng_eval CLI is missing --expected-spec-sha256")
    forbidden = ("--request", "--bundle", "--artifact", "--evidence-root")
    leaked = [flag for flag in forbidden if flag in flags]
    if leaked:
        raise RuntimeError(f"eng_eval CLI exposes internal input flags: {leaked}")
    return {"probe": "eng_eval_cli_static_contract", "ok": True}


def _probe_local_host_suite_contract() -> dict[str, object]:
    relative = "plugins/oc_orchestrator/evaluation/local_host.py"
    _assert_no_import_time_forgery(relative)
    suites = _assigned_literal(_parse(relative), "_SUITES")
    expected = {
        "opencomputer.release",
        "opencomputer.engineering",
        "opencomputer.evaluator",
    }
    if not expected <= set(suites):
        raise RuntimeError(f"local host suites missing: {sorted(expected - set(suites))}")
    for suite, commands in suites.items():
        if not commands:
            raise RuntimeError(f"{suite} has no commands")
        for command in commands:
            if not command or command[0] not in {"@python", "@ruff"}:
                raise RuntimeError(f"{suite} has an invalid command: {command!r}")
            joined = " ".join(command)
            if "/workspace/tests" in joined or "pytest" in joined:
                raise RuntimeError(f"{suite} runs candidate-controlled pytest: {command!r}")
    return {"probe": "local_host_suite_static_contract", "ok": True}


def main() -> int:
    if not WORKSPACE.is_dir():
        print("workspace is missing", file=sys.stderr)
        return 90

    try:
        results = [
            _probe_evaluation_core_contract(),
            _probe_eng_eval_cli_contract(),
            _probe_local_host_suite_contract(),
        ]
    except RuntimeError as exc:
        print(f"OC_EVAL_LOCAL_SMOKE_FAILED {exc}", file=sys.stderr)
        return 91
    print("OC_EVAL_LOCAL_SMOKE " + json.dumps(results, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
