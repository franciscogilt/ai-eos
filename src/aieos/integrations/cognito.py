"""Amazon Cognito user directory, used by the API to invite members when Cognito is the identity provider.

Credentials come from the API task role (cognito-idp:AdminCreateUser and AdminGetUser on one pool).
Cognito emails the invited person a temporary password; nothing secret passes through the API.
"""

from __future__ import annotations

import asyncio
from typing import Any


class DirectoryError(RuntimeError):
    pass


class CognitoDirectory:
    def __init__(self, user_pool_id: str, *, client: Any = None, region: str | None = None) -> None:
        if client is None:
            import boto3

            client = boto3.client("cognito-idp", region_name=region or user_pool_id.split("_", 1)[0])
        self._client = client
        self._pool = user_pool_id

    async def ensure_user(self, email: str) -> str:
        """The `sub` of the user with this email, creating (and emailing) them if they do not exist yet."""
        return await asyncio.to_thread(self._ensure_user, email)

    def _ensure_user(self, email: str) -> str:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            response = self._client.admin_create_user(
                UserPoolId=self._pool,
                Username=email,
                UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}],
                DesiredDeliveryMediums=["EMAIL"],
            )
            attributes = response["User"]["Attributes"]
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "UsernameExistsException":
                raise DirectoryError(
                    f"could not create the user: {exc.response.get('Error', {}).get('Code')}"
                ) from None
            attributes = self._client.admin_get_user(UserPoolId=self._pool, Username=email)["UserAttributes"]
        except BotoCoreError as exc:
            raise DirectoryError(f"could not reach the identity provider: {type(exc).__name__}") from None
        sub = next((a["Value"] for a in attributes if a["Name"] == "sub"), None)
        if not sub:
            raise DirectoryError("the identity provider returned no subject for this user")
        return str(sub)
