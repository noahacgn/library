from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from html import escape, unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


TARGET_URL = "https://www.javlibrary.com/cn/star_mostfav.php"
SCRAPERAPI_URL = "https://api.scraperapi.com"
JAVLIBRARY_BASE_URL = "https://www.javlibrary.com/cn/"
STATE_PATH = Path("data/latest.json")
EXPECTED_RANKING_SIZE = 20
SMTP_HOST = "smtp.qq.com"
SMTP_PORT = 465
FETCH_ATTEMPTS = 4
FETCH_RETRY_DELAYS_SECONDS = (60, 120, 180)
IMAGE_TIMEOUT_SECONDS = 20
MAX_IMAGE_BYTES = 2 * 1024 * 1024
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PLACEHOLDER_IMAGE_KEYWORDS = ("icn-portrait", "nowprinting")
SCRAPERAPI_PROFILES = (
    ("render+wait_for_starbox", {"render": "true", "wait_for_selector": ".starbox"}),
    ("render", {"render": "true"}),
    ("render+premium", {"render": "true", "premium": "true"}),
)


class RankingError(Exception):
    pass


@dataclass(frozen=True)
class PreviousState:
    ranking: list[dict[str, Any]]
    seen_ids: frozenset[str]


@dataclass(frozen=True)
class InlineImage:
    star_id: str
    cid: str
    data: bytes
    subtype: str
    filename: str


@dataclass(frozen=True)
class EvaluationResult:
    status: str
    should_send_email: bool
    should_write_state: bool
    previous_ranking: list[dict[str, Any]]
    current_ranking: list[dict[str, Any]]
    first_time_entries: list[dict[str, Any]]
    returning_entries: list[dict[str, Any]]
    updated_seen_ids: list[str]


class _PortraitImageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.img_attrs: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "img":
            self.img_attrs.append({key.lower(): (value or "").strip() for key, value in attrs})


def fetch_current_ranking(
    api_key: str,
    timeout: int = 120,
    fetcher: Any | None = None,
    attempts: int = FETCH_ATTEMPTS,
    retry_delays: tuple[int, ...] = FETCH_RETRY_DELAYS_SECONDS,
    sleeper: Any = time.sleep,
) -> list[dict[str, Any]]:
    fetcher = fetcher or fetch_ranking_html
    errors: list[str] = []
    for attempt in range(1, attempts + 1):
        for profile_name, scraperapi_params in SCRAPERAPI_PROFILES:
            try:
                html = fetcher(api_key, scraperapi_params, timeout)
                ranking = parse_ranking(html)
                print(f"抓取成功: 第 {attempt}/{attempts} 次 {profile_name}", flush=True)
                return ranking
            except RankingError as exc:
                message = f"第 {attempt} 次 {profile_name}: {exc}"
                errors.append(message)
                print(f"抓取失败: {message}", file=sys.stderr, flush=True)
        if attempt < attempts:
            delay_index = min(attempt - 1, len(retry_delays) - 1)
            delay = retry_delays[delay_index]
            print(f"第 {attempt}/{attempts} 轮均失败，{delay} 秒后重试...", file=sys.stderr, flush=True)
            sleeper(delay)
    raise RankingError("所有 ScraperAPI 参数组合均失败:\n- " + "\n- ".join(errors))


def fetch_ranking_html(api_key: str, scraperapi_params: dict[str, str] | None = None, timeout: int = 120) -> str:
    request_params = {
        "api_key": api_key,
        "url": TARGET_URL,
    }
    request_params.update(scraperapi_params or SCRAPERAPI_PROFILES[0][1])
    params = urllib.parse.urlencode(request_params)
    request_url = f"{SCRAPERAPI_URL}?{params}"
    request = urllib.request.Request(
        request_url,
        headers={
            "User-Agent": "javlibrary-ranking-monitor/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            body = response.read()
    except urllib.error.HTTPError as exc:
        message = exc.read().decode("utf-8", errors="replace").strip()
        raise RankingError(f"ScraperAPI 请求失败: HTTP {exc.code}. {message}") from exc
    except urllib.error.URLError as exc:
        raise RankingError(f"ScraperAPI 请求失败: {exc.reason}") from exc
    except (TimeoutError, http.client.HTTPException, OSError) as exc:
        raise RankingError(f"ScraperAPI 请求失败: {exc}") from exc

    if status and status >= 400:
        raise RankingError(f"ScraperAPI 请求失败: HTTP {status}")
    return body.decode("utf-8", errors="replace")


def parse_ranking(html: str) -> list[dict[str, Any]]:
    if 'class="starbox"' not in html and "class='starbox'" not in html:
        raise RankingError("页面中未找到 starbox 排行榜容器")

    pattern = re.compile(
        r'<div\s+id=["\'](?P<id>[^"\']+)["\']\s+class=["\']searchitem["\']>\s*'
        r"<h3>(?P<rank_html>.*?)</h3>\s*"
        r'<a\s+href=["\'](?P<href>[^"\']+)["\']>(?P<body>.*?)</a>\s*</div>',
        re.IGNORECASE | re.DOTALL,
    )
    items: list[dict[str, Any]] = []
    for match in pattern.finditer(html):
        rank = parse_rank(match.group("rank_html"))
        raw_body = match.group("body")
        image_url = extract_image_url(raw_body)
        body = remove_table(raw_body)
        name = normalize_text(strip_tags(body))
        if not name:
            raise RankingError(f"排行榜第 {rank} 名缺少演员姓名")
        items.append(
            {
                "rank": rank,
                "id": match.group("id"),
                "name": name,
                "url": absolute_star_url(match.group("href")),
                "image_url": image_url,
            }
        )

    if len(items) != EXPECTED_RANKING_SIZE:
        raise RankingError(f"期望解析到 20 条排行榜数据，实际解析到 {len(items)} 条")

    ranks = [item["rank"] for item in items]
    expected_ranks = list(range(1, EXPECTED_RANKING_SIZE + 1))
    if ranks != expected_ranks:
        raise RankingError(f"排行榜名次不连续: {ranks}")
    return items


def is_placeholder_image(url: str) -> bool:
    lower = url.lower()
    return any(keyword in lower for keyword in PLACEHOLDER_IMAGE_KEYWORDS)


def is_http_url(value: str) -> bool:
    lower = value.lower()
    return lower.startswith("http://") or lower.startswith("https://") or lower.startswith("//")


def extract_image_url(body_html: str) -> str | None:
    parser = _PortraitImageParser()
    parser.feed(body_html)
    for attrs in parser.img_attrs:
        src = attrs.get("src", "")
        if src and is_http_url(src) and not is_placeholder_image(src):
            return absolute_star_url(src)
        for attr_name in ("data-src", "data-original", "title"):
            candidate = attrs.get(attr_name, "")
            if candidate and is_http_url(candidate) and not is_placeholder_image(candidate):
                return absolute_star_url(candidate)
        if src and not is_placeholder_image(src):
            return absolute_star_url(src)
    return None


def parse_rank(rank_html: str) -> int:
    rank_text = normalize_text(strip_tags(rank_html))
    match = re.search(r"#(\d+)", rank_text)
    if not match:
        raise RankingError(f"无法解析排行榜名次: {rank_text}")
    return int(match.group(1))


def strip_tags(value: str) -> str:
    return re.sub(r"<[^>]*>", "", value)


def remove_table(value: str) -> str:
    return re.sub(r"<table\b.*?</table>", "", value, flags=re.IGNORECASE | re.DOTALL)


def normalize_text(value: str) -> str:
    return " ".join(unescape(value).split())


def absolute_star_url(href: str) -> str:
    return urllib.parse.urljoin(JAVLIBRARY_BASE_URL, href)


def detect_image_subtype(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _request_image_bytes(url: str, headers: dict[str, str], timeout: int) -> bytes:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        status = getattr(response, "status", None)
        if status and status >= 400:
            raise urllib.error.HTTPError(url, status, f"HTTP {status}", response.headers, None)
        data = response.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"图片体积超过 {MAX_IMAGE_BYTES} 字节限制")
    return data


def download_image(url: str, timeout: int = IMAGE_TIMEOUT_SECONDS) -> tuple[bytes, str] | None:
    base_headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    try:
        try:
            data = _request_image_bytes(url, base_headers, timeout)
        except urllib.error.HTTPError as exc:
            if exc.code != 403:
                raise
            retry_headers = dict(base_headers)
            retry_headers["Referer"] = TARGET_URL
            data = _request_image_bytes(url, retry_headers, timeout)
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError, ValueError) as exc:
        print(f"头像下载失败 ({url}): {exc}", file=sys.stderr, flush=True)
        return None

    subtype = detect_image_subtype(data)
    if not subtype:
        print(f"头像内容不是有效图片 ({url})", file=sys.stderr, flush=True)
        return None
    return data, subtype


def fetch_inline_images(
    entries: list[dict[str, Any]],
    downloader: Any | None = None,
) -> dict[str, InlineImage]:
    downloader = downloader or download_image
    images: dict[str, InlineImage] = {}
    for item in entries:
        image_url = item.get("image_url")
        if not image_url:
            print(f"未提取到头像链接: {item['name']} ({item['id']})", file=sys.stderr, flush=True)
            continue
        downloaded = downloader(image_url)
        if not downloaded:
            continue
        data, subtype = downloaded
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(item["id"])) or "star"
        ext = "jpg" if subtype == "jpeg" else subtype
        images[item["id"]] = InlineImage(
            star_id=item["id"],
            cid=f"star-{safe_id}@javlibrary-monitor",
            data=data,
            subtype=subtype,
            filename=f"{safe_id}.{ext}",
        )
    print(f"头像准备完成: {len(images)}/{len(entries)} 张", flush=True)
    return images


def load_previous_state(state_path: Path) -> PreviousState | None:
    if not state_path.exists():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RankingError(f"状态文件不是有效 JSON: {state_path}") from exc

    if not isinstance(data, dict):
        raise RankingError(f"状态文件根节点不是对象: {state_path}")

    ranking = data.get("ranking")
    if not isinstance(ranking, list):
        raise RankingError(f"状态文件缺少 ranking 数组: {state_path}")
    validate_state_ranking(ranking, state_path)

    seen_ids = data.get("seen_ids")
    if not isinstance(seen_ids, list) or not all(isinstance(item, str) and item for item in seen_ids):
        raise RankingError(f"状态文件缺少有效的 seen_ids 字符串数组: {state_path}")

    return PreviousState(
        ranking=ranking,
        seen_ids=frozenset(seen_ids) | set(ranked_ids(ranking)),
    )


def validate_state_ranking(ranking: list[dict[str, Any]], state_path: Path) -> None:
    if len(ranking) != EXPECTED_RANKING_SIZE:
        raise RankingError(f"状态文件 ranking 应包含 20 条数据: {state_path}")
    required_keys = {"rank", "id", "name", "url"}
    for index, item in enumerate(ranking, 1):
        if not isinstance(item, dict):
            raise RankingError(f"状态文件 ranking 第 {index} 条不是对象: {state_path}")
        missing_keys = sorted(required_keys - set(item))
        if missing_keys:
            raise RankingError(f"状态文件 ranking 第 {index} 条缺少字段 {', '.join(missing_keys)}: {state_path}")


def evaluate_ranking(current_ranking: list[dict[str, Any]], state_path: Path = STATE_PATH) -> EvaluationResult:
    previous_state = load_previous_state(state_path)
    current_ids = ranked_ids(current_ranking)
    if previous_state is None:
        return EvaluationResult(
            status="initialized",
            should_send_email=False,
            should_write_state=True,
            previous_ranking=[],
            current_ranking=current_ranking,
            first_time_entries=[],
            returning_entries=[],
            updated_seen_ids=sorted(set(current_ids)),
        )

    previous_ids = ranked_ids(previous_state.ranking)
    updated_seen_ids = sorted(previous_state.seen_ids | set(current_ids))
    if previous_ids == current_ids:
        return EvaluationResult(
            status="unchanged",
            should_send_email=False,
            should_write_state=False,
            previous_ranking=previous_state.ranking,
            current_ranking=current_ranking,
            first_time_entries=[],
            returning_entries=[],
            updated_seen_ids=updated_seen_ids,
        )

    previous_id_set = set(previous_ids)
    entered = [item for item in current_ranking if item["id"] not in previous_id_set]
    if not entered:
        return EvaluationResult(
            status="reordered",
            should_send_email=False,
            should_write_state=True,
            previous_ranking=previous_state.ranking,
            current_ranking=current_ranking,
            first_time_entries=[],
            returning_entries=[],
            updated_seen_ids=updated_seen_ids,
        )

    first_time_entries = [item for item in entered if item["id"] not in previous_state.seen_ids]
    returning_entries = [item for item in entered if item["id"] in previous_state.seen_ids]
    return EvaluationResult(
        status="new_entries",
        should_send_email=True,
        should_write_state=True,
        previous_ranking=previous_state.ranking,
        current_ranking=current_ranking,
        first_time_entries=first_time_entries,
        returning_entries=returning_entries,
        updated_seen_ids=updated_seen_ids,
    )


def ranked_ids(ranking: list[dict[str, Any]]) -> list[str]:
    return [str(item.get("id", "")) for item in ranking]


def write_state(
    current_ranking: list[dict[str, Any]],
    seen_ids: list[str],
    state_path: Path = STATE_PATH,
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    persisted_ranking = [
        {
            "rank": item["rank"],
            "id": item["id"],
            "name": item["name"],
            "url": item["url"],
        }
        for item in current_ranking
    ]
    state = {
        "source_url": TARGET_URL,
        "checked_at": datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "seen_ids": sorted(set(seen_ids)),
        "ranking": persisted_ranking,
    }
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def build_email_subject(
    first_time_entries: list[dict[str, Any]],
    returning_entries: list[dict[str, Any]],
    is_test: bool = False,
) -> str:
    total = len(first_time_entries) + len(returning_entries)
    prefix = "[测试] " if is_test else ""
    if first_time_entries:
        names = "、".join(item["name"] for item in first_time_entries[:3])
        if len(first_time_entries) > 3:
            names += "等"
        suffix = f"（+{len(returning_entries)} 回榜）" if returning_entries else ""
        return f"{prefix}JAVLibrary 新进榜 {total} 人：{names}{suffix}"

    names = "、".join(item["name"] for item in returning_entries[:3])
    if len(returning_entries) > 3:
        names += "等"
    return f"{prefix}JAVLibrary 新进榜 {total} 人（回榜）：{names}"


def build_plain_email_body(
    first_time_entries: list[dict[str, Any]],
    returning_entries: list[dict[str, Any]],
    current_ranking: list[dict[str, Any]],
) -> str:
    total = len(first_time_entries) + len(returning_entries)
    first_time_ids = {item["id"] for item in first_time_entries}
    returning_ids = {item["id"] for item in returning_entries}

    sections: list[str] = [f"JAVLibrary 演员排行榜有 {total} 位新进榜演员。"]

    new_lines: list[str] = []
    if first_time_entries:
        new_lines.append("首次上榜:")
        for item in first_time_entries:
            new_lines.append(f"- #{item['rank']} {item['name']} ({item['id']})\n  {item['url']}")
    if returning_entries:
        if new_lines:
            new_lines.append("")
        new_lines.append("重回榜单:")
        for item in returning_entries:
            new_lines.append(f"- #{item['rank']} {item['name']} ({item['id']})\n  {item['url']}")
    if new_lines:
        sections.append("\n".join(new_lines))

    ranking_lines: list[str] = []
    for item in current_ranking:
        tag = ""
        if item["id"] in first_time_ids:
            tag = " [首次上榜]"
        elif item["id"] in returning_ids:
            tag = " [重回榜单]"
        ranking_lines.append(f"#{item['rank']} {item['name']}{tag} ({item['id']})\n{item['url']}")
    sections.append("当前完整 Top 20:\n" + "\n\n".join(ranking_lines))
    sections.append(f"来源: {TARGET_URL}")
    return "\n\n".join(sections)


def _render_entry_card_html(
    item: dict[str, Any],
    is_first_time: bool,
    inline_image: InlineImage | None,
) -> str:
    name = escape(str(item["name"]), quote=True)
    star_id = escape(str(item["id"]), quote=True)
    url = escape(str(item["url"]), quote=True)
    rank = item["rank"]

    if is_first_time:
        badge_text = "首次上榜"
        badge_style = "background:#fef2f2;color:#dc2626;border:1px solid #fecaca;"
    else:
        badge_text = "重回榜单"
        badge_style = "background:#eff6ff;color:#2563eb;border:1px solid #bfdbfe;"

    if inline_image is not None:
        cid = escape(inline_image.cid, quote=True)
        avatar_html = (
            f'<a href="{url}" style="text-decoration:none;">'
            f'<img src="cid:{cid}" alt="{name}" width="84" '
            f'style="display:block;width:84px;height:auto;border-radius:6px;border:1px solid #e5e7eb;">'
            f"</a>"
        )
    else:
        avatar_html = (
            f'<a href="{url}" style="text-decoration:none;">'
            f'<div style="width:84px;height:84px;line-height:84px;text-align:center;'
            f'background:#f3f4f6;color:#6b7280;font-size:18px;font-weight:700;'
            f'border-radius:6px;border:1px solid #e5e7eb;">#{rank}</div>'
            f"</a>"
        )

    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:separate;background:#ffffff;border:1px solid #e5e7eb;'
        'border-radius:10px;margin-bottom:12px;">'
        "<tr>"
        '<td width="98" valign="top" style="padding:12px 0 12px 12px;">'
        f"{avatar_html}"
        "</td>"
        '<td valign="middle" style="padding:12px 14px;">'
        f'<div style="margin-bottom:6px;">'
        f'<span style="display:inline-block;padding:2px 8px;font-size:12px;font-weight:600;'
        f'border-radius:999px;{badge_style}">{badge_text}</span>'
        f"</div>"
        f'<div style="font-size:17px;font-weight:700;color:#111827;margin-bottom:4px;">'
        f'<a href="{url}" style="color:#111827;text-decoration:none;">#{rank} {name}</a>'
        f"</div>"
        f'<div style="font-size:12px;color:#6b7280;margin-bottom:8px;">ID: {star_id}</div>'
        f'<div><a href="{url}" style="font-size:13px;color:#2563eb;text-decoration:none;font-weight:600;">'
        f"查看作品页 &rarr;</a></div>"
        "</td>"
        "</tr>"
        "</table>"
    )


def build_html_email_body(
    first_time_entries: list[dict[str, Any]],
    returning_entries: list[dict[str, Any]],
    current_ranking: list[dict[str, Any]],
    inline_images: dict[str, InlineImage],
) -> str:
    total = len(first_time_entries) + len(returning_entries)
    first_time_ids = {item["id"] for item in first_time_entries}
    returning_ids = {item["id"] for item in returning_entries}

    cards: list[str] = []
    for item in first_time_entries:
        cards.append(_render_entry_card_html(item, True, inline_images.get(item["id"])))
    for item in returning_entries:
        cards.append(_render_entry_card_html(item, False, inline_images.get(item["id"])))

    ranking_rows: list[str] = []
    for item in current_ranking:
        name = escape(str(item["name"]), quote=True)
        star_id = escape(str(item["id"]), quote=True)
        url = escape(str(item["url"]), quote=True)
        tag_html = ""
        if item["id"] in first_time_ids:
            tag_html = (
                ' <span style="font-size:11px;color:#dc2626;background:#fef2f2;'
                'padding:1px 6px;border-radius:4px;">首次上榜</span>'
            )
        elif item["id"] in returning_ids:
            tag_html = (
                ' <span style="font-size:11px;color:#2563eb;background:#eff6ff;'
                'padding:1px 6px;border-radius:4px;">重回榜单</span>'
            )
        ranking_rows.append(
            "<tr>"
            f'<td width="42" style="padding:6px 8px;border-bottom:1px solid #f3f4f6;'
            f'font-size:13px;font-weight:600;color:#6b7280;">#{item["rank"]}</td>'
            f'<td style="padding:6px 8px;border-bottom:1px solid #f3f4f6;font-size:14px;">'
            f'<a href="{url}" style="color:#111827;text-decoration:none;">{name}</a>{tag_html}</td>'
            f'<td width="72" align="right" style="padding:6px 8px;border-bottom:1px solid #f3f4f6;'
            f'font-size:12px;color:#9ca3af;">{star_id}</td>'
            "</tr>"
        )

    source_url = escape(TARGET_URL, quote=True)
    subtitle = f"本期新进榜 {total} 人（首次上榜 {len(first_time_entries)} 人 / 重回榜单 {len(returning_entries)} 人）"
    return (
        '<!doctype html><html><body style="margin:0;padding:16px;background:#f6f7f9;'
        'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'PingFang SC\',\'Microsoft YaHei\',sans-serif;'
        'color:#111827;">'
        '<div style="max-width:600px;margin:0 auto;">'
        '<div style="margin-bottom:16px;">'
        '<div style="font-size:20px;font-weight:700;color:#111827;margin-bottom:4px;">JAVLibrary 新进榜通知</div>'
        f'<div style="font-size:13px;color:#6b7280;">{escape(subtitle, quote=True)}</div>'
        "</div>"
        + "".join(cards)
        + '<div style="margin-top:20px;background:#ffffff;border:1px solid #e5e7eb;'
        'border-radius:10px;padding:14px;">'
        '<div style="font-size:15px;font-weight:700;color:#111827;margin-bottom:8px;">当前完整 Top 20</div>'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;">'
        + "".join(ranking_rows)
        + "</table>"
        "</div>"
        '<div style="margin-top:14px;font-size:12px;color:#9ca3af;text-align:center;">'
        f'来源：<a href="{source_url}" style="color:#6b7280;text-decoration:none;">{source_url}</a>'
        "</div>"
        "</div></body></html>"
    )


def build_email_message(
    sender: str,
    subject: str,
    plain_body: str,
    html_body: str,
    inline_images: dict[str, InlineImage],
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = sender
    message["Subject"] = subject
    message.set_content(plain_body)
    message.add_alternative(html_body, subtype="html")
    html_part = message.get_payload()[-1]
    for image in inline_images.values():
        html_part.add_related(
            image.data,
            maintype="image",
            subtype=image.subtype,
            cid=f"<{image.cid}>",
            filename=image.filename,
        )
    return message


def send_email(sender: str, auth_code: str, message: EmailMessage) -> None:
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=60) as smtp:
            smtp.login(sender, auth_code)
            smtp.send_message(message)
    except smtplib.SMTPException as exc:
        raise RankingError(f"QQ 邮箱 SMTP 发送失败: {exc}") from exc
    except OSError as exc:
        raise RankingError(f"QQ 邮箱 SMTP 连接失败: {exc}") from exc


def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RankingError(f"缺少环境变量 {name}")
    return value


def run(
    state_path: Path = STATE_PATH,
    send_notification: bool = True,
    test_email: bool = False,
    image_downloader: Any | None = None,
) -> EvaluationResult:
    api_key = require_env("SCRAPERAPI_KEY")
    email = require_env("QQ_EMAIL")
    auth_code = require_env("QQ_SMTP_AUTH_CODE")

    current_ranking = fetch_current_ranking(api_key)
    result = evaluate_ranking(current_ranking, state_path)

    if test_email:
        first_time_entries = result.first_time_entries
        returning_entries = result.returning_entries
        if not first_time_entries and not returning_entries:
            first_time_entries = current_ranking[:3]
            returning_entries = current_ranking[3:4]
        entries = first_time_entries + returning_entries
        inline_images = fetch_inline_images(entries, downloader=image_downloader)
        if send_notification:
            subject = build_email_subject(first_time_entries, returning_entries, is_test=True)
            plain_body = build_plain_email_body(first_time_entries, returning_entries, current_ranking)
            html_body = build_html_email_body(first_time_entries, returning_entries, current_ranking, inline_images)
            message = build_email_message(email, subject, plain_body, html_body, inline_images)
            send_email(email, auth_code, message)
        return EvaluationResult(
            status="test_email",
            should_send_email=True,
            should_write_state=False,
            previous_ranking=result.previous_ranking,
            current_ranking=current_ranking,
            first_time_entries=first_time_entries,
            returning_entries=returning_entries,
            updated_seen_ids=result.updated_seen_ids,
        )

    if result.should_send_email and send_notification:
        entries = result.first_time_entries + result.returning_entries
        inline_images = fetch_inline_images(entries, downloader=image_downloader)
        subject = build_email_subject(result.first_time_entries, result.returning_entries)
        plain_body = build_plain_email_body(result.first_time_entries, result.returning_entries, current_ranking)
        html_body = build_html_email_body(
            result.first_time_entries,
            result.returning_entries,
            current_ranking,
            inline_images,
        )
        message = build_email_message(email, subject, plain_body, html_body, inline_images)
        send_email(email, auth_code, message)

    if result.should_write_state:
        write_state(result.current_ranking, result.updated_seen_ids, state_path)

    return result


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="检查 JAVLibrary 演员排行榜新进榜并发送 QQ 图文邮件通知。")
    parser.add_argument("--state-path", default=str(STATE_PATH), help="排行榜状态文件路径。")
    parser.add_argument("--no-email", action="store_true", help="检测变化但不发送邮件，用于本地调试。")
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="抓取实时榜单并发送一封测试图文邮件，不更新状态文件。",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    try:
        result = run(
            Path(args.state_path),
            send_notification=not args.no_email,
            test_email=args.test_email,
        )
    except RankingError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    print(f"完成: {result.status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
