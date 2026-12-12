"""CognitoDirectory with a fake boto3 client (no AWS)."""

from __future__ import annotations

import asyncio

import pytest
from botocore.exceptions import ClientError

from aieos.integrations.cognito import CognitoDirectory, DirectoryError


class Client:
    def __init__(self, error: str | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, dict]] = []

    def admin_create_user(self, **kw):
        self.calls.append(("create", kw))
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": "x"}}, "AdminCreateUser")
        return {
            "User": {"Attributes": [{"Name": "sub", "Value": "new-sub"}, {"Name": "email", "Value": kw["Username"]}]}
        }

    def admin_get_user(self, **kw):
        self.calls.append(("get", kw))
        return {"UserAttributes": [{"Name": "sub", "Value": "old-sub"}]}


def test_creates_a_verified_user_and_emails_them():
    client = Client()
    assert asyncio.run(CognitoDirectory("us-east-1_X", client=client).ensure_user("a@x.test")) == "new-sub"
    ((_, kw),) = client.calls
    assert kw["UserPoolId"] == "us-east-1_X" and kw["DesiredDeliveryMediums"] == ["EMAIL"]
    assert {"Name": "email_verified", "Value": "true"} in kw["UserAttributes"]


def test_an_existing_user_is_found_not_recreated():
    client = Client(error="UsernameExistsException")
    assert asyncio.run(CognitoDirectory("us-east-1_X", client=client).ensure_user("a@x.test")) == "old-sub"
    assert [c[0] for c in client.calls] == ["create", "get"]


def test_other_errors_are_reported_without_details():
    with pytest.raises(DirectoryError, match="NotAuthorizedException"):
        asyncio.run(
            CognitoDirectory("us-east-1_X", client=Client(error="NotAuthorizedException")).ensure_user("a@x.test")
        )
