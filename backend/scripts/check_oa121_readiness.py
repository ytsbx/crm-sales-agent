"""首轮联调配置预检。只读当前配置，不连接数据库或输出身份与凭据。"""
from urllib.parse import urlsplit
from uuid import UUID

from app.core.config import settings


def https(value, path=None):
    try:
        url = urlsplit(value)
        return bool(url.scheme == "https" and url.hostname and not url.username and not url.password
                    and not url.query and not url.fragment and (path is None or url.path == path))
    except ValueError:
        return False


def uuid_ok(value):
    try:
        return bool(UUID(value).int)
    except (ValueError, AttributeError, TypeError):
        return False


def checks(c):
    yield "OA HTTPS 与企业 UUID", https(c.oa_base_url) and uuid_ok(c.oa_tenant_id)
    if c.identity_platform_bindings_enabled:
        yield "登录由 OA 身份平台托管", c.oa_oidc_enabled and c.requires_oa_login
    else:
        yield "首轮登录开关", c.oa_oidc_enabled and not c.requires_oa_login
    yield "签发方与回调", https(c.oa_oidc_issuer) and https(c.oa_oidc_callback, "/sso/callback")
    yield "客户端与 S05", bool(c.oa_oidc_client_id and c.oa_oidc_client_secret.get_secret_value()
                               and c.oa_sso_service_token.get_secret_value())
    if not c.identity_platform_bindings_enabled:
        prefix = f"{c.oa_oidc_issuer}|{c.oa_tenant_id}|"
        ids = {v for k, v in c.oa_oidc_bindings.items() if k.startswith(prefix) and k[len(prefix):] and v > 0}
        yield "两名登录员工", len(ids) >= 2
    yield "审批签名与 F02c 凭据", bool(c.oa_integration_secret and c.oa_approval_evidence_token.get_secret_value())
    for kind, mode in (("sample", "whole"), ("inquiry", "staged")):
        key = getattr(c, f"oa_{kind}_template_id").strip() or getattr(c, f"oa_{kind}_template_code").strip()
        policy = c.oa_approval_evidence_templates.get(key, {})
        stages = policy.get("stages", [])
        yield f"{kind} 模板与模式", bool(
            key and policy.get("kind") == kind and policy.get("mode") == mode
            and uuid_ok(policy.get("template_ref", key)) and policy.get("template_version")
            and (not stages if mode == "whole" else isinstance(stages, list)
                 and "sample" in stages and "quotation" in stages)
            and (kind != "inquiry" or c.oa_inquiry_submission_enabled)
        )
        yield f"{kind} 设计预登记", any(
            k.startswith(kind + "-") and all(v.get(f) for f in
                ("request_source", "design_id", "design_version", "round_no", "unit", "file_sha256"))
            for k, v in c.oa_design_bindings.items()
        )
    yield "待办来源与范围", bool(c.oa_task_source and c.oa_task_scope == "sales")
    if not c.identity_platform_bindings_enabled:
        refs = {c.oa_task_assignees[i] for i in ids if c.oa_task_assignees.get(i)}
        yield "两名员工显式 person_ref", len(refs - {"unassigned"}) >= 2
    send, lookup = c.oa_task_token.get_secret_value(), c.oa_task_lookup_token.get_secret_value()
    yield "独立收件与回查凭据", bool(send and lookup and send != lookup)


if __name__ == "__main__":
    results = list(checks(settings))
    for title, ready in results:
        print("已配置" if ready else "待核对", title)
    raise SystemExit(0 if all(ready for _, ready in results) else 1)
