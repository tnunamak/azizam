"""Every action written by the server has plain Activity copy."""
from pathlib import Path
import ast
import re

ROOT = Path(__file__).resolve().parents[1]
SINKS = {"record_audit": 0, "_record_audit_in_transaction": 1, "_audit": 1,
         "_audit_admin_role": 1, "_audit_everyone": 1, "_audit_plan": 0,
         "put_operator_setting_with_audit": None, "put_operator_setting_with_audit_in": None,
         "write_service_registry_with_audit": None, "_write_registry_for_persist": 2, "_persist_service_registry": None}
FINITE = {
    "f'operator.workflow.{change}'": {"operator.workflow.publish", "operator.workflow.state"},
    "f'setup.{event}'": {"setup.settings_copied", "setup.external_client_confirmed", "setup.receipt_viewed"},
    "f'account.{kind}.create'": {"account.invite.create", "account.reset.create"},
    "f'operator.extension_package.{mode}'": {"operator.extension_package.enable", "operator.extension_package.remove", "operator.extension_package.disable"},
}
# These wrappers forward a caller-supplied action unchanged. Their callers,
# literal audit dictionaries and finite dynamic actions are scanned below.
FORWARDED = {
    ("proxy.py", "_mcp_oauth_audit", "action"),
    ("gateway/provider_admin.py", "_audit_provider_reconciliation", "action"),
    ("gateway/me_media.py", "_audit_everyone", "action"),
    ("gateway/admin_runtime.py", "_audit_plan", "action"),
    ("gateway/admin_runtime.py", "_write_registry_for_persist", "action"),
    ("gateway/admin_runtime.py", "_persist_service_registry", "action"),
    ("gateway/accounts.py", "_audit", "action"),
    ("gateway/admin_store.py", "_audit_in_write", "str(audit['action'])"),
    ("gateway/admin_store.py", "_audit_admin_role", "action"),
    ("gateway/admin_store.py", "put_operator_setting_with_audit_in", "audit_action"),
    ("gateway/admin_store.py", "readd_trusted_address", "audit['action']"),
    ("gateway/admin_store.py", "record_audit", "action"),
    ("gateway/admin_store.py", "_commit_config_plan", "audit['action']"),
    ("gateway/admin_store.py", "update_app", "str(audit['action'])"),
    ("gateway/admin_store.py", "delete_trusted_address", "audit['action']"),
    ("gateway/admin_store.py", "put_operator_setting_with_audit", "audit_action"),
    ("gateway/admin_store.py", "write_service_registry_with_audit", "audit_action"),
    ("gateway/admin_store.py", "write_service_registry_and_setting_with_audits", "str(audit.get('action') or '')"),
}


def emitted_actions():
    # access_plans.migrate is written by the migration's direct SQL insert.
    found = {"access_plans.migrate"}
    unresolved = []
    for path in [ROOT / "proxy.py", *sorted((ROOT / "gateway").rglob("*.py"))]:
        tree = ast.parse(path.read_text(encoding="utf8"))
        rel = path.relative_to(ROOT).as_posix()
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        constants = {n.targets[0].id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
                     and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                     and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)}

        def owner(node):
            while node in parents and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                node = parents[node]
            return node

        def values(node, context):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return {node.value}
            if isinstance(node, ast.Name) and node.id in constants:
                return {constants[node.id]}
            if isinstance(node, ast.IfExp):
                return values(node.body, context) | values(node.orelse, context)
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                return {a + b for a in values(node.left, context) for b in values(node.right, context)}
            if ast.unparse(node) in FINITE:
                return FINITE[ast.unparse(node)]
            if (rel == "gateway/service_registry.py" and getattr(context, "name", "") == "ensure_service_registry"
                    and isinstance(node, ast.Name) and node.id == "action"):
                return {a.value.value for a in ast.walk(context) if isinstance(a, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == "action" for t in a.targets)
                        and isinstance(a.value, ast.Constant) and isinstance(a.value.value, str)}
            raise ValueError(ast.unparse(node))

        def record(expr, node):
            if expr is None:
                unresolved.append((rel, node.lineno, "missing action"))
                return
            try:
                found.update(values(expr, owner(node)))
            except ValueError:
                key = (rel, getattr(owner(node), "name", ""), ast.unparse(expr))
                if key not in FORWARDED:
                    unresolved.append((rel, node.lineno, key))

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if name in SINKS:
                    index = SINKS[name]
                    expr = next((k.value for k in node.keywords if k.arg in {"action", "audit_action"}), None)
                    if expr is None and index is not None and len(node.args) > index:
                        expr = node.args[index]
                    record(expr, node)
                if name == "to_thread" and len(node.args) > 1 and ast.unparse(node.args[0]) == "self.deps.audit":
                    record(node.args[1], node)
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == "action":
                        if ((isinstance(value, ast.Constant) and isinstance(value.value, str) and "." in value.value)
                                or (isinstance(value, ast.JoinedStr) and ast.unparse(value) in FINITE)):
                            record(value, node)
    assert not unresolved, unresolved
    return found


def test_every_server_audit_action_has_a_phrase():
    source = (ROOT / "web/src/lib/audit-description.ts").read_text(encoding="utf8")
    block = source.split("const PHRASES", 1)[1].split("};", 1)[0]
    phrases = set(re.findall(r'^\s*"([^"\n]+)"\s*:', block, re.MULTILINE))
    assert not (missing := sorted(emitted_actions() - phrases)), missing


if __name__ == "__main__":
    test_every_server_audit_action_has_a_phrase()
