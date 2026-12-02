import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_current_user
from app.models import AwsCredit, AwsCredential, OperationLog, User
from app.schemas import (
    CredentialCreate,
    CredentialItem,
    CredentialOut,
    CredentialUpdate,
    CreditCreate,
    CreditOut,
    CreditRedeemRequest,
    CreditUpdate,
)
from app.security import decrypt_secret, encrypt_secret, mask_access_key
from app.services import lightsail as ls
from app.services.credits import (
    account_key,
    cached_monthly_cost,
    invalidate_monthly_cost,
    monthly_cost_by_account,
    monthly_forecast,
    redeem_credit,
    sync_user_credits,
)

router = APIRouter(prefix="/credentials", tags=["credentials"])


def _redeem_error_message(message: str) -> str:
    """把 AWS 兑换接口的常见错误翻成可操作的中文提示。"""
    lower = message.lower()
    if "accessdenied" in lower or "access denied" in lower or "not authorized" in lower:
        return "AWS 拒绝访问：当前凭证缺少 billing:RedeemCredits 权限（或该账号未激活 IAM 账单访问）"
    if "already" in lower and ("redeem" in lower or "used" in lower):
        return "该兑换码已经被使用过"
    if "expire" in lower:
        return "该兑换码已过期"
    if "eligib" in lower:
        return "当前 AWS 账号不满足该兑换码的资格条件"
    if "invalid" in lower or "not found" in lower or "does not exist" in lower:
        return "兑换码无效或不存在"
    return message


def _credit_out(
    credit: AwsCredit, label: str | None, cost: float, projected_remaining: float | None = None
) -> CreditOut:
    total = float(credit.total_amount or 0.0)
    remaining = float(credit.remaining_amount or 0.0)
    estimated = credit.estimated_remaining
    # “预计抵扣后”指本月费用从当前余额扣完后的余额，必须以已出账的当前剩余为基数；
    # AWS 的“预计剩余”是按当前消耗速度预测到到期日的余额，不能用来算本月抵扣。
    after = (
        projected_remaining
        if projected_remaining is not None
        else round(remaining - cost, 2)
    )
    products: list[str] = []
    if credit.applicable_products:
        try:
            parsed = json.loads(credit.applicable_products)
            if isinstance(parsed, list):
                products = [str(p) for p in parsed]
        except (TypeError, ValueError):
            products = []
    synced_at = credit.synced_at
    if synced_at is not None and synced_at.tzinfo is None:
        # SQLite 读出的时间不带时区；同步时间按 UTC 返回，前端才能正确换算成本地时间。
        synced_at = synced_at.replace(tzinfo=timezone.utc)
    expires_at = credit.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        # AWS 的 endDate 是 UTC 时间（常见为 23:59:59 UTC），存库时被去掉了时区。
        # 这里补回 UTC，前端才会按浏览器本地时区显示（北京时间会跨到次日）。
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return CreditOut(
        id=credit.id,
        credential_id=credit.credential_id or 0,
        account_id=credit.account_id,
        account_label=label,
        credit_id=credit.credit_id,
        name=credit.name,
        aws_credit_id=credit.aws_credit_id,
        total_amount=credit.total_amount,
        remaining_amount=credit.remaining_amount,
        used_amount=round(max(0.0, total - remaining), 2),
        estimated_remaining=estimated,
        estimated_used=(
            round(max(0.0, total - float(estimated)), 2) if estimated is not None else None
        ),
        settled_used=credit.settled_used,
        settled_through=credit.settled_through,
        status=credit.status,
        applicable_products=products,
        synced_at=synced_at,
        expires_at=expires_at,
        note=credit.note,
        estimated_monthly_cost=cost,
        estimated_remaining_after_cost=after,
        forecast_year_month=datetime.now(timezone.utc).strftime("%Y-%m"),
    )


def _forecast_for_credit(db: Session, user: User, credit: AwsCredit) -> tuple[float, float]:
    """按同账号全部抵扣券的到期顺序，计算该券承担的月费用和抵扣后余额。"""
    siblings = (
        db.query(AwsCredit)
        .filter(AwsCredit.user_id == user.id, AwsCredit.account_id == credit.account_id)
        .all()
    )
    if all(item.id != credit.id for item in siblings):
        siblings.append(credit)
    cost = cached_monthly_cost(user, credit.account_id)
    if cost is None:
        cost = monthly_cost_by_account(user, {credit.account_id}, db=db).get(
            credit.account_id, 0.0
        )
    forecast = monthly_forecast(siblings, cost)
    return forecast.get(
        credit.id,
        (0.0, round(max(0.0, credit.remaining_amount), 2)),
    )


def _remaining_vcpu(cred: AwsCredential) -> float | None:
    if cred.vcpu_quota is None or cred.used_vcpu is None:
        return None
    try:
        return max(0.0, float(cred.vcpu_quota) - float(cred.used_vcpu))
    except (TypeError, ValueError):
        return None


def _item(cred: AwsCredential) -> CredentialItem:
    try:
        ak = decrypt_secret(cred.access_key_id_enc)
        masked = mask_access_key(ak)
    except Exception:  # noqa: BLE001
        masked = "****"
    return CredentialItem(
        id=cred.id,
        access_key_masked=masked,
        account_label=cred.account_label,
        account_id=cred.account_id,
        is_default=bool(cred.is_default),
        last_validated_at=cred.last_validated_at,
        created_at=cred.created_at,
        vcpu_quota=cred.vcpu_quota,
        vcpu_tier=cred.vcpu_tier,
        static_ip_quota=cred.static_ip_quota,
        used_vcpu=cred.used_vcpu,
        used_instance_count=cred.used_instance_count,
        remaining_vcpu=_remaining_vcpu(cred),
        quota_region=cred.quota_region,
        quota_message=cred.quota_message,
        quota_checked_at=cred.quota_checked_at,
    )


def _apply_quota_to_cred(cred: AwsCredential, ak: str, sk: str, region: str = "us-east-1") -> None:
    """查询并写回 Lightsail 配额字段（失败不抛，写入 message）。"""
    # Service Quotas 按 Region 生效；不要固定用 us-east-1 统计实例用量。
    # 自动选择当前实例最多的 Region，兼容账号把实例开在其他区域的情况。
    try:
        regions = ls.get_regions(ak, sk)
        region_counts: list[tuple[int, str]] = []
        for item in regions:
            candidate = item.get("name")
            if not candidate:
                continue
            try:
                count = len(ls.list_instances_in_region(ak, sk, candidate))
            except Exception:
                continue
            region_counts.append((count, candidate))
        if region_counts:
            region = max(region_counts, key=lambda x: x[0])[1]
    except Exception:
        # 区域发现失败时保留默认区域，让后续配额查询仍可返回配额上限。
        pass
    info = ls.get_lightsail_account_quotas(ak, sk, region=region, include_usage=True)
    cred.vcpu_quota = info.get("vcpu_quota")
    cred.vcpu_tier = info.get("vcpu_tier")
    cred.static_ip_quota = info.get("static_ip_quota")
    cred.used_vcpu = info.get("used_vcpu")
    cred.used_instance_count = info.get("used_instance_count")
    cred.quota_region = info.get("region") or region
    msg = info.get("message")
    if info.get("error") and not msg:
        msg = f"配额查询失败: {info['error']}"
    cred.quota_message = msg
    cred.quota_checked_at = datetime.now(timezone.utc)


def _list_out(user: User) -> CredentialOut:
    items = [_item(c) for c in sorted(user.credentials, key=lambda x: (not x.is_default, x.id))]
    default = next((i for i in items if i.is_default), items[0] if items else None)
    return CredentialOut(
        has_credentials=bool(items),
        items=items,
        id=default.id if default else None,
        access_key_masked=default.access_key_masked if default else None,
        account_label=default.account_label if default else None,
        last_validated_at=default.last_validated_at if default else None,
    )


def _clear_other_defaults(db: Session, user_id: int, keep_id: int | None = None) -> None:
    q = db.query(AwsCredential).filter(AwsCredential.user_id == user_id)
    if keep_id is not None:
        q = q.filter(AwsCredential.id != keep_id)
    for c in q.all():
        if c.is_default:
            c.is_default = False
            db.add(c)


@router.get("", response_model=CredentialOut)
def list_credentials(user: User = Depends(get_current_user)) -> CredentialOut:
    return _list_out(user)


@router.get("/credits", response_model=list[CreditOut])
def list_credits(
    credential_id: int | None = None,
    refresh: bool = False,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[CreditOut]:
    if refresh:
        # 手动刷新时强制重扫实例价格；否则沿用 24 小时缓存，避免频繁扫描 AWS。
        invalidate_monthly_cost(user.id)
    rows = (
        db.query(AwsCredit)
        .filter(AwsCredit.user_id == user.id)
        .order_by(AwsCredit.expires_at.asc(), AwsCredit.id.asc())
        .all()
    )
    creds = {c.id: c for c in user.credentials}
    # 凭证重新校验并获得真实 Account ID 后，迁移早期使用 credential:<id>
    # 临时归属的抵扣券，避免月费用扫描因账号键变化而返回 0。
    account_changed = False
    for row in rows:
        cred = creds.get(row.credential_id)
        if cred is None:
            continue
        current_account_id = account_key(cred)
        if row.account_id != current_account_id:
            row.account_id = current_account_id
            db.add(row)
            account_changed = True
    if account_changed:
        db.commit()
    # 先按 AWS 账号分组，再保留数据库原有的到期时间/录入顺序。
    # 费用分摊使用账号内全部抵扣券；接口即使按凭证过滤，展示时也不能漏掉同账号其他券的分摊。
    display_rows = rows if credential_id is None else [r for r in rows if r.credential_id == credential_id]
    rows.sort(key=lambda row: (row.account_id or ""))
    costs = monthly_cost_by_account(user, {r.account_id for r in rows}, db=db)
    by_account: dict[str, list[AwsCredit]] = {}
    for row in rows:
        by_account.setdefault(row.account_id, []).append(row)
    forecast = {
        credit_id: pair
        for account_id, account_rows in by_account.items()
        for credit_id, pair in monthly_forecast(account_rows, costs.get(account_id, 0.0)).items()
    }
    items: list[CreditOut] = []
    for row in display_rows:
        cred = creds.get(row.credential_id)
        cost = forecast.get(row.id, (0.0, 0.0))[0]
        items.append(_credit_out(row, cred.account_label if cred else None, cost))
    return items


@router.post("/credits/sync")
def sync_credits(
    credential_id: int | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """从 AWS Billing API 同步抵扣券（金额、到期日、状态、预计剩余）。"""
    if credential_id is not None and all(c.id != credential_id for c in user.credentials):
        raise HTTPException(status_code=404, detail="凭证不存在")
    result = sync_user_credits(db, user, credential_id)
    db.add(
        OperationLog(
            user_id=user.id,
            action="sync_credits",
            status="success" if not result["errors"] else "partial",
            message=f"synced={result['synced']}, errors={len(result['errors'])}",
        )
    )
    db.commit()
    return result


@router.post("/credits/redeem")
def redeem_credits(
    body: CreditRedeemRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """用 AWS 促销码兑换抵扣券，兑换后立即尝试同步该账号的券列表。"""
    cred = next((c for c in user.credentials if c.id == body.credential_id), None)
    if cred is None:
        raise HTTPException(status_code=404, detail="凭证不存在")
    promo = body.promo_code.strip()
    if not promo:
        raise HTTPException(status_code=400, detail="请输入兑换码")
    masked = f"{promo[:4]}***" if len(promo) > 4 else "***"
    try:
        ak = decrypt_secret(cred.access_key_id_enc)
        sk = decrypt_secret(cred.secret_access_key_enc)
        redeem_credit(ak, sk, promo)
    except Exception as exc:  # noqa: BLE001
        db.add(
            OperationLog(
                user_id=user.id,
                action="redeem_credit",
                status="failed",
                message=f"credential={cred.id}, code={masked}, error={exc}",
            )
        )
        db.commit()
        raise HTTPException(status_code=400, detail=_redeem_error_message(str(exc))) from exc

    # 兑换成功时 AWS 可能尚未入账；同步失败或暂时查不到都不影响兑换结果。
    try:
        result = sync_user_credits(db, user, cred.id)
    except Exception as exc:  # noqa: BLE001
        result = {"synced": 0, "errors": [{"error": str(exc)}]}
    db.add(
        OperationLog(
            user_id=user.id,
            action="redeem_credit",
            status="success",
            message=f"credential={cred.id}, code={masked}, synced={result.get('synced', 0)}",
        )
    )
    db.commit()
    return {
        "message": "兑换成功",
        "synced": result.get("synced", 0),
        "errors": result.get("errors", []),
    }



def create_credit(
    body: CreditCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CreditOut:
    cred = next((c for c in user.credentials if c.id == body.credential_id), None)
    if cred is None:
        raise HTTPException(status_code=404, detail="凭证不存在")
    account_id = account_key(cred)
    credit = AwsCredit(
        user_id=user.id,
        credential_id=cred.id,
        account_id=account_id,
        credit_id=body.credit_id.strip(),
        total_amount=body.total_amount,
        remaining_amount=body.remaining_amount,
        expires_at=body.expires_at,
        note=body.note,
    )
    db.add(credit)
    db.commit()
    db.refresh(credit)
    # 保存操作不阻塞等待 AWS 全区域价格扫描；列表刷新时会异步获取并缓存预计费用。
    cost, _ = _forecast_for_credit(db, user, credit)
    return _credit_out(credit, cred.account_label, cost)


@router.put("/credits/{credit_id}", response_model=CreditOut)
def update_credit(
    credit_id: int,
    body: CreditUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CreditOut:
    credit = db.query(AwsCredit).filter(AwsCredit.id == credit_id, AwsCredit.user_id == user.id).first()
    if credit is None:
        raise HTTPException(status_code=404, detail="抵扣券不存在")
    if body.credit_id is not None:
        credit.credit_id = body.credit_id.strip()
    if body.total_amount is not None:
        credit.total_amount = body.total_amount
    if body.remaining_amount is not None:
        credit.remaining_amount = body.remaining_amount
        # 手动修正余额时，视为重新录入该账号当前余额，清除同账号抵扣券
        # 的旧月度处理标记，否则页面会把本月视为已结算而不再显示预计扣除金额。
        for related in db.query(AwsCredit).filter(
            AwsCredit.user_id == user.id,
            AwsCredit.account_id == credit.account_id,
        ).all():
            related.last_applied_year_month = None
            related.last_applied_amount = None
            db.add(related)
    if "expires_at" in body.model_fields_set:
        credit.expires_at = body.expires_at
    if "note" in body.model_fields_set:
        credit.note = body.note
    credit.updated_at = datetime.now(timezone.utc)
    db.add(credit)
    db.commit()
    db.refresh(credit)
    cred = next((c for c in user.credentials if c.id == credit.credential_id), None)
    cost, _ = _forecast_for_credit(db, user, credit)
    return _credit_out(credit, cred.account_label if cred else None, cost)


@router.delete("/credits/{credit_id}")
def delete_credit(
    credit_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    credit = db.query(AwsCredit).filter(AwsCredit.id == credit_id, AwsCredit.user_id == user.id).first()
    if credit is None:
        raise HTTPException(status_code=404, detail="抵扣券不存在")
    db.delete(credit)
    db.commit()
    return {"message": "抵扣券已删除"}


@router.post("", response_model=CredentialOut, status_code=201)
def create_credential(
    body: CredentialCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CredentialOut:
    ak = body.access_key_id.strip()
    sk = body.secret_access_key.strip()
    try:
        ls.validate_credentials(ak, sk)
    except ls.LightsailError as exc:
        raise HTTPException(status_code=400, detail=f"AWS 凭证校验失败: {exc.message}")

    now = datetime.now(timezone.utc)
    make_default = body.is_default or not user.credentials
    if make_default:
        _clear_other_defaults(db, user.id)

    cred = AwsCredential(
        user_id=user.id,
        access_key_id_enc=encrypt_secret(ak),
        secret_access_key_enc=encrypt_secret(sk),
        account_label=body.account_label,
        is_default=make_default,
        last_validated_at=now,
    )
    _apply_quota_to_cred(cred, ak, sk)
    cred.account_id = ls.get_account_id(ak, sk)
    db.add(cred)
    db.add(
        OperationLog(
            user_id=user.id,
            action="add_credentials",
            status="success",
            message=body.account_label or mask_access_key(body.access_key_id.strip()),
        )
    )
    db.commit()
    db.refresh(user)
    return _list_out(user)


@router.put("/{credential_id}", response_model=CredentialOut)
def update_credential(
    credential_id: int,
    body: CredentialUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CredentialOut:
    cred = (
        db.query(AwsCredential)
        .filter(AwsCredential.id == credential_id, AwsCredential.user_id == user.id)
        .first()
    )
    if not cred:
        raise HTTPException(status_code=404, detail="凭证不存在")

    # 若更新密钥则校验
    if body.access_key_id or body.secret_access_key:
        try:
            old_ak = decrypt_secret(cred.access_key_id_enc)
            old_sk = decrypt_secret(cred.secret_access_key_enc)
        except Exception:  # noqa: BLE001
            old_ak, old_sk = "", ""
        ak = (body.access_key_id or old_ak).strip()
        sk = (body.secret_access_key or old_sk).strip()
        try:
            ls.validate_credentials(ak, sk)
        except ls.LightsailError as exc:
            raise HTTPException(status_code=400, detail=f"AWS 凭证校验失败: {exc.message}")
        if body.access_key_id:
            cred.access_key_id_enc = encrypt_secret(body.access_key_id.strip())
        if body.secret_access_key:
            cred.secret_access_key_enc = encrypt_secret(body.secret_access_key.strip())
        cred.last_validated_at = datetime.now(timezone.utc)
        _apply_quota_to_cred(cred, ak, sk)
        cred.account_id = ls.get_account_id(ak, sk)

    if body.account_label is not None:
        cred.account_label = body.account_label
    if body.is_default is True:
        _clear_other_defaults(db, user.id, keep_id=cred.id)
        cred.is_default = True
    elif body.is_default is False and cred.is_default:
        # 不允许没有任何默认：若取消，自动把另一组设为默认
        cred.is_default = False
        other = (
            db.query(AwsCredential)
            .filter(AwsCredential.user_id == user.id, AwsCredential.id != cred.id)
            .order_by(AwsCredential.id.asc())
            .first()
        )
        if other:
            other.is_default = True
            db.add(other)
        else:
            cred.is_default = True

    db.add(cred)
    db.commit()
    db.refresh(user)
    return _list_out(user)


@router.post("/{credential_id}/default", response_model=CredentialOut)
def set_default(
    credential_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CredentialOut:
    cred = (
        db.query(AwsCredential)
        .filter(AwsCredential.id == credential_id, AwsCredential.user_id == user.id)
        .first()
    )
    if not cred:
        raise HTTPException(status_code=404, detail="凭证不存在")
    _clear_other_defaults(db, user.id, keep_id=cred.id)
    cred.is_default = True
    db.add(cred)
    db.commit()
    db.refresh(user)
    return _list_out(user)


@router.post("/{credential_id}/validate", response_model=CredentialItem)
def validate_one(
    credential_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CredentialItem:
    cred = (
        db.query(AwsCredential)
        .filter(AwsCredential.id == credential_id, AwsCredential.user_id == user.id)
        .first()
    )
    if not cred:
        raise HTTPException(status_code=404, detail="凭证不存在")
    try:
        ak = decrypt_secret(cred.access_key_id_enc)
        sk = decrypt_secret(cred.secret_access_key_enc)
        ls.validate_credentials(ak, sk)
    except ls.LightsailError as exc:
        raise HTTPException(status_code=400, detail=f"校验失败: {exc.message}")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc))
    cred.last_validated_at = datetime.now(timezone.utc)
    _apply_quota_to_cred(cred, ak, sk)
    cred.account_id = ls.get_account_id(ak, sk)
    db.add(cred)
    db.commit()
    db.refresh(cred)
    return _item(cred)


@router.post("/{credential_id}/quotas", response_model=CredentialItem)
def refresh_quotas(
    credential_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CredentialItem:
    """检测该账号 Lightsail 配额（vCPU 档位如 5V/8V/32V，以及静态 IP 等）。"""
    cred = (
        db.query(AwsCredential)
        .filter(AwsCredential.id == credential_id, AwsCredential.user_id == user.id)
        .first()
    )
    if not cred:
        raise HTTPException(status_code=404, detail="凭证不存在")
    try:
        ak = decrypt_secret(cred.access_key_id_enc)
        sk = decrypt_secret(cred.secret_access_key_enc)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"解密凭证失败: {exc}")
    _apply_quota_to_cred(cred, ak, sk)
    db.add(cred)
    db.add(
        OperationLog(
            user_id=user.id,
            action="refresh_quotas",
            status="success" if cred.vcpu_quota is not None else "partial",
            message=cred.quota_message or cred.vcpu_tier or f"credential #{credential_id}",
        )
    )
    db.commit()
    db.refresh(cred)
    return _item(cred)


@router.delete("/{credential_id}")
def delete_credential(
    credential_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    cred = (
        db.query(AwsCredential)
        .filter(AwsCredential.id == credential_id, AwsCredential.user_id == user.id)
        .first()
    )
    if not cred:
        raise HTTPException(status_code=404, detail="凭证不存在")
    was_default = cred.is_default
    db.delete(cred)
    db.flush()
    if was_default:
        other = (
            db.query(AwsCredential)
            .filter(AwsCredential.user_id == user.id)
            .order_by(AwsCredential.id.asc())
            .first()
        )
        if other:
            other.is_default = True
            db.add(other)
    db.add(
        OperationLog(
            user_id=user.id,
            action="delete_credentials",
            status="success",
            message=f"deleted credential #{credential_id}",
        )
    )
    db.commit()
    return {"message": "已删除凭证"}


# ---- 兼容旧接口：PUT /credentials 作为「新增或更新默认」----
@router.put("", response_model=CredentialOut)
def put_compat(
    body: CredentialCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CredentialOut:
    """兼容：若无凭证则新增；若有默认凭证则更新默认那一组。"""
    ak = body.access_key_id.strip()
    sk = body.secret_access_key.strip()
    try:
        ls.validate_credentials(ak, sk)
    except ls.LightsailError as exc:
        raise HTTPException(status_code=400, detail=f"AWS 凭证校验失败: {exc.message}")

    now = datetime.now(timezone.utc)
    default = user.default_credential
    if default is None:
        cred = AwsCredential(
            user_id=user.id,
            access_key_id_enc=encrypt_secret(ak),
            secret_access_key_enc=encrypt_secret(sk),
            account_label=body.account_label,
            is_default=True,
            last_validated_at=now,
        )
        _apply_quota_to_cred(cred, ak, sk)
        db.add(cred)
        action = "add_credentials"
    else:
        default.access_key_id_enc = encrypt_secret(ak)
        default.secret_access_key_enc = encrypt_secret(sk)
        if body.account_label is not None:
            default.account_label = body.account_label
        default.last_validated_at = now
        _apply_quota_to_cred(default, ak, sk)
        default.account_id = ls.get_account_id(ak, sk)
        db.add(default)
        action = "update_credentials"
    db.add(
        OperationLog(
            user_id=user.id,
            action=action,
            status="success",
            message=body.account_label or mask_access_key(body.access_key_id.strip()),
        )
    )
    db.commit()
    db.refresh(user)
    return _list_out(user)
