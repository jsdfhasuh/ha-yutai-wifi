"""Minimal MiIO LAN wire helpers based on the pinned official implementation."""

import hashlib
import hmac
import json
import math
import re
import struct

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


MAGIC = 0x2131
HEADER_BYTES = 32
MAX_PACKET_BYTES = 4096
MAX_ITEMS = 64
MAX_MESSAGE_ID = 2**53 - 1
OFFICIAL_COMMIT = "75b3acb6325a3a8d295688b13904737d6738a6a5"


class WireError(ValueError):
    """Only fixed codes are exposed, never packet or secret values."""


def _uint(value, bits, *, nonzero=False):
    return type(value) is int and (1 if nonzero else 0) <= value < 2**bits


def _device_id(value):
    if not _uint(value, 64, nonzero=True):
        raise WireError("invalid_device_identifier")
    return value


def _message_id(value):
    return type(value) is int and 0 <= value <= MAX_MESSAGE_ID


def _cipher(token):
    if not isinstance(token, bytes) or len(token) != 16:
        raise WireError("invalid_token_length")
    key = hashlib.md5(token).digest()
    iv = hashlib.md5(key + token).digest()
    return Cipher(algorithms.AES(key), modes.CBC(iv))


def _valid_virtual_did(value):
    return (
        isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value) is not None and 0 < int(value) < 2**64
    )


def validate_outbound(message):
    if not isinstance(message, dict) or not _message_id(message.get("id")):
        raise WireError("invalid_outbound_message")
    if set(message) == {"id", "result"}:
        result = message["result"]
        if (
            isinstance(result, dict)
            and set(result) == {"code"}
            and type(result["code"]) is int
            and result["code"] == 0
        ):
            return
        raise WireError("only_success_ack_allowed")
    if set(message) - {"id", "method", "params"}:
        raise WireError("unexpected_outbound_fields")
    method = message.get("method")
    if method == "miIO.info":
        if "params" not in message or message["params"] == [] or message["params"] == {}:
            return
        raise WireError("invalid_info_parameters")
    if method not in ("miIO.sub", "miIO.unsub"):
        raise WireError("outbound_method_not_allowed")
    params = message.get("params")
    if (
        not isinstance(params, dict)
        or set(params) != {"version", "did", "update_ts", "sub_method"}
        or params["version"] != "2.0"
        or params["sub_method"] != "."
        or not _valid_virtual_did(params["did"])
        or not _uint(params["update_ts"], 32)
    ):
        raise WireError("invalid_subscription_parameters")


def encode_message(message, token, did, timestamp):
    """Encode only identity/subscription RPCs or a fixed success notification ACK."""
    _device_id(did)
    if not _uint(timestamp, 32):
        raise WireError("invalid_device_timestamp")
    validate_outbound(message)
    cipher = _cipher(token)
    try:
        clear = json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise WireError("outbound_json_invalid") from None
    if len(clear) > MAX_PACKET_BYTES - HEADER_BYTES - 16:
        raise WireError("outbound_size_limit")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(clear) + padder.finalize()
    encryptor = cipher.encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    header = struct.pack(">HHQI16s", MAGIC, HEADER_BYTES + len(encrypted), did, timestamp, token)
    checksum = hashlib.md5(header + encrypted).digest()
    return header[:16] + checksum + encrypted


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise WireError("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(_value):
    raise WireError("nonfinite_json_number")


def _validate_tree(value, depth=0):
    if depth > 32:
        raise WireError("json_depth_limit")
    if isinstance(value, float) and not math.isfinite(value):
        raise WireError("nonfinite_json_number")
    if isinstance(value, dict):
        for item in value.values():
            _validate_tree(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_tree(item, depth + 1)


def decode_message(packet, token, expected_did):
    """Authenticate/decrypt one datagram; returned JSON must stay in memory."""
    _device_id(expected_did)
    cipher = _cipher(token)
    if (
        not isinstance(packet, bytes)
        or not 48 <= len(packet) <= MAX_PACKET_BYTES
        or (len(packet) - HEADER_BYTES) % 16
    ):
        raise WireError("invalid_encrypted_packet_length")
    magic, declared, did, _timestamp, checksum = struct.unpack(">HHQI16s", packet[:HEADER_BYTES])
    if magic != MAGIC or declared != len(packet):
        raise WireError("invalid_packet_header")
    if did != expected_did:
        raise WireError("unexpected_device_identifier")
    calculated = hashlib.md5(packet[:16] + token + packet[HEADER_BYTES:]).digest()
    if not hmac.compare_digest(checksum, calculated):
        raise WireError("checksum_mismatch")
    try:
        decryptor = cipher.decryptor()
        padded = decryptor.update(packet[HEADER_BYTES:]) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        plaintext = (unpadder.update(padded) + unpadder.finalize()).rstrip(b"\x00")
    except (ValueError, TypeError):
        raise WireError("decryption_or_padding_failed") from None
    try:
        message = json.loads(
            plaintext.decode("utf-8"), object_pairs_hook=_object_pairs, parse_constant=_reject_constant
        )
        if not isinstance(message, dict):
            raise WireError("json_not_object")
        _validate_tree(message)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise WireError("decrypted_json_invalid") from None
    return message


def build_mdid_probe(virtual_did):
    _device_id(virtual_did)
    return b"\x21\x31\x00\x20" + b"\xff" * 12 + b"MDID" + struct.pack(">Q", virtual_did) + bytes(4)


def parse_probe(packet, expected_did):
    """Return internal allowlisted probe fields, never the unknown handshake tail."""
    _device_id(expected_did)
    if not isinstance(packet, bytes) or len(packet) != HEADER_BYTES or packet[:4] != b"\x21\x31\x00\x20":
        raise WireError("invalid_probe_header")
    did, timestamp = struct.unpack(">QI", packet[4:16])
    if did != expected_did:
        raise WireError("unexpected_device_identifier")
    markers = packet[16:20] == b"MSUB" and packet[24:27] == b"PUB"
    result = {
        "timestamp": timestamp,
        "subscription_markers": markers,
        "wildcard_support": markers and packet[28] == 0xFE,
        "capability_response_authenticated": False,
    }
    if markers:
        result["sub_ts"] = struct.unpack(">I", packet[20:24])[0]
        result["sub_type"] = packet[27]
    return result


def _matches_did(value, expected):
    if type(value) is int:
        return value == expected
    return isinstance(value, str) and value == str(expected)


def _target_param(item, expected):
    return isinstance(item, dict) and ("did" not in item or _matches_did(item["did"], expected))


def _number(value):
    return (
        type(value) is bool
        or (type(value) is int and abs(value) <= 10**18)
        or (type(value) is float and math.isfinite(value) and abs(value) <= 10**18)
    )


def _instance_id(value):
    return type(value) is int and 1 <= value <= 65535


def _property(item, expected_did):
    if (
        not _target_param(item, expected_did)
        or not _instance_id(item.get("siid"))
        or not _instance_id(item.get("piid"))
        or not _number(item.get("value"))
    ):
        return None
    clean = {"siid": item["siid"], "piid": item["piid"], "value": item["value"]}
    if "code" in item:
        if type(item["code"]) is not int or not -(2**31) <= item["code"] < 2**31:
            return None
        clean["code"] = item["code"]
    return clean


def sanitize_notification(message, expected_did):
    """Sanitize only messages decoded against the authenticated expected envelope DID."""
    _device_id(expected_did)
    if (
        not isinstance(message, dict)
        or not _message_id(message.get("id"))
        or "result" in message
        or "error" in message
    ):
        return None
    method, params = message.get("method"), message.get("params")
    if method == "properties_changed" and isinstance(params, list):
        properties = []
        filtered = 0
        for item in params[:MAX_ITEMS]:
            cleaned = _property(item, expected_did)
            if cleaned is None:
                filtered += 1
            else:
                properties.append(cleaned)
        return {
            "id": message["id"],
            "method": method,
            "properties": properties,
            "filtered_items": filtered,
            "truncated_items": max(0, len(params) - MAX_ITEMS),
        }
    if method == "event_occured" and isinstance(params, dict):
        if (
            not _target_param(params, expected_did)
            or not _instance_id(params.get("siid"))
            or not _instance_id(params.get("eiid"))
        ):
            return None
        arguments = params.get("arguments", [])
        if not isinstance(arguments, list):
            return None
        clean_arguments = []
        filtered = 0
        for item in arguments[:MAX_ITEMS]:
            if (
                not isinstance(item, dict)
                or not _instance_id(item.get("piid"))
                or not _number(item.get("value"))
            ):
                filtered += 1
                continue
            clean_arguments.append({"piid": item["piid"], "value": item["value"]})
        return {
            "id": message["id"],
            "method": method,
            "event": {"siid": params["siid"], "eiid": params["eiid"], "arguments": clean_arguments},
            "filtered_items": filtered,
            "truncated_items": max(0, len(arguments) - MAX_ITEMS),
        }
    return None
