#!/usr/bin/env python3
"""Auto-sync upstream UniHome official releases into patched fork releases.

Behavior:
- Tracks upstream *official Releases* (non-draft, non-prerelease, with unihome.zip),
  not git tags or main-branch commits.
- Publishes {base_tag}-linp{N} as a normal (non-prerelease) GitHub Release so HA's
  Marketplace sees an available update. HA itself is never auto-upgraded; the user
  clicks Update in HA.
- Verifies official SHA256SUMS.txt (when it lists unihome.zip), applies anchor-based
  patch, and runs functional smoke test with Rust native core before publishing.
- On anchor/smoke failure: refuses to publish and opens (or comments on) an open
  [linp-sync] GitHub Issue. Auto-closes those issues after a later healthy run.

Env: GITHUB_TOKEN (required), GITHUB_REPOSITORY (default xxcccccccdswvbna/unihome),
     GITHUB_SHA (optional target commitish).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from linp_apply_zip_patch import PatchError, patch_zip_bytes, sha256  # noqa: E402

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
ISSUE_PREFIX = "[linp-sync]"


class SyncError(RuntimeError):
    pass


class GitHub:
    def __init__(self, token: str) -> None:
        if not token:
            raise SyncError("GITHUB_TOKEN is not set")
        self.token = token

    def request(self, method: str, url: str, body: bytes | None = None,
                content_type: str = "application/json"):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "linp-upstream-auto-sync",
        }
        if body is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:800]
            raise SyncError(f"GitHub API {method} {url} failed: HTTP {e.code}: {detail}") from e

    def get_json(self, path: str):
        return self.request("GET", API + path)

    def post_json(self, path: str, payload: dict):
        return self.request("POST", API + path, json.dumps(payload).encode("utf-8"))

    def patch_json(self, path: str, payload: dict):
        return self.request("PATCH", API + path, json.dumps(payload).encode("utf-8"))

    def upload_asset(self, upload_url: str, name: str, data: bytes):
        base = upload_url.split("{", 1)[0]
        url = f"{base}?name={urllib.parse.quote(name)}"
        return self.request("POST", url, data, content_type="application/octet-stream")

    def download(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "linp-upstream-auto-sync"})
        with urllib.request.urlopen(req, timeout=300) as r:
            return r.read()


def pick_upstream_release(gh: GitHub, upstream_repo: str, base_tag: str):
    if base_tag:
        rel = gh.get_json(f"/repos/{upstream_repo}/releases/tags/{urllib.parse.quote(base_tag, safe='')}")
        if rel.get("draft") or rel.get("prerelease"):
            raise SyncError(f"{base_tag} is draft or prerelease; refusing auto-sync")
        asset = next((a for a in rel.get("assets", []) if a["name"] == "unihome.zip"), None)
        if not asset:
            raise SyncError(f"{base_tag} has no unihome.zip asset yet; skipping")
        return rel, asset

    rels = gh.get_json(f"/repos/{upstream_repo}/releases?per_page=30")
    for rel in rels:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        asset = next((a for a in rel.get("assets", []) if a["name"] == "unihome.zip"), None)
        if asset:
            return rel, asset
    raise SyncError("No non-draft, non-prerelease upstream release with unihome.zip found")


def verify_official_sums(gh: GitHub, rel: dict, zip_bytes: bytes) -> bool:
    sums_asset = next((a for a in rel.get("assets", []) if a["name"] == "SHA256SUMS.txt"), None)
    if not sums_asset:
        print("No upstream SHA256SUMS.txt asset; skipping upstream checksum cross-check.")
        return False
    text = gh.download(sums_asset["browser_download_url"]).decode("utf-8", errors="replace")
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == "unihome.zip":
            expected = parts[0].lower()
            actual = sha256(zip_bytes)
            if expected != actual:
                raise SyncError(f"Upstream unihome.zip checksum mismatch: {actual} != {expected}")
            print("Upstream SHA256SUMS.txt checksum verified for unihome.zip")
            return True
    print("SHA256SUMS.txt did not list unihome.zip; skipped upstream zip checksum line.")
    return False


def find_open_sync_issues(gh: GitHub, fork_repo: str) -> list[dict]:
    issues = gh.get_json(f"/repos/{fork_repo}/issues?state=open&per_page=100")
    return [
        i for i in issues
        if "pull_request" not in i and str(i.get("title", "")).startswith(ISSUE_PREFIX)
    ]


def close_sync_issues(gh: GitHub, fork_repo: str, note: str) -> None:
    for issue in find_open_sync_issues(gh, fork_repo):
        gh.post_json(f"/repos/{fork_repo}/issues/{issue['number']}/comments", {"body": note})
        gh.patch_json(f"/repos/{fork_repo}/issues/{issue['number']}", {"state": "closed"})
        print(f"Closed resolved sync issue #{issue['number']}")


def report_failure_issue(gh: GitHub, fork_repo: str, title_suffix: str, body: str) -> None:
    title = f"{ISSUE_PREFIX} {title_suffix}"[:250]
    for issue in find_open_sync_issues(gh, fork_repo):
        gh.post_json(
            f"/repos/{fork_repo}/issues/{issue['number']}/comments",
            {"body": f"自动同步再次触发同一拦截，详情：\n\n{body}"[:60000]},
        )
        print(f"Updated existing open sync issue #{issue['number']}")
        return
    issue = gh.post_json(
        f"/repos/{fork_repo}/issues",
        {"title": title, "body": body[:65000]},
    )
    print(f"Opened sync failure issue #{issue['number']}")


def existing_linp_numbers(gh: GitHub, fork_repo: str, upstream_tag: str) -> list[int]:
    rels = gh.get_json(f"/repos/{fork_repo}/releases?per_page=100")
    pat = re.compile(r"^" + re.escape(upstream_tag) + r"-linp(\d+)$")
    nums = []
    for r in rels:
        m = pat.match(r.get("tag_name", ""))
        if m and not r.get("draft"):
            nums.append(int(m.group(1)))
    return sorted(nums)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--upstream-repo", default="elvin-li/unihome")
    ap.add_argument("--fork-repo", default=os.environ.get("GITHUB_REPOSITORY", "xxcccccccdswvbna/unihome"))
    args = ap.parse_args()

    base_tag = os.environ.get("SYNC_BASE_TAG", "").strip()
    force = os.environ.get("SYNC_FORCE", "false").lower() in ("1", "true", "yes")
    dry_run = os.environ.get("SYNC_DRY_RUN", "false").lower() in ("1", "true", "yes")

    gh = GitHub(os.environ.get("GITHUB_TOKEN", ""))
    rel = None
    try:
        rel, asset = pick_upstream_release(gh, args.upstream_repo, base_tag)
        upstream_tag = rel["tag_name"]
        print(f"Selected upstream official release: {upstream_tag} (published {rel.get('published_at')})")

        nums = existing_linp_numbers(gh, args.fork_repo, upstream_tag)
        if nums and not force and not dry_run:
            latest = f"{upstream_tag}-linp{max(nums)}"
            print(f"Already synced: {latest} covers upstream {upstream_tag}. Nothing to publish.")
            close_sync_issues(gh, args.fork_repo, "后续自动检查已确认上游版本已有可用补丁 Release，自动关闭提醒。")
            return 0

        next_n = (max(nums) + 1) if nums else 1
        release_tag = f"{upstream_tag}-linp{next_n}"
        print(f"Building release tag: {release_tag} (dry_run={dry_run}, force={force})")

        raw_zip = gh.download(asset["browser_download_url"])
        verify_official_sums(gh, rel, raw_zip)

        patched_zip = patch_zip_bytes(raw_zip)
        out_dir = Path("dist")
        out_dir.mkdir(parents=True, exist_ok=True)
        zip_path = out_dir / "unihome.zip"
        zip_path.write_bytes(patched_zip)
        zip_sha = sha256(patched_zip)
        (out_dir / "SHA256SUMS.txt").write_text(f"{zip_sha}  unihome.zip\n", encoding="utf-8")

        smoke = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("linp_smoke_test.py")), "--zip", str(zip_path)],
            capture_output=True, text=True,
        )
        print(smoke.stdout)
        if smoke.returncode != 0:
            print(smoke.stderr, file=sys.stderr)
            raise SyncError(f"Smoke test failed (rc={smoke.returncode}):\n{smoke.stdout}\n{smoke.stderr}")

        summary = {
            "upstream_tag": upstream_tag,
            "release_tag": release_tag,
            "zip_sha256": zip_sha,
            "dry_run": dry_run,
            "smoke_tail": smoke.stdout.strip().splitlines()[-3:],
        }
        (out_dir / "sync_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        if dry_run:
            print("DRY RUN OK: patch + checksum + native smoke test passed; no Release/Issue written.")
            return 0

        if patched_zip == raw_zip:
            patch_line = (
                f"- 上游 `{upstream_tag}` 已原生内置领普零长度按键修复（Issue #140），"
                f"本包为官方 `unihome.zip` 原样透传（0 个文件改动），方便从 fork 商店手动更新；\n"
            )
        else:
            patch_line = (
                "- 上游基线尚未内置原生按键修复，已用锚点补丁在上游官方 `unihome.zip` 上重打领普 "
                "MiBeacon 按键补丁（单击/双击/长按），仅变更 `adapter.py`/`hub.py` 两个文件，不注入额外驱动；\n"
            )
        notes = (
            f"上游正式版基线：[`{upstream_tag}`]({rel['html_url']})\n\n"
            f"本版本由 `linp-upstream-sync` 自动生成：\n"
            f"{patch_line}"
            f"- 保留上游全部 Rust 预编译原生库与其余文件（逐字节未改）；\n"
            f"- 已通过原生 fast 通道逐帧按键 + hub 桥接离线冒烟测试；\n"
            f"- `unihome.zip` SHA256：`{zip_sha}`。\n\n"
            f"HA 商店会在检查更新后显示本版本，请自行选择时机点击「更新」。"
        )
        created = gh.post_json(
            f"/repos/{args.fork_repo}/releases",
            {
                "tag_name": release_tag,
                "target_commitish": os.environ.get("GITHUB_SHA") or "main",
                "name": f"UniHome {release_tag} (Linptech local button fix)",
                "body": notes,
                "draft": False,
                "prerelease": False,
            },
        )
        upload_url = created["upload_url"]
        gh.upload_asset(upload_url, "unihome.zip", patched_zip)
        gh.upload_asset(upload_url, "SHA256SUMS.txt", (out_dir / "SHA256SUMS.txt").read_bytes())
        print(f"Published GitHub Release: {release_tag} ({created.get('html_url')})")

        close_sync_issues(gh, args.fork_repo, f"上游自动同步已恢复正常并发布 `{release_tag}`，自动关闭此提醒。")
        return 0

    except Exception as e:
        if dry_run:
            print(f"DRY RUN FAILED (no issue written): {e}", file=sys.stderr)
            return 1
        tag_hint = (rel or {}).get("tag_name") or base_tag or "latest"
        body = (
            f"自动同步上游 `{tag_hint}` 时被安全拦截，**未发布任何有问题的 Release**。\n\n"
            f"原因：\n```\n{str(e)[:6000]}\n```\n\n"
            "常见原因：上游修改了 `adapter.py` 或 `hub.py` 中补丁锚点附近代码，"
            "或离线冒烟测试未通过。处理：人工核对上游 diff、更新 "
            "`scripts/linp_apply_zip_patch.py` 中对应锚点后，在 Actions → `linp-upstream-sync` "
            "手动 Run workflow 重试。"
        )
        try:
            report_failure_issue(gh, args.fork_repo, f"上游 {tag_hint} 自动同步已安全拦截", body)
        except Exception as issue_err:
            print(f"Also failed to create issue: {issue_err}", file=sys.stderr)
        print(f"AUTO-SYNC FAILED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
