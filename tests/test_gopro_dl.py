import io
import json
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gopro_dl  # noqa: E402


class TestAuthParsing(unittest.TestCase):
    def test_bare_token(self):
        creds = gopro_dl.parse_auth_input("abc123.def456.ghi789")
        self.assertEqual(creds.access_token, "abc123.def456.ghi789")
        self.assertIsNone(creds.user_id)

    def test_cookie_header_with_user_id(self):
        raw = "foo=bar; gp_user_id=usr_99; gp_access_token=tok_xyz_123; other=1"
        creds = gopro_dl.parse_auth_input(raw)
        self.assertEqual(creds.access_token, "tok_xyz_123")
        self.assertEqual(creds.user_id, "usr_99")

    def test_bearer_header(self):
        creds = gopro_dl.parse_auth_input("Authorization: Bearer my_jwt_token")
        self.assertEqual(creds.access_token, "my_jwt_token")

    def test_quoted_token(self):
        creds = gopro_dl.parse_auth_input('"quoted_token_val"')
        self.assertEqual(creds.access_token, "quoted_token_val")

    def test_invalid_empty(self):
        with self.assertRaises(ValueError):
            gopro_dl.parse_auth_input("   ")


class TestMediaFilteringAndNaming(unittest.TestCase):
    def test_filter_videos_and_photos(self):
        items = [
            gopro_dl.MediaItem(id="1", filename="GX010001.MP4", media_type="Video"),
            gopro_dl.MediaItem(id="2", filename="GOPR0002.JPG", media_type="Photo"),
            gopro_dl.MediaItem(id="3", filename="GH010003.MP4", media_type="Chaptered"),
            gopro_dl.MediaItem(id="4", filename="G0010004.JPG", media_type="Burst"),
            gopro_dl.MediaItem(id="5", filename="GS010005.360", media_type=""),
        ]
        videos = gopro_dl.filter_media(items, "videos")
        photos = gopro_dl.filter_media(items, "photos")
        all_items = gopro_dl.filter_media(items, "all")
        self.assertEqual([m.id for m in videos], ["1", "3", "5"])
        self.assertEqual([m.id for m in photos], ["2", "4"])
        self.assertEqual(len(all_items), 5)

    def test_sanitize_filename_and_extension(self):
        self.assertEqual(
            gopro_dl.sanitize_filename("../weird:name?.mp4", "abc", "mp4"),
            "weird_name_.mp4",
        )
        self.assertEqual(
            gopro_dl.sanitize_filename("clip01", "abc", "MP4"),
            "clip01.MP4",
        )

    def test_target_directory_and_collision(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            item = gopro_dl.MediaItem(
                id="abcdef1234567",
                filename="GX010001.MP4",
                captured_at="2025-07-15T14:30:00Z",
            )
            dated_dir = gopro_dl.target_directory(base, item, flat=False)
            self.assertEqual(dated_dir, base / "2025-07")
            self.assertEqual(gopro_dl.target_directory(base, item, flat=True), base)

            dated_dir.mkdir(parents=True)
            first = dated_dir / "GX010001.MP4"
            first.write_bytes(b"existing")
            resolved = gopro_dl.resolve_collision(first, item.id)
            self.assertEqual(resolved.name, "GX010001_abcdef12.MP4")


class TestSourceUrlExtraction(unittest.TestCase):
    def test_extract_single_file(self):
        item = gopro_dl.MediaItem(id="m1", filename="GX010001.MP4", file_extension="mp4")
        payload = {
            "_embedded": {
                "files": [{"url": "https://cdn.gopro.com/video1.mp4", "item_number": 1}]
            }
        }
        urls = gopro_dl.extract_source_urls(payload, item)
        self.assertEqual(urls, [("https://cdn.gopro.com/video1.mp4", "GX010001.MP4")])

    def test_extract_multi_chapter_files(self):
        item = gopro_dl.MediaItem(id="m2", filename="GX010002.MP4", file_extension="mp4")
        payload = {
            "_embedded": {
                "files": [
                    {"url": "https://cdn.gopro.com/p1.mp4", "item_number": 1},
                    {"url": "https://cdn.gopro.com/p2.mp4", "item_number": 2},
                ]
            }
        }
        urls = gopro_dl.extract_source_urls(payload, item)
        self.assertEqual(
            urls,
            [
                ("https://cdn.gopro.com/p1.mp4", "GX010002_part1.MP4"),
                ("https://cdn.gopro.com/p2.mp4", "GX010002_part2.MP4"),
            ],
        )

    def test_extract_variation_source_fallback(self):
        item = gopro_dl.MediaItem(id="m3", filename="GX010003.MP4", file_extension="mp4")
        payload = {
            "_embedded": {
                "variations": [
                    {"label": "high_res_proxy_mp4", "url": "https://cdn.gopro.com/proxy.mp4"},
                    {"label": "source", "url": "https://cdn.gopro.com/source.mp4"},
                ]
            }
        }
        urls = gopro_dl.extract_source_urls(payload, item)
        self.assertEqual(urls, [("https://cdn.gopro.com/source.mp4", "GX010003.MP4")])

    def test_prefers_variation_source_over_proxy_in_files(self):
        item = gopro_dl.MediaItem(id="m4", filename="GX012376.MP4", file_extension="mp4")
        payload = {
            "_embedded": {
                "files": [
                    {
                        "url": "https://cdn.gopro.com/abc/high_res_proxy_mp4/default/1.mp4",
                        "item_number": 1,
                    }
                ],
                "variations": [
                    {
                        "label": "high_res_proxy_mp4",
                        "url": "https://cdn.gopro.com/abc/high_res_proxy_mp4/default/1.mp4",
                        "type": "mp4",
                        "available": True,
                    },
                    {
                        "label": "source",
                        "url": "https://cdn.gopro.com/abc/source/default/1.mp4",
                        "type": "mp4",
                        "available": True,
                    },
                ],
            }
        }
        urls = gopro_dl.extract_source_urls(payload, item)
        self.assertEqual(
            urls, [("https://cdn.gopro.com/abc/source/default/1.mp4", "GX012376.MP4")]
        )

    def test_rejects_proxy_only_files_for_zip_fallback(self):
        item = gopro_dl.MediaItem(id="m5", filename="GX012399.MP4", file_extension="mp4")
        payload = {
            "_embedded": {
                "files": [
                    {
                        "url": "https://cdn.gopro.com/abc/high_res_proxy_mp4/default/1.mp4",
                        "item_number": 1,
                    }
                ],
                "variations": [
                    {
                        "label": "high_res_proxy_mp4",
                        "url": "https://cdn.gopro.com/abc/high_res_proxy_mp4/default/1.mp4",
                        "type": "mp4",
                        "available": True,
                    }
                ],
            }
        }
        urls = gopro_dl.extract_source_urls(payload, item)
        self.assertEqual(urls, [])

    def test_multiclipedit_baked_source_infers_mp4_extension(self):
        item = gopro_dl.MediaItem(
            id="m4v1aadnbvoo3",
            filename="gopro_m4v1aadnbvoo3",
            media_type="MultiClipEdit",
            file_extension="",
        )
        payload = {
            "_embedded": {
                "variations": [
                    {
                        "label": "baked_source",
                        "type": "mp4",
                        "url": "https://cdn.gopro.com/abc/baked_source/default/1.mp4",
                        "available": True,
                    }
                ]
            }
        }
        urls = gopro_dl.extract_source_urls(payload, item)
        self.assertEqual(
            urls,
            [
                (
                    "https://cdn.gopro.com/abc/baked_source/default/1.mp4",
                    "gopro_m4v1aadnbvoo3.mp4",
                )
            ],
        )

    def test_multiclipedit_json_extension_overridden_by_mp4_variation(self):
        item = gopro_dl.MediaItem(
            id="m4v1aadnbvoo3",
            filename="gopro_m4v1aadnbvoo3.json",
            media_type="MultiClipEdit",
            file_extension="json",
        )
        payload = {
            "_embedded": {
                "variations": [
                    {
                        "label": "baked_source",
                        "type": "mp4",
                        "url": "https://cdn.gopro.com/abc/baked_source/default/1.mp4",
                        "available": True,
                    }
                ]
            }
        }
        urls = gopro_dl.extract_source_urls(payload, item)
        self.assertEqual(
            urls,
            [
                (
                    "https://cdn.gopro.com/abc/baked_source/default/1.mp4",
                    "gopro_m4v1aadnbvoo3.mp4",
                )
            ],
        )


class TestStateLedgerAndDownloadFlows(unittest.TestCase):
    def test_ledger_persistence(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ledger = gopro_dl.StateLedger(path)
            self.assertFalse(ledger.is_done("id1"))
            ledger.mark_done("id1", ["/tmp/a.mp4"], "direct")

            reloaded = gopro_dl.StateLedger(path)
            self.assertTrue(reloaded.is_done("id1"))
            self.assertEqual(reloaded.completed["id1"]["method"], "direct")

    def test_stream_file_range_resume(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "GX010001.MP4"
            part = dest.with_name(dest.name + ".part")
            part.write_bytes(b"hello ")

            fake_resp = mock.MagicMock()
            fake_resp.status_code = 206
            fake_resp.headers = {"Content-Length": "5"}
            fake_resp.iter_content.return_value = [b"world"]
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.__exit__.return_value = None

            client = gopro_dl.GoProCloudClient(gopro_dl.AuthCredentials("tok"))
            with mock.patch("gopro_dl.requests.get", return_value=fake_resp) as mock_get:
                out = client.stream_file("https://cdn.example/v.mp4", dest, desc="v.mp4")

            self.assertEqual(out, dest)
            self.assertEqual(dest.read_bytes(), b"hello world")
            self.assertFalse(part.exists())
            sent_headers = mock_get.call_args.kwargs["headers"]
            self.assertEqual(sent_headers["Range"], "bytes=6-")

    def test_zip_fallback_download(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("GX010099.MP4", b"fake-mp4-bytes")
        zip_bytes = buf.getvalue()

        fake_resp = mock.MagicMock()
        fake_resp.status_code = 200
        fake_resp.headers = {"Content-Length": str(len(zip_bytes))}
        fake_resp.iter_content.return_value = [zip_bytes]
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = None

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            item = gopro_dl.MediaItem(
                id="zipid12345678",
                filename="GX010099.MP4",
                captured_at="2025-08-01T10:00:00Z",
            )
            client = gopro_dl.GoProCloudClient(gopro_dl.AuthCredentials("tok"))
            with mock.patch.object(client, "get_direct_download_urls", return_value=[]):
                with mock.patch.object(client.session, "get", return_value=fake_resp):
                    saved, method = gopro_dl.download_one_item(
                        client, item, base, flat=False, retries=1
                    )

            self.assertEqual(method, "zip")
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].parent.name, "2025-08")
            self.assertEqual(saved[0].read_bytes(), b"fake-mp4-bytes")


class TestStagingBudget(unittest.TestCase):
    def test_blocks_when_over_budget_and_wakes_on_free(self):
        with tempfile.TemporaryDirectory() as td:
            staging = Path(td)
            staged_file = staging / "2025-09" / "GX01.MP4"
            staged_file.parent.mkdir(parents=True)
            staged_file.write_bytes(b"x" * 700)

            budget = gopro_dl.StagingBudget(staging, max_bytes=1000)
            acquired = threading.Event()
            results: list[bool] = []

            def worker():
                ok = budget.acquire("item2", 500)
                results.append(ok)
                if ok:
                    acquired.set()

            t = threading.Thread(target=worker, daemon=True)
            t.start()
            # Should remain blocked while 700 + 500 > 1000
            self.assertFalse(acquired.wait(timeout=0.15))

            # Free staged file and wake budget
            staged_file.unlink()
            budget.notify_freed()
            self.assertTrue(acquired.wait(timeout=2.0))
            t.join(timeout=2.0)
            self.assertEqual(results, [True])
            budget.release_in_flight("item2")

    def test_allows_single_oversized_item_when_staging_empty(self):
        with tempfile.TemporaryDirectory() as td:
            staging = Path(td)
            budget = gopro_dl.StagingBudget(staging, max_bytes=1000)
            # Empty staging allows a single >max_bytes item so large videos never deadlock
            self.assertTrue(budget.acquire("huge_item", 1500))

            second_acquired = threading.Event()

            def second_worker():
                if budget.acquire("small_item", 100):
                    second_acquired.set()

            t = threading.Thread(target=second_worker, daemon=True)
            t.start()
            self.assertFalse(second_acquired.wait(timeout=0.15))

            budget.release_in_flight("huge_item")
            self.assertTrue(second_acquired.wait(timeout=2.0))
            t.join(timeout=2.0)
            budget.release_in_flight("small_item")

    def test_close_unblocks_waiters(self):
        with tempfile.TemporaryDirectory() as td:
            staging = Path(td)
            (staging / "existing.mp4").write_bytes(b"a" * 900)
            budget = gopro_dl.StagingBudget(staging, max_bytes=1000)
            results: list[bool] = []
            done = threading.Event()

            def worker():
                results.append(budget.acquire("item3", 500))
                done.set()

            t = threading.Thread(target=worker, daemon=True)
            t.start()
            self.assertFalse(done.wait(timeout=0.15))
            budget.close()
            self.assertTrue(done.wait(timeout=2.0))
            t.join(timeout=2.0)
            self.assertEqual(results, [False])


class TestGioDestinationMover(unittest.TestCase):
    def test_moves_dated_file_verifies_size_and_deletes_local(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staging = root / "staging"
            dest = root / "dest"
            dest.mkdir()
            ledger = gopro_dl.StateLedger(root / "state.json")

            local_file = staging / "2025-09" / "GX012376.MP4"
            local_file.parent.mkdir(parents=True)
            payload = b"video-data-1234567890"
            local_file.write_bytes(payload)

            item = gopro_dl.MediaItem(
                id="RD0EQleD9Jaao",
                filename="GX012376.MP4",
                captured_at="2025-09-11T10:00:00Z",
            )
            mover = gopro_dl.GioDestinationMover(str(dest), ledger=ledger, retries=1)
            meta = mover.validate()
            self.assertEqual(meta["display_name"], "dest")

            remote_uris, relpaths = mover.move_item(
                item, [local_file], staging, flat=False
            )
            self.assertEqual(relpaths, ["2025-09/GX012376.MP4"])
            self.assertEqual(len(remote_uris), 1)
            moved = dest / "2025-09" / "GX012376.MP4"
            self.assertTrue(moved.exists())
            self.assertEqual(moved.read_bytes(), payload)
            self.assertFalse(local_file.exists())
            self.assertFalse(local_file.parent.exists())

    def test_collision_across_deleted_local_files_via_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staging = root / "staging"
            dest = root / "dest"
            (dest / "2025-09").mkdir(parents=True)
            (dest / "2025-09" / "GX010001.MP4").write_bytes(b"first-video")

            ledger = gopro_dl.StateLedger(root / "state.json")
            ledger.mark_done(
                "id_first",
                [str(dest / "2025-09" / "GX010001.MP4")],
                "direct+gdrive",
                relpaths=["2025-09/GX010001.MP4"],
            )

            local_file = staging / "2025-09" / "GX010001.MP4"
            local_file.parent.mkdir(parents=True)
            local_file.write_bytes(b"second-video-longer")

            item2 = gopro_dl.MediaItem(
                id="id_second_99",
                filename="GX010001.MP4",
                captured_at="2025-09-12T10:00:00Z",
            )
            mover = gopro_dl.GioDestinationMover(str(dest), ledger=ledger, retries=1)
            _, relpaths = mover.move_item(item2, [local_file], staging, flat=False)

            self.assertEqual(relpaths, ["2025-09/GX010001_id_secon.MP4"])
            self.assertEqual((dest / "2025-09" / "GX010001.MP4").read_bytes(), b"first-video")
            self.assertEqual(
                (dest / "2025-09" / "GX010001_id_secon.MP4").read_bytes(),
                b"second-video-longer",
            )
            self.assertFalse(local_file.exists())

    def test_size_mismatch_preserves_local_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staging = root / "staging"
            dest = root / "dest"
            dest.mkdir()
            ledger = gopro_dl.StateLedger(root / "state.json")

            local_file = staging / "2025-09" / "GX012377.MP4"
            local_file.parent.mkdir(parents=True)
            local_file.write_bytes(b"exact-bytes-here")

            item = gopro_dl.MediaItem(
                id="mismatch1234",
                filename="GX012377.MP4",
                captured_at="2025-09-11T10:00:00Z",
            )
            mover = gopro_dl.GioDestinationMover(str(dest), ledger=ledger, retries=1)
            with mock.patch.object(
                mover, "_verify_remote_file", return_value=("GX012377.MP4", 5)
            ):
                with self.assertRaises(RuntimeError):
                    mover.move_item(item, [local_file], staging, flat=False)

            self.assertTrue(local_file.exists())

    def test_skips_reupload_when_unclaimed_exact_match_exists(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staging = root / "staging"
            dest = root / "dest"
            (dest / "2025-09").mkdir(parents=True)
            payload = b"already-uploaded-payload"
            (dest / "2025-09" / "GX012380.MP4").write_bytes(payload)

            ledger = gopro_dl.StateLedger(root / "state.json")
            local_file = staging / "2025-09" / "GX012380.MP4"
            local_file.parent.mkdir(parents=True)
            local_file.write_bytes(payload)

            item = gopro_dl.MediaItem(
                id="reused123456",
                filename="GX012380.MP4",
                captured_at="2025-09-11T10:00:00Z",
            )
            mover = gopro_dl.GioDestinationMover(str(dest), ledger=ledger, retries=1)
            with mock.patch.object(mover, "_copy_to_remote") as mock_copy:
                _, relpaths = mover.move_item(item, [local_file], staging, flat=False)
                mock_copy.assert_not_called()

            self.assertEqual(relpaths, ["2025-09/GX012380.MP4"])
            self.assertFalse(local_file.exists())


class TestConfigAndPipeline(unittest.TestCase):
    def test_load_config_defaults_and_no_move_override(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(
                json.dumps({"move_to": "/tmp/gdrive_target", "max_staging_gb": 8.5}),
                encoding="utf-8",
            )
            cfg = gopro_dl.load_config(cfg_path)
            self.assertEqual(cfg["move_to"], "/tmp/gdrive_target")
            self.assertEqual(cfg["max_staging_gb"], 8.5)

            parser = gopro_dl.build_parser()
            args_default = parser.parse_args(["--config", str(cfg_path)])
            move_to, max_gb = gopro_dl.resolve_move_settings(args_default, cfg)
            self.assertEqual(move_to, "/tmp/gdrive_target")
            self.assertEqual(max_gb, 8.5)

            args_no_move = parser.parse_args(["--config", str(cfg_path), "--no-move"])
            move_to2, _ = gopro_dl.resolve_move_settings(args_no_move, cfg)
            self.assertIsNone(move_to2)

            args_override = parser.parse_args(
                ["--config", str(cfg_path), "--move-to", "/other", "--max-staging-gb", "4.0"]
            )
            move_to3, max_gb3 = gopro_dl.resolve_move_settings(args_override, cfg)
            self.assertEqual(move_to3, "/other")
            self.assertEqual(max_gb3, 4.0)

    def test_auth_expired_still_flushes_downloaded_items(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staging = root / "staging"
            dest = root / "dest"
            dest.mkdir()
            state_file = root / "state.json"
            log_file = root / "download.log"
            cfg_file = root / "missing_config.json"

            items = [
                gopro_dl.MediaItem(
                    id="item_ok_1",
                    filename="GX010001.MP4",
                    media_type="Video",
                    file_size=12,
                    captured_at="2025-09-11T10:00:00Z",
                ),
                gopro_dl.MediaItem(
                    id="item_exp_2",
                    filename="GX010002.MP4",
                    media_type="Video",
                    file_size=12,
                    captured_at="2025-09-11T11:00:00Z",
                ),
            ]

            def fake_download(client, item, base_out, flat, retries=3, position=None, reuse_staged=False):
                if item.id == "item_exp_2":
                    raise gopro_dl.AuthExpiredError("token expired")
                target = gopro_dl.target_directory(base_out, item, flat) / item.filename
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"twelve-bytes")
                return [target], "direct"

            with mock.patch.object(gopro_dl.GoProCloudClient, "validate", return_value={}):
                with mock.patch.object(gopro_dl.GoProCloudClient, "list_media", return_value=items):
                    with mock.patch.object(gopro_dl, "download_one_item", side_effect=fake_download):
                        rc = gopro_dl.main(
                            [
                                "--token",
                                "fake_tok",
                                "--out",
                                str(staging),
                                "--move-to",
                                str(dest),
                                "--max-staging-gb",
                                "10",
                                "--workers",
                                "1",
                                "--state-file",
                                str(state_file),
                                "--log-file",
                                str(log_file),
                                "--config",
                                str(cfg_file),
                            ]
                        )

            self.assertEqual(rc, 2)
            moved = dest / "2025-09" / "GX010001.MP4"
            self.assertTrue(moved.exists())
            self.assertEqual(moved.read_bytes(), b"twelve-bytes")
            self.assertEqual(list(staging.rglob("*.MP4")), [])

            ledger = gopro_dl.StateLedger(state_file)
            self.assertTrue(ledger.is_done("item_ok_1"))
            self.assertFalse(ledger.is_done("item_exp_2"))

    def test_restart_with_nearly_full_staging_flushes_prestaged_without_deadlock(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staging = root / "staging"
            dest = root / "dest"
            dest.mkdir()
            state_file = root / "state.json"
            log_file = root / "download.log"
            cfg_file = root / "missing_config.json"

            # Pre-populate 1,800 bytes on disk with a 2,000-byte staging cap
            # (1800 + 900 > 2000 would deadlock if budget acquired before prestaged check)
            sub = staging / "2023-05"
            sub.mkdir(parents=True)
            (sub / "GX021808.MP4").write_bytes(b"X" * 900)
            (sub / "GX031808.MP4").write_bytes(b"Y" * 900)

            items = [
                gopro_dl.MediaItem(
                    id="id_2",
                    filename="GX021808.MP4",
                    media_type="Video",
                    file_size=900,
                    captured_at="2023-05-30T10:00:00Z",
                ),
                gopro_dl.MediaItem(
                    id="id_3",
                    filename="GX031808.MP4",
                    media_type="Video",
                    file_size=900,
                    captured_at="2023-05-30T11:00:00Z",
                ),
            ]

            with mock.patch.object(gopro_dl.GoProCloudClient, "validate", return_value={}):
                with mock.patch.object(gopro_dl.GoProCloudClient, "list_media", return_value=items):
                    with mock.patch.object(gopro_dl, "download_one_item") as mock_dl:
                        rc = gopro_dl.main(
                            [
                                "--token",
                                "fake_tok",
                                "--out",
                                str(staging),
                                "--move-to",
                                str(dest),
                                "--max-staging-gb",
                                "0.000002",
                                "--workers",
                                "2",
                                "--state-file",
                                str(state_file),
                                "--log-file",
                                str(log_file),
                                "--config",
                                str(cfg_file),
                            ]
                        )
                        mock_dl.assert_not_called()

            self.assertEqual(rc, 0)
            self.assertEqual((dest / "2023-05" / "GX021808.MP4").read_bytes(), b"X" * 900)
            self.assertEqual((dest / "2023-05" / "GX031808.MP4").read_bytes(), b"Y" * 900)
            self.assertEqual(list(staging.rglob("*.MP4")), [])
            ledger = gopro_dl.StateLedger(state_file)
            self.assertTrue(ledger.is_done("id_2"))
            self.assertTrue(ledger.is_done("id_3"))


class _FakeTokenProvider:
    def __init__(self, token: str = "fake_oauth_token") -> None:
        self.token = token
        self.refresh_count = 0

    def get_token(self, force_refresh: bool = False) -> str:
        if force_refresh:
            self.refresh_count += 1
        return self.token


def _fake_http_response(
    status_code: int,
    json_body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = json_body if json_body is not None else {}
    resp.text = json.dumps(json_body) if json_body is not None else ""
    if status_code >= 400:
        resp.raise_for_status.side_effect = gopro_dl.requests.HTTPError(
            f"HTTP {status_code}", response=resp
        )
    else:
        resp.raise_for_status.return_value = None
    return resp


class TestGoogleDriveApiMover(unittest.TestCase):
    def test_parse_gdrive_destination(self):
        gvfs_path = (
            "/run/user/1000/gvfs/google-drive:host=gmail.com,user=alice/"
            "0AExampleDriveRoot/1ExampleParentFolder/"
            "1ExampleArchiveFolderId_99"
        )
        self.assertEqual(
            gopro_dl.parse_gdrive_destination(gvfs_path),
            ("1ExampleArchiveFolderId_99", "alice@gmail.com"),
        )
        gvfs_uri = (
            "google-drive://alice@gmail.com/0AExampleDriveRoot/"
            "1ExampleArchiveFolderId_99"
        )
        self.assertEqual(
            gopro_dl.parse_gdrive_destination(gvfs_uri),
            ("1ExampleArchiveFolderId_99", "alice@gmail.com"),
        )
        self.assertEqual(
            gopro_dl.parse_gdrive_destination("gdrive://1ExampleArchiveFolderId_99"),
            ("1ExampleArchiveFolderId_99", None),
        )
        self.assertIsNone(gopro_dl.parse_gdrive_destination("/tmp/dest"))

    def test_default_workdir_and_version(self):
        self.assertEqual(gopro_dl.__version__, "0.2.0")
        checkout_dir = Path(gopro_dl.__file__).resolve().parent
        self.assertEqual(gopro_dl.default_workdir(), checkout_dir)
        fake_site_pkg = "/usr/local/lib/python3.12/site-packages/gopro_dl.py"
        with mock.patch.object(gopro_dl, "__file__", fake_site_pkg):
            self.assertEqual(gopro_dl.default_workdir(), Path.cwd())
        with self.assertRaises(SystemExit) as ctx:
            gopro_dl.build_parser().parse_args(["--version"])
        self.assertEqual(ctx.exception.code, 0)

    def test_resumable_chunked_upload_multi_chunk_and_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staging = root / "staging"
            local_file = staging / "2023-05" / "GX011808.MP4"
            local_file.parent.mkdir(parents=True)
            payload = bytes(range(70))
            local_file.write_bytes(payload)

            ledger = gopro_dl.StateLedger(root / "state.json")
            mover = gopro_dl.GoogleDriveApiMover(
                root_folder_id="root_folder_id_123",
                ledger=ledger,
                token_provider=_FakeTokenProvider(),
                retries=1,
                chunk_size=32,
            )

            put_ranges: list[str] = []
            put_chunks: list[bytes] = []

            def fake_request(method, url, **kwargs):
                if method == "GET" and url.endswith("/files"):
                    return _fake_http_response(200, {"files": []})
                if method == "POST" and "/upload/drive/v3/files" in url:
                    return _fake_http_response(
                        200,
                        {},
                        headers={"Location": "https://upload.example/session/abc"},
                    )
                if method == "POST" and url.endswith("/drive/v3/files"):
                    return _fake_http_response(200, {"id": "sub_2023_05", "name": "2023-05"})
                if method == "PUT" and url == "https://upload.example/session/abc":
                    cr = kwargs["headers"]["Content-Range"]
                    put_ranges.append(cr)
                    put_chunks.append(kwargs["data"])
                    if cr == "bytes 0-31/70":
                        return _fake_http_response(308, headers={"Range": "bytes=0-31"})
                    if cr == "bytes 32-63/70":
                        return _fake_http_response(308, headers={"Range": "bytes=0-63"})
                    if cr == "bytes 64-69/70":
                        return _fake_http_response(
                            200,
                            {"id": "file_123", "name": "GX011808.MP4", "size": "70"},
                        )
                raise AssertionError(f"Unexpected HTTP call: {method} {url} {kwargs}")

            item = gopro_dl.MediaItem(
                id="aoRoeWWVp2RJ7",
                filename="GX011808.MP4",
                captured_at="2023-05-30T10:00:00Z",
            )
            fake_session = mock.MagicMock()
            fake_session.request.side_effect = fake_request
            with mock.patch.object(mover, "_session", return_value=fake_session):
                uris, relpaths = mover.move_item(item, [local_file], staging, flat=False)

            self.assertEqual(
                put_ranges,
                ["bytes 0-31/70", "bytes 32-63/70", "bytes 64-69/70"],
            )
            self.assertEqual(b"".join(put_chunks), payload)
            self.assertEqual(relpaths, ["2023-05/GX011808.MP4"])
            self.assertEqual(len(uris), 1)
            self.assertFalse(local_file.exists())
            self.assertFalse(local_file.parent.exists())

    def test_resumable_chunk_transient_503_recovers_via_range_probe(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staging = root / "staging"
            local_file = staging / "2023-05" / "GX021808.MP4"
            local_file.parent.mkdir(parents=True)
            local_file.write_bytes(b"A" * 70)

            ledger = gopro_dl.StateLedger(root / "state.json")
            mover = gopro_dl.GoogleDriveApiMover(
                root_folder_id="root_folder_id_123",
                ledger=ledger,
                token_provider=_FakeTokenProvider(),
                retries=1,
                chunk_size=32,
            )

            seen_ranges: list[str] = []
            failed_once = [False]

            def fake_request(method, url, **kwargs):
                if method == "GET" and url.endswith("/files"):
                    return _fake_http_response(200, {"files": []})
                if method == "POST" and "/upload/drive/v3/files" in url:
                    return _fake_http_response(
                        200,
                        {},
                        headers={"Location": "https://upload.example/session/retry"},
                    )
                if method == "POST" and url.endswith("/drive/v3/files"):
                    return _fake_http_response(200, {"id": "sub_2023_05", "name": "2023-05"})
                if method == "PUT" and url == "https://upload.example/session/retry":
                    cr = kwargs["headers"]["Content-Range"]
                    seen_ranges.append(cr)
                    if cr == "bytes 0-31/70":
                        return _fake_http_response(308, headers={"Range": "bytes=0-31"})
                    if cr == "bytes 32-63/70" and not failed_once[0]:
                        failed_once[0] = True
                        return _fake_http_response(503)
                    if cr == "bytes */70":
                        return _fake_http_response(308, headers={"Range": "bytes=0-31"})
                    if cr == "bytes 32-63/70":
                        return _fake_http_response(308, headers={"Range": "bytes=0-63"})
                    if cr == "bytes 64-69/70":
                        return _fake_http_response(
                            200,
                            {"id": "file_456", "name": "GX021808.MP4", "size": "70"},
                        )
                raise AssertionError(f"Unexpected HTTP call: {method} {url} {kwargs}")

            item = gopro_dl.MediaItem(
                id="46y6mN2zMQ6LK",
                filename="GX021808.MP4",
                captured_at="2023-05-30T10:00:00Z",
            )
            fake_session = mock.MagicMock()
            fake_session.request.side_effect = fake_request
            with mock.patch("gopro_dl.time.sleep", return_value=None):
                with mock.patch.object(mover, "_session", return_value=fake_session):
                    _, relpaths = mover.move_item(item, [local_file], staging, flat=False)

            self.assertEqual(
                seen_ranges,
                [
                    "bytes 0-31/70",
                    "bytes 32-63/70",
                    "bytes */70",
                    "bytes 32-63/70",
                    "bytes 64-69/70",
                ],
            )
            self.assertEqual(relpaths, ["2023-05/GX021808.MP4"])
            self.assertFalse(local_file.exists())

    def test_size_mismatch_never_deletes_local_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staging = root / "staging"
            local_file = staging / "2023-05" / "GX031808.MP4"
            local_file.parent.mkdir(parents=True)
            local_file.write_bytes(b"B" * 70)

            ledger = gopro_dl.StateLedger(root / "state.json")
            mover = gopro_dl.GoogleDriveApiMover(
                root_folder_id="root_folder_id_123",
                ledger=ledger,
                token_provider=_FakeTokenProvider(),
                retries=1,
                chunk_size=100,
            )

            def fake_request(method, url, **kwargs):
                if method == "GET" and url.endswith("/files"):
                    return _fake_http_response(200, {"files": []})
                if method == "POST" and "/upload/drive/v3/files" in url:
                    return _fake_http_response(
                        200,
                        {},
                        headers={"Location": "https://upload.example/session/bad"},
                    )
                if method == "POST" and url.endswith("/drive/v3/files"):
                    return _fake_http_response(200, {"id": "sub_2023_05", "name": "2023-05"})
                if method == "PUT" and url == "https://upload.example/session/bad":
                    return _fake_http_response(
                        200,
                        {"id": "file_bad", "name": "GX031808.MP4", "size": "50"},
                    )
                raise AssertionError(f"Unexpected HTTP call: {method} {url} {kwargs}")

            item = gopro_dl.MediaItem(
                id="rdDdNWqOkMN4B",
                filename="GX031808.MP4",
                captured_at="2023-05-30T10:00:00Z",
            )
            fake_session = mock.MagicMock()
            fake_session.request.side_effect = fake_request
            with mock.patch.object(mover, "_session", return_value=fake_session):
                with self.assertRaises(RuntimeError):
                    mover.move_item(item, [local_file], staging, flat=False)

            self.assertTrue(local_file.exists())


class TestCloudPurge(unittest.TestCase):
    def test_purge_refuses_unverified_items_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_file = root / "state.json"
            log_file = root / "download.log"
            cfg_file = root / "missing_config.json"

            ledger = gopro_dl.StateLedger(state_file)
            ledger.mark_done("id1", ["gdrive://x/id1"], "direct+gdrive", relpaths=["2025-09/a.mp4"])

            items = [
                gopro_dl.MediaItem(id="id1", filename="a.mp4", media_type="Video"),
                gopro_dl.MediaItem(id="id2", filename="b.mp4", media_type="Video"),
            ]

            with mock.patch.object(gopro_dl.GoProCloudClient, "validate", return_value={}):
                with mock.patch.object(gopro_dl.GoProCloudClient, "list_media", return_value=items):
                    with mock.patch.object(gopro_dl.GoProCloudClient, "delete_media_batch") as mock_del:
                        rc = gopro_dl.main(
                            [
                                "purge",
                                "--yes",
                                "--token",
                                "fake_tok",
                                "--state-file",
                                str(state_file),
                                "--log-file",
                                str(log_file),
                                "--config",
                                str(cfg_file),
                            ]
                        )
                        mock_del.assert_not_called()

            self.assertEqual(rc, 1)

    def test_purge_requires_yes_when_non_interactive(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_file = root / "state.json"
            log_file = root / "download.log"
            cfg_file = root / "missing_config.json"

            ledger = gopro_dl.StateLedger(state_file)
            ledger.mark_done("id1", ["gdrive://x/id1"], "direct+gdrive", relpaths=["2025-09/a.mp4"])
            items = [gopro_dl.MediaItem(id="id1", filename="a.mp4", media_type="Video")]

            with mock.patch("gopro_dl.sys.stdin.isatty", return_value=False):
                with mock.patch.object(gopro_dl.GoProCloudClient, "validate", return_value={}):
                    with mock.patch.object(gopro_dl.GoProCloudClient, "list_media", return_value=items):
                        with mock.patch.object(gopro_dl.GoProCloudClient, "delete_media_batch") as mock_del:
                            rc = gopro_dl.main(
                                [
                                    "purge",
                                    "--token",
                                    "fake_tok",
                                    "--state-file",
                                    str(state_file),
                                    "--log-file",
                                    str(log_file),
                                    "--config",
                                    str(cfg_file),
                                ]
                            )
                            mock_del.assert_not_called()

            self.assertEqual(rc, 1)

    def test_purge_permanent_deletes_verified_active_and_trashed_items(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_file = root / "state.json"
            log_file = root / "download.log"
            cfg_file = root / "missing_config.json"

            ledger = gopro_dl.StateLedger(state_file)
            ledger.mark_done("id1", ["gdrive://x/id1"], "direct+gdrive", relpaths=["2025-09/a.mp4"])
            ledger.mark_done("id2", ["gdrive://x/id2"], "direct+gdrive", relpaths=["2025-09/b.jpg"])

            active_items = [
                gopro_dl.MediaItem(id="id1", filename="a.mp4", media_type="Video"),
                gopro_dl.MediaItem(id="id2", filename="b.jpg", media_type="Photo"),
            ]
            delete_calls: list[tuple[list[str], bool]] = []

            def fake_delete(ids, permanent=False, retries=3):
                delete_calls.append((list(ids), permanent))

            # First list_media returns active_items, post-purge check returns []
            list_media_seq = [active_items, []]
            # First list_deleted_media returns 1 trashed item, post-purge check returns []
            list_deleted_seq = [[{"id": "id_trash", "filename": "old.mp4"}], []]

            with mock.patch("gopro_dl.time.sleep", return_value=None):
                with mock.patch.object(gopro_dl.GoProCloudClient, "validate", return_value={}):
                    with mock.patch.object(
                        gopro_dl.GoProCloudClient, "list_media", side_effect=list_media_seq
                    ):
                        with mock.patch.object(
                            gopro_dl.GoProCloudClient,
                            "list_deleted_media",
                            side_effect=list_deleted_seq,
                        ):
                            with mock.patch.object(
                                gopro_dl.GoProCloudClient,
                                "delete_media_batch",
                                side_effect=fake_delete,
                            ):
                                rc = gopro_dl.main(
                                    [
                                        "purge",
                                        "--permanent",
                                        "--yes",
                                        "--token",
                                        "fake_tok",
                                        "--state-file",
                                        str(state_file),
                                        "--log-file",
                                        str(log_file),
                                        "--config",
                                        str(cfg_file),
                                    ]
                                )

            self.assertEqual(rc, 0)
            self.assertEqual(delete_calls[0], (["id1", "id2"], False))
            self.assertEqual(delete_calls[1][1], True)
            self.assertEqual(set(delete_calls[1][0]), {"id1", "id2", "id_trash"})


if __name__ == "__main__":
    unittest.main()
