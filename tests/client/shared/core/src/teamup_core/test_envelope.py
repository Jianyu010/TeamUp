"""Offline wire-contract checks for provider operations."""

import base64
import json
import random
import sys
from uuid import UUID

import pytest
from teamup_core import envelope

OP_ID = "6db71815-3e01-4442-b746-dc28dcd0b9d5"
PREV = "cf350bfc-81ea-47cb-b836-82d020413cc4"
SHARE = {
    "create_share": {"token_hash": "ab" * 32, "restricted_account": "team:app"},
    "redeem_share": {
        "share_id": PREV,
        "redeemer_account": "team:app",
        "redeemer_member_key": "another-session",
    },
    "revoke_share": {"share_id": PREV},
}
KINDS = {
    "create_room",
    "join_room",
    "leave_room",
    "remove_member",
    "publish_board",
    "acknowledge_board",
    "send_message",
    "create_task",
    "join_task",
    "record_task_progress",
    "finish_task",
    "handoff_leadership",
    "confirm_room_leadership",
    "invite",
    "accept_invitation",
    "revoke_invitation",
    *SHARE,
}


def operation(**overrides):
    return {
        "op_id": OP_ID,
        "member_key": "session",
        "kind": "send_message",
        "args": {},
        "prev": None,
        **overrides,
    }


def wire(raw):
    return "teamup-op v1 " + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def unchecked(op):
    return wire(
        json.dumps(
            op, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    )


def rejected(op):
    with pytest.raises(envelope.EnvelopeError, match="^invalid_request$"):
        envelope.encode(op)
    assert envelope.decode(unchecked(op)) is None


def test_round_trip_properties():
    assert len(KINDS) == 19 and envelope.KINDS == KINDS
    rng = random.Random(500)
    for kind in sorted(KINDS):
        for index in range(30):
            text = "".join(rng.choices('abc \n\0\\"中文é🚲', k=rng.randrange(80)))
            args = SHARE.get(
                kind, {"text": text, "nested": [None, True, {"n": 2**53 - index}]}
            )
            op = operation(
                op_id=str(UUID(int=rng.getrandbits(128))),
                kind=kind,
                args=args,
                prev=PREV if index % 2 else None,
            )
            row = envelope.encode(op)
            assert row == unchecked(op)
            assert envelope.decode(row) == op
            assert envelope.encode(envelope.decode(row)) == row


def test_payload_compares_intent_within_one_scope():
    op = operation(args={"z": [2, 1], "a": {"b": "房间", "a": -(2**53)}})
    payload = envelope.canonical_payload(op)
    assert (
        payload
        == '["send_message",{"a":{"a":-9007199254740992,"b":"房间"},"z":[2,1]},null]'.encode()
    )
    other = operation(
        member_key="other",
        op_id=PREV,
        args={"a": {"a": -(2**53), "b": "房间"}, "z": [2, 1]},
    )
    assert envelope.canonical_payload(other) == payload
    for change in ({"kind": "join_task"}, {"prev": PREV}, {"args": {"z": [1, 2]}}):
        assert envelope.canonical_payload({**op, **change}) != payload


def test_garbage_never_becomes_an_operation():
    rng = random.Random(501)
    for _ in range(1000):
        junk = rng.randbytes(rng.randrange(512))
        assert envelope.decode(wire(junk)) is None
        assert envelope.decode("teamup-op v1 " + junk.decode("latin1")) is None
    for raw in (b"null", b"[]", b"{}", b"\xff", b"[" * 3000 + b"]" * 3000):
        assert envelope.decode(wire(raw)) is None


def test_one_wire_spelling():
    op = operation(args={"text": "雪"})
    row = envelope.encode(op)
    raw = json.dumps(
        op, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    for bad in (
        "",
        "plain chat",
        None,
        row.encode(),
        row + "=",
        row + "\n",
        " " + row,
        row.replace("v1 ", "v2 "),
        row.replace("v1 ", "v1  "),
        row[:-1],
        wire(b'{"args":{},' + raw[1:]),
        wire(raw + b" "),
        wire(json.dumps(op).encode()),
        wire(raw.replace("雪".encode(), b"\\u96ea")),
        wire(raw.replace("雪".encode(), b"\\ud800")),
    ):
        assert envelope.decode(bad) is None


def test_free_text_is_not_a_secret_field():
    # A retry key or ordinary message may happen to look like a share token.
    op = operation(args={"client_message_id": "a" * 43, "text": "b" * 43})
    assert envelope.decode(envelope.encode(op)) == op


def test_exact_fields_and_argument_types():
    for field in operation():
        op = operation()
        del op[field]
        rejected(op)
    for change in (
        {"account": "forged"},
        {"kind": "create_child_room"},
        {"kind": []},
        {"op_id": OP_ID.upper()},
        {"op_id": "z" * 36},
        {"prev": PREV.replace("-", "")},
        {"op_id": None},
        {"member_key": "  "},
        {"member_key": 1},
        {"args": []},
    ):
        rejected(operation(**change))
    for number in (1.0, float("inf"), float("nan"), -(2**53) - 1, 2**53 + 1):
        rejected(operation(args={"x": [number]}))
    for invalid in ({1: "value"}, {"x": ()}, {"x": b"bytes"}, {"x": "\ud800"}):
        with pytest.raises(envelope.EnvelopeError, match="invalid_request"):
            envelope.encode(operation(args=invalid))


@pytest.mark.parametrize(
    "key", ["token", "SECRET", "password", "credential", "share_token", "app_secret"]
)
def test_secret_fields_rejected_at_any_depth(key):
    rejected(operation(args={"a": [{"nested": {key: "synthetic"}}]}))
    rejected(
        operation(kind="create_share", args={"token_hash": "ab" * 32, key: "synthetic"})
    )


def test_exact_share_arguments():
    op = operation(kind="create_share", args={"token_hash": "ab" * 32})
    assert envelope.decode(envelope.encode(op)) == op
    for kind, args in SHARE.items():
        rejected(operation(kind=kind, args={**args, "extra": "untrusted"}))
        for field in args:
            if field != "restricted_account":
                rejected(
                    operation(
                        kind=kind, args={k: v for k, v in args.items() if k != field}
                    )
                )
            for invalid in (None, [], " "):
                rejected(operation(kind=kind, args={**args, field: invalid}))
    for invalid in ("a" * 43, "g" * 64, "AB" * 32):
        rejected(operation(kind="create_share", args={"token_hash": invalid}))
    rejected(operation(kind="revoke_share", args={"share_id": PREV.upper()}))


@pytest.mark.parametrize("size", [39_999, 40_000, 40_001])
def test_slack_text_boundary_including_prefix_and_base64(size):
    # With a 13-character prefix these three lengths are all attainable.
    empty = operation(args={"text": ""})
    raw = json.dumps(empty, sort_keys=True, separators=(",", ":")).encode()
    extra = (size - len("teamup-op v1 ")) * 3 // 4 - len(raw)
    op = operation(args={"text": "a" * extra})
    row = unchecked(op)
    assert len(row) == size
    if size > 40_000:
        with pytest.raises(envelope.EnvelopeError, match="^too_large$"):
            envelope.encode(op)
        assert envelope.decode(row) is None
    else:
        assert envelope.encode(op) == row
        assert envelope.decode(row) == op


def test_feishu_full_request_body_boundary():
    text = "a" * 40_000
    body = {
        "receive_id": "oc_" + "a" * 32,
        "msg_type": "text",
        "uuid": OP_ID,
        "content": json.dumps({"text": text}),
    }
    size = len(json.dumps(body, separators=(",", ":")).encode())
    assert 40_000 < size < 150_000
    envelope.check_size(text, feishu_request_bytes=size)
    for size in (149_999, 150_000):
        envelope.check_size(text, feishu_request_bytes=size)
    with pytest.raises(envelope.EnvelopeError, match="^too_large$"):
        envelope.check_size(text, feishu_request_bytes=150_001)


@pytest.mark.parametrize("limit", [None, 200])
@pytest.mark.parametrize("depth", [63, 64, 65])
def test_args_depth_is_independent_of_parser_headroom(depth, limit):
    nested = 0
    for level in range(depth - 1):
        nested = {"x": nested} if level % 2 else [nested]
    op = operation(args={"items": nested})
    row = unchecked(op)
    old = sys.getrecursionlimit()
    try:
        if limit:
            sys.setrecursionlimit(limit)
        decoded = envelope.decode(row)
        if depth > 64:
            with pytest.raises(envelope.EnvelopeError, match="invalid_request"):
                envelope.encode(op)
        else:
            assert envelope.encode(op) == row
    finally:
        sys.setrecursionlimit(old)
    assert decoded == (op if depth <= 64 else None)


def test_depth_scan_ignores_escaped_string_delimiters():
    text = chr(92) + '"' + "[" * 100 + "}" * 100 + chr(92)
    op = operation(args={text: text})
    assert envelope.decode(envelope.encode(op)) == op


def test_depth_rejected_before_recursive_parser(monkeypatch):
    def unexpected_parse(*args, **kwargs):
        pytest.fail("oversized nesting reached the parser")

    nested = b'{"args":' + b"[" * 65 + b"0" + b"]" * 65 + b"}"
    with monkeypatch.context() as patch:
        patch.setattr(json, "loads", unexpected_parse)
        assert envelope.decode(wire(nested)) is None
