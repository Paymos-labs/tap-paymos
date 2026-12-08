"""Paymos SDK HMAC-SHA256 request signing conformance tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import requests

from tap_paymos.auth import (
    PaymosHmacAuthenticator,
    authorization_header,
    build_query,
    encode_path_segment,
    sha256_hex,
    sign,
    sign_headers,
    string_to_sign,
)

# Canonical Paymos SDK conformance vectors from plugins/sdk-conformance/contract.json.
# Embedded directly so this repository is 100% self-contained in standalone CI.
POST_SIGNING_VECTOR = {
    "api_key": "pk_test_key",
    "api_secret": "sk_test_secret",
    "timestamp": "1700000000",
    "method": "POST",
    "path": "/v1/invoices",
    "query": "",
    "body": '{"amount":"10.00"}',
    "body_sha256": "e9eb495accbce2a0e95bbe079b9f9e42ccae20371c1516e3ed3036d2a787cf53",
    "signature": "AS+pbf8GlSGee9Oh5XhpasBpXB488AGEoqjDMx+dwak=",
    "authorization": "HMAC-SHA256 pk_test_key:AS+pbf8GlSGee9Oh5XhpasBpXB488AGEoqjDMx+dwak=",
}

POST_EMPTY_BODY_VECTOR = {
    "api_key": "pk_test_key",
    "api_secret": "sk_test_secret",
    "timestamp": "1700000000",
    "method": "POST",
    "path": "/v1/invoices/inv_74BPZFhr9qy9Uz2fbRkdJX/cancel",
    "query": "",
    "body": "",
    "body_sha256": "",
    "signature": "3vOr/bIyVDPQWapX33E1H5tdzAseP+orHIX0q/HNuR8=",
    "authorization": "HMAC-SHA256 pk_test_key:3vOr/bIyVDPQWapX33E1H5tdzAseP+orHIX0q/HNuR8=",
}

GET_QUERY_SIGNING_VECTOR = {
    "api_key": "pk_test_key",
    "api_secret": "sk_test_secret",
    "timestamp": "1700000000",
    "method": "GET",
    "path": "/v1/invoices",
    "query": "?limit=50&project_id=prj%2Fa&status=paid&status=paid_over",
    "body": "",
    "signature": "O8M5GGSzzJAgj5w1jDViIWS4njJvohvnZi7+twuG+e0=",
}


def test_embedded_vectors_match_monorepo_contract_when_present() -> None:
    """When run inside the Paymos monorepo, verify zero drift against contract.json."""
    contract_path = Path(__file__).resolve().parents[2] / "sdk-conformance" / "contract.json"
    if not contract_path.is_file():
        pytest.skip("Standalone checkout without sibling sdk-conformance/contract.json")

    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    vectors = contract["vectors"]
    for key, expected in POST_SIGNING_VECTOR.items():
        assert vectors["post_signing"][key] == expected
    for key, expected in POST_EMPTY_BODY_VECTOR.items():
        assert vectors["post_empty_body_signing"][key] == expected
    for key, expected in GET_QUERY_SIGNING_VECTOR.items():
        assert vectors["get_query_signing"][key] == expected


def test_post_signing_conformance_vector() -> None:
    v = POST_SIGNING_VECTOR
    assert sha256_hex(v["body"]) == v["body_sha256"]
    assert sha256_hex(v["body"].encode("utf-8")) == v["body_sha256"]
    canonical = string_to_sign(v["timestamp"], v["method"], v["path"], v["query"], v["body"])
    assert sign(v["api_secret"], canonical) == v["signature"]
    assert (
        authorization_header(
            v["api_key"],
            v["api_secret"],
            v["timestamp"],
            v["method"],
            v["path"],
            v["query"],
            v["body"],
        )
        == v["authorization"]
    )


def test_post_empty_body_signing_conformance_vector() -> None:
    """Empty body MUST hash to empty string '', never sha256('') == e3b0c442..."""
    v = POST_EMPTY_BODY_VECTOR
    assert sha256_hex("") == ""
    assert sha256_hex(b"") == ""
    assert sha256_hex(None) == ""
    canonical = string_to_sign(v["timestamp"], v["method"], v["path"], v["query"], v["body"])
    assert canonical.endswith("\n")
    assert "e3b0c442" not in canonical
    assert sign(v["api_secret"], canonical) == v["signature"]
    assert (
        authorization_header(
            v["api_key"],
            v["api_secret"],
            v["timestamp"],
            v["method"],
            v["path"],
            v["query"],
            v["body"],
        )
        == v["authorization"]
    )


def test_get_query_signing_conformance_vector() -> None:
    v = GET_QUERY_SIGNING_VECTOR
    query = build_query({"status": ["paid_over", "paid"], "project_id": "prj/a", "limit": 50})
    assert query == v["query"]
    canonical = string_to_sign(v["timestamp"], v["method"], v["path"], query, v["body"])
    assert sign(v["api_secret"], canonical) == v["signature"]
    assert (
        authorization_header(
            v["api_key"],
            v["api_secret"],
            v["timestamp"],
            v["method"],
            v["path"],
            query,
            v["body"],
        )
        == f"HMAC-SHA256 {v['api_key']}:{v['signature']}"
    )


def test_build_query_canonicalization_and_validation() -> None:
    assert build_query({}) == ""
    assert build_query({"cursor": None, "limit": 20}) == "?limit=20"
    assert build_query({"q": "a b+c~d_e-f.g"}) == "?q=a%20b%2Bc~d_e-f.g"
    assert encode_path_segment("inv/1 2~3") == "inv%2F1%202~3"

    with pytest.raises(ValueError):
        build_query({"limit": True})
    with pytest.raises(ValueError):
        build_query({"limit": 1.5})
    with pytest.raises(ValueError):
        build_query({"status": []})
    with pytest.raises(ValueError):
        build_query({"project_id": ""})


def test_authenticator_signs_prepared_requests_matching_vectors() -> None:
    fixed_clock = lambda: 1700000000.9  # noqa: E731
    auth = PaymosHmacAuthenticator(
        api_key="pk_test_key",
        api_secret="sk_test_secret",
        clock=fixed_clock,
    )

    # 1. GET with sorted RFC 3986 query
    get_url = "https://api.paymos.io/v1/invoices" + build_query(
        {"status": ["paid_over", "paid"], "project_id": "prj/a", "limit": 50}
    )
    get_req = requests.Request("GET", get_url).prepare()
    signed_get = auth(get_req)
    assert signed_get.headers["X-Request-Timestamp"] == "1700000000"
    assert (
        signed_get.headers["Authorization"]
        == f"HMAC-SHA256 pk_test_key:{GET_QUERY_SIGNING_VECTOR['signature']}"
    )

    # 2. POST with JSON body bytes
    post_req = requests.Request(
        "POST",
        "https://api.paymos.io/v1/invoices",
        data=POST_SIGNING_VECTOR["body"].encode("utf-8"),
    ).prepare()
    signed_post = auth(post_req)
    assert signed_post.headers["X-Request-Timestamp"] == "1700000000"
    assert signed_post.headers["Authorization"] == POST_SIGNING_VECTOR["authorization"]

    # 3. POST with empty body
    empty_post_req = requests.Request(
        "POST",
        "https://api.paymos.io/v1/invoices/inv_74BPZFhr9qy9Uz2fbRkdJX/cancel",
    ).prepare()
    signed_empty = auth(empty_post_req)
    assert signed_empty.headers["X-Request-Timestamp"] == "1700000000"
    assert signed_empty.headers["Authorization"] == POST_EMPTY_BODY_VECTOR["authorization"]

    # 4. Standalone sign_headers helper
    headers = sign_headers(
        "pk_test_key",
        "sk_test_secret",
        1700000000,
        "POST",
        "/v1/invoices",
        "",
        POST_SIGNING_VECTOR["body"],
    )
    assert headers == {
        "Authorization": POST_SIGNING_VECTOR["authorization"],
        "X-Request-Timestamp": "1700000000",
    }
