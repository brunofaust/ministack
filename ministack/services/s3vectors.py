"""
S3 Vectors Service Emulator.
# guard:allow — stdlib `logging` matches every sibling MiniStack service
# module's own convention (see services/s3tables.py); this is not busydone
# code and does not follow busydone's structlog rule.

Provides BOTH the ``s3vectors`` control plane (vector buckets, vector
indexes, vector bucket policies) and data plane (PutVectors / GetVectors /
DeleteVectors / ListVectors / QueryVectors). Buckets, index definitions and
policies are held in memory; every index's vectors and metadata live in ONE
Zvec collection (``zvec``, Apache-2.0) persisted under
``${STATE_DIR}/s3vectors-zvec/``, which also provides the full-text (BM25)
index behind ``textSearchConfigurations``.

Every index is ``ENHANCED``: ``CreateIndex`` accepts
``metadataConfiguration.nonFilterableMetadataKeys`` (rejected in a query
``filter``) and ``textSearchConfigurations`` (a metadata key made full-text
searchable; ``language`` picks the Zvec FTS tokenizer, ranking parity with AWS
is not a goal). ``QueryVectors`` takes ``queryVector`` (vector ranking),
``queryTexts`` (BM25 ranking, one entry per searchable key) or both (hybrid:
Reciprocal Rank Fusion of the two rankings, k=60). The metadata ``filter`` is
applied before ranking is cut to ``topK``.

Unlike S3 Tables (``services/s3tables.py``, the closest analogue and the
template this module's idioms are copied from), S3 Vectors has NO
ARN-in-path scheme to parse: per botocore's ``s3vectors`` service model
(``rest-json``, apiVersion 2025-07-15, ``signingName: s3vectors``), every
operation is a ``POST`` to a single FIXED path, with the resource identity
(name or ARN) carried entirely in the JSON body:

  POST /CreateVectorBucket         CreateVectorBucket
  POST /GetVectorBucket            GetVectorBucket
  POST /DeleteVectorBucket         DeleteVectorBucket
  POST /ListVectorBuckets          ListVectorBuckets
  POST /PutVectorBucketDefaultIndexMode  PutVectorBucketDefaultIndexMode
  POST /PutVectorBucketPolicy      PutVectorBucketPolicy
  POST /GetVectorBucketPolicy      GetVectorBucketPolicy
  POST /DeleteVectorBucketPolicy   DeleteVectorBucketPolicy
  POST /CreateIndex                CreateIndex
  POST /GetIndex                   GetIndex
  POST /DeleteIndex                DeleteIndex
  POST /ListIndexes                ListIndexes
  POST /PutVectors                 PutVectors
  POST /GetVectors                 GetVectors
  POST /DeleteVectors              DeleteVectors
  POST /ListVectors                ListVectors
  POST /QueryVectors               QueryVectors

A vector bucket ARN is ``arn:aws:s3vectors:{region}:{account}:bucket/{name}``;
a vector index ARN is that bucket ARN with ``/index/{indexName}`` appended
(botocore patterns). Every control-plane resource-locating operation accepts
either the bare name(s) or the ARN — ``_resolve_index_identity`` normalizes
both forms the same way ``s3tables._canonical_bucket_arn`` does.

Deleting a vector bucket cascades to its indexes and their vectors (mirrors
``s3tables._delete_table_bucket``'s cascade — a deliberate idiom match, not
an independent design choice: real S3 Vectors requires the bucket be empty
first, but this emulator follows the sibling service's precedent).
"""

import copy
import hashlib
import json
import logging
import math
import os
import shutil
import threading
import time

from ministack.core.arn import ArnParseError, parse_arn
from ministack.core.persistence import PERSIST_STATE, STATE_DIR, load_state
from ministack.core.responses import (
    AccountRegionScopedDict,
    error_response_json,
    get_account_id,
    get_region,
    json_response,
)

logger = logging.getLogger("s3vectors")

_VALID_DATA_TYPES = ("float32",)
_VALID_DISTANCE_METRICS = ("euclidean", "cosine")

# ── In-memory state ────────────────────────────────────────

_vector_buckets = AccountRegionScopedDict()   # bucket_name -> bucket dict
_bucket_policies = AccountRegionScopedDict()  # bucket_arn -> policy JSON string
_indexes = AccountRegionScopedDict()          # "bucket_arn\x00index_name" -> index dict
# Vectors, metadata and the full-text index of every index live in one Zvec
# collection under ZVEC_DIR; this module keeps only the open handles, least recently used first.
# An open full-text index holds about 55 MB, so the oldest is closed past the limit and reopened on use.
ZVEC_DIR = os.path.join(STATE_DIR, "s3vectors-zvec")
_MAX_OPEN_COLLECTIONS = 8
_collections = {}                             # index_arn -> open zvec.Collection
_collections_lock = threading.RLock()


# ── Persistence ────────────────────────────────────────────

def get_state():
    with _collections_lock:
        for collection in _collections.values():
            collection.flush()
    return {
        "vector_buckets": copy.deepcopy(_vector_buckets),
        "bucket_policies": copy.deepcopy(_bucket_policies),
        "indexes": copy.deepcopy(_indexes),
    }


def load_persisted_state(data):
    _vector_buckets.update(data.get("vector_buckets", {}))
    _bucket_policies.update(data.get("bucket_policies", {}))
    _indexes.update(data.get("indexes", {}))


def reset():
    _vector_buckets.clear()
    _bucket_policies.clear()
    _indexes.clear()
    with _collections_lock:
        for collection in _collections.values():
            collection.close()
        _collections.clear()
    shutil.rmtree(ZVEC_DIR, ignore_errors=True)


_saved = load_state("s3vectors") if PERSIST_STATE else None
if _saved:
    load_persisted_state(_saved)
else:
    # Collections without the index definitions that describe them are stale.
    shutil.rmtree(ZVEC_DIR, ignore_errors=True)


# ── ARN / identity helpers ─────────────────────────────────

def _bucket_arn(name):
    return f"arn:aws:s3vectors:{get_region()}:{get_account_id()}:bucket/{name}"


def _index_arn(bucket_arn, index_name):
    return f"{bucket_arn}/index/{index_name}"


def _bucket_name_from_arn(bucket_arn):
    try:
        spec = parse_arn(bucket_arn)
    except ArnParseError:
        return None
    if (
        spec.partition != "aws"
        or spec.service != "s3vectors"
        or spec.region != get_region()
        or spec.account_id != get_account_id()
    ):
        return None
    prefix = "bucket/"
    if not spec.resource.startswith(prefix):
        return None
    name = spec.resource[len(prefix):]
    if not name or "/" in name:
        return None
    return name


def _canonical_bucket_arn(bucket_ref):
    if not isinstance(bucket_ref, str) or not bucket_ref:
        return None
    if not bucket_ref.startswith("arn:"):
        return _bucket_arn(bucket_ref)
    name = _bucket_name_from_arn(bucket_ref)
    return _bucket_arn(name) if name else None


def _bucket_ref_from_data(data):
    return data.get("vectorBucketArn") or data.get("vectorBucketName") or ""


def _find_bucket_by_arn(arn):
    arn = _canonical_bucket_arn(arn)
    if not arn:
        return None
    for b in _vector_buckets.values():
        if b["vectorBucketArn"] == arn:
            return b
    return None


def _existing_bucket_arn(bucket_ref):
    arn = _canonical_bucket_arn(bucket_ref)
    if not arn or not _find_bucket_by_arn(arn):
        return None
    return arn


def _bucket_not_found(ref):
    return error_response_json("NotFoundException", f"The vector bucket {ref} does not exist", 404)


def _index_not_found(ref):
    return error_response_json("NotFoundException", f"The vector index {ref} does not exist", 404)


def _index_key(bucket_arn, index_name):
    return f"{bucket_arn}\x00{index_name}"


def _resolve_index_identity(data):
    """Resolve ``(bucket_arn, index_name)`` from either an ``indexArn`` OR a
    ``vectorBucketName``/``vectorBucketArn`` + ``indexName`` pair — the same
    two calling conventions every data-plane and index-scoped control-plane
    operation accepts. Returns ``(None, None)`` when nothing usable was
    supplied; does NOT verify the index actually exists (see ``_find_index``).
    """
    index_arn = data.get("indexArn")
    if index_arn:
        try:
            spec = parse_arn(index_arn)
        except ArnParseError:
            return None, None
        if (
            spec.partition != "aws"
            or spec.service != "s3vectors"
            or spec.region != get_region()
            or spec.account_id != get_account_id()
        ):
            return None, None
        parts = spec.resource.split("/")
        if len(parts) != 4 or parts[0] != "bucket" or parts[2] != "index":
            return None, None
        return _bucket_arn(parts[1]), parts[3]
    index_name = data.get("indexName")
    if not index_name:
        return None, None
    bucket_arn = _canonical_bucket_arn(_bucket_ref_from_data(data))
    return bucket_arn, index_name


def _find_index(bucket_arn, index_name):
    if not bucket_arn or not index_name:
        return None
    return _indexes.get(_index_key(bucket_arn, index_name))


# ── Vector bucket control plane ─────────────────────────────

def _create_vector_bucket(data):
    name = data.get("vectorBucketName", "")
    if not name:
        return error_response_json("ValidationException", "vectorBucketName is required", 400)
    if name in _vector_buckets:
        return error_response_json("ConflictException", f"Vector bucket {name} already exists", 409)
    arn = _bucket_arn(name)
    encryption = data.get("encryptionConfiguration") or {"sseType": "AES256"}
    _vector_buckets[name] = {
        "vectorBucketName": name,
        "vectorBucketArn": arn,
        "creationTime": int(time.time()),
        "encryptionConfiguration": encryption,
    }
    logger.info("S3Vectors: created vector bucket %s", name)
    return json_response({"vectorBucketArn": arn})


def _list_vector_buckets(data):
    prefix = data.get("prefix") or ""
    buckets = [
        {"vectorBucketName": b["vectorBucketName"], "vectorBucketArn": b["vectorBucketArn"],
         "creationTime": b["creationTime"]}
        for b in _vector_buckets.values()
        if b["vectorBucketName"].startswith(prefix)
    ]
    return json_response({"vectorBuckets": buckets})


def _get_vector_bucket(data):
    ref = _bucket_ref_from_data(data)
    bucket = _find_bucket_by_arn(ref) if ref else None
    if not bucket:
        return _bucket_not_found(ref or "<unspecified>")
    return json_response({"vectorBucket": bucket})


def _delete_vector_bucket(data):
    ref = _bucket_ref_from_data(data)
    arn = _canonical_bucket_arn(ref)
    if not arn:
        return _bucket_not_found(ref or "<unspecified>")
    name = None
    for n, b in _vector_buckets.items():
        if b["vectorBucketArn"] == arn:
            name = n
            break
    if not name:
        return _bucket_not_found(ref)
    for key in list(_indexes.keys()):
        if not key.startswith(arn + "\x00"):
            continue
        _drop_collection(_indexes[key]["indexArn"])
        del _indexes[key]
    _bucket_policies.pop(arn, None)
    del _vector_buckets[name]
    logger.info("S3Vectors: deleted vector bucket %s", name)
    return json_response({})


def _put_vector_bucket_default_index_mode(data):
    """Store the mode; only ENHANCED, because this emulator has no CLASSIC index to create."""
    ref = _bucket_ref_from_data(data)
    arn = _existing_bucket_arn(ref)
    if not arn:
        return _bucket_not_found(ref or "<unspecified>")
    mode = data.get("defaultIndexMode")
    if mode != "ENHANCED":
        return error_response_json("ValidationException", f"Unsupported defaultIndexMode: {mode!r}", 400)
    _find_bucket_by_arn(arn)["defaultIndexMode"] = mode
    return json_response({})


# ── Vector bucket policy ────────────────────────────────────

def _put_vector_bucket_policy(data):
    ref = _bucket_ref_from_data(data)
    arn = _existing_bucket_arn(ref)
    if not arn:
        return _bucket_not_found(ref or "<unspecified>")
    policy = data.get("policy")
    if not policy:
        return error_response_json("ValidationException", "policy is required", 400)
    _bucket_policies[arn] = policy
    return json_response({})


def _get_vector_bucket_policy(data):
    ref = _bucket_ref_from_data(data)
    arn = _existing_bucket_arn(ref)
    if not arn:
        return _bucket_not_found(ref or "<unspecified>")
    policy = _bucket_policies.get(arn)
    if policy is None:
        return error_response_json("NotFoundException", "The vector bucket policy does not exist", 404)
    return json_response({"policy": policy})


def _delete_vector_bucket_policy(data):
    ref = _bucket_ref_from_data(data)
    arn = _existing_bucket_arn(ref)
    if not arn:
        return _bucket_not_found(ref or "<unspecified>")
    _bucket_policies.pop(arn, None)
    return json_response({})


# ── Vector index control plane ──────────────────────────────

def _create_index(data):
    index_name = data.get("indexName", "")
    if not index_name:
        return error_response_json("ValidationException", "indexName is required", 400)
    bucket_ref = _bucket_ref_from_data(data)
    bucket_arn = _existing_bucket_arn(bucket_ref)
    if not bucket_arn:
        return _bucket_not_found(bucket_ref or "<unspecified>")

    data_type = data.get("dataType", "")
    if data_type not in _VALID_DATA_TYPES:
        return error_response_json("ValidationException", f"Invalid dataType: {data_type!r}", 400)
    dimension = data.get("dimension")
    if not isinstance(dimension, int) or isinstance(dimension, bool) or not (1 <= dimension <= 4096):
        return error_response_json("ValidationException", "dimension must be an integer between 1 and 4096", 400)
    distance_metric = data.get("distanceMetric", "")
    if distance_metric not in _VALID_DISTANCE_METRICS:
        return error_response_json("ValidationException", f"Invalid distanceMetric: {distance_metric!r}", 400)

    metadata_configuration, error = _normalize_metadata_configuration(data.get("metadataConfiguration"))
    if error:
        return error_response_json("ValidationException", error, 400)

    key = _index_key(bucket_arn, index_name)
    if key in _indexes:
        return error_response_json("ConflictException", f"Vector index {index_name} already exists", 409)

    bucket_name = _bucket_name_from_arn(bucket_arn) or bucket_arn.rsplit("/", 1)[-1]
    arn = _index_arn(bucket_arn, index_name)
    _indexes[key] = {
        "vectorBucketName": bucket_name,
        "indexName": index_name,
        "indexArn": arn,
        "creationTime": int(time.time()),
        "dataType": data_type,
        "dimension": dimension,
        "distanceMetric": distance_metric,
        "metadataConfiguration": metadata_configuration,
        "encryptionConfiguration": data.get("encryptionConfiguration"),
        "indexMode": "ENHANCED",
    }
    logger.info("S3Vectors: created index %s/%s", bucket_name, index_name)
    return json_response({"indexArn": arn})


def _get_index(data):
    bucket_arn, index_name = _resolve_index_identity(data)
    index = _find_index(bucket_arn, index_name)
    if not index:
        return _index_not_found(data.get("indexArn") or index_name or "<unspecified>")
    return json_response({"index": index})


def _delete_index(data):
    bucket_arn, index_name = _resolve_index_identity(data)
    key = _index_key(bucket_arn, index_name) if bucket_arn and index_name else None
    if not key or key not in _indexes:
        return _index_not_found(data.get("indexArn") or index_name or "<unspecified>")
    index_arn = _indexes[key]["indexArn"]
    _drop_collection(index_arn)
    del _indexes[key]
    logger.info("S3Vectors: deleted index %s", index_arn)
    return json_response({})


def _list_indexes(data):
    bucket_ref = _bucket_ref_from_data(data)
    bucket_arn = _existing_bucket_arn(bucket_ref)
    if not bucket_arn:
        return _bucket_not_found(bucket_ref or "<unspecified>")
    prefix = data.get("prefix") or ""
    result = [
        {"vectorBucketName": idx["vectorBucketName"], "indexName": idx["indexName"],
         "indexArn": idx["indexArn"], "creationTime": idx["creationTime"]}
        for key, idx in _indexes.items()
        if key.startswith(bucket_arn + "\x00") and idx["indexName"].startswith(prefix)
    ]
    return json_response({"indexes": result})


# ── Metadata configuration (non-filterable keys, text search) ───────────────

_RRF_K = 60
_MAX_METADATA_KEYS = 10
_LANGUAGES = ("en", "fr", "es", "pt", "it", "de", "nl", "zh", "ja", "ko")
# Zvec's tokenizers stand in for AWS's per-language analyzers; every Latin-script
# language uses the standard tokenizer. Ranking parity with AWS is not a goal.
_TOKENIZERS = {"zh": "jieba", "ja": "ngram", "ko": "ngram"}


def _is_metadata_key(value):
    return isinstance(value, str) and 1 <= len(value) <= 63


def _normalize_metadata_configuration(raw):
    """Validate a ``MetadataConfiguration`` and return ``(normalized, error)``.

    ``normalized`` is None when the caller sent none, otherwise it keeps only the
    two documented members; each text search configuration gains
    ``status: ACTIVE`` (the emulated index is built synchronously).
    """
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, "metadataConfiguration must be an object"
    out = {}
    non_filterable = raw.get("nonFilterableMetadataKeys")
    if non_filterable is not None:
        if (not isinstance(non_filterable, list) or len(non_filterable) > _MAX_METADATA_KEYS
                or not all(_is_metadata_key(k) for k in non_filterable)):
            return None, (f"nonFilterableMetadataKeys must be a list of at most {_MAX_METADATA_KEYS} "
                          "metadata keys of 1 to 63 characters")
        out["nonFilterableMetadataKeys"] = list(non_filterable)
    configurations = raw.get("textSearchConfigurations")
    if configurations is not None:
        if not isinstance(configurations, list) or len(configurations) > _MAX_METADATA_KEYS:
            return None, f"textSearchConfigurations must be a list of at most {_MAX_METADATA_KEYS} configurations"
        normalized, seen = [], set()
        for configuration in configurations:
            key = configuration.get("metadataKey") if isinstance(configuration, dict) else None
            if not _is_metadata_key(key):
                return None, "textSearchConfigurations entries need a metadataKey of 1 to 63 characters"
            if key in seen:
                return None, f"textSearchConfigurations has more than one configuration for metadataKey {key!r}"
            seen.add(key)
            entry = {"metadataKey": key}
            language = configuration.get("language")
            if language is not None:
                if language not in _LANGUAGES:
                    return None, f"Invalid language {language!r}; valid values are {', '.join(_LANGUAGES)}"
                entry["language"] = language
            entry["status"] = "ACTIVE"
            normalized.append(entry)
        out["textSearchConfigurations"] = normalized
    return out, None


def _non_filterable_keys(index):
    return set((index.get("metadataConfiguration") or {}).get("nonFilterableMetadataKeys") or [])


def _text_configurations(index):
    return (index.get("metadataConfiguration") or {}).get("textSearchConfigurations") or []


def _fts_field(index, metadata_key):
    """The Zvec FTS field that indexes ``metadata_key``, or None when it is not searchable."""
    for position, configuration in enumerate(_text_configurations(index)):
        if configuration["metadataKey"] == metadata_key:
            return f"fts_{position}"
    return None


# ── Zvec collection per index ───────────────────────────────

def _collection_dir(index_arn):
    return os.path.join(ZVEC_DIR, hashlib.sha256(index_arn.encode()).hexdigest()[:32])


def _doc_id(vector_key):
    # Zvec rejects "/" and ":" in ids and caps their length; the key is a field.
    return "v-" + hashlib.sha256(vector_key.encode()).hexdigest()[:32]


def _collection_schema(index):
    import zvec

    fields = [
        zvec.FieldSchema("vector_key", zvec.DataType.STRING),
        zvec.FieldSchema("metadata_json", zvec.DataType.STRING),
    ]
    for position, configuration in enumerate(_text_configurations(index)):
        fields.append(zvec.FieldSchema(
            f"fts_{position}", zvec.DataType.STRING, nullable=True,
            index_param=zvec.FtsIndexParam(
                tokenizer_name=_TOKENIZERS.get(configuration.get("language"), "standard"),
                filters=["lowercase", "ascii_folding"],
            ),
        ))
    metric = zvec.MetricType.COSINE if index["distanceMetric"] == "cosine" else zvec.MetricType.L2
    return zvec.CollectionSchema(
        name="s3vectors",
        fields=fields,
        vectors=zvec.VectorSchema(
            "embedding", zvec.DataType.VECTOR_FP32, index["dimension"],
            index_param=zvec.FlatIndexParam(metric_type=metric),
        ),
    )


def _collection(index):
    """The open Zvec collection of ``index``, created (or reopened from disk) on first use."""
    import zvec

    index_arn = index["indexArn"]
    with _collections_lock:
        collection = _collections.pop(index_arn, None)
        if collection is None:
            path = _collection_dir(index_arn)
            if os.path.isdir(path):
                collection = zvec.open(path)
            else:
                os.makedirs(ZVEC_DIR, exist_ok=True)
                collection = zvec.create_and_open(path, _collection_schema(index))
        _collections[index_arn] = collection
        while len(_collections) > _MAX_OPEN_COLLECTIONS:
            _collections.pop(next(iter(_collections))).close()
        return collection


def _drop_collection(index_arn):
    with _collections_lock:
        collection = _collections.pop(index_arn, None)
        if collection is not None:
            collection.destroy()
        shutil.rmtree(_collection_dir(index_arn), ignore_errors=True)


def _doc_count(collection):
    return collection.stats.doc_count


def _text_fields(index, metadata):
    """The FTS field values of one vector: a string, or the strings of a list, per searchable key."""
    fields = {}
    for position, configuration in enumerate(_text_configurations(index)):
        value = metadata.get(configuration["metadataKey"])
        if isinstance(value, list):
            value = " ".join(item for item in value if isinstance(item, str))
        if isinstance(value, str) and value:
            fields[f"fts_{position}"] = value
    return fields


def _stored_vectors(index, include_data):
    """Every stored vector of ``index`` as ``{key: {"vector": [...] | None, "metadata": {...}}}``."""
    collection = _collection(index)
    rows = {}
    if _doc_count(collection) == 0:
        return rows
    with collection.iter_docs(output_fields=["vector_key", "metadata_json"], include_vector=include_data) as docs:
        for doc in docs:
            rows[doc.field("vector_key")] = {
                "vector": list(doc.vectors["embedding"]) if include_data else None,
                "metadata": json.loads(doc.field("metadata_json")),
            }
    return rows


# ── Data plane helpers (ported from tests/e2e/mocks/s3vectors/server.py) ───

def _extract_floats(raw):
    """Normalize a ``VectorData`` union (``{"float32": [...]}}``) or a bare
    list to plain ``list[float]``. Real S3 Vectors wraps both stored vectors
    (``data``) and the query vector (``queryVector``) in this typed envelope;
    a bare list is also accepted for looser callers."""
    if isinstance(raw, dict):
        return list(raw.get("float32", raw.get("Float32", [])))
    if isinstance(raw, list):
        return list(raw)
    return []


def _filter_keys(flt):
    """Every metadata key a ``filter`` document names."""
    keys = set()
    if isinstance(flt, dict):
        for name, value in flt.items():
            if name in ("$and", "$or"):
                for sub in value if isinstance(value, list) else []:
                    keys |= _filter_keys(sub)
            else:
                keys.add(name)
    return keys


def _metadata_matches(metadata, flt):
    """Evaluate an S3 Vectors metadata filter against one vector's metadata.

    Supports ``$eq``/``$ne``/``$in``/``$nin`` predicates and ``$and``/``$or``
    combinators (plus the ``{"field": value}`` shorthand for ``$eq``). An
    empty/None filter matches everything; an unrecognised operator fails
    closed (non-matching) rather than silently returning the whole index.
    """
    if not flt:
        return True
    if "$and" in flt:
        return all(_metadata_matches(metadata, sub) for sub in flt["$and"])
    if "$or" in flt:
        return any(_metadata_matches(metadata, sub) for sub in flt["$or"])
    for field_name, predicate in flt.items():
        if not isinstance(predicate, dict):
            if metadata.get(field_name) != predicate:
                return False
            continue
        for op, expected in predicate.items():
            actual = metadata.get(field_name)
            if op == "$eq":
                if actual != expected:
                    return False
            elif op == "$ne":
                if actual == expected:
                    return False
            elif op == "$in":
                if actual not in expected:
                    return False
            elif op == "$nin":
                if actual in expected:
                    return False
            else:
                return False
    return True


# ── Data plane operations ───────────────────────────────────

def _put_vectors(data):
    bucket_arn, index_name = _resolve_index_identity(data)
    index = _find_index(bucket_arn, index_name)
    if not index:
        return _index_not_found(data.get("indexArn") or index_name or "<unspecified>")
    vectors = data.get("vectors") or []
    if not vectors:
        return error_response_json("ValidationException", "vectors is required", 400)
    dimension = index["dimension"]
    entries = {}
    for v in vectors:
        key = v.get("key", "")
        if not key:
            return error_response_json("ValidationException", "vector key is required", 400)
        floats = _extract_floats(v.get("data"))
        if len(floats) != dimension:
            return error_response_json(
                "ValidationException",
                f"Vector {key!r} has dimension {len(floats)}, expected {dimension}",
                400,
            )
        metadata = v.get("metadata") or {}
        if not isinstance(metadata, dict):
            return error_response_json("ValidationException", f"Vector {key!r} metadata must be an object", 400)
        entries[key] = (floats, metadata)  # a key repeated in one request keeps its last entry
    import zvec

    docs = [
        zvec.Doc(
            id=_doc_id(key),
            fields={"vector_key": key, "metadata_json": json.dumps(metadata), **_text_fields(index, metadata)},
            vectors={"embedding": floats},
        )
        for key, (floats, metadata) in entries.items()
    ]
    collection = _collection(index)
    failures = [status.message() for status in collection.upsert(docs) if not status.ok()]
    if failures:
        return error_response_json("InternalServerException", f"Vector write failed: {failures[:3]}", 500)
    collection.flush()
    logger.info("S3Vectors: put %d vector(s) into %s", len(entries), index["indexArn"])
    return json_response({})


def _get_vectors(data):
    bucket_arn, index_name = _resolve_index_identity(data)
    index = _find_index(bucket_arn, index_name)
    if not index:
        return _index_not_found(data.get("indexArn") or index_name or "<unspecified>")
    keys = data.get("keys") or []
    return_data = bool(data.get("returnData"))
    return_metadata = bool(data.get("returnMetadata"))
    found = _collection(index).fetch(
        [_doc_id(key) for key in keys], output_fields=["vector_key", "metadata_json"], include_vector=return_data)
    results = []
    for key in keys:
        doc = found.get(_doc_id(key))
        if doc is None:
            continue
        out = {"key": key}
        if return_data:
            out["data"] = {"float32": list(doc.vectors["embedding"])}
        if return_metadata:
            out["metadata"] = json.loads(doc.field("metadata_json"))
        results.append(out)
    return json_response({"vectors": results})


def _delete_vectors(data):
    bucket_arn, index_name = _resolve_index_identity(data)
    index = _find_index(bucket_arn, index_name)
    if not index:
        return _index_not_found(data.get("indexArn") or index_name or "<unspecified>")
    keys = data.get("keys") or []
    if keys:
        collection = _collection(index)
        collection.delete([_doc_id(key) for key in keys])  # a key that is not stored is not an error
        collection.flush()
    return json_response({})


def _list_vectors(data):
    bucket_arn, index_name = _resolve_index_identity(data)
    index = _find_index(bucket_arn, index_name)
    if not index:
        return _index_not_found(data.get("indexArn") or index_name or "<unspecified>")
    return_data = bool(data.get("returnData"))
    return_metadata = bool(data.get("returnMetadata"))
    results = []
    for key, entry in sorted(_stored_vectors(index, return_data).items()):
        out = {"key": key}
        if return_data:
            out["data"] = {"float32": entry["vector"]}
        if return_metadata:
            out["metadata"] = entry["metadata"]
        results.append(out)
    return json_response({"vectors": results})


def _validation_error(message):
    return error_response_json("ValidationException", message, 400)


def _query_texts_error(index, query_texts):
    """Validate ``queryTexts``; return an error message or None."""
    if not isinstance(query_texts, list) or not 1 <= len(query_texts) <= _MAX_METADATA_KEYS:
        return f"queryTexts must contain between 1 and {_MAX_METADATA_KEYS} entries"
    seen = set()
    for entry in query_texts:
        text = entry.get("text") if isinstance(entry, dict) else None
        key = entry.get("metadataKey") if isinstance(entry, dict) else None
        if not isinstance(text, str) or not 1 <= len(text) <= 1024:
            return "queryTexts text must contain between 1 and 1024 characters"
        if not _is_metadata_key(key):
            return "queryTexts metadataKey is required"
        if key in seen:
            return f"queryTexts must target distinct metadata keys; {key!r} appears more than once"
        seen.add(key)
        if _fts_field(index, key) is None:
            return f"metadataKey {key!r} is not configured for text search on this index"
    return None


def _ranked_vectors(index, collection, query_vec, flt):
    """Every stored vector that passes ``flt``, nearest first, as ``[(key, distance, metadata)]``."""
    import zvec

    if _doc_count(collection) == 0:
        return []
    docs = collection.query(
        zvec.Query("embedding", vector=query_vec), topk=_doc_count(collection),
        output_fields=["vector_key", "metadata_json"])
    ranked = []
    for doc in docs:
        metadata = json.loads(doc.field("metadata_json"))
        if not _metadata_matches(metadata, flt):
            continue
        # Zvec reports L2 as a squared distance; S3 Vectors reports the Euclidean distance.
        distance = math.sqrt(max(doc.score, 0.0)) if index["distanceMetric"] == "euclidean" else doc.score
        ranked.append((doc.field("vector_key"), distance, metadata))
    return ranked


def _ranked_texts(index, collection, query_texts, flt):
    """Every stored vector that matches a query text and passes ``flt``, best BM25 first, as
    ``[(key, [(metadataKey, bm25)], metadata)]``; several keys rank by their summed BM25."""
    import zvec

    if _doc_count(collection) == 0:
        return []
    matched = {}
    for entry in query_texts:
        query = zvec.Query(
            _fts_field(index, entry["metadataKey"]), fts=zvec.Fts(match_string=entry["text"]),
            param=zvec.FtsQueryParam(default_operator="OR"))
        for doc in collection.query(query, topk=_doc_count(collection), output_fields=["vector_key", "metadata_json"]):
            metadata = json.loads(doc.field("metadata_json"))
            if not _metadata_matches(metadata, flt):
                continue
            row = matched.setdefault(doc.field("vector_key"), ([], metadata))
            row[0].append((entry["metadataKey"], doc.score))
    ranked = [(key, scores, metadata) for key, (scores, metadata) in matched.items()]
    ranked.sort(key=lambda row: (-sum(score for _, score in row[1]), row[0]))
    return ranked


def _query_vectors(data):
    bucket_arn, index_name = _resolve_index_identity(data)
    index = _find_index(bucket_arn, index_name)
    if not index:
        return _index_not_found(data.get("indexArn") or index_name or "<unspecified>")
    top_k = data.get("topK")
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k < 1:
        return _validation_error("topK must be a positive integer")
    query_mode = data.get("queryMode")
    if query_mode not in (None, "CLASSIC", "ENHANCED"):
        return _validation_error(f"Invalid queryMode: {query_mode!r}")
    if query_mode == "CLASSIC":
        return _validation_error("queryMode CLASSIC cannot be used on an ENHANCED index")
    query_vec = _extract_floats(data.get("queryVector")) if data.get("queryVector") is not None else None
    query_texts = data.get("queryTexts")
    if query_vec is None and query_texts is None:
        return _validation_error("A request must include queryVector, queryTexts, or both")
    if query_vec is not None and len(query_vec) != index["dimension"]:
        return _validation_error(f"queryVector has dimension {len(query_vec)}, expected {index['dimension']}")
    if query_texts is not None:
        error = _query_texts_error(index, query_texts)
        if error:
            return _validation_error(error)
    flt = data.get("filter") or {}
    excluded = sorted(_filter_keys(flt) & _non_filterable_keys(index))
    if excluded:
        return _validation_error(f"Filter cannot use non-filterable metadata keys: {', '.join(excluded)}")
    return_metadata = bool(data.get("returnMetadata"))
    return_distance = bool(data.get("returnDistance"))
    return_scores = bool(data.get("returnScores"))
    metric = index["distanceMetric"]
    collection = _collection(index)

    vector_ranking = _ranked_vectors(index, collection, query_vec, flt) if query_vec is not None else []
    text_ranking = _ranked_texts(index, collection, query_texts, flt) if query_texts is not None else []

    # Each result: (key, metadata, distance | None, bm25 scores | None, fused | None)
    if query_vec is not None and query_texts is not None:
        vector_rank = {key: rank for rank, (key, _, _) in enumerate(vector_ranking[:top_k], 1)}
        text_rank = {key: rank for rank, (key, _, _) in enumerate(text_ranking[:top_k], 1)}
        distances = {key: (distance, metadata) for key, distance, metadata in vector_ranking[:top_k]}
        texts = {key: (scores, metadata) for key, scores, metadata in text_ranking[:top_k]}
        fused = {
            key: sum(1.0 / (_RRF_K + ranks[key]) for ranks in (vector_rank, text_rank) if key in ranks)
            for key in {**vector_rank, **text_rank}
        }
        results = []
        for key in sorted(fused, key=lambda key: (-fused[key], key))[:top_k]:
            distance, metadata = distances.get(key, (None, None))
            bm25, text_metadata = texts.get(key, (None, None))
            results.append((key, metadata if distance is not None else text_metadata, distance, bm25, fused[key]))
    elif query_vec is not None:
        results = [(key, metadata, distance, None, None) for key, distance, metadata in vector_ranking[:top_k]]
    else:
        results = [(key, metadata, None, scores, None) for key, scores, metadata in text_ranking[:top_k]]

    out_vectors = []
    for key, metadata, distance, bm25, fused_score in results:
        out = {"key": key}
        if return_distance and distance is not None:
            out["distance"] = distance
        if return_metadata:
            out["metadata"] = metadata
        if return_scores and (bm25 is not None or fused_score is not None):
            scores = {}
            if fused_score is not None:
                scores["fused"] = fused_score
                if distance is not None:
                    scores["vectorDistance"] = distance
            if bm25 is not None:
                scores["bm25Scores"] = [{"metadataKey": k, "score": score} for k, score in bm25]
            out["scores"] = scores
        out_vectors.append(out)
    logger.info("S3Vectors: query on %s returning %d", index["indexArn"], len(out_vectors))
    return json_response({"vectors": out_vectors, "distanceMetric": metric})


# ── REST router ──────────────────────────────────────────────

_OPERATIONS = {
    "/CreateVectorBucket": _create_vector_bucket,
    "/GetVectorBucket": _get_vector_bucket,
    "/DeleteVectorBucket": _delete_vector_bucket,
    "/ListVectorBuckets": _list_vector_buckets,
    "/PutVectorBucketDefaultIndexMode": _put_vector_bucket_default_index_mode,
    "/PutVectorBucketPolicy": _put_vector_bucket_policy,
    "/GetVectorBucketPolicy": _get_vector_bucket_policy,
    "/DeleteVectorBucketPolicy": _delete_vector_bucket_policy,
    "/CreateIndex": _create_index,
    "/GetIndex": _get_index,
    "/DeleteIndex": _delete_index,
    "/ListIndexes": _list_indexes,
    "/PutVectors": _put_vectors,
    "/GetVectors": _get_vectors,
    "/DeleteVectors": _delete_vectors,
    "/ListVectors": _list_vectors,
    "/QueryVectors": _query_vectors,
}


async def handle_request(method, path, headers, body, query_params):
    if method != "POST":
        return error_response_json(
            "UnknownOperationException", f"Unknown S3Vectors operation: {method} {path}", 400
        )
    data = json.loads(body) if body else {}
    clean = path.rstrip("/")
    handler = _OPERATIONS.get(clean)
    if handler is None:
        return error_response_json(
            "UnknownOperationException", f"Unknown S3Vectors operation: {method} {path}", 400
        )
    return handler(data)
