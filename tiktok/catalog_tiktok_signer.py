"""Pure-Python TikTok web request signer (X-Dynosaur, X-Bogus, X-Gnarly).

Algorithm ported from sangzun-han/Tiktok-Api (MIT License, commit d438d72)
for read-only anonymous public relationship list queries.
"""

import base64
import hashlib
import os
import time

MASK32 = 0xFFFFFFFF

DYNOSAUR_PARAM = "X-Dynosaur"
MS_TOKEN_PARAM = "msToken"
BOGUS_PARAM = "X-Bogus"
GNARLY_PARAM = "X-Gnarly"

BOGUS_VALUE = "1"
ENVELOPE_TAG = 0x4B

ALPHABET = "u09tbS3UvgDEe6r-ZVMXzLpsAohTn7mdINQlW412GqBjfYiyk8JORCF5/xKHwacP"
STANDARD = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_B64_TRANS = str.maketrans(STANDARD, ALPHABET)

CHACHA_INIT = (1196819126, 600974999, 3863347763, 1451689750)

FNV_OFFSET = 2166136260
FNV_PRIME = 16777619

KEY_WORDS = 12

DEFAULT_SDK_VERSION = "5.3.2"
DEFAULT_SCM_VERSION = "2.0.0.561"

ENV_CODE = 65
UB_CODE = 8
VM_STATE_HASH = 0xC46CE353

CANVAS_HASH = "-1"
WEBGL_HASH = "0"
COMPONENT_VERSION = "0"
DEVICE_HASH = "0"

DEFAULT_PAGE = "www.tiktok.com/"
CALL_SEQUENCE_START = 1

# Field encoders: (xor_base, add_base, pre_xor, rotate, post_add).
ENCODER_A = (103, 1, None, 2, 1)
ENCODER_B = (102, 0, 165, 1, 0)

MUST_ESCAPE = {
    " ": "%20",
    '"': "%22",
    "<": "%3C",
    ">": "%3E",
    "`": "%60",
    "#": "%23",
    "&": "%26",
    "=": "%3D",
}


def escape_query_component(text):
    out = []
    for ch in text:
        escaped = MUST_ESCAPE.get(ch)
        if escaped is not None:
            out.append(escaped)
        elif " " < ch <= "~":
            out.append(ch)
        else:
            for byte in ch.encode("utf-8"):
                out.append(f"%{byte:02X}")
    return "".join(out)


def encode_query(pairs):
    return "&".join(
        f"{escape_query_component(str(k))}={escape_query_component(str(v))}"
        for k, v in pairs
    )


def hash_state(text):
    value = FNV_OFFSET
    for byte in text.encode("utf-8"):
        step = ((value ^ byte) * FNV_PRIME) & MASK32
        value = (step + ((step * 32) & MASK32)) & MASK32
    return value


def encode_field(text, config):
    xor_base, add_base, pre_xor, rotate, post_add = config
    chars = list(text)
    if len(chars) >= 256:
        raise ValueError("TIKTOK_SIGNER_FIELD_TOO_LONG")
    size = max(len(chars) + 2, 6)
    out = bytearray(size)

    for index, ch in enumerate(chars):
        value = (ord(ch) ^ (xor_base + index)) & MASK32
        value = (value + add_base + (170 & index)) % 256
        if pre_xor is not None:
            value ^= pre_xor
        value = ((value << rotate) | (value >> (8 - rotate))) & 0xFF
        out[index] = ((value ^ 187) + post_add) % 256

    for index in range(len(chars), size - 2):
        out[index] = (221 + index) & 0xFF
    out[size - 2] = 0
    out[size - 1] = len(chars) & 0xFF
    return bytes(out)


def _be(value, size):
    return (value & MASK32).to_bytes(size, "big")


def _le(value, size):
    return (value & MASK32).to_bytes(size, "little")


def pack_payload(fields, order=None, lead_count=False):
    keys = list(order) if order is not None else sorted(fields.keys())
    parts = []
    count = 0
    for key in keys:
        value = fields.get(key)
        if value is None:
            continue
        if not 0 <= key <= 255:
            raise ValueError("TIKTOK_SIGNER_FIELD_KEY_RANGE")
        length = len(value)
        if length > 0xFFFF:
            raise ValueError("TIKTOK_SIGNER_PAYLOAD_TOO_LARGE")
        parts.append(bytes((key, (length >> 8) & 0xFF, length & 0xFF)))
        parts.append(value)
        count += 1
    body = b"".join(parts)
    if lead_count:
        if count > 255:
            raise ValueError("TIKTOK_SIGNER_FIELD_COUNT_OVERFLOW")
        return bytes((count,)) + body
    return body


def mix_state(timestamp, nonce, env_code=ENV_CODE):
    ts = timestamp & MASK32
    n = nonce & MASK32
    folded = ((ts >> 16) ^ (n >> 16) ^ ts ^ n) & 0xFFFF
    return (folded | ((env_code & 0xFFFF) << 16)) & MASK32


def fold_checksum(values, mode):
    accumulator = MASK32
    for value in values:
        if isinstance(value, str):
            raw = value.encode("utf-8")[:4]
            number = 0 if (mode == 1 or not raw) else int.from_bytes(raw, "big")
        else:
            number = value & MASK32
        accumulator = (accumulator ^ number) & MASK32
    return accumulator


def _rotl32(value, bits):
    return ((value << bits) | (value >> (32 - bits))) & MASK32


def _quarter_round(state, a, b, c, d):
    state[a] = (state[a] + state[b]) & MASK32
    state[d] = _rotl32(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & MASK32
    state[b] = _rotl32(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b]) & MASK32
    state[d] = _rotl32(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & MASK32
    state[b] = _rotl32(state[b] ^ state[c], 7)


def _keystream(state, rounds):
    working = list(state)
    done = 0
    while done < rounds:
        _quarter_round(working, 0, 4, 8, 12)
        _quarter_round(working, 1, 5, 9, 13)
        _quarter_round(working, 2, 6, 10, 14)
        _quarter_round(working, 3, 7, 11, 15)
        done += 1
        if done >= rounds:
            break
        _quarter_round(working, 0, 5, 10, 15)
        _quarter_round(working, 1, 6, 11, 12)
        _quarter_round(working, 2, 7, 12, 13)
        _quarter_round(working, 3, 4, 13, 14)
        done += 1
    return [(working[i] + state[i]) & MASK32 for i in range(16)]


def _crypt(key, rounds, payload):
    state = list(CHACHA_INIT) + [word & MASK32 for word in key]
    length = len(payload)
    word_count = (length + 3) // 4
    padded = payload + b"\x00" * (word_count * 4 - length)
    words = [int.from_bytes(padded[i * 4 : i * 4 + 4], "little") for i in range(word_count)]

    offset = 0
    while offset + 16 < word_count:
        block = _keystream(state, rounds)
        state[12] = (state[12] + 1) & MASK32
        for i in range(16):
            words[offset + i] = (words[offset + i] ^ block[i]) & MASK32
        offset += 16
    block = _keystream(state, rounds)
    for i in range(word_count - offset):
        words[offset + i] = (words[offset + i] ^ block[i]) & MASK32

    out = b"".join(word.to_bytes(4, "little") for word in words)
    return out[:length]


def seal(payload, key):
    rounds = (sum(word & 0xF for word in key) & 0xF) + 5
    ciphertext = _crypt(key, rounds, payload)
    key_bytes = b"".join(_le(word, 4) for word in key)
    position = (sum(key_bytes) + sum(ciphertext)) % (len(ciphertext) + 1)
    spliced = ciphertext[:position] + key_bytes + ciphertext[position:]
    standard = base64.b64encode(bytes((ENVELOPE_TAG,)) + spliced).decode("ascii")
    return standard.translate(_B64_TRANS)


def _md5_hex(data):
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    return hashlib.md5(raw).hexdigest()


def _clock_nonce():
    return (int(time.time() * 1000) * 1000) & MASK32


def _random_key():
    raw = os.urandom(KEY_WORDS * 4)
    return [int.from_bytes(raw[i * 4 : i * 4 + 4], "little") for i in range(KEY_WORDS)]


def dynosaur_payload(
    query,
    user_agent,
    *,
    timestamp,
    nonce,
    sequence=CALL_SEQUENCE_START,
    sdk_version=DEFAULT_SDK_VERSION,
    scm_version=DEFAULT_SCM_VERSION,
    page=DEFAULT_PAGE,
    env_code=ENV_CODE,
    ub_code=UB_CODE,
):
    fields = {
        0x21: encode_field("1", ENCODER_B),
        0x22: encode_field("1", ENCODER_B),
        0x23: encode_field("0", ENCODER_A),
        0x24: encode_field(str(mix_state(timestamp, nonce, env_code)), ENCODER_A),
        0x25: encode_field(str(sequence), ENCODER_A),
        0x26: encode_field(str(env_code), ENCODER_A),
        0x27: encode_field(str(timestamp), ENCODER_A),
        0x28: encode_field(WEBGL_HASH, ENCODER_A),
        0x29: encode_field("0", ENCODER_A),
        0x2A: encode_field(sdk_version, ENCODER_A),
        0x2B: _be(hash_state(""), 4),
        0x2C: encode_field(CANVAS_HASH, ENCODER_A),
        0x2D: encode_field("0", ENCODER_A),
        0x2E: _be(hash_state(query), 4),
        0x2F: encode_field(str(sequence), ENCODER_A),
        0x30: _be(hash_state(user_agent), 4),
        0x31: encode_field(scm_version, ENCODER_A),
        0x32: encode_field(COMPONENT_VERSION, ENCODER_A),
        0x33: encode_field(DEVICE_HASH, ENCODER_A),
        0x34: encode_field(str(nonce), ENCODER_A),
        0x35: encode_field(page, ENCODER_A),
        0x36: encode_field(str(ub_code), ENCODER_A),
        0x37: encode_field("0", ENCODER_A),
        0x38: _be(VM_STATE_HASH, 4),
        0x20: encode_field("0", ENCODER_A),
    }

    checksum = 0
    for key in sorted(fields.keys()):
        checksum ^= fields[key][1]
    fields[0x20] = encode_field(str(checksum), ENCODER_B)

    return pack_payload(fields)


def gnarly_fields(
    signed_query,
    user_agent,
    *,
    body=b"",
    timestamp,
    nonce,
    nonce2,
    sequence=CALL_SEQUENCE_START,
    sdk_version=DEFAULT_SDK_VERSION,
    scm_version=DEFAULT_SCM_VERSION,
    env_code=ENV_CODE,
    ub_code=UB_CODE,
):
    query_md5 = _md5_hex(signed_query)
    body_md5 = _md5_hex(body)
    agent_md5 = _md5_hex(user_agent)
    mixed = mix_state(timestamp, nonce, env_code)

    covered = [
        0,
        env_code,
        ub_code,
        query_md5,
        body_md5,
        agent_md5,
        timestamp,
        0,
        nonce,
        sdk_version,
        scm_version,
        CALL_SEQUENCE_START,
        sequence,
        sequence,
        mixed,
        nonce2,
    ]
    first = fold_checksum(covered, 2)
    second = fold_checksum([*covered, first], 1)

    return {
        0x00: _be(second, 4),
        0x01: _be(env_code, 2),
        0x02: _be(ub_code, 2),
        0x03: query_md5.encode("ascii"),
        0x04: body_md5.encode("ascii"),
        0x05: agent_md5.encode("ascii"),
        0x06: _be(timestamp, 4),
        0x08: _be(nonce, 4),
        0x09: sdk_version.encode("ascii"),
        0x0A: scm_version.encode("ascii"),
        0x0B: _be(CALL_SEQUENCE_START, 2),
        0x0C: _be(sequence, 2),
        0x0D: _be(sequence, 2),
        0x0E: _be(mixed, 4),
        0x0F: _be(nonce2, 4),
        0x10: _be(first, 4),
    }


def gnarly_payload(signed_query, user_agent, *, order=None, **options):
    return pack_payload(gnarly_fields(signed_query, user_agent, **options), order, True)


def sign_request(
    pairs,
    *,
    user_agent,
    ms_token="",
    body=b"",
    timestamp=None,
    nonce=None,
    nonce2=None,
    sequence=CALL_SEQUENCE_START,
    sdk_version=DEFAULT_SDK_VERSION,
    scm_version=DEFAULT_SCM_VERSION,
    page=DEFAULT_PAGE,
    env_code=ENV_CODE,
    ub_code=UB_CODE,
    dynosaur_key=None,
    gnarly_key=None,
):
    timestamp = int(time.time()) if timestamp is None else int(timestamp)
    nonce = _clock_nonce() if nonce is None else int(nonce)
    nonce2 = ((~_clock_nonce()) & MASK32) if nonce2 is None else int(nonce2)

    query = encode_query(pairs)
    dynosaur = seal(
        dynosaur_payload(
            query,
            user_agent,
            timestamp=timestamp,
            nonce=nonce,
            sequence=sequence,
            sdk_version=sdk_version,
            scm_version=scm_version,
            page=page,
            env_code=env_code,
            ub_code=ub_code,
        ),
        _random_key() if dynosaur_key is None else dynosaur_key,
    )

    safe_dynosaur = escape_query_component(dynosaur)
    safe_ms_token = escape_query_component(str(ms_token))
    prefix = f"{query}&" if query else ""
    sealed_query = f"{prefix}{DYNOSAUR_PARAM}={safe_dynosaur}&{MS_TOKEN_PARAM}={safe_ms_token}"
    gnarly = seal(
        gnarly_payload(
            sealed_query,
            user_agent,
            body=body,
            timestamp=timestamp,
            nonce=nonce,
            nonce2=nonce2,
            sequence=sequence,
            sdk_version=sdk_version,
            scm_version=scm_version,
        ),
        _random_key() if gnarly_key is None else gnarly_key,
    )

    safe_gnarly = escape_query_component(gnarly)
    signed = f"{sealed_query}&{BOGUS_PARAM}={BOGUS_VALUE}&{GNARLY_PARAM}={safe_gnarly}"
    return {
        "query": signed,
        "parameters": {
            DYNOSAUR_PARAM: dynosaur,
            MS_TOKEN_PARAM: ms_token,
            BOGUS_PARAM: BOGUS_VALUE,
            GNARLY_PARAM: gnarly,
        },
    }
