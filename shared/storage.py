"""Nomination and claim photos in a private S3-compatible bucket. Only signed, short-lived links can read them."""
from functools import lru_cache
from uuid import uuid4

import boto3
from botocore.config import Config

from shared import config

LINK_SECONDS = 300


@lru_cache(maxsize=1)
def _client():
    return boto3.client(
        "s3", endpoint_url=config.require("BUCKET_ENDPOINT"), region_name=config.get("BUCKET_REGION", "auto"),
        aws_access_key_id=config.require("BUCKET_ACCESS_KEY_ID"),
        aws_secret_access_key=config.require("BUCKET_SECRET_ACCESS_KEY"),
        # Checksum trailers are an AWS extension that other S3 services may refuse.
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}, connect_timeout=5, read_timeout=20,
                      retries={"max_attempts": 2}, request_checksum_calculation="when_required",
                      response_checksum_validation="when_required"))


def put_photo(jpeg: bytes) -> str:
    """Returns the object key, which is all the database stores."""
    client, key = _client(), f"photos/{uuid4()}.jpg"
    client.put_object(Bucket=config.require("BUCKET_NAME"), Key=key, Body=jpeg, ContentType="image/jpeg")
    return key


def delete(key: str) -> None:
    _client().delete_object(Bucket=config.require("BUCKET_NAME"), Key=key)


def signed_url(key: str) -> str:
    return _client().generate_presigned_url("get_object", Params={"Bucket": config.require("BUCKET_NAME"), "Key": key},
                                            ExpiresIn=LINK_SECONDS)
