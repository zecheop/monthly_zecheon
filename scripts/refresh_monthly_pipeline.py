#!/usr/bin/env python3
from __future__ import annotations

import argparse
import gzip
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional
from zoneinfo import ZoneInfo


KST = ZoneInfo("Asia/Seoul")
BASE_DIR = Path(__file__).resolve().parents[1]
ANALYZER_ROOT = BASE_DIR.parent / "chzzk-chat-analyzer"
ANALYSIS_LOG_DIR = ANALYZER_ROOT / "analysis_logs"
RETRY_INCOMPLETE_MAX_AGE_DAYS = 14

if str(ANALYZER_ROOT) not in sys.path:
    sys.path.insert(0, str(ANALYZER_ROOT))

from analyze_chzzk_vod_chat import (  # type: ignore
    DEFAULT_USER_AGENT,
    analyze_video_set,
    apply_monthly_video_comparisons,
    apply_previous_period_comparisons,
    build_calendar_analysis_period,
    build_session,
    fetch_videos_in_date_range,
    load_all_mergeable_log_payloads,
    resolve_channel_name,
    save_mergeable_log,
)
from web_app import load_web_ui_preferences, resolve_python_session  # type: ignore

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import month_patch  # type: ignore  # noqa: E402


@dataclass
class RefreshResult:
    updated: bool
    built: bool
    pushed: bool
    message: str
    log_path: Optional[Path] = None


def run_command(
    args: list[str],
    *,
    cwd: Path,
    capture_output: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        text=True,
        capture_output=capture_output,
        check=check,
    )


def get_repo_status_lines(repo_dir: Path) -> list[str]:
    result = run_command(["git", "status", "--short"], cwd=repo_dir)
    return [line for line in result.stdout.splitlines() if line.strip()]


def ensure_pages_repo_clean() -> None:
    status_lines = get_repo_status_lines(BASE_DIR)
    if status_lines:
        raise RuntimeError(
            "chzzk-streamer-pages 저장소에 커밋되지 않은 변경이 있어 자동 반영을 중단합니다.\n"
            + "\n".join(status_lines)
        )


def month_label_from(dt: datetime) -> str:
    return dt.strftime("%Y-%m")


def month_date_range(dt: datetime) -> tuple[str, str]:
    return dt.strftime("%Y-%m-01"), dt.strftime("%Y-%m-%d")


def read_log_payload(path: Path) -> dict:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(path.read_text(encoding="utf-8"))


def find_month_logs(month_label: str) -> list[Path]:
    found = [p for p in ANALYSIS_LOG_DIR.glob(f"chzzk-merge-log-*-{month_label}-*.json") if p.is_file()]
    found.extend(p for p in ANALYSIS_LOG_DIR.glob(f"chzzk-merge-log-*-{month_label}-*.json.gz") if p.is_file())
    return sorted(set(found), key=lambda p: p.name)


def find_latest_month_log(month_label: str) -> Optional[Path]:
    candidates = find_month_logs(month_label)
    return candidates[-1] if candidates else None


def load_logged_video_numbers(log_path: Optional[Path]) -> set[int]:
    if not log_path or not log_path.exists():
        return set()
    try:
        payload = read_log_payload(log_path)
    except (OSError, ValueError, TypeError):
        return set()
    videos = ((payload.get("summary") or {}).get("videos") or [])
    video_numbers: set[int] = set()
    for row in videos:
        try:
            value = int(row.get("videoNo"))
        except (TypeError, ValueError, AttributeError):
            continue
        video_numbers.add(value)
    return video_numbers


def load_logged_video_items(log_path: Optional[Path]) -> list[dict]:
    if not log_path or not log_path.exists():
        return []
    try:
        payload = read_log_payload(log_path)
    except (OSError, ValueError, TypeError):
        return []
    videos = ((payload.get("summary") or {}).get("videos") or [])
    return [dict(row) for row in videos if isinstance(row, dict) and row.get("videoNo")]


def parse_video_datetime_kst(video: dict) -> Optional[datetime]:
    raw_ts = video.get("publishDateAt")
    if raw_ts:
        try:
            ts = float(raw_ts)
            if ts > 1e12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=KST)
        except (TypeError, ValueError, OSError):
            pass
    for key in ("liveOpenDate", "publishDate"):
        raw = str(video.get(key) or "").strip()
        if not raw:
            continue
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(raw[:19], fmt).replace(tzinfo=KST)
            except ValueError:
                continue
    return None


def load_retryable_video_numbers(
    log_path: Optional[Path],
    *,
    now: Optional[datetime] = None,
    max_age_days: int = RETRY_INCOMPLETE_MAX_AGE_DAYS,
) -> set[int]:
    """수집이 failed/partial로 끝난 최근 방송(기본 14일 이내)을 재시도 대상으로 고른다."""
    if not log_path or not log_path.exists():
        return set()
    ref_now = now or datetime.now(KST)
    cutoff = ref_now - timedelta(days=max_age_days)
    retryable: set[int] = set()
    for row in load_logged_video_items(log_path):
        status = str(row.get("collectionStatus") or "").strip().lower()
        if status == "complete":
            continue
        dt = parse_video_datetime_kst(row)
        if dt is None or dt < cutoff:
            continue
        try:
            retryable.add(int(row["videoNo"]))
        except (TypeError, ValueError, KeyError):
            continue
    return retryable


def video_state_map(videos: Iterable[dict]) -> dict[int, tuple[str, int]]:
    out: dict[int, tuple[str, int]] = {}
    for row in videos:
        try:
            vno = int(row.get("videoNo"))
        except (TypeError, ValueError, AttributeError):
            continue
        status = str(row.get("collectionStatus") or "").strip().lower()
        cnt = int(row.get("messageCount") or row.get("collectedMessageCount") or 0)
        out[vno] = (status, cnt)
    return out


def has_video_improvement(prev_states: dict[int, tuple[str, int]], new_videos: Iterable[dict], target_ids: set[int]) -> bool:
    new_states = video_state_map(new_videos)
    for vno in target_ids:
        old_status, old_cnt = prev_states.get(vno, ("", 0))
        new_status, new_cnt = new_states.get(vno, ("", 0))
        if old_status != "complete" and new_status == "complete":
            return True
        if new_cnt > old_cnt:
            return True
    return False


def normalize_video_numbers(videos: Iterable[dict]) -> set[int]:
    numbers: set[int] = set()
    for row in videos:
        try:
            value = int(row.get("videoNo"))
        except (TypeError, ValueError, AttributeError):
            continue
        numbers.add(value)
    return numbers


def parse_video_sort_timestamp(video: dict) -> float:
    raw_timestamp = video.get("publishDateAt")
    try:
        if raw_timestamp:
            return float(raw_timestamp)
    except (TypeError, ValueError):
        pass
    raw_date = str(video.get("publishDate") or "").strip()
    if raw_date:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(raw_date, fmt).replace(tzinfo=KST).timestamp() * 1000
            except ValueError:
                continue
    try:
        return float(video.get("videoNo") or 0)
    except (TypeError, ValueError):
        return 0.0


def merge_current_and_logged_videos(current_videos: list[dict], logged_videos: list[dict]) -> list[dict]:
    merged_by_no: dict[int, dict] = {}
    for source in (logged_videos, current_videos):
        for video in source:
            try:
                video_no = int(video.get("videoNo"))
            except (TypeError, ValueError, AttributeError):
                continue
            merged = dict(merged_by_no.get(video_no) or {})
            merged.update(video)
            merged["videoNo"] = video_no
            merged_by_no[video_no] = merged
    return sorted(merged_by_no.values(), key=parse_video_sort_timestamp, reverse=True)


def detect_new_current_month_videos(*, force: bool = False) -> tuple[dict, list[dict], set[int], set[int]]:
    now = datetime.now(KST)
    month_label = month_label_from(now)
    date_from, date_to = month_date_range(now)
    channel_id, _, timeout = resolve_python_session()
    session = build_session(os.getenv("USER_AGENT", DEFAULT_USER_AGENT))
    videos = fetch_videos_in_date_range(
        session=session,
        channel_id=channel_id,
        date_from=date_from,
        date_to=date_to,
        max_videos=200,
        timeout=timeout,
    )
    latest_log = find_latest_month_log(month_label)
    existing_video_numbers = load_logged_video_numbers(latest_log)
    logged_videos = load_logged_video_items(latest_log)
    current_video_numbers = normalize_video_numbers(videos)
    brand_new_numbers = current_video_numbers - existing_video_numbers
    retryable_video_numbers = load_retryable_video_numbers(latest_log, now=now) & current_video_numbers
    unseen_video_numbers = brand_new_numbers | retryable_video_numbers
    retained_video_numbers = normalize_video_numbers(logged_videos) - current_video_numbers
    merged_videos = merge_current_and_logged_videos(videos, logged_videos)
    metadata = {
        "monthLabel": month_label,
        "dateFrom": date_from,
        "dateTo": date_to,
        "channelId": channel_id,
        "timeout": timeout,
        "latestLog": latest_log,
        "force": force,
        "retainedVideoNumbers": retained_video_numbers,
        "brandNewVideoNumbers": brand_new_numbers,
        "retryableVideoNumbers": retryable_video_numbers,
        "prevVideoStates": video_state_map(logged_videos),
    }
    return metadata, merged_videos, existing_video_numbers, unseen_video_numbers


def build_current_month_log(metadata: dict, videos: list[dict]) -> Optional[Path]:
    channel_id = metadata["channelId"]
    timeout = int(metadata["timeout"])
    session = build_session(os.getenv("USER_AGENT", DEFAULT_USER_AGENT))
    _, stopwords, _ = resolve_python_session()
    saved_preferences = load_web_ui_preferences()
    custom_word_groups = saved_preferences.get("customWordGroups") or ""
    channel_name = resolve_channel_name(
        channel_id,
        session=session,
        timeout=timeout,
        sources=videos,
    )
    summary = analyze_video_set(
        session=session,
        videos=videos,
        timeout=timeout,
        top_n=20,
        stopwords=stopwords,
        include_non_chat=False,
        selected_categories=None,
        custom_excluded_words=None,
        custom_word_groups=custom_word_groups,
    )
    # 재시도만으로 실행된 경우 실제로 개선된 방송이 없으면 저장/커밋을 생략한다(무한 커밋 방지).
    brand_new = metadata.get("brandNewVideoNumbers") or set()
    retryable = metadata.get("retryableVideoNumbers") or set()
    if not metadata.get("force") and not brand_new and retryable:
        prev_states = metadata.get("prevVideoStates") or {}
        if not has_video_improvement(prev_states, summary.get("videos") or [], retryable):
            return None
    summary["analysisPeriod"] = build_calendar_analysis_period(
        metadata["dateFrom"],
        metadata["dateTo"],
        kind="monthly_archive",
    )
    summary = apply_monthly_video_comparisons(summary)
    summary = apply_previous_period_comparisons(
        summary,
        load_all_mergeable_log_payloads(str(ANALYZER_ROOT)),
    )
    return save_mergeable_log(
        summary,
        str(ANALYZER_ROOT),
        channel_id=channel_id,
        channel_name=channel_name,
        label=metadata["monthLabel"],
        date_from=metadata["dateFrom"],
        date_to=metadata["dateTo"],
        saved_result_anonymized_top_chatters=False,
    )


def cleanup_superseded_month_logs(month_label: str, keep_path: Path, *, dry_run: bool = False) -> list[Path]:
    removed: list[Path] = []
    for path in find_month_logs(month_label):
        if path == keep_path:
            continue
        removed.append(path)
        if not dry_run:
            path.unlink(missing_ok=True)
    return removed


def merge_late_videos_into_previous_month(*, dry_run: bool = False) -> Optional[str]:
    """월말에 시작해 자정을 넘긴 방송은 다시보기가 다음 달에 올라온다.

    월 구분은 방송 시작 시각 기준이므로, 새 달 초에 지난달 범위를 다시 조회해서
    지난달 로그에 없는 방송이 있으면 그 로그에 더해 넣는다. (지난달 로그를 통째로 다시 만들면
    이미 삭제된 다시보기의 채팅이 사라지기 때문에 로그에 방송만 더하는 방식을 쓴다.)
    """
    now = datetime.now(KST)
    if now.day > 7:
        return None
    previous_day = now.replace(day=1) - timedelta(days=1)
    previous_label = month_label_from(previous_day)
    previous_log = find_latest_month_log(previous_label)
    if previous_log is None:
        return None

    channel_id, stopwords, timeout = resolve_python_session()
    session = build_session(os.getenv("USER_AGENT", DEFAULT_USER_AGENT))
    videos = fetch_videos_in_date_range(
        session=session,
        channel_id=channel_id,
        date_from=previous_day.strftime("%Y-%m-01"),
        date_to=previous_day.strftime("%Y-%m-%d"),
        max_videos=200,
        timeout=timeout,
    )
    logged_numbers = load_logged_video_numbers(previous_log)
    retryable_numbers = load_retryable_video_numbers(previous_log, now=now)
    late_videos = sorted(
        (
            video
            for video in videos
            if int(video.get("videoNo") or 0) not in logged_numbers
            or int(video.get("videoNo") or 0) in retryable_numbers
        ),
        key=parse_video_sort_timestamp,
    )
    if not late_videos:
        return None
    if dry_run:
        return f"{previous_label} 로그에 늦게 올라왔거나 재시도가 필요한 방송 {len(late_videos)}개가 있습니다. (--dry-run)"

    payload = read_log_payload(previous_log)
    summary = payload["summary"]
    prev_by_no = {int(v["videoNo"]): v for v in (summary.get("videos") or []) if v.get("videoNo")}
    prev_states = video_state_map(prev_by_no.values())
    custom_word_groups = load_web_ui_preferences().get("customWordGroups") or ""
    changed_count = 0
    for video in late_videos:
        vno = int(video.get("videoNo") or 0)
        video_summary = month_patch.analyze_video_for_month(
            session,
            video,
            summary,
            timeout=timeout,
            stopwords=stopwords,
            custom_word_groups=custom_word_groups,
        )
        new_entry = video_summary["videos"][0]
        if vno in prev_by_no:
            old_status, old_cnt = prev_states.get(vno, ("", 0))
            if not has_video_improvement(prev_states, [new_entry], {vno}):
                continue
            if old_cnt > 0:
                # 기존 부분 수집분을 빼려면 저장된 원본/캐시로 재계산 후 제거한다.
                old_summary = month_patch.analyze_video_for_month(
                    session,
                    prev_by_no[vno],
                    summary,
                    timeout=timeout,
                    stopwords=stopwords,
                    custom_word_groups=custom_word_groups,
                )
                summary = month_patch.patch_summary(summary, old_summary, -1)
        summary = month_patch.patch_summary(summary, video_summary, +1, video_entry=new_entry)
        changed_count += 1
    if changed_count == 0:
        return None
    summary = apply_previous_period_comparisons(summary, load_all_mergeable_log_payloads(str(ANALYZER_ROOT)))
    new_path = save_mergeable_log(
        summary,
        str(ANALYZER_ROOT),
        channel_id=channel_id,
        channel_name=payload.get("channelName"),
        label=previous_label,
        date_from=payload["dateFrom"],
        date_to=payload["dateTo"],
        saved_result_anonymized_top_chatters=False,
    )
    cleanup_superseded_month_logs(previous_label, new_path, dry_run=False)
    return f"{previous_label} 로그에 방송 {changed_count}개를 반영(추가/재시도)했습니다."


def build_pages_site() -> None:
    run_command([sys.executable, "build_site_data.py"], cwd=BASE_DIR, capture_output=True)


def docs_have_changes() -> bool:
    result = run_command(["git", "status", "--short", "--", "docs"], cwd=BASE_DIR)
    return bool(result.stdout.strip())


def stage_commit_push_docs(month_label: str, *, dry_run: bool = False) -> bool:
    if not docs_have_changes():
        return False
    if dry_run:
        return True
    run_command(["git", "add", "docs"], cwd=BASE_DIR)
    staged_diff = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=str(BASE_DIR),
    )
    if staged_diff.returncode == 0:
        return False
    run_command(
        ["git", "commit", "-m", f"Auto-update monthly report for {month_label}"],
        cwd=BASE_DIR,
    )
    run_command(["git", "push", "origin", "main"], cwd=BASE_DIR)
    return True


def refresh_monthly_pipeline(*, force: bool = False, dry_run: bool = False, allow_dirty: bool = False) -> RefreshResult:
    if not allow_dirty:
        ensure_pages_repo_clean()
    late_message = merge_late_videos_into_previous_month(dry_run=dry_run)
    metadata, videos, existing_video_numbers, unseen_video_numbers = detect_new_current_month_videos(force=force)
    month_label = metadata["monthLabel"]
    if late_message and not dry_run and (not videos or (existing_video_numbers and not unseen_video_numbers and not force)):
        # 이번 달 로그는 그대로지만 지난달 로그가 바뀌었으니 사이트만 다시 만든다.
        build_pages_site()
        live_changed = stage_commit_push_docs(month_label, dry_run=False)
        return RefreshResult(True, True, live_changed, late_message + (" 라이브 페이지를 갱신했습니다." if live_changed else ""))
    if not videos:
        return RefreshResult(False, False, False, f"{month_label}에는 아직 분석 가능한 다시보기가 없습니다.")
    if existing_video_numbers and not unseen_video_numbers and not force:
        return RefreshResult(False, False, False, f"{month_label} 로그에 새 다시보기가 없어 건너뜁니다.")
    if dry_run:
        preview_message = (
            f"{month_label} 로그를 갱신해야 합니다. "
            f"새 다시보기 {len(unseen_video_numbers)}개 감지"
            if unseen_video_numbers
            else f"{month_label} 로그 강제 재생성이 필요합니다."
        )
        return RefreshResult(True, False, False, preview_message + " (--dry-run)")

    log_path = build_current_month_log(metadata, videos)
    if log_path is None:
        return RefreshResult(
            False,
            False,
            False,
            f"{month_label} 실패/부분 방송을 재시도했지만 아직 개선되지 않아 기존 로그를 유지합니다.",
        )
    removed_logs = cleanup_superseded_month_logs(month_label, log_path, dry_run=False)
    build_pages_site()
    live_changed = stage_commit_push_docs(month_label, dry_run=False)
    if live_changed:
        return RefreshResult(
            True,
            True,
            True,
            f"{month_label} 로그와 라이브 페이지를 새 다시보기 기준으로 갱신했습니다."
            + (f" 이전 로그 {len(removed_logs)}개를 정리했습니다." if removed_logs else ""),
            log_path=log_path,
        )
    return RefreshResult(
        True,
        True,
        False,
        f"{month_label} 로그는 갱신했지만, 라이브 페이지에는 변경이 없어 푸시는 생략했습니다."
        + (f" 이전 로그 {len(removed_logs)}개를 정리했습니다." if removed_logs else ""),
        log_path=log_path,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="임재천 월간 로그와 GitHub Pages 라이브 사이트를 자동 갱신합니다.")
    parser.add_argument("--force", action="store_true", help="새 다시보기가 없어도 현재 달 로그를 강제로 다시 만듭니다.")
    parser.add_argument("--dry-run", action="store_true", help="로그/사이트를 갱신하되 커밋과 푸시는 하지 않습니다.")
    parser.add_argument("--allow-dirty", action="store_true", help="테스트용으로 pages 저장소 변경 감지를 무시합니다.")
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    try:
        result = refresh_monthly_pipeline(
            force=bool(args.force),
            dry_run=bool(args.dry_run),
            allow_dirty=bool(args.allow_dirty),
        )
    except subprocess.CalledProcessError as exc:
        print(f"[auto-refresh] 실패: {exc}", file=sys.stderr)
        if exc.stdout:
            print(f"[auto-refresh] stdout: {exc.stdout}", file=sys.stderr)
        if exc.stderr:
            print(f"[auto-refresh] stderr: {exc.stderr}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[auto-refresh] 실패: {exc}", file=sys.stderr)
        return 1

    print(f"[auto-refresh] {result.message}")
    if result.log_path:
        print(f"[auto-refresh] 로그 파일: {result.log_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
