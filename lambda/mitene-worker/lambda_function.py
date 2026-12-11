import json
import logging
import os
import re
import time
from typing import Any

import boto3
from bs4 import BeautifulSoup
import requests
from datetime import datetime

logger = logging.getLogger()
log_level = os.getenv("LOG_LEVEL", "INFO").upper()
logger.setLevel(log_level)

s3 = boto3.client("s3")

MITENE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
)
RATE_LIMIT_HEADERS = (
    "Retry-After",
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "X-RateLimit-Reset",
    "X-RateLimit-Reset-After",
)


def _log_mitene_forbidden_response(response: requests.Response) -> None:
    if response.status_code != 403:
        return

    rate_limit_headers = {
        header: response.headers[header]
        for header in RATE_LIMIT_HEADERS
        if header in response.headers
    }
    logger.warning(
        "Mitene login returned 403: url=%s, response_body=%r, "
        "rate_limit_headers=%s",
        response.url,
        response.text[:1000],
        rate_limit_headers,
    )


def _make_filename(media_file: dict) -> str:
    """メディア情報からダウンロード先のファイル名を生成する

    Args:
        media_file (dict): メディアファイル情報
                          tookAt（ISO形式日時）と contentType を含む

    Returns:
        str: ファイル名（形式: YYYYMMDDHHMMss.{拡張子}）
    """
    captured_at = media_file["tookAt"]
    captured_at_datetime = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    timestamp_str = captured_at_datetime.strftime("%Y%m%d%H%M%S")
    extension = media_file["contentType"].split("/")[-1]
    return f"{timestamp_str}.{extension}"


def _is_within_target_period(
    media_file: dict, target_start_at: datetime, target_end_at: datetime
) -> bool:
    """メディアの撮影日時が対象期間内か判定する。

    対象期間は開始日時を含み、終了日時を含まない。
    """
    captured_at = datetime.fromisoformat(media_file["tookAt"].replace("Z", "+00:00"))
    return target_start_at <= captured_at < target_end_at


def _make_download_url(media_file: dict, base_url: str) -> str:
    """認証が必要なメディア download エンドポイント URL を返す。

    Args:
        media_file (dict): メディアファイル情報（uuid を含む）
        base_url (str): アルバムのベースURL

    Returns:
        str: メディアダウンロード用のURL
    """
    return f"{base_url}/media_files/{media_file['uuid']}/download"


def _find_gon_media_script_text(soup: BeautifulSoup) -> str | None:
    """JavaScript の gon.media オブジェクトを抽出

    Args:
        soup (BeautifulSoup): HTMLパース済みオブジェクト

    Returns:
        str | None: gon.media オブジェクトのJSON文字列、見つからない場合は None
    """
    for script in soup.find_all("script"):
        script_text = script.string
        if not script_text:
            continue
        if "gon.media" not in script_text:
            continue

        match = re.search(r"gon\.media\s*=\s*(\{)", script_text)
        if not match:
            continue

        start = match.start(1)
        depth = 0
        for i in range(start, len(script_text)):
            ch = script_text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return script_text[start : i + 1]

    return None


def _login_to_mitene(album_url: str, password: str) -> requests.Session:
    """CSRF token を取得してログインし、認証済み Session を返す。

    Cookie は返却する Session のみに保持し、ログには出力しない。
    """
    login_url = f"{album_url.rstrip('/')}/login"
    session = requests.Session()
    session.headers.update({"User-Agent": MITENE_USER_AGENT})

    response = session.get(login_url, timeout=30)
    _log_mitene_forbidden_response(response)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    token_input = soup.find("input", {"name": "authenticity_token"})
    if not token_input or not token_input.get("value"):
        raise ValueError("authenticity_token was not found in login page")

    response = session.post(
        login_url,
        data={
            "authenticity_token": token_input["value"],
            "session[password]": password,
            "commit": "ログイン",
        },
        allow_redirects=False,
        timeout=30,
    )
    _log_mitene_forbidden_response(response)
    if response.status_code != 302:
        response.raise_for_status()
        raise requests.exceptions.HTTPError(
            f"Unexpected login response status: {response.status_code}",
            response=response,
        )

    return session


def _fetch_album_page(
    session: requests.Session, page_url: str
) -> BeautifulSoup:
    """認証済み Session でアルバムページを取得してパースする。

    Args:
        session (requests.Session): 認証済み HTTP Session
        page_url (str): アルバムページの URL

    Returns:
        BeautifulSoup: パースされたHTMLオブジェクト

    Raises:
        requests.exceptions.HTTPError: HTTPリクエスト失敗時
    """
    logger.debug(f"Fetching album page: {page_url}")
    response = session.get(page_url, timeout=30)
    logger.debug(f"HTTP status: {response.status_code}")
    response.raise_for_status()
    return BeautifulSoup(response.text, "html.parser")


def _extract_album_data(soup: BeautifulSoup) -> dict:
    """アルバムページから、メディアダウンロードに必要なデータを抽出する

    Args:
        soup (BeautifulSoup): HTMLパース済みオブジェクト

    Returns:
        dict: gon.media オブジェクトのパース済み辞書
              mediaFiles, hasNext 等のキーを含む

    Raises:
        Exception: gon.media が見つからない場合
    """
    json_string = _find_gon_media_script_text(soup)
    if not json_string:
        logger.error("Could not find gon.media in script tags")
        raise Exception("Could not find JavaScript variable 'gon'")
    data = json.loads(json_string)
    logger.debug(f"Extracted album data: {len(data.get('mediaFiles', []))} media files")
    return data


def _download_media_files_to_s3(
    session: requests.Session,
    album_data: dict,
    base_url: str,
    s3_bucket: str,
    target_start_at: datetime,
    target_end_at: datetime,
    s3_prefix: str = "mitene-download",
) -> dict:
    """アルバムデータに基づいて、メディアをダウンロードしてS3に保存する

    Args:
        session (requests.Session): 認証済み HTTP Session
        album_data (dict): アルバムデータ（mediaFiles キーを含む）
        base_url (str): アルバムのベースURL
        s3_bucket (str): S3バケット名
        s3_prefix (str): S3での保存パスプリフィックス（デフォルト: "mitene-download"）

    Returns:
        dict: 処理結果サマリー
              {
                  "total": 総メディア数,
                  "success": 成功数,
                  "failed": 失敗数,
                  "skipped": 対象期間外としてスキップした数,
                  "files": [{"filename": str, "s3_key": str}, ...]
              }
    """
    results: dict[str, Any] = {
        "total": len(album_data["mediaFiles"]),
        "success": 0,
        "failed": 0,
        "skipped": 0,
        "files": [],
    }

    for media_file in album_data["mediaFiles"]:
        try:
            # 旅行の期間のみダウンロードしたい
            # みてねの仕様上期間指定ができないため、期間内の場合のみダウンロードする
            if not _is_within_target_period(
                media_file, target_start_at, target_end_at
            ):
                results["skipped"] += 1
                logger.info(
                    f"Skipped outside target period: {media_file.get('uuid')}"
                )
                continue

            filename = _make_filename(media_file)
            s3_key = f"{s3_prefix}/{filename}"

            media_url = _make_download_url(media_file, base_url)

            logger.info(f"Downloading: {filename}")
            response = session.get(media_url, allow_redirects=True, timeout=30)
            response.raise_for_status()

            # S3にアップロード
            s3.put_object(
                Bucket=s3_bucket,
                Key=s3_key,
                Body=response.content,
                ContentType=media_file.get("contentType", "application/octet-stream"),
                Metadata={
                    "original-filename": filename,
                    "media-uuid": media_file.get("uuid", ""),
                    "media-type": media_file.get("mediaType", ""),
                },
            )

            logger.info(f"Uploaded to S3: s3://{s3_bucket}/{s3_key}")
            results["files"].append({"filename": filename, "s3_key": s3_key})
            results["success"] += 1

            # みてね負荷軽減のため1秒待機
            time.sleep(1)

        except requests.exceptions.HTTPError as e:
            logger.error(
                f"Failed to download/upload {media_file.get('uuid')}: {str(e)}"
            )
            results["failed"] += 1
        except Exception as e:
            logger.error(
                f"Failed to download/upload {media_file.get('uuid')}: {str(e)}"
            )
            results["failed"] += 1

    return results


def lambda_handler(event, context):
    """ワーカーLambda - SQS経由で呼ばれる（batch_size=1固定）

    1メッセージ = 1ページ = 1Lambda実行

    環境変数:
        S3_BUCKET_NAME (str): メディア保存先のS3バケット名（必須）
        MITENE_ALBUM_PASSWORD (str): アルバムログイン用パスワード（必須）

    Returns:
        dict: Lambda実行結果
    """
    logger.info("[mitene-worker] Starting Lambda handler")

    try:
        # 環境変数を取得
        s3_bucket = os.getenv("S3_BUCKET_NAME")
        album_password = os.getenv("MITENE_ALBUM_PASSWORD")

        # 環境変数の検証
        logger.info("Environment variables check:")
        logger.info(f"  S3_BUCKET_NAME: {'SET' if s3_bucket else 'NOT SET'}")
        pwd_status = "SET" if album_password else "NOT SET"
        logger.info(f"  MITENE_ALBUM_PASSWORD: {pwd_status}")

        if not s3_bucket:
            raise ValueError("S3_BUCKET_NAME is not set")
        if not album_password:
            raise ValueError("MITENE_ALBUM_PASSWORD is not set")

        # SQSメッセージから抽出
        logger.debug(f"SQS event records count: {len(event['Records'])}")
        record = event["Records"][0]
        message_body = json.loads(record["body"])
        album_url = message_body["album_url"]
        page = message_body["page"]
        base_url = message_body["base_url"]
        target_start_at = datetime.fromisoformat(
            message_body["target_start_at"].replace("Z", "+00:00")
        )
        target_end_at = datetime.fromisoformat(
            message_body["target_end_at"].replace("Z", "+00:00")
        )
        if target_start_at.tzinfo is None or target_end_at.tzinfo is None:
            raise ValueError("Target period must include a timezone")
        if target_start_at >= target_end_at:
            raise ValueError("target_start_at must be before target_end_at")

        logger.info(f"[Step 1/2] Fetching page {page} from album...")
        logger.debug(f"  album_url: {album_url}")
        logger.debug(f"  page: {page}")
        logger.debug(f"  base_url: {base_url}")
        logger.debug(f"  target_start_at: {target_start_at.isoformat()}")
        logger.debug(f"  target_end_at: {target_end_at.isoformat()}")

        # ログインからメディア取得まで同一 Session を利用する。
        session = _login_to_mitene(album_url, album_password)

        # ページをスクレイプ
        page_url = f"{album_url}?page={page}"
        album_page_soup = _fetch_album_page(session, page_url)
        album_data = _extract_album_data(album_page_soup)
        logger.info("[Step 1/2] ✓ Page fetched and parsed")

        # メディアをダウンロードしてS3に保存
        logger.info("[Step 2/2] Downloading media files to S3...")
        results = _download_media_files_to_s3(
            session,
            album_data,
            base_url,
            s3_bucket,
            target_start_at,
            target_end_at,
            s3_prefix="mitene-download",
        )
        logger.info("[Step 2/2] ✓ Media processing complete")

        logger.info(
            f"[SUCCESS] Page {page} completed: "
            f"{results['success']} success, {results['failed']} failed"
        )

        return {
            "statusCode": 200,
            "body": json.dumps(
                {
                    "message": "Page processed successfully",
                    "page": page,
                    "results": results,
                }
            ),
        }

    except json.JSONDecodeError as e:
        logger.error(f"[FAILED] Failed to parse SQS message: {str(e)}", exc_info=True)
        raise
    except Exception as e:
        logger.error(f"[FAILED] Error in worker: {str(e)}", exc_info=True)
        raise
