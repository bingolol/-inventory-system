"""Conservative AST proof that a G-40 keyword is an ORM selection, not a value.

No runtime application import, no exemptions keyed by source paths or symbol
names like ``db``. A real mapped model (or its actual column projection), an
unambiguous declared SQLAlchemy Session/factory and that model's exact mapped
column are required. Aliases and unfamiliar/shadowed expressions fail closed.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=None)
def model_columns(backend: Path):
    """Resolve actual project declarative models, including explicit reexports.

    Read source declarations only: the audit script must not instantiate the
    application or select any user's SQLite file. The runtime-mapping parity
    test independently verifies these declared Model/column identities.
    """
    exports = {}
    columns = {}
    trees = {path.stem: ast.parse(path.read_text(encoding="utf-8"))
             for path in sorted(backend.glob("models*.py"))}
    for module, tree in trees.items():
        bases = {alias.asname or alias.name for n in tree.body
                 if isinstance(n, ast.ImportFrom) and n.module in ("database", "backend.database")
                 for alias in n.names if alias.name == "Base"}
        column_names = {alias.asname or alias.name for n in tree.body
                        if isinstance(n, ast.ImportFrom) and n.module in ("sqlalchemy", "sqlalchemy.orm")
                        for alias in n.names if alias.name in ("Column", "mapped_column")}
        for klass in tree.body:
            if not isinstance(klass, ast.ClassDef) or not any(
                    isinstance(base, ast.Name) and base.id in bases for base in klass.bases):
                continue
            if not any(isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
                       and isinstance(n.value.value, str) and any(isinstance(t, ast.Name)
                       and t.id == "__tablename__" for t in n.targets) for n in klass.body):
                continue
            names = set()
            for stmt in klass.body:
                if not isinstance(stmt, (ast.Assign, ast.AnnAssign)) or not isinstance(stmt.value, ast.Call):
                    continue
                if not isinstance(stmt.value.func, ast.Name) or stmt.value.func.id not in column_names:
                    continue
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                names.update(t.id for t in targets if isinstance(t, ast.Name))
            if names:
                canonical = f"{module}.{klass.name}"
                columns[canonical] = frozenset(names)
                exports[canonical] = canonical
    # Actual module import reexports also denote that one mapped class. Do not
    # infer from the class name alone or from a foreign module's same name.
    for module, tree in trees.items():
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module in trees:
                for alias in node.names:
                    original = f"{node.module}.{alias.name}"
                    if original in columns:
                        exports[f"{module}.{alias.asname or alias.name}"] = original
    if not columns:
        raise RuntimeError("G-40: no real mapped model declarations found")
    return exports, columns


_SCOPES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_SESSION_TYPES = frozenset({"sqlalchemy.orm.Session", "sqlalchemy.orm.session.Session",
                            "database.SecureSession", "backend.database.SecureSession"})
_SESSION_FACTORIES = _SESSION_TYPES | {"database.SessionLocal", "backend.database.SessionLocal"}


class _Bindings:
    """Only unique, lexical, explicitly sourced bindings prove identity.

    A competing reassignment, an imported same-name class from another
    module, dynamic attribute replacement, star import or ambiguous scope
    deliberately prevents a proof. This is not a general Python type checker.
    """
    def __init__(self, tree):
        self.parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        self.bound = defaultdict(lambda: defaultdict(list))
        self.star = set()
        for node in ast.walk(tree):
            scope = self.scope(node)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.asname or alias.name.split(".")[0]
                    path = alias.name if alias.asname else name
                    self.add(scope, name, "import", path if self.parents.get(node) is scope else None)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "*":
                        self.star.add(scope)
                    else:
                        path = (f"{node.module}.{alias.name}" if not node.level and node.module
                                and self.parents.get(node) is scope else None)
                        self.add(scope, alias.asname or alias.name, "import", path)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.add(scope, node.name)
            elif isinstance(node, ast.arg):
                # Annotation binds in the definition environment, not a later
                # local import. A receiver with any default is ambiguous.
                owner = scope
                args = owner.args if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) else None
                if args is not None:
                    positional = (*args.posonlyargs, *args.args)
                    defaulted = {a.arg for a in positional[len(positional)-len(args.defaults):]}
                    defaulted.update(a.arg for a, default in zip(args.kwonlyargs, args.kw_defaults) if default is not None)
                    if node.arg in defaulted:
                        self.add(scope, node.arg)
                    else:
                        self.add(scope, node.arg, "argument", (node.annotation, owner))
            elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                holder = self.parents.get(node)
                value = None
                if isinstance(node.ctx, ast.Store):
                    if isinstance(holder, ast.Assign) and holder.targets == [node]:
                        value = holder.value
                    elif isinstance(holder, ast.AnnAssign) and holder.target is node:
                        value = holder.value
                    elif isinstance(holder, ast.withitem) and holder.optional_vars is node:
                        value = holder.context_expr
                self.add(scope, node.id, "factory", value)
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                root = node.value
                while isinstance(root, ast.Attribute):
                    root = root.value
                if isinstance(root, ast.Name):
                    self.add(scope, root.id)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                for name in node.names:
                    # A nested writer to an enclosing binding can invalidate
                    # the earlier proof for its caller as well.
                    enclosing = scope
                    while enclosing is not None:
                        self.add(enclosing, name)
                        enclosing = self.scope(enclosing)
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
                # A separate mutable alias can replace .query or an imported
                # model. We do not assume that alias is read-only.
                self.add(scope, node.value.id)
            elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                self.add(scope, node.name)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                self.add(scope, node.rest)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr"):
                if node.args and isinstance(node.args[0], ast.Name):
                    self.add(scope, node.args[0].id)

    def add(self, scope, name, kind="unknown", value=None):
        self.bound[scope][name].append((kind, value))

    def scope(self, node):
        cur = self.parents.get(node)
        while cur is not None and not isinstance(cur, _SCOPES):
            cur = self.parents.get(cur)
        return cur

    def lookup(self, name, node):
        scope = self.scope(node)
        while scope is not None:
            if scope in self.star:
                return None
            candidates = self.bound[scope].get(name, ())
            if candidates:
                return candidates[0] if len(candidates) == 1 else None
            scope = self.scope(scope)
            # Function bodies do not close over their containing class's
            # namespace; using a class-import as a global would be a fake proof.
            while isinstance(scope, ast.ClassDef):
                scope = self.scope(scope)
        return None

    def imported(self, expression, at):
        if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
            # Forward annotations are accepted only if their elementary
            # name/attribute resolves to an actual import at this source site.
            try:
                expression = ast.parse(expression.value, mode="eval").body
            except SyntaxError:
                return None
        parts = []
        while isinstance(expression, ast.Attribute):
            parts.append(expression.attr)
            expression = expression.value
        if not isinstance(expression, ast.Name):
            return None
        binding = self.lookup(expression.id, at)
        if binding is None or binding[0] != "import" or binding[1] is None:
            return None
        return ".".join([binding[1], *reversed(parts)])

    def session(self, expression, at):
        if not isinstance(expression, ast.Name):
            return False
        binding = self.lookup(expression.id, at)
        if binding is None:
            return False
        kind, value = binding
        if kind == "argument":
            annotation, definition = value
            return self.imported(annotation, definition) in _SESSION_TYPES
        if kind == "factory" and isinstance(value, ast.Call):
            return self.imported(value.func, at) in _SESSION_FACTORIES
        return False


def _normal_module(path):
    return path.removeprefix("backend.") if path else None


def filter_roles(tree: ast.Module, backend: Path) -> dict[ast.Call, str]:
    """Give each filter_by call an evidence-bearing role or a blocker reason."""
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "filter_by"]
    if not calls:
        return {}
    bindings = _Bindings(tree)
    exports, columns = model_columns(backend)
    roles = {}
    for call in calls:
        query = call.func.value
        if isinstance(bindings.scope(call), ast.ClassDef):
            roles[call] = "unproved_session_receiver"
            continue
        if not (isinstance(query, ast.Call) and isinstance(query.func, ast.Attribute)
                and query.func.attr == "query" and query.args and not query.keywords):
            roles[call] = "not_direct_model_query"
            continue
        mapped = set()
        for argument in query.args:
            path = _normal_module(bindings.imported(argument, call))
            if path in exports:
                mapped.add(exports[path])
                continue
            # Query may project a real mapped column rather than a whole row.
            model, _, column = (path or "").rpartition(".")
            if model in exports and column in columns[exports[model]]:
                mapped.add(exports[model])
            else:
                mapped.add(None)
        if len(mapped) != 1 or None in mapped:
            roles[call] = "unproved_or_ambiguous_model"
            continue
        model = next(iter(mapped))
        if call.args or any(kw.arg not in columns[model] for kw in call.keywords):
            roles[call] = "unproved_mapped_filter_field"
            continue
        if not bindings.session(query.func.value, call):
            roles[call] = "unproved_session_receiver"
            continue
        roles[call] = "verified_orm_filter"
    return roles
