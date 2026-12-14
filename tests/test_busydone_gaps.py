"""Focused regressions for BusyDone-required AWS parity gaps."""

import importlib
import json
from urllib.parse import urlencode

import pytest


def _payload(response):
    """Decode a MiniStack JSON response tuple."""
    return json.loads(response[2] or "{}")


def test_s3vectors_control_and_data_plane_query():
    """S3 Vectors creates an index, stores vectors, and returns nearest matches."""
    vectors = importlib.import_module("ministack.services.s3vectors")
    vectors.reset()
    bucket_arn = _payload(vectors._create_vector_bucket({"vectorBucketName": "busy-vectors"}))["vectorBucketArn"]
    index_arn = _payload(vectors._create_index({
        "vectorBucketArn": bucket_arn,
        "indexName": "context",
        "dataType": "float32",
        "dimension": 2,
        "distanceMetric": "euclidean",
    }))["indexArn"]
    assert vectors._put_vectors({
        "indexArn": index_arn,
        "vectors": [
            {"key": "near", "data": {"float32": [0.0, 0.0]}, "metadata": {"kind": "ticket"}},
            {"key": "far", "data": {"float32": [10.0, 10.0]}, "metadata": {"kind": "ticket"}},
        ],
    })[0] == 200
    result = _payload(vectors._query_vectors({
        "indexArn": index_arn,
        "queryVector": {"float32": [1.0, 1.0]},
        "topK": 1,
        "returnDistance": True,
    }))
    assert result["vectors"][0]["key"] == "near"


def test_cognito_rejects_invalid_refresh_token():
    """A recognized refresh flow rejects a token absent from the token store."""
    from ministack.services import cognito

    result, error = cognito._refresh_auth_result({"_users": {}}, "pool", "client", "garbage")
    assert result is None
    assert _payload(error)["__type"] == "NotAuthorizedException"

    oauth = cognito._oauth2_token(
        {},
        {},
        urlencode({"grant_type": "refresh_token", "refresh_token": "garbage"}).encode(),
        {},
    )
    assert oauth[0] == 400
    assert _payload(oauth)["error"] == "invalid_grant"


def test_bd_1135_cognito_rejects_unknown_oauth_grant_from_raw_form():
    """BD-1135: a nonempty unknown raw-form grant is unsupported."""
    from ministack.services import cognito

    oauth = cognito._oauth2_token(
        {},
        {},
        urlencode({"grant_type": "made-up"}).encode(),
        {},
    )
    assert oauth[0] == 400
    assert _payload(oauth)["error"] == "unsupported_grant_type"


def _confidential_cognito_user():
    """Create a confirmed user and a client that requires secret credentials."""
    from ministack.services import cognito

    cognito.reset()
    pool_id = _payload(cognito._create_user_pool({"PoolName": "busy-confidential"}))["UserPool"]["Id"]
    client = _payload(cognito._create_user_pool_client({
        "UserPoolId": pool_id,
        "ClientName": "busy-confidential-client",
        "GenerateSecret": True,
        "ExplicitAuthFlows": ["ALLOW_USER_PASSWORD_AUTH", "ALLOW_CUSTOM_AUTH"],
    }))["UserPoolClient"]
    user = {
        "Username": "alice",
        "Enabled": True,
        "UserStatus": "CONFIRMED",
        "_password": "Password1!",
        "Attributes": [{"Name": "sub", "Value": "alice-sub"}],
    }
    cognito._user_pools[pool_id]["_users"]["alice"] = user
    return cognito, pool_id, client, user


@pytest.mark.parametrize("path", ("public", "admin", "api"))
def test_bd_1439_refresh_token_is_bound_to_its_issuing_client(path):
    """BD-1439: a refresh token cannot mint tokens through another app client."""
    cognito, pool_id, confidential_client, user = _confidential_cognito_user()
    public_client = _payload(cognito._create_user_pool_client({
        "UserPoolId": pool_id,
        "ClientName": "busy-public-client",
        "ExplicitAuthFlows": ["ALLOW_USER_PASSWORD_AUTH"],
    }))["UserPoolClient"]
    confidential_client_id = confidential_client["ClientId"]
    refresh_token = cognito._build_auth_result(pool_id, confidential_client_id, user)["RefreshToken"]
    public_client_id = public_client["ClientId"]

    if path == "public":
        response = cognito._initiate_auth({
            "ClientId": public_client_id,
            "AuthFlow": "REFRESH_TOKEN_AUTH",
            "AuthParameters": {"REFRESH_TOKEN": refresh_token},
        })
    elif path == "admin":
        response = cognito._admin_initiate_auth({
            "UserPoolId": pool_id,
            "ClientId": public_client_id,
            "AuthFlow": "REFRESH_TOKEN_AUTH",
            "AuthParameters": {"REFRESH_TOKEN": refresh_token},
        })
    else:
        response = cognito._get_tokens_from_refresh_token({
            "ClientId": public_client_id,
            "RefreshToken": refresh_token,
        })
    assert _payload(response)["__type"] == "NotAuthorizedException"



def test_bd_1137_cognito_totp_accepts_current_and_adjacent_time_steps():
    """BD-1137: TOTP verification accepts the current step and its two neighbors."""
    from ministack.services import cognito

    secret = "JBSWY3DPEHPK3PXP"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cognito.time, "time", lambda: 1_700_000_000)
        codes = [cognito._totp_code(secret, offset) for offset in (-1, 0, 1)]
        assert all(cognito._totp_matches(secret, code) for code in codes)


def test_s3vectors_routes_by_signing_scope():
    """SigV4 s3vectors requests route to the S3 Vectors service."""
    from ministack.core.router import detect_service

    headers = {"authorization": "AWS4-HMAC-SHA256 Credential=test/20260829/us-east-1/s3vectors/aws4_request"}
    assert detect_service("POST", "/", headers, {}) == "s3vectors"


def test_s3vectors_rejects_foreign_index_arns_for_all_data_operations():
    """Index ARN identity is scoped to the active account and region."""
    from ministack.core.responses import request_scope
    from ministack.services import s3vectors

    s3vectors.reset()
    with request_scope("111111111111", "us-east-1"):
        bucket_arn = _payload(s3vectors._create_vector_bucket({"vectorBucketName": "scoped"}))["vectorBucketArn"]
        index_arn = _payload(s3vectors._create_index({
            "vectorBucketArn": bucket_arn,
            "indexName": "idx",
            "dataType": "float32",
            "dimension": 2,
            "distanceMetric": "euclidean",
        }))["indexArn"]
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


def test_s3vectors_default_index_mode_is_stored_on_the_bucket():
    """PutVectorBucketDefaultIndexMode keeps ENHANCED, refuses CLASSIC and an unknown bucket."""
    import asyncio

    from ministack.services import s3vectors

    s3vectors.reset()
    s3vectors._create_vector_bucket({"vectorBucketName": "modes"})

    def put(bucket, mode):
        body = json.dumps({"vectorBucketName": bucket, "defaultIndexMode": mode}).encode()
        return asyncio.run(s3vectors.handle_request("POST", "/PutVectorBucketDefaultIndexMode", {}, body, {}))[0]

    assert put("modes", "ENHANCED") == 200
    assert put("modes", "CLASSIC") == 400
    assert put("absent", "ENHANCED") == 404
    bucket = _payload(s3vectors._get_vector_bucket({"vectorBucketName": "modes"}))["vectorBucket"]
    assert bucket["defaultIndexMode"] == "ENHANCED"


def test_s3vectors_non_post_methods_never_mutate():
    """Every S3 Vectors operation rejects GET, PUT, and DELETE."""
    import asyncio

    from ministack.services import s3vectors

    s3vectors.reset()
    body = json.dumps({"vectorBucketName": "method-guard"}).encode()
    for method in ("GET", "PUT", "DELETE"):
        response = asyncio.run(s3vectors.handle_request(method, "/CreateVectorBucket", {}, body, {}))
        assert response[0] == 400
        assert not s3vectors._vector_buckets


def test_ses_event_destination_route_rejects_invalid_shapes_without_mutation():
    """SES validates destination shape completely before storing it."""
    import asyncio

    from ministack.services import ses

    ses.reset()
    ses._create_configuration_set({"ConfigurationSet.Name": "cfg"})
    cases = (
        {},
        {"EventDestination.Name": "dest"},
        {"EventDestination.Name": "dest", "EventDestination.MatchingEventTypes.member.1": "send"},
        {
            "EventDestination.Name": "dest",
            "EventDestination.MatchingEventTypes.member.1": "send",
            "EventDestination.SNSDestination.TopicARN": "arn:aws:sns:us-east-1:000000000000:t",
            "EventDestination.KinesisFirehoseDestination.IAMRoleARN": "arn:aws:iam::000000000000:role/r",
            "EventDestination.KinesisFirehoseDestination.DeliveryStreamARN": "arn:aws:firehose:us-east-1:000000000000:deliverystream/d",
        },
        {
            "EventDestination.Name": "dest",
            "EventDestination.MatchingEventTypes.member.1": "send",
            "EventDestination.KinesisFirehoseDestination.IAMRoleARN": "arn:aws:iam::000000000000:role/r",
        },
        {
            "EventDestination.Name": "dest",
            "EventDestination.MatchingEventTypes.member.1": "send",
            "EventDestination.SNSDestination.TopicARN": "",
        },
        {
            "EventDestination.Name": "dest",
            "EventDestination.MatchingEventTypes.member.1": "send",
            "EventDestination.CloudWatchDestination.DimensionConfigurations.member.1.DimensionName": "dimension",
        },
    )
    for fields in cases:
        params = {"Action": "CreateConfigurationSetEventDestination", "ConfigurationSetName": "cfg", **fields}
        response = asyncio.run(ses.handle_request("POST", "/", {}, urlencode(params).encode(), {}))
        assert response[0] == 400
        assert not ses._configuration_sets["cfg"].get("EventDestinations")


def _enhanced_index(vectors, *, name="hybrid", config=None, metric="cosine"):
    """A fresh vector bucket plus an index with ``config`` as its metadataConfiguration."""
    vectors.reset()
    bucket_arn = _payload(vectors._create_vector_bucket({"vectorBucketName": f"{name}-bucket"}))["vectorBucketArn"]
    response = vectors._create_index({
        "vectorBucketArn": bucket_arn,
        "indexName": name,
        "dataType": "float32",
        "dimension": 2,
        "distanceMetric": metric,
        "metadataConfiguration": config,
    })
    assert response[0] == 200, response
    return _payload(response)["indexArn"]


def _put(vectors, index_arn, rows):
    assert vectors._put_vectors({
        "indexArn": index_arn,
        "vectors": [{"key": key, "data": {"float32": vec}, "metadata": meta} for key, vec, meta in rows],
    })[0] == 200


_HYBRID_CONFIG = {
    "nonFilterableMetadataKeys": ["body"],
    "textSearchConfigurations": [{"metadataKey": "body", "language": "en"}, {"metadataKey": "title"}],
}


def test_s3vectors_index_is_enhanced_and_reports_its_metadata_configuration():
    """GetIndex returns indexMode ENHANCED and the non-filterable and text search configuration."""
    vectors = importlib.import_module("ministack.services.s3vectors")
    index_arn = _enhanced_index(vectors, config=_HYBRID_CONFIG)
    index = _payload(vectors._get_index({"indexArn": index_arn}))["index"]
    assert index["indexMode"] == "ENHANCED"
    assert index["metadataConfiguration"] == {
        "nonFilterableMetadataKeys": ["body"],
        "textSearchConfigurations": [
            {"metadataKey": "body", "language": "en", "status": "ACTIVE"},
            {"metadataKey": "title", "status": "ACTIVE"},
        ],
    }
    for bad in (
        {"textSearchConfigurations": [{"metadataKey": "a", "language": "xx"}]},
        {"textSearchConfigurations": [{"metadataKey": "a"}, {"metadataKey": "a"}]},
        {"nonFilterableMetadataKeys": ["k"] * 11},
    ):
        bucket_arn = index_arn.split("/index/")[0]
        response = vectors._create_index({
            "vectorBucketArn": bucket_arn, "indexName": "bad", "dataType": "float32",
            "dimension": 2, "distanceMetric": "cosine", "metadataConfiguration": bad,
        })
        assert response[0] == 400
        assert _payload(response)["__type"] == "ValidationException"


def test_s3vectors_zvec_backed_data_plane_round_trip_and_persists_per_index():
    """Vectors and metadata round-trip through the index's Zvec collection; delete and overwrite apply."""
    import os

    vectors = importlib.import_module("ministack.services.s3vectors")
    index_arn = _enhanced_index(vectors, config=_HYBRID_CONFIG)
    _put(vectors, index_arn, [("a/1", [1.0, 0.0], {"kind": "x"}), ("b:2", [0.0, 1.0], {"kind": "y"})])
    _put(vectors, index_arn, [("a/1", [3.0, 4.0], {"kind": "z"})])
    got = _payload(vectors._get_vectors({
        "indexArn": index_arn, "keys": ["a/1", "missing"], "returnData": True, "returnMetadata": True}))
    assert [v["key"] for v in got["vectors"]] == ["a/1"]
    assert got["vectors"][0]["data"]["float32"] == pytest.approx([3.0, 4.0])
    assert got["vectors"][0]["metadata"] == {"kind": "z"}
    listed = _payload(vectors._list_vectors({"indexArn": index_arn, "returnMetadata": True}))["vectors"]
    assert [v["key"] for v in listed] == ["a/1", "b:2"]
    assert vectors._delete_vectors({"indexArn": index_arn, "keys": ["a/1", "missing"]})[0] == 200
    assert [v["key"] for v in _payload(vectors._list_vectors({"indexArn": index_arn}))["vectors"]] == ["b:2"]
    assert len(os.listdir(vectors.ZVEC_DIR)) == 1
    assert vectors._delete_index({"indexArn": index_arn})[0] == 200
    assert not os.listdir(vectors.ZVEC_DIR)


def test_s3vectors_closes_the_least_recently_used_index_and_reopens_it_with_its_data():
    """Open full-text indexes are bounded (about 55 MB each); a closed one answers from disk and can be deleted."""
    vectors = importlib.import_module("ministack.services.s3vectors")
    first = _enhanced_index(vectors, config=_HYBRID_CONFIG)
    _put(vectors, first, [("k", [1.0, 0.0], {"body": "quick fox"})])
    arns = [first]
    for number in range(vectors._MAX_OPEN_COLLECTIONS + 1):
        created = vectors._create_index({
            "vectorBucketArn": first.split("/index/")[0], "indexName": f"more-{number}", "dataType": "float32",
            "dimension": 2, "distanceMetric": "cosine", "metadataConfiguration": _HYBRID_CONFIG})
        arns.append(_payload(created)["indexArn"])
        _put(vectors, arns[-1], [("k", [0.0, 1.0], {"body": f"dog {number}"})])
    assert list(vectors._collections) == arns[2:]

    found = _payload(vectors._query_vectors({
        "indexArn": first, "topK": 5, "queryTexts": [{"text": "fox", "metadataKey": "body"}]}))["vectors"]
    assert [v["key"] for v in found] == ["k"]
    assert list(vectors._collections) == [*arns[3:], first]
    assert vectors._delete_index({"indexArn": arns[1]})[0] == 200  # closed, only on disk
    vectors.reset()


def test_s3vectors_filter_is_applied_before_topk_and_rejects_non_filterable_keys():
    """A filter selects among all vectors before topK, and a non-filterable key in it is a ValidationException."""
    vectors = importlib.import_module("ministack.services.s3vectors")
    index_arn = _enhanced_index(vectors, config=_HYBRID_CONFIG)
    _put(vectors, index_arn, [
        ("near-a", [1.0, 0.0], {"kind": "a", "body": "alpha"}),
        ("near-a2", [0.9, 0.1], {"kind": "a", "body": "alpha"}),
        ("far-b", [0.0, 1.0], {"kind": "b", "body": "beta"}),
    ])
    result = _payload(vectors._query_vectors({
        "indexArn": index_arn, "queryVector": {"float32": [1.0, 0.0]}, "topK": 1,
        "filter": {"kind": {"$eq": "b"}}, "returnMetadata": True, "returnDistance": True}))
    assert [v["key"] for v in result["vectors"]] == ["far-b"]
    assert result["vectors"][0]["metadata"] == {"kind": "b", "body": "beta"}
    assert result["vectors"][0]["distance"] == pytest.approx(1.0)
    rejected = vectors._query_vectors({
        "indexArn": index_arn, "queryVector": {"float32": [1.0, 0.0]}, "topK": 1,
        "filter": {"$and": [{"kind": {"$eq": "a"}}, {"body": {"$eq": "alpha"}}]}})
    assert rejected[0] == 400
    assert _payload(rejected)["__type"] == "ValidationException"


def test_s3vectors_text_only_query_ranks_by_bm25_and_returns_scores():
    """queryTexts alone ranks by BM25 per searchable key, with bm25Scores and no distance."""
    vectors = importlib.import_module("ministack.services.s3vectors")
    index_arn = _enhanced_index(vectors, config=_HYBRID_CONFIG)
    _put(vectors, index_arn, [
        ("fox", [1.0, 0.0], {"body": "the quick brown fox", "title": "fox tales"}),
        ("foxes", [0.0, 1.0], {"body": "fox fox fox jumps", "title": "other"}),
        ("dog", [0.7, 0.7], {"body": "a lazy dog", "title": "dogs"}),
    ])
    result = _payload(vectors._query_vectors({
        "indexArn": index_arn, "topK": 5, "queryTexts": [{"text": "fox", "metadataKey": "body"}],
        "returnScores": True, "returnDistance": True}))
    assert [v["key"] for v in result["vectors"]] == ["foxes", "fox"]
    top = result["vectors"][0]
    assert "distance" not in top
    assert top["scores"]["bm25Scores"][0]["metadataKey"] == "body"
    assert top["scores"]["bm25Scores"][0]["score"] > result["vectors"][1]["scores"]["bm25Scores"][0]["score"]
    assert "fused" not in top["scores"]
    # a text query honours the metadata filter, and the title key is searchable too
    filtered = _payload(vectors._query_vectors({
        "indexArn": index_arn, "topK": 5, "queryTexts": [{"text": "dogs", "metadataKey": "title"}],
        "filter": {"title": {"$ne": "dogs"}}}))
    assert filtered["vectors"] == []


def test_s3vectors_hybrid_query_fuses_vector_and_text_rankings_with_rrf():
    """queryVector plus queryTexts returns the RRF (k=60) of both rankings with fused, bm25Scores and vectorDistance."""
    vectors = importlib.import_module("ministack.services.s3vectors")
    index_arn = _enhanced_index(vectors, config=_HYBRID_CONFIG)
    _put(vectors, index_arn, [
        ("v-first", [1.0, 0.0], {"body": "nothing relevant"}),
        ("both", [0.9, 0.436], {"body": "fox fox fox den"}),
        ("t-only", [0.0, 1.0], {"body": "fox fox fox fox fox"}),
    ])
    result = _payload(vectors._query_vectors({
        "indexArn": index_arn, "queryVector": {"float32": [1.0, 0.0]}, "topK": 3,
        "queryTexts": [{"text": "fox", "metadataKey": "body"}], "returnScores": True, "returnMetadata": True}))
    by_key = {v["key"]: v for v in result["vectors"]}
    # vector order: v-first, both, t-only; text order: t-only, both (v-first does not match "fox")
    assert by_key["both"]["scores"]["fused"] == pytest.approx(1 / 62 + 1 / 62)
    assert by_key["v-first"]["scores"]["fused"] == pytest.approx(1 / 61)
    assert "bm25Scores" not in by_key["v-first"]["scores"]
    assert by_key["t-only"]["scores"]["fused"] == pytest.approx(1 / 63 + 1 / 61)
    assert by_key["t-only"]["scores"]["vectorDistance"] == pytest.approx(1.0)
    assert by_key["both"]["scores"]["bm25Scores"][0]["metadataKey"] == "body"
    assert by_key["both"]["metadata"] == {"body": "fox fox fox den"}
    fused = [v["scores"]["fused"] for v in result["vectors"]]
    assert fused == sorted(fused, reverse=True)
    # no scores are added to a vector-only request
    plain = _payload(vectors._query_vectors({
        "indexArn": index_arn, "queryVector": {"float32": [1.0, 0.0]}, "topK": 1, "returnScores": True}))
    assert "scores" not in plain["vectors"][0]


def test_s3vectors_query_text_validation():
    """queryTexts need distinct, text-searchable keys; a request needs a queryVector or queryTexts."""
    vectors = importlib.import_module("ministack.services.s3vectors")
    index_arn = _enhanced_index(vectors, config=_HYBRID_CONFIG)
    base = {"indexArn": index_arn, "topK": 1}
    for extra in (
        {},
        {"queryTexts": [{"text": "x", "metadataKey": "body"}, {"text": "y", "metadataKey": "body"}]},
        {"queryTexts": [{"text": "x", "metadataKey": "kind"}]},
        {"queryTexts": [{"text": "", "metadataKey": "body"}]},
        {"queryTexts": [{"text": "x", "metadataKey": "body"}], "queryMode": "CLASSIC"},
    ):
        response = vectors._query_vectors({**base, **extra})
        assert response[0] == 400, extra
        assert _payload(response)["__type"] == "ValidationException"
    # an index without text search configuration rejects queryTexts
    plain_arn = _enhanced_index(vectors, name="plain")
    response = vectors._query_vectors({
        "indexArn": plain_arn, "topK": 1, "queryTexts": [{"text": "x", "metadataKey": "body"}]})
    assert response[0] == 400
