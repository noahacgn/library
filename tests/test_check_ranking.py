import io
import json
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from scripts import check_ranking


FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16
FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def ranking_item(rank, star_id, name, image_url=None):
    item = {
        "rank": rank,
        "id": star_id,
        "name": name,
        "url": f"https://www.javlibrary.com/cn/vl_star.php?s={star_id}",
    }
    if image_url is not None:
        item["image_url"] = image_url
    return item


def ranking(ids=None, with_images=True):
    ids = ids or [f"aa{i:03d}" for i in range(1, 21)]
    names_by_id = {
        "aa001": "小松空",
        "aa002": "早坂奏音",
        "aa003": "いち花",
        "new01": "新人一",
        "new02": "新人二",
        "new03": "新人三",
        "new04": "新人四",
        "ret01": "回榜一",
    }
    items = []
    for index, star_id in enumerate(ids, 1):
        image_url = f"https://example.test/{star_id}.jpg" if with_images else None
        items.append(ranking_item(index, star_id, actor_name(star_id, names_by_id), image_url=image_url))
    return items


def actor_name(star_id, names_by_id):
    if star_id in names_by_id:
        return names_by_id[star_id]
    return f"演员{int(star_id[-3:])}"


def html_for(ids=None):
    items = []
    for item in ranking(ids):
        href = f"vl_star.php?s={item['id']}"
        items.append(
            f'<div id="{item["id"]}" class="searchitem">'
            f'<h3>#{item["rank"]} <span style="color:#00ff00;">▲</span></h3>'
            f'<a href="{href}"><table class="portrait"><tbody><tr><td>'
            f'<img src="../img/icn-portrait.jpg" title="{item["image_url"]}">'
            f'</td></tr></tbody></table>{item["name"]}</a></div>'
        )
    return '<html><body><div class="starbox">' + "".join(items) + "</div></body></html>"


def write_state_file(state_path: Path, ids=None, seen_ids=None):
    items = ranking(ids, with_images=False)
    seen = seen_ids if seen_ids is not None else [item["id"] for item in items]
    state_path.write_text(
        json.dumps(
            {
                "source_url": check_ranking.TARGET_URL,
                "checked_at": "old",
                "seen_ids": seen,
                "ranking": items,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


class ParseRankingTests(unittest.TestCase):
    def test_parses_top_20_and_portrait_urls_from_minimal_html(self):
        items = check_ranking.parse_ranking(html_for())

        self.assertEqual(20, len(items))
        self.assertEqual(ranking_item(1, "aa001", "小松空", "https://example.test/aa001.jpg"), items[0])
        self.assertEqual(ranking_item(2, "aa002", "早坂奏音", "https://example.test/aa002.jpg"), items[1])
        self.assertEqual(ranking_item(3, "aa003", "いち花", "https://example.test/aa003.jpg"), items[2])

    def test_extract_image_url_prefers_real_src_and_skips_placeholders(self):
        self.assertEqual(
            "https://pics.dmm.co.jp/mono/actjpgs/a.jpg",
            check_ranking.extract_image_url('<img src="https://pics.dmm.co.jp/mono/actjpgs/a.jpg" title="name">'),
        )
        self.assertEqual(
            "https://pics.dmm.co.jp/mono/actjpgs/b.jpg",
            check_ranking.extract_image_url('<img src="../img/icn-portrait.jpg" title="//pics.dmm.co.jp/mono/actjpgs/b.jpg">'),
        )
        self.assertIsNone(
            check_ranking.extract_image_url('<img src="../img/icn-portrait.jpg" title="https://pics.dmm.co.jp/nowprinting.gif">')
        )
        self.assertIsNone(check_ranking.extract_image_url('<img src="../img/icn-portrait.jpg">'))

    def test_rejects_html_without_starbox(self):
        with self.assertRaisesRegex(check_ranking.RankingError, "starbox"):
            check_ranking.parse_ranking("<html></html>")

    def test_rejects_incomplete_ranking(self):
        with self.assertRaisesRegex(check_ranking.RankingError, "20"):
            check_ranking.parse_ranking(html_for(["aa001", "aa002"]))


class ImageDownloadTests(unittest.TestCase):
    def test_detect_image_subtype(self):
        self.assertEqual("jpeg", check_ranking.detect_image_subtype(FAKE_JPEG))
        self.assertEqual("png", check_ranking.detect_image_subtype(FAKE_PNG))
        self.assertEqual("gif", check_ranking.detect_image_subtype(b"GIF89a1234"))
        self.assertEqual("webp", check_ranking.detect_image_subtype(b"RIFF1234WEBPxxxx"))
        self.assertIsNone(check_ranking.detect_image_subtype(b"<html>blocked</html>"))

    def test_download_image_retries_with_referer_on_403(self):
        seen_headers = []

        def fake_request(url, headers, timeout):
            seen_headers.append(dict(headers))
            if len(seen_headers) == 1:
                raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
            return FAKE_JPEG

        with mock.patch("scripts.check_ranking._request_image_bytes", side_effect=fake_request):
            result = check_ranking.download_image("https://example.test/a.jpg")

        self.assertEqual((FAKE_JPEG, "jpeg"), result)
        self.assertNotIn("Referer", seen_headers[0])
        self.assertEqual(check_ranking.TARGET_URL, seen_headers[1]["Referer"])

    def test_download_image_returns_none_for_non_image_payload(self):
        with (
            mock.patch("scripts.check_ranking._request_image_bytes", return_value=b"<html>403</html>"),
            redirect_stderr(io.StringIO()),
        ):
            result = check_ranking.download_image("https://example.test/a.jpg")

        self.assertIsNone(result)

    def test_fetch_inline_images_skips_failed_or_missing_images(self):
        entries = [
            ranking_item(1, "new01", "新人一", "https://example.test/new01.jpg"),
            ranking_item(2, "new02", "新人二", "https://example.test/fail.jpg"),
            ranking_item(3, "new03", "新人三", None),
        ]

        def downloader(url):
            if url.endswith("new01.jpg"):
                return FAKE_PNG, "png"
            return None

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            images = check_ranking.fetch_inline_images(entries, downloader=downloader)

        self.assertEqual(["new01"], list(images.keys()))
        self.assertEqual("png", images["new01"].subtype)
        self.assertEqual("new01.png", images["new01"].filename)
        self.assertEqual("star-new01@javlibrary-monitor", images["new01"].cid)


class FetchFallbackTests(unittest.TestCase):
    def test_profiles_exclude_unsupported_ultra_premium(self):
        profile_names = [name for name, _ in check_ranking.SCRAPERAPI_PROFILES]

        self.assertEqual(["render+wait_for_starbox", "render", "render+premium"], profile_names)
        for _, params in check_ranking.SCRAPERAPI_PROFILES:
            self.assertNotIn("ultra_premium", params)

    def test_fetch_ranking_html_wraps_timeout_errors(self):
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaisesRegex(check_ranking.RankingError, "timed out"):
                check_ranking.fetch_ranking_html("key")

    def test_fetch_current_ranking_falls_back_after_request_error(self):
        calls = []

        def fetcher(api_key, scraperapi_params, timeout):
            calls.append(scraperapi_params)
            if len(calls) == 1:
                raise check_ranking.RankingError("HTTP 500")
            return html_for()

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            items = check_ranking.fetch_current_ranking("key", fetcher=fetcher)

        self.assertEqual(20, len(items))
        self.assertEqual({"render": "true", "wait_for_selector": ".starbox"}, calls[0])
        self.assertEqual({"render": "true"}, calls[1])

    def test_fetch_current_ranking_falls_back_after_parse_error(self):
        calls = []

        def fetcher(api_key, scraperapi_params, timeout):
            calls.append(scraperapi_params)
            if len(calls) == 1:
                return "<html></html>"
            return html_for()

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            items = check_ranking.fetch_current_ranking("key", fetcher=fetcher)

        self.assertEqual(20, len(items))
        self.assertEqual({"render": "true", "wait_for_selector": ".starbox"}, calls[0])
        self.assertEqual({"render": "true"}, calls[1])

    def test_fetch_current_ranking_retries_all_profiles_after_transient_failures(self):
        calls = []
        sleeps = []
        success_call = len(check_ranking.SCRAPERAPI_PROFILES) + 1

        def fetcher(api_key, scraperapi_params, timeout):
            calls.append(scraperapi_params)
            if len(calls) < success_call:
                raise check_ranking.RankingError("HTTP 500")
            return html_for()

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            items = check_ranking.fetch_current_ranking(
                "key",
                fetcher=fetcher,
                attempts=2,
                retry_delays=(7,),
                sleeper=sleeps.append,
            )

        self.assertEqual(20, len(items))
        self.assertEqual(7, sleeps[0])
        self.assertEqual(success_call, len(calls))


class RankingChangeTests(unittest.TestCase):
    def test_missing_previous_state_initializes_without_email(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "latest.json"
            result = check_ranking.evaluate_ranking(ranking(), state_path)

            self.assertEqual("initialized", result.status)
            self.assertFalse(result.should_send_email)
            self.assertTrue(result.should_write_state)
            self.assertEqual(20, len(result.updated_seen_ids))

    def test_same_ranked_ids_do_not_notify_or_write_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "latest.json"
            write_state_file(state_path)

            result = check_ranking.evaluate_ranking(ranking(), state_path)

            self.assertEqual("unchanged", result.status)
            self.assertFalse(result.should_send_email)
            self.assertFalse(result.should_write_state)

    def test_reorder_without_new_entries_writes_state_without_email(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "latest.json"
            write_state_file(state_path)
            swapped = ranking(["aa002", "aa001"] + [f"aa{i:03d}" for i in range(3, 21)])

            result = check_ranking.evaluate_ranking(swapped, state_path)

            self.assertEqual("reordered", result.status)
            self.assertFalse(result.should_send_email)
            self.assertTrue(result.should_write_state)
            self.assertEqual([], result.first_time_entries)
            self.assertEqual([], result.returning_entries)

    def test_new_entries_split_first_time_and_returning_and_trigger_email(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "latest.json"
            base_ids = [f"aa{i:03d}" for i in range(1, 21)]
            write_state_file(state_path, ids=base_ids, seen_ids=base_ids + ["ret01"])

            new_ids = base_ids[:18] + ["new01", "ret01"]
            result = check_ranking.evaluate_ranking(ranking(new_ids), state_path)

            self.assertEqual("new_entries", result.status)
            self.assertTrue(result.should_send_email)
            self.assertTrue(result.should_write_state)
            self.assertEqual(["new01"], [item["id"] for item in result.first_time_entries])
            self.assertEqual(["ret01"], [item["id"] for item in result.returning_entries])
            self.assertIn("new01", result.updated_seen_ids)
            self.assertIn("ret01", result.updated_seen_ids)

    def test_malformed_state_fails_fast(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "latest.json"
            state_path.write_text(
                json.dumps({"source_url": check_ranking.TARGET_URL, "checked_at": "old", "ranking": [{"rank": 1}]}),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(check_ranking.RankingError, "状态文件"):
                check_ranking.evaluate_ranking(ranking(), state_path)

    def test_missing_seen_ids_fails_fast(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "latest.json"
            state_path.write_text(
                json.dumps(
                    {
                        "source_url": check_ranking.TARGET_URL,
                        "checked_at": "old",
                        "ranking": ranking(with_images=False),
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(check_ranking.RankingError, "seen_ids"):
                check_ranking.evaluate_ranking(ranking(), state_path)

    def test_write_state_persists_seen_ids_and_strips_image_url(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "latest.json"
            items = ranking()
            check_ranking.write_state(items, ["zz999", "aa001", "aa001"], state_path)

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(["aa001", "zz999"], saved["seen_ids"])
            self.assertNotIn("image_url", saved["ranking"][0])


class EmailFormattingTests(unittest.TestCase):
    def test_email_subject_formats_first_time_and_returning(self):
        first_three = [
            ranking_item(1, "new01", "新人一"),
            ranking_item(2, "new02", "新人二"),
            ranking_item(3, "new03", "新人三"),
        ]
        returning_one = [ranking_item(4, "ret01", "回榜一")]

        self.assertEqual(
            "JAVLibrary 新进榜 4 人：新人一、新人二、新人三（+1 回榜）",
            check_ranking.build_email_subject(first_three, returning_one),
        )
        self.assertEqual(
            "JAVLibrary 新进榜 5 人：新人一、新人二、新人三等（+1 回榜）",
            check_ranking.build_email_subject(first_three + [ranking_item(5, "new04", "新人四")], returning_one),
        )
        self.assertEqual(
            "JAVLibrary 新进榜 1 人（回榜）：回榜一",
            check_ranking.build_email_subject([], returning_one),
        )
        self.assertTrue(
            check_ranking.build_email_subject(first_three[:1], [], is_test=True).startswith("[测试] ")
        )

    def test_html_and_mime_message_embed_cid_images_and_keep_top_20(self):
        current = ranking([f"aa{i:03d}" for i in range(1, 19)] + ["new01", "ret01"])
        first_time = [current[18]]
        returning = [current[19]]
        inline_images = {
            "new01": check_ranking.InlineImage(
                star_id="new01",
                cid="star-new01@javlibrary-monitor",
                data=FAKE_JPEG,
                subtype="jpeg",
                filename="new01.jpg",
            )
        }

        plain = check_ranking.build_plain_email_body(first_time, returning, current)
        html = check_ranking.build_html_email_body(first_time, returning, current, inline_images)
        message = check_ranking.build_email_message("me@qq.com", "subject", plain, html, inline_images)

        self.assertIn("首次上榜", plain)
        self.assertIn("重回榜单", plain)
        self.assertIn("当前完整 Top 20", plain)
        self.assertIn("cid:star-new01@javlibrary-monitor", html)
        self.assertIn("#20", html)
        self.assertIn("当前完整 Top 20", html)
        self.assertEqual("multipart/alternative", message.get_content_type())
        related_part = message.get_payload()[1]
        self.assertEqual("multipart/related", related_part.get_content_type())
        image_part = related_part.get_payload()[1]
        self.assertEqual("image/jpeg", image_part.get_content_type())
        self.assertEqual("<star-new01@javlibrary-monitor>", image_part["Content-ID"])

    def test_run_test_email_sends_without_mutating_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "latest.json"
            write_state_file(state_path)
            before = state_path.read_text(encoding="utf-8")
            sent = []

            with (
                mock.patch.dict(
                    "os.environ",
                    {"SCRAPERAPI_KEY": "k", "QQ_EMAIL": "me@qq.com", "QQ_SMTP_AUTH_CODE": "code"},
                ),
                mock.patch("scripts.check_ranking.fetch_current_ranking", return_value=ranking()),
                mock.patch("scripts.check_ranking.send_email", side_effect=lambda s, c, m: sent.append(m)),
                redirect_stdout(io.StringIO()),
            ):
                result = check_ranking.run(
                    state_path=state_path,
                    send_notification=True,
                    test_email=True,
                    image_downloader=lambda url: (FAKE_JPEG, "jpeg"),
                )

            self.assertEqual("test_email", result.status)
            self.assertEqual(1, len(sent))
            self.assertTrue(sent[0]["Subject"].startswith("[测试] "))
            self.assertEqual(before, state_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
