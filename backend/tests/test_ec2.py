"""EC2 服务层单元测试：用 botocore Stubber 模拟 AWS，不产生真实网络调用。"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import boto3
import pytest
from botocore.stub import Stubber

from app.services import ec2

INSTANCE_ID = "i-0123456789abcdef0"
REGION = "us-east-1"


def _stubbed_client():
    client = boto3.client(
        "ec2",
        region_name=REGION,
        aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
        aws_secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    )
    return client, Stubber(client)


def test_normalize_instance_fields():
    raw = {
        "InstanceId": INSTANCE_ID,
        "State": {"Name": "running"},
        "InstanceType": "t3.micro",
        "PublicIpAddress": "203.0.113.10",
        "PrivateIpAddress": "10.0.0.5",
        "Placement": {"AvailabilityZone": "us-east-1a"},
        "LaunchTime": datetime(2024, 5, 1, 12, 0, tzinfo=timezone.utc),
        "PlatformDetails": "Linux/UNIX",
        "KeyName": "my-key",
        "ImageId": "ami-123",
        "VpcId": "vpc-1",
        "SubnetId": "subnet-1",
        "Architecture": "x86_64",
        "SecurityGroups": [{"GroupName": "default", "GroupId": "sg-1"}],
        "Tags": [{"Key": "Name", "Value": "web-1"}, {"Key": "env", "Value": "prod"}],
    }

    item = ec2._normalize_instance(raw, REGION)

    assert item["instance_id"] == INSTANCE_ID
    assert item["name"] == "web-1"
    assert item["region"] == REGION
    assert item["state"] == "running"
    assert item["platform"] == "linux"
    assert item["public_ip"] == "203.0.113.10"
    assert item["private_ip"] == "10.0.0.5"
    assert item["availability_zone"] == "us-east-1a"
    assert item["security_groups"] == ["default"]
    assert item["tags"] == {"Name": "web-1", "env": "prod"}


def test_normalize_windows_platform_and_missing_name():
    item = ec2._normalize_instance(
        {"InstanceId": INSTANCE_ID, "State": {"Name": "stopped"}, "Platform": "Windows"},
        REGION,
    )
    assert item["platform"] == "windows"
    assert item["name"] is None
    assert item["tags"] == {}


def test_list_instances_in_region_skips_terminated(monkeypatch):
    client, stubber = _stubbed_client()
    stubber.add_response(
        "describe_instances",
        {
            "Reservations": [
                {
                    "Instances": [
                        {"InstanceId": INSTANCE_ID, "State": {"Name": "running"}},
                        {"InstanceId": "i-0aaaaaaaaaaaaaaaa", "State": {"Name": "terminated"}},
                    ]
                }
            ]
        },
        {},
    )
    stubber.activate()
    monkeypatch.setattr(ec2, "make_client", lambda *args, **kwargs: client)

    items = ec2.list_instances_in_region("ak", "sk", REGION)

    assert [item["instance_id"] for item in items] == [INSTANCE_ID]
    stubber.assert_no_pending_responses()


def test_terminate_instance_success(monkeypatch):
    client, stubber = _stubbed_client()
    stubber.add_response(
        "describe_instance_attribute",
        {"DisableApiTermination": {"Value": False}},
        {"InstanceId": INSTANCE_ID, "Attribute": "disableApiTermination"},
    )
    stubber.add_response(
        "terminate_instances",
        {
            "TerminatingInstances": [
                {"InstanceId": INSTANCE_ID, "CurrentState": {"Name": "shutting-down"}}
            ]
        },
        {"InstanceIds": [INSTANCE_ID]},
    )
    stubber.activate()
    monkeypatch.setattr(ec2, "make_client", lambda *args, **kwargs: client)

    result = ec2.terminate_instance("ak", "sk", REGION, INSTANCE_ID)

    assert result["instance_id"] == INSTANCE_ID
    assert result["state"] == "shutting-down"
    assert "终止" in result["message"]
    stubber.assert_no_pending_responses()


def test_terminate_instance_blocked_by_termination_protection(monkeypatch):
    client, stubber = _stubbed_client()
    stubber.add_response(
        "describe_instance_attribute",
        {"DisableApiTermination": {"Value": True}},
        {"InstanceId": INSTANCE_ID, "Attribute": "disableApiTermination"},
    )
    stubber.activate()
    monkeypatch.setattr(ec2, "make_client", lambda *args, **kwargs: client)

    with pytest.raises(ec2.Ec2Error) as excinfo:
        ec2.terminate_instance("ak", "sk", REGION, INSTANCE_ID)

    assert "终止保护" in excinfo.value.message
    stubber.assert_no_pending_responses()


def test_terminate_instance_missing_instance(monkeypatch):
    client, stubber = _stubbed_client()
    stubber.add_client_error(
        "describe_instance_attribute",
        service_error_code="InvalidInstanceID.NotFound",
        service_message="The instance ID does not exist",
        expected_params={"InstanceId": INSTANCE_ID, "Attribute": "disableApiTermination"},
    )
    stubber.activate()
    monkeypatch.setattr(ec2, "make_client", lambda *args, **kwargs: client)

    with pytest.raises(ec2.Ec2Error) as excinfo:
        ec2.terminate_instance("ak", "sk", REGION, INSTANCE_ID)

    assert "不存在" in excinfo.value.message
    assert excinfo.value.code == "InvalidInstanceID.NotFound"


def test_router_list_aggregates_credentials_and_dedupes_errors(monkeypatch):
    from app.routers import ec2 as ec2_router

    user = SimpleNamespace(
        id=99,
        credentials=[
            SimpleNamespace(id=901, account_label="acct-1"),
            SimpleNamespace(id=902, account_label="acct-2"),
        ],
    )
    monkeypatch.setattr(
        ec2_router,
        "get_user_aws_keys_and_cred",
        lambda u, cid: (f"ak{cid}", f"sk{cid}", object()),
    )
    monkeypatch.setattr(
        ec2_router,
        "_regions_for",
        lambda cid, ak, sk: ["us-east-1", "eu-west-1", "ap-south-1"],
    )

    def fake_list(ak, sk, region):
        if ak == "ak901" and region != "us-east-1":
            raise ec2.Ec2Error("AWS 错误 [AuthFailure]: 未开通该区域", code="AuthFailure")
        if ak == "ak901":
            return [{"instance_id": "i-11111111", "name": "web", "region": region, "state": "running"}]
        return [{"instance_id": f"i-2222222{region[-1]}", "name": "db", "region": region, "state": "running"}]

    monkeypatch.setattr(ec2, "list_instances_in_region", fake_list)

    result = asyncio.run(ec2_router.list_ec2_instances(credential_id=None, user=user))

    assert len(result.items) == 4
    assert result.scanned_regions == 6
    assert result.credential_count == 2
    assert len(result.errors) == 1
    assert "2 个区域" in result.errors[0]
    assert {item.credential_id for item in result.items} == {901, 902}

