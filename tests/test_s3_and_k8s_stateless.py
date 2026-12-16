"""Offline unit tests for S3 object storage, secret-file loading, and stateless runtime env overrides."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from xarac.analytics_qsl import AnalyticsAndQslEngine
from xarac.config import StationConfig
from xarac.db import XaracDatabase
from xarac.db_config import DatabaseConfig, load_database_config
from xarac.file_transfer import FileTransferAndBbsEngine
from xarac.s3_store import (
    GarageS3Client,
    S3Config,
    S3StoreError,
    XaracObjectStore,
    _parse_list_objects_v2_xml,
    read_secret_from_env_or_files,
)
from xarac.session_engine import XaracSessionEngine
from xarac.tls_config import load_persisted_tls_settings


class _InMemoryS3Client:
    """Offline mock matching `GarageS3Client` for deterministic end-to-end storage tests."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}

    def put_object(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        self.objects[key] = (bytes(data), content_type)

    def head_object(self, key: str) -> bool:
        return key in self.objects

    def get_object(self, key: str) -> bytes | None:
        item = self.objects.get(key)
        return item[0] if item is not None else None

    def delete_object(self, key: str) -> bool:
        self.objects.pop(key, None)
        return True

    def list_objects(self, prefix: str = "", *, max_keys: int = 1000) -> list[dict[str, Any]]:
        _ = max_keys
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return [
            {"key": k, "size": len(v[0]), "last_modified": now_iso}
            for k, v in sorted(self.objects.items())
            if k.startswith(prefix)
        ]


def test_garage_s3_client_sigv4_xml_parsing_and_http_errors() -> None:
    """Verifies SigV4 header construction, multi-page ListObjectsV2 XML parsing, and HTTP error handling."""
    with pytest.raises(ValueError):
        GarageS3Client("ftp://bad-scheme:3900", "xarac-bucket", "ak", "sk")
    with pytest.raises(ValueError):
        GarageS3Client("http://s3.example.org:3900", "bad/bucket", "ak", "sk")

    client = GarageS3Client(
        "http://s3.example.org:3900",
        "xarac-bucket",
        "GKtestkey",
        "supersecret",
        region="garage",
    )
    fixed_ts = datetime.datetime(2026, 12, 2, 12, 0, 0, tzinfo=datetime.timezone.utc)
    headers = client._build_signed_headers(
        "PUT",
        client._canonical_uri("xarac/ic705/files/INFO.TXT"),
        "",
        b"hello",
        content_type="text/plain",
        now=fixed_ts,
    )
    assert headers["Host"] == "s3.example.org:3900"
    assert headers["x-amz-date"] == "20261202T120000Z"
    assert "Credential=GKtestkey/20261202/garage/s3/aws4_request" in headers["Authorization"]
    assert headers["Content-Length"] == "5"

    # Multi-page ListObjectsV2 XML parsing
    xml_page1 = (
        "<ListBucketResult>"
        "<IsTruncated>true</IsTruncated>"
        "<NextContinuationToken>tok-2</NextContinuationToken>"
        "<Contents><Key>xarac/ic705/files/A.TXT</Key><Size>12</Size>"
        "<LastModified>2026-12-02T12:00:00.000Z</LastModified></Contents>"
        "</ListBucketResult>"
    )
    xml_page2 = (
        "<ListBucketResult>"
        "<IsTruncated>false</IsTruncated>"
        "<Contents><Key>xarac/ic705/files/B&amp;C.TXT</Key><Size>34</Size>"
        "<LastModified>2026-12-02T12:05:00.000Z</LastModified></Contents>"
        "</ListBucketResult>"
    )
    objs1, trunc1, tok1 = _parse_list_objects_v2_xml(xml_page1)
    assert trunc1 is True
    assert tok1 == "tok-2"
    assert objs1[0]["key"] == "xarac/ic705/files/A.TXT"

    responses = [
        (200, {}, xml_page1.encode("utf-8")),
        (200, {}, xml_page2.encode("utf-8")),
    ]
    with patch.object(client, "_request", side_effect=responses):
        listed = client.list_objects("xarac/ic705/files/")
    assert [o["key"] for o in listed] == ["xarac/ic705/files/A.TXT", "xarac/ic705/files/B&C.TXT"]

    # PUT / HEAD / GET / 404 / DELETE / error handling
    with patch.object(client, "_request", return_value=(200, {}, b"")):
        client.put_object("xarac/ic705/files/A.TXT", b"abc")
        assert client.head_object("xarac/ic705/files/A.TXT") is True
    with patch.object(client, "_request", return_value=(404, {}, b"")):
        assert client.head_object("xarac/ic705/files/MISSING.TXT") is False
    with patch.object(client, "_request", return_value=(200, {}, b"abc")):
        assert client.get_object("xarac/ic705/files/A.TXT") == b"abc"
    with patch.object(client, "_request", return_value=(404, {}, b"")):
        assert client.get_object("xarac/ic705/files/MISSING.TXT") is None
    with patch.object(client, "_request", return_value=(204, {}, b"")):
        assert client.delete_object("xarac/ic705/files/A.TXT") is True
    with patch.object(client, "_request", return_value=(500, {}, b"Internal Error")):
        with pytest.raises(S3StoreError):
            client.put_object("xarac/ic705/files/A.TXT", b"abc")
        with pytest.raises(S3StoreError):
            client.head_object("xarac/ic705/files/A.TXT")
        with pytest.raises(S3StoreError):
            client.get_object("xarac/ic705/files/A.TXT")
        with pytest.raises(S3StoreError):
            client.delete_object("xarac/ic705/files/A.TXT")


def test_secret_file_loading_for_s3_and_mysql(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verifies CKV_K8S_35 secret-file loading for both Garage S3 and MySQL credentials."""
    s3_sec_dir = tmp_path / "secrets-s3"
    db_sec_dir = tmp_path / "secrets-db"
    s3_sec_dir.mkdir()
    db_sec_dir.mkdir()
    (s3_sec_dir / "WEFAX_S3_ACCESS_KEY_ID").write_text("GKfromfile\n", encoding="utf-8")
    (s3_sec_dir / "WEFAX_S3_SECRET_ACCESS_KEY").write_text("secret-from-file\n", encoding="utf-8")
    (db_sec_dir / "XARAC_MYSQL_PASSWORD").write_text("mysql-pw-from-file\n", encoding="utf-8")

    for var in (
        "XARAC_S3_ACCESS_KEY_ID",
        "WEFAX_S3_ACCESS_KEY_ID",
        "XARAC_S3_SECRET_ACCESS_KEY",
        "WEFAX_S3_SECRET_ACCESS_KEY",
        "XARAC_MYSQL_PASSWORD",
        "XARAC_MYSQL_PASSWORD_FILE",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("XARAC_S3_ENDPOINT", "http://s3.example.org:3900")
    monkeypatch.setenv("XARAC_S3_BUCKET", "xarac-bucket")
    monkeypatch.setenv("XARAC_S3_PREFIX", "xarac/ic705")

    assert read_secret_from_env_or_files(("WEFAX_S3_ACCESS_KEY_ID",), secret_dirs=(str(s3_sec_dir),)) == "GKfromfile"
    store = XaracObjectStore.from_env(secret_dirs=(str(s3_sec_dir),))
    assert store.is_enabled is True
    status = store.status_dict()
    assert status["enabled"] is True
    assert status["bucket"] == "xarac-bucket"
    assert status["prefix"] == "xarac/ic705"
    assert "secret-from-file" not in str(status)
    assert "GKfromfile" not in str(status)

    # MySQL secret-file loading via DatabaseConfig.from_env
    monkeypatch.setenv("XARAC_DB_BACKEND", "mysql")
    monkeypatch.setenv("XARAC_MYSQL_HOST", "db.example.org")
    monkeypatch.setenv("XARAC_MYSQL_DATABASE", "xarac")
    monkeypatch.setenv("XARAC_MYSQL_PREFIX", "ic_705_")
    monkeypatch.setenv("XARAC_MYSQL_USER", "xarac")
    db_cfg = DatabaseConfig.from_env(secret_dirs=(str(db_sec_dir),)).validated()
    assert db_cfg.backend == "mysql"
    assert db_cfg.mysql_password == "mysql-pw-from-file"
    assert db_cfg.public_dict()["mysql_password_set"] is True
    assert "mysql-pw-from-file" not in str(db_cfg.public_dict())

    # Explicit XARAC_MYSQL_PASSWORD_FILE also works when default secret_dirs don't contain it
    explicit_pw = tmp_path / "custom_mysql_pw"
    explicit_pw.write_text("explicit-file-pw\r\n", encoding="utf-8")
    monkeypatch.setenv("XARAC_MYSQL_PASSWORD_FILE", str(explicit_pw))
    monkeypatch.setenv("XARAC_DB_CONFIG_OVERRIDE", "true")
    loaded = load_database_config(str(tmp_path))
    assert loaded.mysql_password == "explicit-file-pw"


def test_stateless_s3_persistence_across_local_scratch_wipe(tmp_path: Path) -> None:
    """Simulates a Kubernetes Pod restart (emptyDir wipe) and confirms files/, bbs/, and qsl/ persist via S3."""
    fake_s3 = _InMemoryS3Client()
    cfg_s3 = S3Config(
        endpoint="http://s3.example.org:3900",
        region="garage",
        bucket="xarac-bucket",
        prefix="xarac/ic705",
        access_key_id="ak",
        secret_access_key="sk",
    )
    store = XaracObjectStore(fake_s3, config=cfg_s3)  # type: ignore[arg-type]

    # Pod 1: write P2P file, BBS file, and QSL card
    scratch1 = tmp_path / "pod1-tmp"
    st_cfg1 = StationConfig(callsign="K7NGS", data_dir=str(scratch1))
    db1 = XaracDatabase(tmp_path / "pod1.db")
    files1 = FileTransferAndBbsEngine(st_cfg1, object_store=store)
    qsl1 = AnalyticsAndQslEngine(st_cfg1, db1, object_store=store)
    try:
        # 1. P2P RX file saved & synced to S3
        files1.handle_incoming_offer("NTXNVIS-INFO.TXT", len(b"NVIS info payload"))
        done, reply, rec = files1.append_incoming_chunk(b"NVIS info payload")
        assert done is True and reply == "<SFOK>" and rec is not None
        assert "xarac/ic705/files/NTXNVIS-INFO.TXT" in fake_s3.objects

        # 2. BBS file uploaded & synced to S3
        files1.save_local_bbs_file("BULLETIN.TXT", b"Ham radio bulletin")
        assert "xarac/ic705/bbs/BULLETIN.TXT" in fake_s3.objects

        # 3. QSL SVG generated & synced to S3
        qsl_res = qsl1.generate_qsl_card("KD6HWZ", "20m", 14105000, "VARA", "+05", "+03", "73 Bruce")
        qsl_fname = qsl_res["filename"]
        assert f"xarac/ic705/qsl/{qsl_fname}" in fake_s3.objects
    finally:
        db1.close()

    # Pod 2: brand-new empty scratch dir (simulating K8s emptyDir Pod restart)
    scratch2 = tmp_path / "pod2-tmp"
    st_cfg2 = StationConfig(callsign="K7NGS", data_dir=str(scratch2))
    db2 = XaracDatabase(tmp_path / "pod2.db")
    files2 = FileTransferAndBbsEngine(st_cfg2, object_store=store)
    qsl2 = AnalyticsAndQslEngine(st_cfg2, db2, object_store=store)
    try:
        # P2P file hydrates transparently from S3
        hydrated_file = files2.get_saved_file_path("NTXNVIS-INFO.TXT")
        assert hydrated_file is not None
        assert Path(hydrated_file[1]).read_bytes() == b"NVIS info payload"

        # BBS file lists from S3, blocks non-overwrite duplicates via HEAD (no list_files), serves `<BG:>`, and deletes cleanly
        with patch.object(store, "list_files", side_effect=AssertionError("save_local_bbs_file must use HEAD exists()")):
            with pytest.raises(ValueError, match="already exists"):
                files2.save_local_bbs_file("BULLETIN.TXT", b"dup", overwrite=False)
        bbs_list = files2.list_local_bbs_files()
        assert [b["filename"] for b in bbs_list] == ["BULLETIN.TXT"]
        ok_bg, bg_name, bg_bytes = files2.handle_bbs_get_request("BULLETIN.TXT")
        assert ok_bg is True and bg_name == "BULLETIN.TXT" and bg_bytes == b"Ham radio bulletin"
        assert files2.delete_local_bbs_file("BULLETIN.TXT") is True
        assert "xarac/ic705/bbs/BULLETIN.TXT" not in fake_s3.objects
        assert files2.list_local_bbs_files() == []

        # QSL card lists from S3 and hydrates transparently
        qsl_cards = qsl2.list_qsl_cards()
        assert any(c["filename"] == qsl_fname for c in qsl_cards)
        hydrated_qsl = qsl2.get_qsl_file_path(qsl_fname)
        assert hydrated_qsl is not None
        assert b"KD6HWZ" in Path(hydrated_qsl[1]).read_bytes()
    finally:
        db2.close()


@pytest.mark.asyncio
async def test_runtime_env_override_pins_k8s_infra_while_preserving_operator_prefs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies XARAC_RUNTIME_ENV_OVERRIDE=true overrides stale 127.0.0.1/TLS/data_dir rows from DB."""
    db_path = tmp_path / "xarac.db"
    db = XaracDatabase(db_path)
    # Seed legacy PM2 Docker parameters in DB
    for key, val in {
        "callsign": "K7NGS",
        "away_message": "Custom operator away text",
        "data_dir": "/data",
        "xara_host": "127.0.0.1",
        "xara_control_port": "8360",
        "rigctld_host": "127.0.0.1",
        "rigctld_port": "4535",
        "tls_enabled": "true",
        "tls_certfile": "/certs/server.crt",
        "tls_keyfile": "/certs/server.key",
        "grid_buster_url": "https://grid-buster.example.org",
    }.items():
        db.set_parameter(key, val)

    k8s_scratch = tmp_path / "k8s-empty-dir"
    monkeypatch.setenv("XARAC_RUNTIME_ENV_OVERRIDE", "true")
    monkeypatch.setenv("XARAC_DATA_DIR", str(k8s_scratch))
    monkeypatch.setenv("XARA_HOST", "radio-host.example.org")
    monkeypatch.setenv("RIGCTLD_HOST", "radio-host.example.org")
    monkeypatch.setenv("XARAC_TLS_ENABLED", "false")
    monkeypatch.setenv("GRID_BUSTER_URL", "http://grid-buster.example.org:3000")
    monkeypatch.delenv("XARAC_S3_ENDPOINT", raising=False)

    # TLS pre-boot loader must honor XARAC_TLS_ENABLED=false over persisted DB tls_enabled=true
    tls_preboot = load_persisted_tls_settings(str(tmp_path))
    assert tls_preboot["tls_enabled"] is False

    eng = XaracSessionEngine(config=StationConfig(), db=db)
    try:
        assert eng.config.data_dir == str(k8s_scratch)
        assert eng.config.xara_host == "radio-host.example.org"
        assert eng.config.rigctld_host == "radio-host.example.org"
        assert eng.config.tls_enabled is False
        assert eng.config.grid_buster_url == "http://grid-buster.example.org:3000"
        # Operator preferences from DB remain untouched!
        assert eng.config.callsign == "K7NGS"
        assert eng.config.away_message == "Custom operator away text"
        assert "s3" in eng.get_full_status()
    finally:
        await eng.shutdown()
        db.close()


def test_s3_store_error_paths_and_http_transport(tmp_path: Path) -> None:
    """Covers disabled store, invalid categories/keys, S3StoreError recording, and HTTPConnection transport."""
    # Disabled store returns safe defaults without crashing
    disabled = XaracObjectStore(None, config=S3Config())
    assert disabled.is_enabled is False
    assert disabled.put_file("files", "a.txt", b"1") is False
    assert disabled.exists("files", "a.txt") is False
    assert disabled.get_file("files", "a.txt") is None
    assert disabled.delete_file("files", "a.txt") is False
    assert disabled.list_files("files") == []
    assert disabled.hydrate_to_local("files", "a.txt", str(tmp_path / "a.txt")) is False

    # Invalid category or traversal filename rejected
    client = GarageS3Client("http://s3.example.org:3900", "xarac-bucket", "ak", "sk")
    store = XaracObjectStore(
        client,
        config=S3Config(endpoint="http://s3.example.org:3900", bucket="xarac-bucket", prefix="xarac/ic705", access_key_id="ak", secret_access_key="sk"),
    )
    with pytest.raises(ValueError):
        store.put_file("unknown_cat", "a.txt", b"x")
    with pytest.raises(ValueError):
        store.put_file("files", "../evil.txt", b"x")

    # S3StoreError sets last_error and returns safe fallback values
    with patch.object(client, "put_object", side_effect=S3StoreError("boom-put")):
        assert store.put_file("files", "a.txt", b"x") is False
        assert "boom-put" in store.status_dict()["last_error"]
    with patch.object(client, "head_object", side_effect=S3StoreError("boom-head")):
        assert store.exists("files", "a.txt") is False
        assert "boom-head" in store.status_dict()["last_error"]
    with patch.object(client, "get_object", side_effect=S3StoreError("boom-get")):
        assert store.get_file("files", "a.txt") is None
        assert "boom-get" in store.status_dict()["last_error"]
    with patch.object(client, "delete_object", side_effect=S3StoreError("boom-del")):
        assert store.delete_file("files", "a.txt") is False
        assert "boom-del" in store.status_dict()["last_error"]
    with patch.object(client, "list_objects", side_effect=S3StoreError("boom-list")):
        assert store.list_files("files") == []
        assert "boom-list" in store.status_dict()["last_error"]

    # Exercise GarageS3Client._request over mocked httpx.Client (HTTP + HTTPS TLS>=1.2 + connection error)
    class _FakeResp:
        status_code = 200
        content = b"payload-ok"
        headers = {"Content-Type": "application/octet-stream"}

    captured_verify: list[Any] = []

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured_verify.append(kwargs.get("verify"))

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def request(self, *args: Any, **kwargs: Any) -> _FakeResp:
            return _FakeResp()

    with patch("xarac.s3_store.httpx.Client", _FakeClient):
        assert client.get_object("xarac/ic705/files/a.txt") == b"payload-ok"
        https_client = GarageS3Client("https://s3.example.org", "xarac-bucket", "ak", "sk")
        assert https_client.get_object("xarac/ic705/files/a.txt") == b"payload-ok"
    assert captured_verify[0] is True
    import ssl as _ssl

    assert isinstance(captured_verify[1], _ssl.SSLContext)
    assert captured_verify[1].minimum_version == _ssl.TLSVersion.TLSv1_2

    class _FailClient(_FakeClient):
        def request(self, *args: Any, **kwargs: Any) -> _FakeResp:
            raise OSError("network unreachable")

    with patch("xarac.s3_store.httpx.Client", _FailClient):
        with pytest.raises(S3StoreError, match="network unreachable"):
            client.get_object("xarac/ic705/files/a.txt")
