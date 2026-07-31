"""Resumable upload: the integrity rules, and the ways an upload could lie."""

from __future__ import annotations

import hashlib

import pytest

from fieldsync.media import MediaStore, UploadError, chunk_count

DATA = bytes(range(256)) * 900  # 230,400 B — not a chunk multiple, on purpose


@pytest.fixture
def media(store, tmp_path) -> MediaStore:
    return MediaStore(store, tmp_path / "media")


def _begin(media: MediaStore, uid: str = "u1", *, chunk: int = 65_536, data: bytes = DATA):
    return media.begin(
        uid,
        "R1",
        "IMG_1",
        len(data),
        hashlib.sha256(data).hexdigest(),
        device_id="a",
        chunk_size=chunk,
    )


def _upload_all(media: MediaStore, uid: str, data: bytes, chunk: int) -> None:
    for i in range(chunk_count(len(data), chunk)):
        media.put_chunk(uid, i, data[i * chunk : (i + 1) * chunk])


def test_chunk_count_rounds_up() -> None:
    assert chunk_count(10, 4) == 3
    assert chunk_count(8, 4) == 2
    assert chunk_count(1, 4) == 1
    with pytest.raises(UploadError):
        chunk_count(0, 4)


def test_a_complete_upload_round_trips_byte_exactly(media) -> None:
    _begin(media)
    _upload_all(media, "u1", DATA, 65_536)
    st = media.finalise("u1")
    assert st.complete
    assert media.read("u1") == DATA


def test_bytes_received_accounts_for_the_short_final_chunk(media) -> None:
    """Counting `chunks * chunk_size` would show >100% and hit exactly 100% early.

    A UI reading that number would report the photo as uploaded before the last
    partial chunk arrived, which is the moment a user closes the app.
    """
    chunk = 65_536
    st = _begin(media)
    total = st.total_chunks
    last_index = total - 1
    media.put_chunk("u1", last_index, DATA[last_index * chunk :])
    st = media.state("u1")
    assert st.bytes_received == len(DATA) - last_index * chunk
    assert st.bytes_received < chunk  # the short chunk, not a full one


def test_missing_chunks_are_reported_and_finalise_refuses(media) -> None:
    st = _begin(media)
    for i in range(st.total_chunks - 1):
        media.put_chunk("u1", i, DATA[i * 65_536 : (i + 1) * 65_536])
    assert media.state("u1").missing == [st.total_chunks - 1]
    with pytest.raises(UploadError, match="missing 1 chunk"):
        media.finalise("u1")


def test_chunks_may_arrive_out_of_order(media) -> None:
    chunk = 65_536
    st = _begin(media)
    for i in reversed(range(st.total_chunks)):
        media.put_chunk("u1", i, DATA[i * chunk : (i + 1) * chunk])
    assert media.finalise("u1").complete
    assert media.read("u1") == DATA


def test_resending_a_chunk_is_idempotent(media) -> None:
    chunk = 65_536
    _begin(media)
    for _ in range(3):
        media.put_chunk("u1", 0, DATA[:chunk])
    _upload_all(media, "u1", DATA, chunk)
    assert media.finalise("u1").complete
    assert media.read("u1") == DATA


def test_a_wrong_length_chunk_is_refused_by_index(media) -> None:
    """The truncated-write artefact, caught with an index the client can act on."""
    _begin(media)
    with pytest.raises(UploadError, match="chunk 0 is 100 bytes, expected 65536"):
        media.put_chunk("u1", 0, b"x" * 100)
    assert 0 in media.state("u1").missing


def test_a_corrupt_chunk_is_refused_and_left_unrecorded(media) -> None:
    """Rejected at the door, and the bitmap still shows it missing so a resume refetches."""
    chunk = 65_536
    _begin(media)
    good = DATA[:chunk]
    mangled = bytes([good[0] ^ 0xFF]) + good[1:]
    with pytest.raises(UploadError, match="chunk 0 digest mismatch"):
        media.put_chunk("u1", 0, mangled, chunk_sha256=hashlib.sha256(good).hexdigest())
    assert 0 in media.state("u1").missing


def test_an_out_of_range_chunk_is_refused(media) -> None:
    st = _begin(media)
    with pytest.raises(UploadError, match="out of range"):
        media.put_chunk("u1", st.total_chunks, b"x")
    with pytest.raises(UploadError, match="out of range"):
        media.put_chunk("u1", -1, b"x")


def test_finalise_refuses_a_whole_file_digest_mismatch(media, tmp_path) -> None:
    """Every chunk right-length and every per-chunk digest absent, yet wrong overall.

    This is the case only the whole-file digest catches: chunks that are individually
    plausible but are not the declared file. Nothing is deleted, because the parts are
    the only evidence of what went wrong and re-uploading over a bad link is expensive.
    """
    chunk = 65_536
    media.begin(
        "u2", "R1", "IMG_2", len(DATA), "0" * 64, device_id="a", chunk_size=chunk
    )
    for i in range(chunk_count(len(DATA), chunk)):
        media.put_chunk("u2", i, DATA[i * chunk : (i + 1) * chunk])
    with pytest.raises(UploadError, match="!= declared"):
        media.finalise("u2")
    assert not media.state("u2").complete
    assert not (tmp_path / "media" / "u2.bin").exists()
    # The chunks survive, so a retry is cheap.
    assert media.state("u2").missing == []


def test_redeclaring_the_same_upload_returns_progress(media) -> None:
    """A rebooted tablet must get its partial progress back, not a fresh start."""
    chunk = 65_536
    _begin(media)
    media.put_chunk("u1", 0, DATA[:chunk])
    again = _begin(media)
    assert again.received[0] is True
    assert len(again.missing) == again.total_chunks - 1


def test_redeclaring_with_different_parameters_is_refused(media) -> None:
    """Two different files competing for one id would assemble a mixture of both."""
    _begin(media)
    with pytest.raises(UploadError, match="different parameters"):
        media.begin(
            "u1", "R1", "IMG_1", len(DATA) + 1, "f" * 64, device_id="a", chunk_size=65_536
        )


def test_finalise_is_idempotent(media) -> None:
    _begin(media)
    _upload_all(media, "u1", DATA, 65_536)
    a = media.finalise("u1")
    b = media.finalise("u1")
    assert a.complete and b.complete


def test_reading_an_incomplete_upload_is_refused(media) -> None:
    _begin(media)
    with pytest.raises(UploadError, match="not complete"):
        media.read("u1")


def test_unknown_upload_ids_are_refused(media) -> None:
    assert media.state("nope") is None
    with pytest.raises(UploadError, match="unknown upload"):
        media.put_chunk("nope", 0, b"x")
    with pytest.raises(UploadError, match="unknown upload"):
        media.finalise("nope")


def test_a_single_chunk_file_works(media) -> None:
    """The degenerate case: one short chunk. Off-by-ones live here."""
    small = b"tiny photo"
    media.begin(
        "u3",
        "R1",
        "IMG_3",
        len(small),
        hashlib.sha256(small).hexdigest(),
        device_id="a",
        chunk_size=1024,
    )
    st = media.state("u3")
    assert st.total_chunks == 1
    media.put_chunk("u3", 0, small)
    assert media.finalise("u3").complete
    assert media.read("u3") == small


def test_an_exact_multiple_of_chunk_size_works(media) -> None:
    """The other boundary: no short final chunk at all."""
    chunk = 1024
    exact = b"z" * (chunk * 3)
    media.begin(
        "u4",
        "R1",
        "IMG_4",
        len(exact),
        hashlib.sha256(exact).hexdigest(),
        device_id="a",
        chunk_size=chunk,
    )
    assert media.state("u4").total_chunks == 3
    _upload_all(media, "u4", exact, chunk)
    assert media.finalise("u4").complete
    assert media.read("u4") == exact


def test_a_partial_chunk_write_leaves_no_recorded_chunk(media, tmp_path, monkeypatch) -> None:
    """The bitmap is set only after an atomic rename, so 'present' implies 'complete'.

    Writing in place and marking the bitmap first would let a crash leave a short
    chunk that the bitmap swears is good — and the whole-file digest would then fail
    at the very end with no indication of which chunk to resend.
    """
    chunk = 65_536
    _begin(media)
    real_replace = type(tmp_path).replace

    def boom(self, target):
        raise OSError("power loss during rename")

    monkeypatch.setattr(type(tmp_path), "replace", boom)
    with pytest.raises(OSError, match="power loss"):
        media.put_chunk("u1", 0, DATA[:chunk])
    monkeypatch.setattr(type(tmp_path), "replace", real_replace)
    assert 0 in media.state("u1").missing, "a chunk that never landed is recorded as present"
