"""Focused regressions for BusyDone-required AWS parity gaps."""

import base64
import hashlib
import hmac
import importlib
import json
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest


def _payload(response):
    """Decode a MiniStack JSON response tuple."""
    return json.loads(response[2] or "{}")


def test_glue_reset_seeds_default_database():
    """Glue exposes AWS's default Data Catalog database after a reset."""
    from ministack.services import glue

    glue.reset()
    assert _payload(glue._get_database({"Name": "default"}))["Database"]["Name"] == "default"


def test_ses_configuration_set_event_destination_round_trip():
    """SES stores, describes, updates, and deletes event destinations."""
    from ministack.services import ses

    ses.reset()
    assert ses._create_configuration_set({"ConfigurationSet.Name": "cfg"})[0] == 200
    create = getattr(ses, "_create_configuration_set_event_destination")
    update = getattr(ses, "_update_configuration_set_event_destination")
    delete = getattr(ses, "_delete_configuration_set_event_destination")
    assert create({
        "ConfigurationSetName": "cfg",
        "EventDestination.Name": "events",
        "EventDestination.Enabled": "true",
        "EventDestination.MatchingEventTypes.member.1": "send",
        "EventDestination.SNSDestination.TopicARN": "arn:aws:sns:us-east-1:000000000000:events",
    })[0] == 200
    described = ses._describe_configuration_set({
        "ConfigurationSetName": "cfg",
        "ConfigurationSetAttributeNames.member.1": "eventDestinations",
    })[2].decode()
    assert "events" in described and "<Enabled>true</Enabled>" in described
    assert update({
        "ConfigurationSetName": "cfg",
        "EventDestination.Name": "events",
        "EventDestination.Enabled": "false",
        "EventDestination.MatchingEventTypes.member.1": "send",
        "EventDestination.SNSDestination.TopicARN": "arn:aws:sns:us-east-1:000000000000:events",
    })[0] == 200
    assert delete({"ConfigurationSetName": "cfg", "EventDestinationName": "events"})[0] == 200


def test_s3tables_seeds_maintenance_defaults():
    """S3 Tables exposes default bucket and table maintenance settings."""
    from ministack.services import s3tables

    bucket = getattr(s3tables, "_default_bucket_maintenance_configuration")()
    table = getattr(s3tables, "_default_table_maintenance_configuration")()
    assert set(bucket) == {"icebergUnreferencedFileRemoval"}
    assert set(table) == {"icebergCompaction", "icebergSnapshotManagement"}


def test_cloudfront_seeds_read_only_managed_policies():
    """CloudFront ships stable managed policy IDs and rejects mutation."""
    from ministack.services import cloudfront

    cloudfront.reset()
    policy_id = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
    managed = getattr(cloudfront, "_managed_cache_policies")
    assert managed[policy_id]["Config"]["Name"] == "Managed-CachingDisabled"
    assert cloudfront._update_cache_policy(policy_id, {}, b"")[0] == 403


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


def test_cognito_rejects_bad_confirmation_codes():
    """Cognito confirmation helpers reject missing or incorrect issued codes."""
    from ministack.services import cognito

    cognito.reset()
    pool_id = _payload(cognito._create_user_pool({"PoolName": "busy-codes"}))["UserPool"]["Id"]
    client_id = _payload(cognito._create_user_pool_client({
        "UserPoolId": pool_id,
        "ClientName": "busy-codes-client",
    }))["UserPoolClient"]["ClientId"]
    cognito._sign_up({"ClientId": client_id, "Username": "alice", "Password": "Password1!"})
    bad_signup = cognito._confirm_sign_up({
        "ClientId": client_id,
        "Username": "alice",
        "ConfirmationCode": "wrong",
    })
    assert _payload(bad_signup)["__type"] == "CodeMismatchException"
    cognito._forgot_password({"ClientId": client_id, "Username": "alice"})
    bad_reset = cognito._confirm_forgot_password({
        "ClientId": client_id,
        "Username": "alice",
        "ConfirmationCode": "wrong",
        "Password": "Changed1!",
    })
    assert _payload(bad_reset)["__type"] == "CodeMismatchException"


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


@pytest.mark.parametrize("form", ({}, {"grant_type": ""}), ids=("missing", "blank"))
def test_bd_1135_cognito_rejects_absent_oauth_grant_from_raw_form(form):
    """BD-1135: a missing or blank raw-form grant is an invalid request."""
    from ministack.services import cognito

    oauth = cognito._oauth2_token(
        {},
        {},
        urlencode(form).encode(),
        {},
    )
    assert oauth[0] == 400
    assert _payload(oauth)["error"] == "invalid_request"


def test_cognito_validates_secret_hash():
    """SecretHash values are cryptographically checked."""
    from ministack.services import cognito

    secret = "client-secret"
    expected = base64.b64encode(hmac.new(secret.encode(), b"aliceclient-id", hashlib.sha256).digest()).decode()
    verify_hash = getattr(cognito, "_verify_secret_hash")
    assert verify_hash({"ClientSecret": secret}, "client-id", "alice", {"SecretHash": expected}) is None
    assert _payload(verify_hash({"ClientSecret": secret}, "client-id", "alice", {"SecretHash": "bad"}))["__type"] == "NotAuthorizedException"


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


@pytest.mark.parametrize("admin", (False, True), ids=("public", "admin"))
def test_bd_1436_confidential_auth_starts_require_secret_hash(admin):
    """BD-1436: password and CUSTOM_AUTH starts require AuthParameters.SECRET_HASH."""
    cognito, pool_id, client, _user = _confidential_cognito_user()
    auth_params = {"USERNAME": "alice", "PASSWORD": "Password1!"}
    data = {"ClientId": client["ClientId"], "AuthFlow": "USER_PASSWORD_AUTH", "AuthParameters": auth_params}
    if admin:
        data.update({"UserPoolId": pool_id, "AuthFlow": "ADMIN_USER_PASSWORD_AUTH"})
        response = cognito._admin_initiate_auth(data)
    else:
        response = cognito._initiate_auth(data)
    assert _payload(response)["__type"] == "NotAuthorizedException"

    custom = {"ClientId": client["ClientId"], "AuthFlow": "CUSTOM_AUTH", "AuthParameters": {"USERNAME": "alice"}}
    if admin:
        custom["UserPoolId"] = pool_id
        response = cognito._admin_initiate_auth(custom)
    else:
        response = cognito._initiate_auth(custom)
    assert _payload(response)["__type"] == "NotAuthorizedException"


@pytest.mark.parametrize("admin", (False, True), ids=("public", "admin"))
def test_bd_1436_confidential_challenge_responses_require_secret_hash(admin):
    """BD-1436: challenge responses do not mint tokens without SECRET_HASH."""
    cognito, pool_id, client, user = _confidential_cognito_user()
    user["UserStatus"] = "FORCE_CHANGE_PASSWORD"
    data = {
        "ClientId": client["ClientId"],
        "ChallengeName": "NEW_PASSWORD_REQUIRED",
        "ChallengeResponses": {"USERNAME": "alice", "NEW_PASSWORD": "Changed1!"},
    }
    if admin:
        data["UserPoolId"] = pool_id
        response = cognito._admin_respond_to_auth_challenge(data)
    else:
        response = cognito._respond_to_auth_challenge(data)
    assert _payload(response)["__type"] == "NotAuthorizedException"


def test_bd_1437_rejects_forged_access_token_with_known_sub():
    """BD-1437: an unsigned JWT payload cannot impersonate a user by subject."""
    cognito, pool_id, client, user = _confidential_cognito_user()
    forged_payload = base64.urlsafe_b64encode(json.dumps({"sub": "alice-sub"}).encode()).rstrip(b"=").decode()
    pool = cognito._user_pools[pool_id]
    real_access_token = cognito._build_auth_result(pool_id, client["ClientId"], user)["AccessToken"]
    assert cognito._user_from_token(real_access_token, pool, pool_id) is user
    assert cognito._user_from_token(f"forged.{forged_payload}.signature", pool, pool_id) is None


def test_bd_1438_confidential_refresh_api_requires_client_secret():
    """BD-1438: GetTokensFromRefreshToken needs its confidential client secret."""
    cognito, pool_id, client, user = _confidential_cognito_user()
    client_id = client["ClientId"]
    refresh_token = cognito._build_auth_result(pool_id, client_id, user)["RefreshToken"]
    cognito._refresh_tokens[refresh_token] = {"pool_id": pool_id, "client_id": client_id, "username": "alice"}

    refresh = cognito._get_tokens_from_refresh_token({"ClientId": client_id, "RefreshToken": refresh_token})
    assert _payload(refresh)["__type"] == "NotAuthorizedException"


@pytest.mark.parametrize("admin", (False, True), ids=("public", "admin"))
def test_bd_1438_confidential_refresh_auth_requires_secret_hash(admin):
    """BD-1438: native refresh authentication requires AuthParameters.SECRET_HASH."""
    cognito, pool_id, client, user = _confidential_cognito_user()
    client_id = client["ClientId"]
    refresh_token = cognito._build_auth_result(pool_id, client_id, user)["RefreshToken"]
    auth_params = {"REFRESH_TOKEN": refresh_token}
    data = {"ClientId": client_id, "AuthFlow": "REFRESH_TOKEN_AUTH", "AuthParameters": auth_params}
    if admin:
        data.update({"UserPoolId": pool_id, "AuthFlow": "REFRESH_TOKEN_AUTH"})
        response = cognito._admin_initiate_auth(data)
    else:
        response = cognito._initiate_auth(data)
    assert _payload(response)["__type"] == "NotAuthorizedException"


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



@pytest.mark.parametrize("grant_type", ("authorization_code", "refresh_token"))
@pytest.mark.parametrize("client_secret", ("", "wrong-secret"), ids=("omitted", "wrong"))
def test_bd_1438_confidential_oauth_grants_require_client_secret(grant_type, client_secret):
    """BD-1438: OAuth code and refresh grants reject omitted and wrong secrets."""
    cognito, pool_id, client, user = _confidential_cognito_user()
    client_id = client["ClientId"]
    refresh_token = cognito._build_auth_result(pool_id, client_id, user)["RefreshToken"]
    cognito._refresh_tokens[refresh_token] = {"pool_id": pool_id, "client_id": client_id, "username": "alice"}

    cognito._authorization_codes["busy-code"] = {
        "client_id": client_id,
        "pool_id": pool_id,
        "username": "alice",
        "redirect_uri": "",
        "expires_at": time.time() + 60,
    }
    form = {"grant_type": grant_type, "client_id": client_id, "client_secret": client_secret}
    if grant_type == "authorization_code":
        form["code"] = "busy-code"
    else:
        form["refresh_token"] = refresh_token
    oauth = cognito._oauth2_token({}, {}, urlencode(form).encode(), {})
    assert oauth[0] == 400
    assert _payload(oauth)["error"] == "invalid_client"


def test_bd_1137_cognito_totp_accepts_current_and_adjacent_time_steps():
    """BD-1137: TOTP verification accepts the current step and its two neighbors."""
    from ministack.services import cognito

    secret = "JBSWY3DPEHPK3PXP"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cognito.time, "time", lambda: 1_700_000_000)
        codes = [cognito._totp_code(secret, offset) for offset in (-1, 0, 1)]
        assert all(cognito._totp_matches(secret, code) for code in codes)


class _FakeEcs:
    """Minimal ECS task-definition lookup used by the Step Functions regression."""

    @staticmethod
    def _describe_task_definition(_data):
        return 200, {}, json.dumps({"taskDefinition": {"containerDefinitions": [
            {"name": "app", "essential": True},
            {"name": "sidecar", "essential": False},
        ]}})


def test_stepfunctions_fails_on_essential_ecs_exit_only():
    """ecs:runTask.sync maps essential non-zero exits to States.TaskFailed."""
    from ministack.services import stepfunctions

    check = getattr(stepfunctions, "_raise_if_ecs_task_failed")
    task = {
        "taskDefinitionArn": "arn:task-definition/demo:1",
        "containers": [{"name": "sidecar", "exitCode": 9}, {"name": "app", "exitCode": 0}],
    }
    check(_FakeEcs, [task])
    task["containers"][1]["exitCode"] = 2
    with pytest.raises(stepfunctions._ExecutionError) as exc:
        check(_FakeEcs, [task])
    assert exc.value.error == "States.TaskFailed"


def test_rds_endpoint_summary_does_not_guess_missing_ports():
    """RDS admin inspection reports pending endpoints as null, never fabricated."""
    from ministack.services import rds

    rds._instances["pending-busy"] = {"DBInstanceIdentifier": "pending-busy", "DBInstanceStatus": "creating"}
    try:
        summary = getattr(rds, "rds_endpoints_summary")()
        entry = next(item for item in summary["instances"] if item["db_instance_identifier"] == "pending-busy")
        assert entry["host_mapped"] is None
        assert entry["in_network"] is None
    finally:
        rds._instances.pop("pending-busy", None)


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


def test_rds_endpoint_summary_is_request_scoped():
    """RDS endpoint discovery never leaks another account or region."""
    from ministack.core.responses import request_scope
    from ministack.services import rds

    rds.reset()
    with request_scope("111111111111", "us-east-1"):
        rds._instances["east-a"] = {"DBInstanceIdentifier": "east-a"}
    with request_scope("222222222222", "us-west-2"):
        rds._instances["west-b"] = {"DBInstanceIdentifier": "west-b"}
    with request_scope("111111111111", "us-east-1"):
        assert [entry["db_instance_identifier"] for entry in rds.rds_endpoints_summary()["instances"]] == ["east-a"]
    with request_scope("222222222222", "us-west-2"):
        assert [entry["db_instance_identifier"] for entry in rds.rds_endpoints_summary()["instances"]] == ["west-b"]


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


class _LifecycleContainer:
    """Docker lifecycle double for essential-container transition tests."""

    def __init__(self, status, exit_code):
        self.status = status
        self.exit_code = exit_code
        self.stopped = False

    def reload(self):
        return None

    def wait(self):
        return {"StatusCode": self.exit_code}

    def stop(self, timeout=5):
        self.stopped = True
        self.status = "exited"


def test_ecs_essential_exit_stops_live_sidecars_and_fails_stepfunctions(monkeypatch):
    """An essential exit stops sidecars, completes the task, and fails runTask.sync."""
    from ministack.services import ecs, stepfunctions

    app = _LifecycleContainer("exited", 7)
    sidecar = _LifecycleContainer("running", 0)
    containers = {"app-id": app, "sidecar-id": sidecar}
    monkeypatch.setattr(ecs, "_get_docker", lambda: SimpleNamespace(
        containers=SimpleNamespace(get=lambda docker_id: containers[docker_id])
    ))
    task_containers = ecs._build_task_containers({"containerDefinitions": [
        {"name": "app", "image": "app", "essential": True},
        {"name": "sidecar", "image": "sidecar", "essential": False},
    ]}, [])
    task = {
        "taskArn": "arn:aws:ecs:us-east-1:000000000000:task/default/essential-exit",
        "lastStatus": "RUNNING",
        "desiredStatus": "RUNNING",
        "_docker_ids": ["app-id", "sidecar-id"],
        "containers": task_containers,
        "clusterArn": "",
    }
    monkeypatch.setitem(ecs._tasks, task["taskArn"], task)
    ecs._maybe_mark_stopped(task)
    assert task["lastStatus"] == "STOPPED"
    assert sidecar.stopped is True
    assert all("_essential" not in item for item in ecs._sanitize(task)["containers"])
    with pytest.raises(stepfunctions._ExecutionError):
        stepfunctions._raise_if_ecs_task_failed(SimpleNamespace(), [task])


def test_ecs_nonessential_exit_does_not_stop_live_essential_container(monkeypatch):
    """A failed nonessential sidecar leaves its essential app task running."""
    from ministack.services import ecs

    app = _LifecycleContainer("running", 0)
    sidecar = _LifecycleContainer("exited", 9)
    docker_containers = {"app-id": app, "sidecar-id": sidecar}
    monkeypatch.setattr(ecs, "_get_docker", lambda: SimpleNamespace(
        containers=SimpleNamespace(get=lambda docker_id: docker_containers[docker_id])
    ))
    task_containers = ecs._build_task_containers({"containerDefinitions": [
        {"name": "app", "image": "app", "essential": True},
        {"name": "sidecar", "image": "sidecar", "essential": False},
    ]}, [])
    task = {
        "taskArn": "arn:aws:ecs:us-east-1:000000000000:task/default/nonessential-exit",
        "lastStatus": "RUNNING",
        "desiredStatus": "RUNNING",
        "_docker_ids": ["app-id", "sidecar-id"],
        "containers": task_containers,
        "clusterArn": "",
    }
    monkeypatch.setitem(ecs._tasks, task["taskArn"], task)

    ecs._maybe_mark_stopped(task)

    assert task["lastStatus"] == "RUNNING"
    assert app.stopped is False
    assert all("_essential" not in item for item in ecs._sanitize(task)["containers"])


def test_ecs_launch_exception_stops_task_for_stepfunctions(monkeypatch):
    """A Docker launch exception produces an immediate TaskFailedToStart task."""
    from ministack.services import ecs, stepfunctions

    class FailingContainers:
        def get(self, _name):
            raise RuntimeError("not found")

        def run(self, _image, **_kwargs):
            raise RuntimeError("launch failed")

    monkeypatch.setattr(ecs, "_get_docker", lambda: SimpleNamespace(containers=FailingContainers()))
    ecs.reset()
    ecs._register_task_definition({
        "family": "launch-failure",
        "containerDefinitions": [{"name": "app", "image": "broken", "essential": True}],
    })
    task = _payload(ecs._run_task({"cluster": "default", "taskDefinition": "launch-failure"}))["tasks"][0]
    for _ in range(200):
        task = ecs._tasks[task["taskArn"]]
        if task["lastStatus"] == "STOPPED":
            break
        time.sleep(0.01)
    assert task["lastStatus"] == "STOPPED"
    assert task["stopCode"] == "TaskFailedToStart"
    with pytest.raises(stepfunctions._ExecutionError):
        stepfunctions._raise_if_ecs_task_failed(SimpleNamespace(), [task])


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
