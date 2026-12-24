"""RSS -> Threads. Default is read-only; only the scheduled workflow uses --publish.

The remote Git journal is written before each irreversible publish request.
An ambiguous request is held for human reconciliation, never retried blindly.
"""
import argparse
import errno
import html
import http.client
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RSS_URL = "https://jcview.com/rss"
TISTORY_HOST = "my-view-5452.tistory.com"
FALLBACK_RSS_URL = f"https://{TISTORY_HOST}/rss"
EXPECTED_USERNAME = "nue_day.note"
STATE_FILE = "state/last_published.txt"
JOURNAL_FILE = "state/publish_history.json"
RSS_ATTEMPTS = 4  # initial request + at most three retries
RSS_TIMEOUT = 30  # socket connect/read timeout (seconds)
API_TIMEOUT = 30
MAX_RSS_BYTES = 5 * 1024 * 1024
MAX_BACKOFF = 90
ACTIVE = {"reserved", "main_ready", "main_publishing", "main_published",
          "reply_ready", "reply_publishing"}
UNCERTAIN = {"main_publishing", "reply_publishing"}
TERMINAL = {"legacy_skipped", "published"}


class PublishError(RuntimeError):
    """Safe diagnostic; never include raw API responses or credentials."""


@dataclass(frozen=True)
class Post:
    key: str
    title: str
    link: str
    timestamp: int
    number: int | None


def canonical_url(value):
    try:
        u = urllib.parse.urlsplit(html.unescape(value.strip()))
        if (u.scheme not in {"https", "http"} or u.hostname not in {"jcview.com", "www.jcview.com", TISTORY_HOST}
                or u.username or u.password or u.port not in {None, 80, 443} or not u.path.strip("/")):
            raise ValueError()
        path = urllib.parse.quote(urllib.parse.unquote(u.path.rstrip("/")), safe="/-._~")
        return "https://jcview.com" + path
    except (ValueError, AttributeError):
        raise PublishError("[RSS_PARSE_ERROR] jcview.com 게시글 주소가 잘못되었습니다.") from None


def parse_date(value):
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            raise ValueError()
        return int(date.timestamp())
    except (ValueError, TypeError, OverflowError):
        raise PublishError("[RSS_PARSE_ERROR] 게시일(pubDate)이 잘못되었습니다.") from None


def parse_rss(raw):
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise PublishError("[RSS_PARSE_ERROR] RSS XML 파싱 실패") from None
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise PublishError("[RSS_PARSE_ERROR] RSS channel 없음")
    posts = {}
    for item in channel.findall("item"):
        title = html.unescape(item.findtext("title", "").strip())
        link = canonical_url(item.findtext("link", ""))
        if not title:
            raise PublishError("[RSS_PARSE_ERROR] 게시글 제목 없음")
        timestamp = parse_date(item.findtext("pubDate", ""))
        guid = item.findtext("guid", "").strip()
        # Tistory provides a stable numeric GUID, including when the slug changes.
        number = None
        if guid:
            try:
                canonical_guid = canonical_url(guid)
                path = urllib.parse.urlsplit(canonical_guid).path.strip("/")
                if path.isdecimal():
                    number = int(path)
            except PublishError:
                pass
        key = f"https://jcview.com/{number}" if number is not None else link
        post = Post(key, title, link, timestamp, number)
        if key in posts and posts[key] != post:
            raise PublishError("[RSS_PARSE_ERROR] 동일 GUID에 서로 다른 항목")
        posts[key] = post
    return sorted(posts.values(), key=lambda p: (p.timestamp, p.number or 0, p.key))


def network_kind(exc):
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "TLS_CERTIFICATE", False
    if isinstance(reason, ssl.SSLError):
        return "TLS", False
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "TIMEOUT", True
    if isinstance(reason, socket.gaierror):
        return "DNS", reason.errno == socket.EAI_AGAIN
    if isinstance(reason, (http.client.RemoteDisconnected, http.client.IncompleteRead, ConnectionError)):
        return "CONNECTION", True
    if isinstance(reason, OSError):
        return "NETWORK", reason.errno in {errno.ECONNRESET, errno.ECONNREFUSED, errno.ETIMEDOUT,
                                           errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EPIPE}
    return "NETWORK", False


def retry_after(headers, now=None):
    value = headers.get("Retry-After") if headers else None
    if not value:
        return None
    try:
        return max(0, int(value))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                return None
            return max(0, int((date - (now or datetime.now(timezone.utc))).total_seconds()) + 1)
        except (ValueError, TypeError, OverflowError):
            return None


def fetch_rss(url, opener=urllib.request.urlopen, sleep=time.sleep):
    print(f"[RSS_CHECK] RSS 확인 중: {url}", flush=True)
    current_url = url
    for attempt in range(1, RSS_ATTEMPTS + 1):
        request = urllib.request.Request(current_url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/rss+xml, application/xml, text/xml"})
        delay = min(MAX_BACKOFF, 2 ** attempt)
        may_switch = False
        try:
            with opener(request, timeout=RSS_TIMEOUT) as response:
                raw = response.read(MAX_RSS_BYTES + 1)
            if len(raw) > MAX_RSS_BYTES:
                raise PublishError("[RSS_READ_ERROR] RSS 크기 제한 초과")
            posts = parse_rss(raw)
            print(f"[RSS_OK] RSS 연결 및 파싱 성공: {len(posts)}개 ({current_url})", flush=True)
            return posts
        except urllib.error.HTTPError as exc:
            status = exc.code
            kind = f"HTTP_{status}"
            temporary = status in {408, 429, 500, 502, 503, 504}
            requested = retry_after(exc.headers)
            exc.close()
            if requested is not None and status in {429, 503}:
                delay = max(delay, requested)
            # Never bypass a rate limit or a server-requested wait.
            may_switch = temporary and status != 429 and requested is None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            kind, temporary = network_kind(exc)
            may_switch = temporary
        print(f"[RSS_ATTEMPT_FAILED] {attempt}/{RSS_ATTEMPTS} {kind}", flush=True)
        if not temporary or attempt == RSS_ATTEMPTS or delay > MAX_BACKOFF:
            raise PublishError(f"[RSS_FETCH_FAILED] {kind}; attempt={attempt}") from None
        if may_switch and attempt >= 2 and current_url == RSS_URL:
            current_url = FALLBACK_RSS_URL
            print(f"[RSS_FALLBACK] 검증된 동일 티스토리 원본 RSS로 전환: {current_url}", flush=True)
        print(f"[RSS_RETRY] {delay}초 후 재시도", flush=True)
        sleep(delay)
    raise AssertionError("unreachable")


def record_for(post, status):
    return {"status": status, "title": post.title, "link": post.link,
            "timestamp": post.timestamp, "number": post.number}


def load_initial(posts, legacy):
    # Do not backfill historical items on deployment. Only items newer than the
    # existing marker are eligible; a missing marker must be reconciled manually.
    if not legacy:
        raise PublishError("[STATE_ERROR] 기존 발행 기준이 없습니다. 최초 기준 확인 필요")
    baseline = next((p for p in posts if p.link == canonical_url(legacy)
                     or p.key == canonical_url(legacy)), None)
    if baseline is None:
        raise PublishError("[STATE_ERROR] RSS에서 기존 발행 기준을 찾지 못했습니다. 자동 재게시 차단")
    old = {p.key: record_for(p, "legacy_skipped") for p in posts
           if p.timestamp <= baseline.timestamp
           or (p.number is not None and baseline.number is not None and p.number <= baseline.number)}
    return {"version": 1, "cutoff": baseline.timestamp, "baseline_number": baseline.number,
            "records": old}


def validate_journal(journal):
    if not isinstance(journal, dict) or journal.get("version") != 1:
        raise PublishError("[STATE_ERROR] 지원하지 않는 상태 파일 형식")
    if not isinstance(journal.get("cutoff"), int) or not isinstance(journal.get("records"), dict):
        raise PublishError("[STATE_ERROR] 상태 파일 구조 오류")
    active = 0
    for key, rec in journal["records"].items():
        if (not isinstance(key, str) or not isinstance(rec, dict)
                or rec.get("status") not in ACTIVE | TERMINAL
                or not isinstance(rec.get("title"), str) or not rec["title"]
                or not isinstance(rec.get("link"), str)
                or not isinstance(rec.get("timestamp"), int)):
            raise PublishError("[STATE_ERROR] 손상된 게시 이력")
        if canonical_url(rec["link"]) != rec["link"]:
            raise PublishError("[STATE_ERROR] 게시 이력 URL 오류")
        status = rec["status"]
        for fields, statuses in [
            (("main_container",), {"main_ready", "main_publishing", "main_published", "reply_ready", "reply_publishing", "published"}),
            (("main_id",), {"main_published", "reply_ready", "reply_publishing", "published"}),
            (("reply_container",), {"reply_ready", "reply_publishing", "published"}),
            (("reply_id",), {"published"}),
        ]:
            if status in statuses and any(not valid_id(rec.get(f)) for f in fields):
                raise PublishError("[STATE_ERROR] 게시 체크포인트 ID 누락")
        active += status in ACTIVE
    if active > 1:
        raise PublishError("[STATE_ERROR] 진행 중인 게시 기록이 여러 개입니다.")
    number = journal.get("baseline_number")
    if number is not None and not isinstance(number, int):
        raise PublishError("[STATE_ERROR] 기준 GUID 오류")


def valid_id(value):
    return isinstance(value, str) and value.isdecimal()


def choose_post(posts, journal):
    records = journal["records"]
    known_links = {r["link"] for r in records.values()}
    baseline_number = journal.get("baseline_number")
    candidates = [p for p in posts if p.key not in records and p.link not in known_links
                  and p.timestamp > journal["cutoff"]
                  and (p.number is None or baseline_number is None or p.number > baseline_number)]
    return candidates[0] if candidates else None  # oldest eligible first; one per run


class GitStore:
    def __init__(self, root=ROOT):
        self.root = Path(root)

    def load(self):
        path = self.root / JOURNAL_FILE
        if not path.exists():
            return None
        try:
            journal = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise PublishError("[STATE_ERROR] 상태 파일 읽기 실패") from None
        validate_journal(journal)
        return journal

    def legacy(self):
        try:
            return (self.root / STATE_FILE).read_text(encoding="utf-8").strip()
        except OSError:
            raise PublishError("[STATE_ERROR] 기존 발행 상태 읽기 실패") from None

    def git(self, *args):
        try:
            result = subprocess.run(["git", *args], cwd=self.root, capture_output=True,
                                    text=True, timeout=60, check=True)
            return result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            # Git output can include authentication data. Do not print it.
            raise PublishError(f"[STATE_SAVE_FAILED] git {args[0]} 실패; 이후 게시 중단") from None

    def verify_current(self):
        self.git("fetch", "origin", "main")
        if self.git("rev-parse", "HEAD") != self.git("rev-parse", "FETCH_HEAD"):
            raise PublishError("[STATE_SAVE_FAILED] 원격 main과 불일치; 이후 게시 중단")
        if self.git("status", "--porcelain", "--", JOURNAL_FILE, STATE_FILE):
            raise PublishError("[STATE_SAVE_FAILED] 상태 파일에 미커밋 변경이 있습니다.")

    def save(self, journal, last=None):
        validate_journal(journal)
        try:
            path = self.root / JOURNAL_FILE
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(journal, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            tmp.replace(path)
            files = [JOURNAL_FILE]
            if last is not None:
                path = self.root / STATE_FILE
                tmp = path.with_suffix(".tmp")
                tmp.write_text(last + "\n", encoding="utf-8")
                tmp.replace(path)
                files.append(STATE_FILE)
        except OSError:
            raise PublishError("[STATE_SAVE_FAILED] 상태 파일 쓰기 실패") from None
        self.git("add", "--", *files)
        self.git("commit", "-m", "chore: Threads publication checkpoint [skip ci]", "--", *files)
        self.git("push", "origin", "HEAD:refs/heads/main")
        print("[STATE_SAVED] 원격 상태 저장 성공", flush=True)


class ThreadsAPI:
    def __init__(self, token, opener=urllib.request.urlopen):
        if not token:
            raise PublishError("[THREADS_CONFIG_ERROR] THREADS_LONG_TOKEN 설정 필요")
        self.token = token
        self.opener = opener
        self.user_id = None

    def request(self, stage, path, params, method="POST"):
        params = dict(params, access_token=self.token)
        if method == "GET":
            url = f"https://graph.threads.net/v1.0/{path}?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(url)
        else:
            req = urllib.request.Request(f"https://graph.threads.net/v1.0/{path}",
                                         data=urllib.parse.urlencode(params).encode(), method="POST")
        try:
            with self.opener(req, timeout=API_TIMEOUT) as response:
                result = json.loads(response.read(1024 * 1024))
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                error = json.loads(exc.read(65536)).get("error", {})
                details = " ".join(f"{k}={error[k]}" for k in ("code", "error_subcode")
                                   if isinstance(error.get(k), int))
            except (ValueError, AttributeError, TypeError, OSError):
                details = ""
            exc.close()
            raise PublishError(f"[THREADS_API_ERROR] {stage} HTTP {status} {details}".rstrip()) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            kind, _ = network_kind(exc)
            raise PublishError(f"[THREADS_API_ERROR] {stage} {kind}") from None
        except (ValueError, UnicodeError):
            raise PublishError(f"[THREADS_API_ERROR] {stage} 응답 파싱 오류") from None
        if not isinstance(result, dict) or not valid_id(result.get("id")):
            raise PublishError(f"[THREADS_API_ERROR] {stage} 응답 ID 없음")
        return result

    def identify(self):
        result = self.request("account", "me", {"fields": "id,username"}, "GET")
        if str(result.get("username", "")).lower() != EXPECTED_USERNAME:
            raise PublishError("[THREADS_ACCOUNT_ERROR] 대상 계정 불일치; 게시 중단")
        self.user_id = result["id"]
        print("[THREADS_ACCOUNT_OK] 대상 계정 확인", flush=True)

    def create(self, text, reply_to=None):
        params = {"media_type": "TEXT", "text": text}
        if reply_to:
            params["reply_to_id"] = reply_to
        return self.request("create_reply" if reply_to else "create_main",
                            f"{self.user_id}/threads", params)["id"]

    def publish(self, creation_id):
        # Never retry a write automatically; timeout could mean success remotely.
        return self.request("publish", f"{self.user_id}/threads_publish",
                            {"creation_id": creation_id})["id"]


def run(posts, store, api_factory, dry_run=True, sleep=time.sleep):
    journal = store.load()
    if journal is None:
        if not posts:
            print("[NO_NEW_POST] RSS에 게시글 없음")
            return
        journal = load_initial(posts, store.legacy())
        print("[STATE_MIGRATION] 기존 게시 기준과 과거 RSS 항목 보존")
        if not dry_run:
            store.save(journal)
    records = journal["records"]
    active = [(k, r) for k, r in records.items() if r["status"] in ACTIVE]
    if active:
        key, rec = active[0]
        print(f"[RESUME] {key} status={rec['status']}", flush=True)
        if rec["status"] in UNCERTAIN:
            raise PublishError("[RECONCILE_REQUIRED] 이전 게시 결과 불명확: " + key +
                               " / " + rec["status"] + "; 재발행 차단")
        if dry_run:
            print("[DRY_RUN] 진행 상태만 확인; API 요청 및 저장 없음")
            return
    else:
        post = choose_post(posts, journal)
        if post is None:
            print("[NO_NEW_POST] 이미 처리한 글 또는 새 글 없음")
            return
        print(f"[NEW_POST] {post.key} {post.title}", flush=True)
        if dry_run:
            print("[DRY_RUN] 게시 대상만 확인; API 요청 및 저장 없음")
            return
        key, rec = post.key, record_for(post, "reserved")
        records[key] = rec
        store.save(journal)
    api = api_factory()
    api.identify()

    def checkpoint(status, **extra):
        rec.update(extra, status=status)
        store.save(journal, last=rec["link"] if status == "published" else None)

    if rec["status"] == "reserved":
        cid = api.create(rec["title"])  # existing title-only main post
        checkpoint("main_ready", main_container=cid)
    if rec["status"] == "main_ready":
        sleep(30)  # preserve existing container processing wait
        checkpoint("main_publishing")  # durable before irreversible request
        mid = api.publish(rec["main_container"])
        checkpoint("main_published", main_id=mid)
        print("[THREADS_MAIN_PUBLISHED] 본문 발행 성공", flush=True)
    if rec["status"] == "main_published":
        cid = api.create(rec["link"], reply_to=rec["main_id"])
        checkpoint("reply_ready", reply_container=cid)
    if rec["status"] == "reply_ready":
        sleep(30)
        checkpoint("reply_publishing")
        rid = api.publish(rec["reply_container"])
        checkpoint("published", reply_id=rid)
        print("[THREADS_PUBLISHED] 본문 및 링크 댓글 발행 성공; 원격 상태 저장 완료", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="RSS and state only (default)")
    modes.add_argument("--publish", action="store_true", help="scheduled workflow only")
    args = parser.parse_args(argv)
    try:
        store = GitStore()
        if args.publish:
            if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("GITHUB_EVENT_NAME") != "schedule"
                    or os.environ.get("GITHUB_REF") != "refs/heads/main"
                    or os.environ.get("GITHUB_RUN_ATTEMPT") != "1"):
                raise PublishError("[SAFETY] 실제 게시 기능은 정상 예약 실행에서만 허용")
            store.verify_current()
        posts = fetch_rss(os.environ.get("RSS_URL", RSS_URL))
        run(posts, store, lambda: ThreadsAPI(os.environ.get("THREADS_LONG_TOKEN")),
            dry_run=not args.publish)
        return 0
    except PublishError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 1
    except Exception as exc:
        # No traceback or raw exception text: API credentials may be present.
        print(f"[UNEXPECTED_ERROR] {type(exc).__name__}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
