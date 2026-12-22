from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from openpilot.common.async_process import run_process


REPO_DIR = "/data/openpilot"
GIT_STATUS_TTL = 600.0
GIT_STATUS_POLL_INTERVAL = 60.0
FETCH_TIMEOUT = 25.0
GIT_TIMEOUT = 8.0

_generation = 0
_cache: dict[str, Any] | None = None
_lock: asyncio.Lock | None = None


def _now() -> float:
  return time.time()


def _lock_for_loop() -> asyncio.Lock:
  global _lock
  if _lock is None:
    _lock = asyncio.Lock()
  return _lock


def _error_state(message: str, **extra: Any) -> dict[str, Any]:
  return {
    "available": False,
    "state": "error",
    "behind": 0,
    "ahead": 0,
    "branch": "",
    "upstream": "",
    "checked_at": int(_now()),
    "error": message,
    **extra,
  }


async def _git(args: list[str], timeout: float = GIT_TIMEOUT) -> tuple[int, str]:
  try:
    return await run_process(["git", *args], cwd=REPO_DIR, timeout=timeout)
  except asyncio.TimeoutError:
    return 124, "timeout"
  except Exception as exc:
    return 1, str(exc)


async def _git_text(args: list[str], timeout: float = GIT_TIMEOUT) -> str:
  rc, out = await _git(args, timeout=timeout)
  return out if rc == 0 else ""


async def _resolve_tracking(branch: str) -> dict[str, str]:
  remote = ""
  remote_branch = ""
  upstream = ""

  if branch:
    remote = await _git_text(["config", "--get", f"branch.{branch}.remote"])
    merge_refs = (await _git_text(["config", "--get-all", f"branch.{branch}.merge"])).splitlines()
    # The repair path reconnects duplicate entries to this selected branch.
    merge_ref = f"refs/heads/{branch}" if len(set(merge_refs)) > 1 else next(iter(merge_refs), "")
    if remote and merge_ref.startswith("refs/heads/"):
      remote_branch = merge_ref[len("refs/heads/"):]
      upstream = f"{remote}/{remote_branch}"

  if not upstream:
    upstream = await _git_text(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
    if upstream and "/" in upstream:
      remote, remote_branch = upstream.split("/", 1)

  if not remote:
    remotes = (await _git_text(["remote"])).split()
    remote = "origin" if "origin" in remotes else (remotes[0] if remotes else "")

  if remote and not remote_branch and branch:
    remote_branch = branch
    upstream = upstream or f"{remote}/{remote_branch}"

  return {
    "remote": remote,
    "remote_branch": remote_branch,
    "upstream": upstream,
  }


async def checkout_identity() -> tuple[str, str, dict[str, str], str]:
  """Read the checkout without fetching. The remote URL is private, never serialized."""
  branch = await _git_text(["branch", "--show-current"])
  head = await _git_text(["rev-parse", "--verify", "HEAD"])
  if not branch or not head:
    raise RuntimeError("Cannot determine the checked-out Git branch")
  tracking = await _resolve_tracking(branch)
  remote = tracking["remote"]
  url = await _git_text(["remote", "get-url", remote]) if remote and remote != "." else remote
  if remote and not url:
    raise RuntimeError("Cannot verify the selected Git remote")
  return branch, head, tracking, url


async def _read_status() -> dict[str, Any]:
  # Network checks must not hold the checkout lock, download objects or update refs.
  checkout = await checkout_identity()
  branch, head, tracking, _ = checkout
  remote = tracking["remote"]
  remote_branch = tracking["remote_branch"]
  status = _error_state("", branch=branch, head=head, target_head="", **tracking)
  if not remote or not remote_branch:
    return {**status, "state": "no_upstream", "error": "no upstream branch"}

  ref = f"refs/heads/{remote_branch}"
  rc, out = await _git(["ls-remote", "--exit-code", "--refs", "--", remote, ref], timeout=FETCH_TIMEOUT)
  tips = [parts[0] for line in out.splitlines() if len(parts := line.split()) == 2 and parts[1] == ref]
  if rc or len(tips) != 1 or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", tips[0]):
    return {**status, "state": "fetch_error", "error": "Remote branch check failed"}
  target = tips[0]
  ahead = behind = 0
  pending = False
  if target != head:
    # A newly advertised tip usually isn't local yet. Don't guess its ancestry or count.
    local_ref = ref if remote == "." else f"refs/remotes/{remote}/{remote_branch}"
    if await _git_text(["rev-parse", "--verify", local_ref]) == target:
      counts = (await _git_text(["rev-list", "--left-right", "--count", f"{head}...{target}"])).split()
      if len(counts) != 2 or not all(part.isdigit() for part in counts):
        return {**status, "error": "Cannot compare Git commits"}
      ahead, behind = map(int, counts)
    else:
      pending = True
  if checkout != await checkout_identity():
    return _error_state("Checkout changed during Git status check", state="busy")
  return {**status, "available": True, "state": "ok", "behind": behind, "ahead": ahead,
          "target_head": target, "comparison_pending": pending, "checked_at": int(_now())}


async def get_git_status(force: bool = False) -> dict[str, Any]:
  global _cache
  if _cache and not force and (_now() - float(_cache.get("checked_at", 0))) < GIT_STATUS_TTL:
    return dict(_cache)

  async with _lock_for_loop():
    if _cache and not force and (_now() - float(_cache.get("checked_at", 0))) < GIT_STATUS_TTL:
      return dict(_cache)
    generation = _generation
    try:
      status = await _read_status()
    except RuntimeError as exc:
      status = _error_state(str(exc))
    if generation != _generation:
      return _error_state("Checkout changed during Git status check", state="busy")
    _cache = status if status["available"] else None
    return dict(status)


def clear_git_status_cache() -> None:
  global _cache, _generation
  _generation += 1
  _cache = None


async def git_status_loop(interval: float = GIT_STATUS_POLL_INTERVAL, initial_delay: float = 8.0) -> None:
  if initial_delay > 0:
    await asyncio.sleep(initial_delay)

  while True:
    try:
      await get_git_status(force=True)
    except asyncio.CancelledError:
      raise
    except Exception as exc:
      print(f"[git_status] periodic check failed: {exc}")
    await asyncio.sleep(interval)
