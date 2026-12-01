"""EC2 相关 boto3 调用封装。

所有客户端都使用调用方传入的用户密钥（数据库内加密存储），刻意不读取进程、
环境变量或本机 ~/.aws 中的默认凭证，与 aws_lightsail 模块保持一致。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)

# 这些状态下实例已经不可用，列表里不再展示
_HIDDEN_STATES = {"terminated"}
# 已经处于终止流程中的状态，无需再轮询
_TERMINAL_STATES = {"shutting-down", "terminated"}


class Ec2Error(Exception):
    """EC2 调用失败，message 直接面向用户展示。"""

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.message = message
        self.code = code


def make_client(access_key_id: str, secret_access_key: str, region: str = "us-east-1"):
    """创建 EC2 客户端（供测试替换）。"""
    return boto3.client(
        "ec2",
        region_name=region,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
    )


def _raise_from_aws(exc: Exception) -> None:
    """把 boto3 异常转换成带 AWS 错误码的中文错误。"""
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {}) or {}
        code = error.get("Code", "ClientError")
        msg = error.get("Message", str(exc))
        raise Ec2Error(f"AWS 错误 [{code}]: {msg}", code=code) from exc
    if isinstance(exc, BotoCoreError):
        raise Ec2Error(f"AWS 连接错误: {exc}") from exc
    raise Ec2Error(str(exc)) from exc


def get_regions(access_key_id: str, secret_access_key: str) -> list[str]:
    """返回账号已启用的 EC2 区域名列表。"""
    try:
        client = make_client(access_key_id, secret_access_key, "us-east-1")
        resp = client.describe_regions(AllRegions=False)
        names = sorted(
            {r["RegionName"] for r in resp.get("Regions", []) or [] if r.get("RegionName")}
        )
        if names:
            return names
    except Exception as exc:  # 权限不足时回退，避免整页不可用
        logger.warning("describe_regions 失败，回退到 boto3 内置区域列表: %s", exc)

    try:
        session = boto3.Session(
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )
        return sorted(session.get_available_regions("ec2"))
    except Exception as exc:
        _raise_from_aws(exc)
        return []


def _normalize_instance(instance: dict[str, Any], region: str) -> dict[str, Any]:
    tags = {
        tag.get("Key"): tag.get("Value")
        for tag in instance.get("Tags") or []
        if tag.get("Key")
    }
    launch_time = instance.get("LaunchTime")
    if isinstance(launch_time, datetime) and launch_time.tzinfo is None:
        launch_time = launch_time.replace(tzinfo=timezone.utc)

    platform = "windows" if (instance.get("Platform") or "").lower() == "windows" else "linux"
    placement = instance.get("Placement") or {}

    return {
        "instance_id": instance.get("InstanceId") or "",
        "name": tags.get("Name") or None,
        "region": region,
        "state": (instance.get("State") or {}).get("Name") or "unknown",
        "instance_type": instance.get("InstanceType"),
        "public_ip": instance.get("PublicIpAddress"),
        "private_ip": instance.get("PrivateIpAddress"),
        "availability_zone": placement.get("AvailabilityZone"),
        "launch_time": launch_time,
        "platform": platform,
        "platform_details": instance.get("PlatformDetails"),
        "key_name": instance.get("KeyName"),
        "image_id": instance.get("ImageId"),
        "vpc_id": instance.get("VpcId"),
        "subnet_id": instance.get("SubnetId"),
        "architecture": instance.get("Architecture"),
        "security_groups": [
            group.get("GroupName") or group.get("GroupId") or ""
            for group in instance.get("SecurityGroups") or []
            if group.get("GroupName") or group.get("GroupId")
        ],
        "tags": {str(k): str(v) for k, v in tags.items() if v is not None},
    }


def list_instances_in_region(
    access_key_id: str, secret_access_key: str, region: str
) -> list[dict[str, Any]]:
    """列出一个区域内全部未终止的 EC2 实例。"""
    try:
        client = make_client(access_key_id, secret_access_key, region)
        items: list[dict[str, Any]] = []
        paginator = client.get_paginator("describe_instances")
        for page in paginator.paginate():
            for reservation in page.get("Reservations", []) or []:
                for instance in reservation.get("Instances", []) or []:
                    if (instance.get("State") or {}).get("Name") in _HIDDEN_STATES:
                        continue
                    item = _normalize_instance(instance, region)
                    if item["instance_id"]:
                        items.append(item)
        return items
    except Exception as exc:
        _raise_from_aws(exc)
        return []


def _wait_termination(client: Any, instance_id: str, timeout: float = 12.0) -> str | None:
    """短暂轮询终止结果，返回最终观测到的状态。"""
    deadline = time.monotonic() + timeout
    last_state: str | None = None
    while time.monotonic() < deadline:
        try:
            resp = client.describe_instances(InstanceIds=[instance_id])
        except Exception:  # 轮询失败不影响“已提交”的事实
            break
        state = None
        for reservation in resp.get("Reservations", []) or []:
            for instance in reservation.get("Instances", []) or []:
                state = (instance.get("State") or {}).get("Name")
        if state:
            last_state = state
            if state in _TERMINAL_STATES:
                return state
        time.sleep(2)
    return last_state


def terminate_instance(
    access_key_id: str,
    secret_access_key: str,
    region: str,
    instance_id: str,
) -> dict[str, Any]:
    """终止实例并返回结果；实例不存在、已终止或开启终止保护时抛出 Ec2Error。"""
    try:
        client = make_client(access_key_id, secret_access_key, region)

        # 先确认实例存在，并给出“终止保护”的明确提示
        try:
            attr = client.describe_instance_attribute(
                InstanceId=instance_id,
                Attribute="disableApiTermination",
            )
            if (attr.get("DisableApiTermination") or {}).get("Value"):
                raise Ec2Error(
                    "该实例已开启「终止保护」（DisableApiTermination），请先在 AWS 控制台关闭保护后再删除",
                    code="OperationNotPermitted",
                )
        except Ec2Error:
            raise
        except ClientError as exc:
            code = (exc.response.get("Error") or {}).get("Code", "")
            if code in {"InvalidInstanceID.NotFound", "InvalidInstanceID.Malformed"}:
                raise Ec2Error("实例不存在或已被删除", code=code) from exc
            # 没有读取属性的权限时继续尝试终止，由 terminate_instances 返回最终错误
            logger.warning("读取 EC2 终止保护属性失败，继续尝试终止: %s", exc)

        resp = client.terminate_instances(InstanceIds=[instance_id])
        transitions = resp.get("TerminatingInstances") or []
        current_state = None
        if transitions:
            current_state = (transitions[0].get("CurrentState") or {}).get("Name")

        final_state = current_state
        if current_state not in _TERMINAL_STATES:
            final_state = _wait_termination(client, instance_id) or current_state

        if final_state == "terminated":
            text = "EC2 实例已终止"
        elif final_state == "shutting-down":
            text = "终止请求已提交，实例正在关闭"
        else:
            text = "终止请求已提交"

        return {
            "instance_id": instance_id,
            "region": region,
            "state": final_state or "shutting-down",
            "message": text,
        }
    except Ec2Error:
        raise
    except Exception as exc:
        _raise_from_aws(exc)
        return {}
