"""Freeze trusted CRM facts before signing, recheck OA on every release."""

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import rfc8785
from sqlalchemy import select

from app.core.config import settings as cfg
from app.core.errors import AppError, ErrorCode


def stop():
    raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "本轮 OA 审批证据尚未核实，暂不能执行此操作", 422)


def digest(snapshot):
    return sha256(rfc8785.dumps(snapshot)).hexdigest()


def design_key(row):
    return f"{row.oa_type}-{row.inquiry_id}-v{row.inquiry_version}"


def registered_policy(row):
    policy = cfg.oa_approval_evidence_templates.get(row.process_code)
    if policy is None and any(
        entry.get("kind") == row.oa_type for entry in cfg.oa_approval_evidence_templates.values()
    ):
        # A renamed template cannot silently fall through to legacy whole-order approval.
        stop()
    return policy


async def prepare(session, business, row, payload, uploads):
    if row.oa_type not in ("sample", "inquiry"):
        return
    policy = registered_policy(row)
    if policy is None:
        if row.oa_evidence:
            stop()
        return
    design = cfg.oa_design_bindings.get(design_key(row))
    if (
        not design
        or policy.get("kind") != row.oa_type
        or not cfg.oa_tenant_id
        or not cfg.oa_approval_evidence_token.get_secret_value()
        or not cfg.oa_base_url.startswith("https://")
        or policy.get("mode") not in ("whole", "staged")
        or not policy.get("template_version")
        or not all(
            design.get(k) for k in ("design_id", "design_version", "round_no", "unit", "request_source")
        )
        or not design.get("file_sha256")
    ):
        stop()
    if ((policy["mode"] == "whole" and policy.get("stages"))
            or (policy["mode"] == "staged" and not policy.get("stages"))):
        stop()
    try:
        template_ref = str(UUID(policy.get("template_ref", row.process_code)))
    except (ValueError, TypeError, AttributeError):
        stop()
    files = []
    for key, (owner, name, content, mime) in uploads.files.items():
        try:
            data = content.read_bytes() if isinstance(content, Path) else content
        except OSError:
            stop()
        uploads.files[key] = (owner, name, data, mime)
        files.append(sha256(data).hexdigest())
    if files != design["file_sha256"]:
        stop()
    if row.oa_type == "sample":
        from app.modules.sample.model import SampleItem

        items = (
            await session.scalars(
                select(SampleItem)
                .where(SampleItem.sample_request_id == business.id)
                .order_by(SampleItem.id)
            )
        ).all()
        if len(items) != 1:
            stop()
        qty = items[0].quantity
        due = business.deliver_date or business.target_completion_date
        requirements = "\n".join(
            filter(
                None,
                [
                    items[0].item_name,
                    items[0].specification,
                    business.material_spec,
                    business.craft_requirement,
                    business.sample_purpose,
                ],
            )
        )
    else:
        qty, due = business.quantity, None
        requirements = "\n".join(filter(None, [business.title, business.description]))
    if not qty or qty <= 0 or not requirements.strip() or not business.customer_id:
        stop()
    snapshot = dict(
        tenant_id=cfg.oa_tenant_id,
        request_source=design["request_source"],
        request_id=design.get("request_id") or f"{row.oa_type}-{business.id}",
        design_id=design["design_id"],
        design_version=design["design_version"],
        round_no=design["round_no"],
        customer_ref=str(business.customer_id),
        qty=format(qty, "f"),
        unit=design["unit"],
        requested_date=due.isoformat() if due else None,
        requirements=requirements,
        file_sha256=files,
    )
    scope = dict(
        template_ref=template_ref,
        template_version=policy["template_version"],
        business_version=row.inquiry_version,
        round_no=row.submit_round,
        intent_hash=digest(snapshot),
    )
    frozen = dict(scope=scope, snapshot=snapshot, policy=policy, design=design)
    if row.oa_evidence and row.oa_evidence != frozen:
        stop()
    row.oa_evidence = frozen
    payload["evidence"] = scope


def validate(result, expected, policy, action):
    if not isinstance(result, dict) or any(
        type(result.get(k)) is not type(v) or result[k] != v for k, v in expected.items()
    ):
        stop()
    if (
        result.get("mode") != policy["mode"]
        or not result.get("evidence_ref")
        or type(result.get("revision")) is not int
        or result["revision"] < 1
        or not isinstance(result.get("stages"), list)
    ):
        stop()
    verified = datetime.fromisoformat(result["verified_at"])
    if not verified.tzinfo or abs((datetime.now(UTC) - verified).total_seconds()) > 120:
        stop()
    stages = {s["stage_code"]: s["state"] for s in result["stages"]}
    if policy["mode"] == "whole":
        if stages or result["state"] != "approved":
            stop()
    elif (
        policy["mode"] != "staged"
        or len(stages) != len(result["stages"])
        or set(stages) != set(policy["stages"])
        or stages.get(action) != "approved"
        or result["state"] not in ("pending", "approved")
        or any(s not in ("approved", "pending") for s in stages.values())
        or (result["state"] == "approved" and "pending" in stages.values())
    ):
        stop()


async def verify(row, action):
    policy = registered_policy(row)
    if not row.oa_evidence and policy is None:
        return False
    token = cfg.oa_approval_evidence_token.get_secret_value()
    frozen = row.oa_evidence
    if (
        not token
        or not policy
        or policy.get("kind") != row.oa_type
        or not frozen
        or frozen["policy"] != policy
        or row.status not in ("pending", "approved")
        or not row.instance_id
        or frozen["design"] != cfg.oa_design_bindings.get(design_key(row))
        or frozen["snapshot"]["tenant_id"] != cfg.oa_tenant_id
        or not cfg.oa_base_url.startswith("https://")
    ):
        stop()
    scope = dict(external_ref=row.idempotency_key, **frozen["scope"])
    if (
        scope["round_no"] != row.submit_round
        or scope["business_version"] != row.inquiry_version
        or scope["intent_hash"] != digest(frozen["snapshot"])
    ):
        stop()
    try:
        approval = str(UUID(row.instance_id))
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(
                cfg.oa_base_url.rstrip("/") + "/integration/v1/approval-evidence/" + approval,
                params=scope,
                headers={"Authorization": "Bearer " + token, "X-Request-ID": str(uuid4())},
            )
            response.raise_for_status()
            validate(response.json(), dict(approval_id=approval, **scope), policy, action)
    except (httpx.HTTPError, TypeError, KeyError, ValueError, AttributeError):
        stop()
    return True
