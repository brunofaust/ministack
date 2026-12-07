"""S3 Vectors tests: boto3 against the live endpoint plus in-process service checks."""

import asyncio
import json
import uuid

import pytest
from botocore.exceptions import ClientError
from conftest import make_client

from ministack.core.responses import request_scope
from ministack.services import s3vectors


@pytest.fixture(scope="module")
def s3vectors_client():
    return make_client("s3vectors")


def _name(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _payload(response):
    return json.loads(response[2] or "{}")


def _index_kwargs(**overrides):
    kwargs = {"dataType": "float32", "dimension": 2, "distanceMetric": "euclidean"}
    kwargs.update(overrides)
    return kwargs


def _error_code(excinfo):
    return excinfo.value.response["Error"]["Code"]


# ── boto3 against the live endpoint ──────────────────────────


def test_s3vectors_bucket_lifecycle(s3vectors_client):
    name = _name("vb")
    arn = s3vectors_client.create_vector_bucket(vectorBucketName=name)["vectorBucketArn"]
    assert arn.endswith(f":bucket/{name}")
    try:
        assert s3vectors_client.get_vector_bucket(vectorBucketName=name)["vectorBucket"]["vectorBucketArn"] == arn
        assert s3vectors_client.get_vector_bucket(vectorBucketArn=arn)["vectorBucket"]["vectorBucketName"] == name
        listed = s3vectors_client.list_vector_buckets(prefix=name)["vectorBuckets"]
        assert [b["vectorBucketName"] for b in listed] == [name]
        with pytest.raises(ClientError) as exc:
            s3vectors_client.create_vector_bucket(vectorBucketName=name)
        assert _error_code(exc) == "ConflictException"
    finally:
        s3vectors_client.delete_vector_bucket(vectorBucketName=name)
    with pytest.raises(ClientError) as exc:
        s3vectors_client.get_vector_bucket(vectorBucketName=name)
    assert _error_code(exc) == "NotFoundException"


def test_s3vectors_bucket_policy_round_trip(s3vectors_client):
    name = _name("vb")
    s3vectors_client.create_vector_bucket(vectorBucketName=name)
    try:
        with pytest.raises(ClientError) as exc:
            s3vectors_client.get_vector_bucket_policy(vectorBucketName=name)
        assert _error_code(exc) == "NotFoundException"
        policy = json.dumps({"Version": "2012-10-17", "Statement": []})
        s3vectors_client.put_vector_bucket_policy(vectorBucketName=name, policy=policy)
        assert s3vectors_client.get_vector_bucket_policy(vectorBucketName=name)["policy"] == policy
        s3vectors_client.delete_vector_bucket_policy(vectorBucketName=name)
        with pytest.raises(ClientError) as exc:
            s3vectors_client.get_vector_bucket_policy(vectorBucketName=name)
        assert _error_code(exc) == "NotFoundException"
    finally:
        s3vectors_client.delete_vector_bucket(vectorBucketName=name)


def test_s3vectors_delete_bucket_requires_no_indexes(s3vectors_client):
    name = _name("vb")
    s3vectors_client.create_vector_bucket(vectorBucketName=name)
    s3vectors_client.create_index(vectorBucketName=name, indexName="idx", **_index_kwargs())
    with pytest.raises(ClientError) as exc:
        s3vectors_client.delete_vector_bucket(vectorBucketName=name)
    assert _error_code(exc) == "ConflictException"
    # The refused delete left the bucket and its index in place.
    assert s3vectors_client.get_index(vectorBucketName=name, indexName="idx")["index"]["indexName"] == "idx"
    s3vectors_client.delete_index(vectorBucketName=name, indexName="idx")
    s3vectors_client.delete_vector_bucket(vectorBucketName=name)


def test_s3vectors_index_lifecycle_and_validation(s3vectors_client):
    bucket = _name("vb")
    s3vectors_client.create_vector_bucket(vectorBucketName=bucket)
    try:
        index_arn = s3vectors_client.create_index(
            vectorBucketName=bucket, indexName="idx", **_index_kwargs(dimension=3, distanceMetric="cosine")
        )["indexArn"]
        assert index_arn.endswith(f":bucket/{bucket}/index/idx")
        index = s3vectors_client.get_index(indexArn=index_arn)["index"]
        assert (index["dimension"], index["distanceMetric"], index["dataType"]) == (3, "cosine", "float32")
        assert [i["indexName"] for i in s3vectors_client.list_indexes(vectorBucketName=bucket)["indexes"]] == ["idx"]
        with pytest.raises(ClientError) as exc:
            s3vectors_client.create_index(vectorBucketName=bucket, indexName="idx", **_index_kwargs())
        assert _error_code(exc) == "ConflictException"
        with pytest.raises(ClientError) as exc:
            s3vectors_client.create_index(vectorBucketName=bucket, indexName="bad", **_index_kwargs(distanceMetric="manhattan"))
        assert _error_code(exc) == "ValidationException"
        with pytest.raises(ClientError) as exc:
            s3vectors_client.create_index(vectorBucketName="no-such-bucket", indexName="idx", **_index_kwargs())
        assert _error_code(exc) == "NotFoundException"
        s3vectors_client.delete_index(indexArn=index_arn)
        with pytest.raises(ClientError) as exc:
            s3vectors_client.get_index(indexArn=index_arn)
        assert _error_code(exc) == "NotFoundException"
    finally:
        for index in s3vectors_client.list_indexes(vectorBucketName=bucket)["indexes"]:
            s3vectors_client.delete_index(indexArn=index["indexArn"])
        s3vectors_client.delete_vector_bucket(vectorBucketName=bucket)


def test_s3vectors_put_get_list_delete_vectors(s3vectors_client):
    bucket = _name("vb")
    s3vectors_client.create_vector_bucket(vectorBucketName=bucket)
    s3vectors_client.create_index(vectorBucketName=bucket, indexName="idx", **_index_kwargs())
    try:
        s3vectors_client.put_vectors(
            vectorBucketName=bucket,
            indexName="idx",
            vectors=[
                {"key": "a", "data": {"float32": [1.0, 2.0]}, "metadata": {"kind": "x"}},
                {"key": "b", "data": {"float32": [3.0, 4.0]}},
            ],
        )
        got = s3vectors_client.get_vectors(
            vectorBucketName=bucket, indexName="idx", keys=["a", "b", "missing"],
            returnData=True, returnMetadata=True,
        )["vectors"]
        by_key = {v["key"]: v for v in got}
        assert set(by_key) == {"a", "b"}
        assert by_key["a"]["data"]["float32"] == [1.0, 2.0]
        assert by_key["a"]["metadata"] == {"kind": "x"}
        listed = s3vectors_client.list_vectors(vectorBucketName=bucket, indexName="idx")["vectors"]
        assert sorted(v["key"] for v in listed) == ["a", "b"]
        s3vectors_client.delete_vectors(vectorBucketName=bucket, indexName="idx", keys=["a"])
        listed = s3vectors_client.list_vectors(vectorBucketName=bucket, indexName="idx")["vectors"]
        assert [v["key"] for v in listed] == ["b"]
        with pytest.raises(ClientError) as exc:
            s3vectors_client.put_vectors(
                vectorBucketName=bucket, indexName="idx",
                vectors=[{"key": "wrong-dim", "data": {"float32": [1.0]}}],
            )
        assert _error_code(exc) == "ValidationException"
    finally:
        s3vectors_client.delete_index(vectorBucketName=bucket, indexName="idx")
        s3vectors_client.delete_vector_bucket(vectorBucketName=bucket)


@pytest.mark.parametrize(
    ("metric", "query", "expected_order"),
    [
        ("euclidean", [0.9, 0.9], ["near", "mid", "far"]),
        ("cosine", [0.0, 1.0], ["up", "diag", "right"]),
    ],
)
def test_s3vectors_query_vectors_orders_by_distance(s3vectors_client, metric, query, expected_order):
    bucket = _name("vb")
    s3vectors_client.create_vector_bucket(vectorBucketName=bucket)
    s3vectors_client.create_index(vectorBucketName=bucket, indexName="idx", **_index_kwargs(distanceMetric=metric))
    try:
        points = (
            {"near": [1.0, 1.0], "mid": [5.0, 5.0], "far": [20.0, 20.0]}
            if metric == "euclidean"
            else {"right": [1.0, 0.0], "diag": [1.0, 1.0], "up": [0.0, 2.0]}
        )
        s3vectors_client.put_vectors(
            vectorBucketName=bucket, indexName="idx",
            vectors=[{"key": k, "data": {"float32": v}, "metadata": {"group": "g"}} for k, v in points.items()],
        )
        result = s3vectors_client.query_vectors(
            vectorBucketName=bucket, indexName="idx", topK=3,
            queryVector={"float32": query}, returnDistance=True, returnMetadata=True,
        )
        assert [v["key"] for v in result["vectors"]] == expected_order
        assert result["vectors"][0]["metadata"] == {"group": "g"}
        distances = [v["distance"] for v in result["vectors"]]
        assert distances == sorted(distances)
        top1 = s3vectors_client.query_vectors(
            vectorBucketName=bucket, indexName="idx", topK=1, queryVector={"float32": query},
        )["vectors"]
        assert [v["key"] for v in top1] == expected_order[:1]
    finally:
        s3vectors_client.delete_index(vectorBucketName=bucket, indexName="idx")
        s3vectors_client.delete_vector_bucket(vectorBucketName=bucket)


def test_s3vectors_query_filters_on_metadata(s3vectors_client):
    bucket = _name("vb")
    s3vectors_client.create_vector_bucket(vectorBucketName=bucket)
    s3vectors_client.create_index(vectorBucketName=bucket, indexName="idx", **_index_kwargs())
    try:
        s3vectors_client.put_vectors(
            vectorBucketName=bucket, indexName="idx",
            vectors=[
                {"key": "red", "data": {"float32": [0.0, 0.0]}, "metadata": {"color": "red"}},
                {"key": "blue", "data": {"float32": [0.1, 0.1]}, "metadata": {"color": "blue"}},
            ],
        )
        result = s3vectors_client.query_vectors(
            vectorBucketName=bucket, indexName="idx", topK=5, queryVector={"float32": [0.0, 0.0]},
            filter={"color": "blue"},
        )
        assert [v["key"] for v in result["vectors"]] == ["blue"]
    finally:
        s3vectors_client.delete_index(vectorBucketName=bucket, indexName="idx")
        s3vectors_client.delete_vector_bucket(vectorBucketName=bucket)


def test_s3vectors_deleting_an_index_deletes_its_vectors(s3vectors_client):
    bucket = _name("vb")
    s3vectors_client.create_vector_bucket(vectorBucketName=bucket)
    try:
        for _ in range(2):
            s3vectors_client.create_index(vectorBucketName=bucket, indexName="idx", **_index_kwargs())
            assert s3vectors_client.list_vectors(vectorBucketName=bucket, indexName="idx")["vectors"] == []
            s3vectors_client.put_vectors(
                vectorBucketName=bucket, indexName="idx", vectors=[{"key": "k", "data": {"float32": [1.0, 1.0]}}],
            )
            s3vectors_client.delete_index(vectorBucketName=bucket, indexName="idx")
    finally:
        s3vectors_client.delete_vector_bucket(vectorBucketName=bucket)


# ── in-process service checks ────────────────────────────────


def test_s3vectors_routes_by_signing_scope():
    from ministack.core.router import detect_service

    headers = {"authorization": "AWS4-HMAC-SHA256 Credential=test/20260829/us-east-1/s3vectors/aws4_request"}
    assert detect_service("POST", "/", headers, {}) == "s3vectors"


def test_s3vectors_state_persists_and_resets():
    from ministack.app import _state_map

    assert _state_map["s3vectors"] == "s3vectors"
    s3vectors.reset()
    bucket_arn = _payload(s3vectors._create_vector_bucket({"vectorBucketName": "persisted"}))["vectorBucketArn"]
    index_arn = _payload(s3vectors._create_index({"vectorBucketArn": bucket_arn, "indexName": "idx", **_index_kwargs()}))[
        "indexArn"
    ]
    s3vectors._put_vectors({"indexArn": index_arn, "vectors": [{"key": "k", "data": {"float32": [1.0, 2.0]}}]})
    s3vectors._put_vector_bucket_policy({"vectorBucketArn": bucket_arn, "policy": "{}"})

    saved = s3vectors.get_state()
    s3vectors.reset()
    assert s3vectors._get_vector_bucket({"vectorBucketName": "persisted"})[0] == 404
    assert not s3vectors._vectors

    s3vectors.load_persisted_state(saved)
    assert s3vectors._get_vector_bucket({"vectorBucketName": "persisted"})[0] == 200
    assert s3vectors._get_index({"indexArn": index_arn})[0] == 200
    assert _payload(s3vectors._get_vectors({"indexArn": index_arn, "keys": ["k"], "returnData": True}))["vectors"][0][
        "data"
    ] == {"float32": [1.0, 2.0]}
    assert _payload(s3vectors._get_vector_bucket_policy({"vectorBucketArn": bucket_arn}))["policy"] == "{}"
    s3vectors.reset()
    assert not (s3vectors._vector_buckets or s3vectors._indexes or s3vectors._vectors or s3vectors._bucket_policies)


def test_s3vectors_rejects_foreign_index_arns_for_all_data_operations():
    """Index ARN identity is scoped to the active account and region."""
    s3vectors.reset()
    with request_scope("111111111111", "us-east-1"):
        bucket_arn = _payload(s3vectors._create_vector_bucket({"vectorBucketName": "scoped"}))["vectorBucketArn"]
        index_arn = _payload(s3vectors._create_index({"vectorBucketArn": bucket_arn, "indexName": "idx", **_index_kwargs()}))[
            "indexArn"
        ]
        foreign_arns = (
            index_arn.replace("111111111111", "222222222222"),
            index_arn.replace("us-east-1", "us-west-2"),
        )
        for foreign in foreign_arns:
            for operation, data in (
                (s3vectors._get_index, {"indexArn": foreign}),
                (s3vectors._delete_index, {"indexArn": foreign}),
                (s3vectors._put_vectors, {"indexArn": foreign, "vectors": [{"key": "x", "data": [1.0, 2.0]}]}),
                (s3vectors._query_vectors, {"indexArn": foreign, "queryVector": [1.0, 2.0], "topK": 1}),
            ):
                assert operation(data)[0] == 404
        assert s3vectors._get_index({"indexArn": index_arn})[0] == 200
    s3vectors.reset()


def test_s3vectors_non_post_methods_never_mutate():
    s3vectors.reset()
    body = json.dumps({"vectorBucketName": "method-guard"}).encode()
    for method in ("GET", "PUT", "DELETE"):
        response = asyncio.run(s3vectors.handle_request(method, "/CreateVectorBucket", {}, body, {}))
        assert response[0] == 400
        assert not s3vectors._vector_buckets


@pytest.mark.parametrize("body", [b"{not json", b"[1, 2]"])
def test_s3vectors_malformed_body_is_a_validation_error(body):
    response = asyncio.run(s3vectors.handle_request("POST", "/CreateVectorBucket", {}, body, {}))
    assert response[0] == 400
    assert _payload(response)["__type"] == "ValidationException"
