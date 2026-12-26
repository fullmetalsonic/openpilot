import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import types

import pytest

from openpilot.selfdrive.carrot.server.services.git_config import (
  fetch_all_commands, fetch_branch_commands, prepare_git_pull, repair_git_config, shallow_remote_refs,
)


def git(repo, *args, check=True):
  proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
  if check:
    assert proc.returncode == 0, proc.stdout + proc.stderr
  return proc.stdout.strip() if check else proc


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch):
  monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
  monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
  monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")


def checkout(tmp_path, branch="carrot-wip"):
  seed, remote, device = (tmp_path / name for name in ("seed", "origin.git", "device"))
  seed.mkdir()
  git(seed, "init", "-b", branch)
  git(seed, "config", "user.name", "Git repair test")
  git(seed, "config", "user.email", "test@example.invalid")
  (seed / "version.txt").write_text("old\n")
  git(seed, "add", "version.txt")
  git(seed, "commit", "-qm", "initial")
  git(tmp_path, "clone", "--bare", str(seed), str(remote))
  git(tmp_path, "clone", "--depth=1", "--branch", branch, remote.as_uri(), str(device))
  (seed / "version.txt").write_text("new\n")
  git(seed, "commit", "-qam", "update")
  git(seed, "push", str(remote), branch)
  return seed, remote, device


@pytest.mark.parametrize("branch", ["carrot-wip", "carrot-cinque-terre", "carrot-bmr_v6"])
def test_migrated_fetch_and_upstream_repaired_without_switching_model(tmp_path, branch):
  _, remote, device = checkout(tmp_path, branch)
  old_spec = "+refs/heads/release-tizi-staging:refs/remotes/origin/release-tizi-staging"
  git(device, "config", "--replace-all", "remote.origin.fetch", old_spec)
  git(device, "config", f"branch.{branch}.merge", "refs/heads/release-tizi-staging")
  before = git(device, "rev-parse", "HEAD")
  failed = git(device, "pull", "--ff-only", check=False)
  assert failed.returncode != 0
  assert "couldn't find remote ref refs/heads/release-tizi-staging" in failed.stderr

  rc, output = repair_git_config(str(device))

  assert rc == 0, output
  assert "Removed obsolete fetch ref" in output
  assert f"Upstream repaired: {branch} -> origin/{branch}" in output
  assert git(device, "branch", "--show-current") == branch
  assert git(device, "rev-parse", "HEAD") == before
  assert git(device, "remote", "get-url", "origin") == remote.as_uri()
  git(device, "pull", "--ff-only")
  assert git(device, "rev-parse", "HEAD") == git(remote, "rev-parse", f"refs/heads/{branch}")


def test_removes_duplicate_stale_refs_but_preserves_custom_mappings_and_changes(tmp_path):
  _, _, device = checkout(tmp_path)
  old_spec = "+refs/heads/deleted:refs/remotes/origin/deleted"
  for spec in [old_spec, old_spec, "+refs/tags/*:refs/tags/*", "^refs/heads/private/*"]:
    git(device, "config", "--add", "remote.origin.fetch", spec)
  (device / "version.txt").write_text("local staged change\n")
  git(device, "add", "version.txt")
  (device / "untracked.txt").write_text("keep me\n")
  status = git(device, "status", "--porcelain")
  index = git(device, "write-tree")
  head = git(device, "rev-parse", "HEAD")

  rc, output = repair_git_config(str(device))

  assert rc == 0, output
  specs = git(device, "config", "--get-all", "remote.origin.fetch").splitlines()
  assert old_spec not in specs
  assert "+refs/tags/*:refs/tags/*" in specs
  assert "^refs/heads/private/*" in specs
  assert git(device, "status", "--porcelain") == status
  assert git(device, "write-tree") == index
  assert git(device, "rev-parse", "HEAD") == head


def test_valid_differently_named_upstream_and_non_origin_remote_are_preserved(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "remote", "rename", "origin", "my-fork")
  git(device, "branch", "-m", "my-local-branch")
  rc, output = repair_git_config(str(device))
  assert rc == 0, output
  assert git(device, "rev-parse", "--abbrev-ref", "@{upstream}") == "my-fork/carrot-wip"
  assert git(device, "branch", "--show-current") == "my-local-branch"
  before = (device / ".git/config").read_bytes()
  rc, output = repair_git_config(str(device))
  assert rc == 0, output
  assert (device / ".git/config").read_bytes() == before


def test_missing_upstream_reconnected_by_exact_current_branch_name(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "branch", "--unset-upstream")
  rc, output = repair_git_config(str(device))
  assert rc == 0, output
  assert git(device, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/carrot-wip"


def test_missing_remote_branch_does_not_guess_a_model_or_modify_config(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "branch", "-m", "carrot-missing-model")
  git(device, "config", "branch.carrot-missing-model.merge", "refs/heads/deleted")
  before = (device / ".git/config").read_bytes()
  rc, output = repair_git_config(str(device))
  assert rc != 0
  assert "No valid upstream or matching remote branch" in output
  assert (device / ".git/config").read_bytes() == before
  assert git(device, "branch", "--show-current") == "carrot-missing-model"


def test_unreachable_remote_preserves_config_and_worktree(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
  before = (device / ".git/config").read_bytes()
  (device / "version.txt").write_text("keep local change\n")
  rc, output = repair_git_config(str(device))
  assert rc != 0
  assert "Git configuration repair failed" in output
  assert (device / ".git/config").read_bytes() == before
  assert (device / "version.txt").read_text() == "keep local change\n"


def test_remote_change_can_repair_fetch_before_user_selects_a_new_branch(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "branch", "-m", "release-tizi-staging")
  git(device, "config", "--replace-all", "remote.origin.fetch",
      "+refs/heads/release-tizi-staging:refs/remotes/origin/release-tizi-staging")
  rc, output = repair_git_config(str(device), remote="origin", repair_upstream=False)
  assert rc == 0, output
  assert git(device, "branch", "--show-current") == "release-tizi-staging"
  git(device, "fetch", "origin")
  assert git(device, "rev-parse", "--verify", "refs/remotes/origin/carrot-wip")


def test_detached_head_remains_detached(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "checkout", "--detach")
  head = git(device, "rev-parse", "HEAD")
  rc, output = repair_git_config(str(device))
  assert rc == 0, output
  assert git(device, "branch", "--show-current") == ""
  assert git(device, "rev-parse", "HEAD") == head


def test_fetch_failure_does_not_reconnect_upstream(tmp_path, monkeypatch):
  _, _, device = checkout(tmp_path)
  git(device, "config", "branch.carrot-wip.merge", "refs/heads/deleted")
  real_run = subprocess.run

  def fail_fetch(argv, **kwargs):
    if argv[:2] == ["git", "fetch"]:
      return subprocess.CompletedProcess(argv, 1, "", "fetch failed")
    return real_run(argv, **kwargs)

  monkeypatch.setattr(subprocess, "run", fail_fetch)
  rc, output = repair_git_config(str(device))
  assert rc != 0
  assert "fetch failed" in output
  assert git(device, "config", "branch.carrot-wip.merge") == "refs/heads/deleted"


@pytest.fixture
def web_dispatcher(tmp_path, monkeypatch):
  """Load the real tool dispatcher without starting vehicle-only feature imports."""
  from openpilot.common import repo_update
  monkeypatch.setattr(repo_update, "LOCK_PATH", str(tmp_path / "repo.lock"))
  _, _, device = checkout(tmp_path)
  server_dir = Path(__file__).parents[1]
  base = "openpilot.selfdrive.carrot.server.features"
  for name, directory in [(base, server_dir / "features"), (base + ".tools", server_dir / "features/tools")]:
    package = types.ModuleType(name)
    package.__path__ = [str(directory)]
    monkeypatch.setitem(sys.modules, name, package)
  hardware = types.ModuleType("openpilot.system.hardware")
  hardware.HARDWARE = types.SimpleNamespace(get_device_type=lambda: "tici")
  monkeypatch.setitem(sys.modules, hardware.__name__, hardware)
  loaded = {}
  for name in ("jobs", "actions", "dispatcher"):
    module_name = f"{base}.tools.{name}"
    spec = importlib.util.spec_from_file_location(module_name, server_dir / f"features/tools/{name}.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    loaded[name] = module
  dispatcher = loaded["dispatcher"]
  monkeypatch.setattr(dispatcher.jobs, "persist_changed", lambda: None)
  monkeypatch.setattr(dispatcher, "write_git_pull_time", lambda: None)
  monkeypatch.setattr(dispatcher, "clear_recovered_git_ref_error", lambda: None)
  real_run = subprocess.run
  commands = []

  def run(argv, **kwargs):
    if kwargs.get("cwd") == "/data/openpilot":
      kwargs["cwd"] = str(device)
      commands.append(argv)
    return real_run(argv, **kwargs)

  async def capture(argv, *, cwd, **kwargs):
    result = run(argv, cwd=cwd, timeout=kwargs["timeout"], capture_output=True, text=True)
    return result.returncode, result.stdout + result.stderr

  async def stream(job, argv, *, cwd, **kwargs):
    rc, out = await capture(argv, cwd=cwd, **kwargs)
    dispatcher.jobs.append(job, out)
    return rc

  monkeypatch.setattr(subprocess, "run", run)
  monkeypatch.setattr(dispatcher.jobs, "capture_exec", capture)
  monkeypatch.setattr(dispatcher.jobs, "stream_exec", stream)
  return dispatcher, device, commands


@pytest.mark.parametrize('api', ['job', 'sync'])
@pytest.mark.parametrize('action', ['reboot', 'reset_calib', 'rebuild_all'])
def test_web_reboots_use_chime_helper(web_dispatcher, monkeypatch, api, action):
  dispatcher, _, _ = web_dispatcher
  calls = []
  real_popen = subprocess.Popen

  def popen(argv, **kwargs):
    if argv[0] == 'bash':
      calls.append(('command', argv))
      return None
    return real_popen(argv, **kwargs)

  monkeypatch.setattr(dispatcher, 'spawn_reboot', lambda **kw: calls.append(('reboot', kw)))
  monkeypatch.setattr(dispatcher, 'request_full_rebuild', lambda: calls.append(('request', None)))
  monkeypatch.setattr(dispatcher.subprocess, 'Popen', popen)
  monkeypatch.setattr(dispatcher.os, 'remove', lambda path: None)

  async def no_sleep(delay):
    pass

  monkeypatch.setattr(dispatcher.asyncio, 'sleep', no_sleep)
  result = dispatch(dispatcher, api, action)
  assert result['ok']
  delay = {'delay': 1.0} if action in ('reset_calib', 'rebuild_all') and api == 'sync' else {}
  # Rebuild All never runs SCons from the web server; it leaves a request for
  # the launcher and reboots.
  assert calls == ([('request', None)] if action == 'rebuild_all' else []) + [('reboot', delay)]


@pytest.mark.parametrize('api', ['job', 'sync'])
def test_rebuild_all_does_not_reboot_without_request(web_dispatcher, monkeypatch, api):
  dispatcher, _, _ = web_dispatcher
  calls = []

  def fail():
    raise OSError('read-only file system')

  monkeypatch.setattr(dispatcher, 'spawn_reboot', lambda **kw: calls.append(('reboot', kw)))
  monkeypatch.setattr(dispatcher, 'request_full_rebuild', fail)
  result = dispatch(dispatcher, api, 'rebuild_all')
  assert not result['ok'] and 'read-only file system' in result['error']
  assert calls == []


def dispatch(dispatcher, api, action, **payload):
  if api == "job":
    job = {"id": "git-repair-test", "action": action, "payload": payload}
    asyncio.run(dispatcher.run_tool_job(job))
    return job["result"]
  response = asyncio.run(dispatcher.dispatch_sync(None, {"action": action, **payload}))
  return json.loads(response.text)


@pytest.mark.parametrize("api", ["job", "sync"])
def test_manual_pull_recovers_orphaned_index_lock(web_dispatcher, api, monkeypatch):
  from openpilot.common import repo_update
  dispatcher, device, _ = web_dispatcher
  lock = device / ".git/index.lock"
  lock.write_bytes(b"interrupted Git operation")
  monkeypatch.setattr(repo_update, "STALE_INDEX_SECONDS", -1)
  monkeypatch.setattr(repo_update, "git_process_running", lambda: False)
  result = dispatch(dispatcher, api, "git_pull")
  assert result["ok"], result
  assert not lock.exists()


@pytest.mark.parametrize("api", ["job", "sync"])
def test_manual_git_waits_while_build_owns_checkout(web_dispatcher, api):
  from openpilot.common.repo_update import repo_lock
  dispatcher, _, commands = web_dispatcher
  with repo_lock():
    result = dispatch(dispatcher, api, "git_pull")
  assert not result["ok"]
  assert result["error_code"] == "GIT_BUSY"
  assert commands == []


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("mode", ["hard", "mixed", "soft"])
def test_web_reset_repairs_migration_before_requested_reset(web_dispatcher, api, mode):
  dispatcher, device, commands = web_dispatcher
  git(device, "config", "--replace-all", "remote.origin.fetch",
      "+refs/heads/release-tizi-staging:refs/remotes/origin/release-tizi-staging")
  git(device, "config", "branch.carrot-wip.merge", "refs/heads/release-tizi-staging")
  (device / "version.txt").write_text("user change\n")

  result = dispatch(dispatcher, api, "git_reset", mode=mode, target="HEAD")

  assert result["ok"], result
  assert git(device, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/carrot-wip"
  fetch = ["git", "fetch", "--prune", "--no-recurse-submodules", "origin", "+refs/heads/carrot-wip:refs/remotes/origin/carrot-wip"]
  assert commands.index(fetch) < commands.index(["git", "reset", f"--{mode}", "HEAD"])
  assert (device / "version.txt").read_text() == ("old\n" if mode == "hard" else "user change\n")


@pytest.mark.parametrize("api", ["job", "sync"])
def test_web_pull_repairs_config_and_updates_current_branch(web_dispatcher, api):
  dispatcher, device, _ = web_dispatcher
  git(device, "config", "--replace-all", "remote.origin.fetch",
      "+refs/heads/release-tizi-staging:refs/remotes/origin/release-tizi-staging")
  result = dispatch(dispatcher, api, "git_pull")
  assert result["ok"], result
  assert (device / "version.txt").read_text() == "new\n"
  assert git(device, "branch", "--show-current") == "carrot-wip"


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("action", ["git_reset", "git_pull"])
def test_web_repair_failure_does_not_reset_or_pull(web_dispatcher, api, action):
  dispatcher, device, commands = web_dispatcher
  git(device, "remote", "set-url", "origin", str(device / "missing.git"))
  (device / "version.txt").write_text("keep my changes\n")
  result = dispatch(dispatcher, api, action, mode="hard", target="HEAD")
  assert not result["ok"], result
  assert not any(cmd[:2] in (["git", "reset"], ["git", "pull"]) for cmd in commands)
  assert (device / "version.txt").read_text() == "keep my changes\n"


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("action", ["git_remote_set", "git_remote_add"])
def test_web_remote_change_removes_inherited_fetch_ref(web_dispatcher, api, action):
  dispatcher, device, _ = web_dispatcher
  url = git(device, "remote", "get-url", "origin")
  git(device, "config", "--replace-all", "remote.origin.fetch",
      "+refs/heads/release-tizi-staging:refs/remotes/origin/release-tizi-staging")
  result = dispatch(dispatcher, api, action, name="origin", url=url)
  assert result["ok"], result
  git(device, "fetch", "origin")


def add_other_model(device):
  seed = device.parent / "seed"
  remote = device.parent / "origin.git"
  git(seed, "checkout", "-b", "carrot-other", "HEAD~1")
  (seed / "other-model.txt").write_text("other model only\n")
  git(seed, "add", "other-model.txt")
  git(seed, "commit", "-qm", "other model")
  git(seed, "push", str(remote), "carrot-other")
  git(device, "config", "--replace-all", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
  return git(seed, "rev-parse", "carrot-wip")


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("duplicate_tracking", [False, True])
def test_pull_applies_only_selected_model_despite_multiple_fetch_heads(web_dispatcher, monkeypatch, api, duplicate_tracking):
  dispatcher, device, commands = web_dispatcher
  expected = add_other_model(device)
  if duplicate_tracking:
    git(device, "config", "--add", "branch.carrot-wip.merge", "refs/heads/carrot-other")
    failed = git(device, "pull", "--ff-only", check=False)
    assert failed.returncode != 0
    assert "Cannot fast-forward to multiple branches" in failed.stderr

  def prepare(repo):
    result = prepare_git_pull(repo)
    # Reproduce an unrelated fetch changing FETCH_HEAD after target selection.
    git(device, "fetch", "origin", "carrot-wip", "carrot-other")
    assert len((device / ".git/FETCH_HEAD").read_text().splitlines()) == 2
    return result

  monkeypatch.setattr(dispatcher, "prepare_git_pull", prepare)
  result = dispatch(dispatcher, api, "git_pull")
  assert result["ok"], result
  assert git(device, "rev-parse", "HEAD") == expected
  assert git(device, "branch", "--show-current") == "carrot-wip"
  assert git(device, "config", "--get-all", "branch.carrot-wip.merge") == "refs/heads/carrot-wip"
  assert not (device / "other-model.txt").exists()
  assert ["git", "merge", "--ff-only", expected] in commands


def test_ambiguous_tracking_without_exact_branch_does_not_guess_model(tmp_path):
  _, _, device = checkout(tmp_path)
  add_other_model(device)
  git(device, "branch", "-m", "unknown-model")
  git(device, "config", "--add", "branch.unknown-model.merge", "refs/heads/carrot-other")
  config = (device / ".git/config").read_bytes()
  before = git(device, "rev-parse", "HEAD")
  rc, output, target = prepare_git_pull(str(device))
  assert rc != 0 and not target, output
  assert (device / ".git/config").read_bytes() == config
  assert git(device, "rev-parse", "HEAD") == before


def test_auto_update_repairs_tracking_and_ignores_unrelated_fetch(web_dispatcher, monkeypatch):
  from openpilot.selfdrive.carrot.server.services import auto_update, git_status

  _, device, commands = web_dispatcher
  expected = add_other_model(device)
  git(device, "config", "--add", "branch.carrot-wip.merge", "refs/heads/carrot-other")
  events = []

  async def run_git(args, timeout=10):  # noqa: ASYNC109 -- matches the production Git adapter
    proc = await asyncio.to_thread(subprocess.run, ["git", *args], cwd="/data/openpilot", capture_output=True, text=True, timeout=timeout)
    return proc.returncode, (proc.stdout + proc.stderr).strip()

  async def notify(head):
    pass

  def prepare(repo):
    result = prepare_git_pull(repo)
    git(device, "fetch", "origin", "carrot-wip", "carrot-other")
    return result

  monkeypatch.setattr(git_status, "_git", run_git)
  monkeypatch.setattr(auto_update, "_git", run_git)
  monkeypatch.setattr(auto_update, "get_git_status", git_status._read_status)
  monkeypatch.setattr(auto_update, "prepare_git_pull", prepare)
  monkeypatch.setattr(auto_update, "read_auto_update_state", dict)
  monkeypatch.setattr(auto_update, "write_auto_update_event", lambda status, **fields: events.append(status) or {"status": status})
  monkeypatch.setattr(auto_update, "_set_auto_update_alert", lambda *args: None)
  monkeypatch.setattr(auto_update, "write_git_pull_time", lambda: None)
  monkeypatch.setattr(auto_update, "_notify_cwp", notify)
  monkeypatch.setattr(auto_update, "_last_pull_at", float("-inf"))
  assert asyncio.run(auto_update._attempt_update(types.SimpleNamespace(ready=lambda: True))) == (True, True, expected)
  assert events == ["pulling", "updated"]
  assert git(device, "rev-parse", "HEAD") == expected
  assert not (device / "other-model.txt").exists()
  assert ["git", "merge", "--ff-only", expected] in commands


def test_recovery_pull_uses_same_selected_branch_repair(tmp_path, monkeypatch):
  from openpilot.selfdrive.carrot.server.services import git_config
  _, _, device = checkout(tmp_path)
  expected = add_other_model(device)
  git(device, "config", "--add", "branch.carrot-wip.merge", "refs/heads/carrot-other")
  monkeypatch.chdir(device)
  assert git_config.main() == 0
  assert git(device, "rev-parse", "HEAD") == expected
  assert not (device / "other-model.txt").exists()


def test_duplicate_tracking_preserves_valid_renamed_branch_and_remote(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "branch", "-m", "my-local-branch")
  git(device, "remote", "rename", "origin", "my-fork")
  git(device, "config", "--add", "branch.my-local-branch.merge", "refs/heads/carrot-wip")
  rc, output, target = prepare_git_pull(str(device))
  assert rc == 0, output
  assert target == git(device, "rev-parse", "refs/remotes/my-fork/carrot-wip")
  assert git(device, "config", "--get-all", "branch.my-local-branch.merge") == "refs/heads/carrot-wip"
  assert git(device, "branch", "--show-current") == "my-local-branch"


def test_duplicate_tracking_is_not_repaired_before_successful_fetch(tmp_path, monkeypatch):
  _, _, device = checkout(tmp_path)
  add_other_model(device)
  git(device, "config", "--add", "branch.carrot-wip.merge", "refs/heads/carrot-other")
  before = (device / ".git/config").read_bytes()
  original = subprocess.run

  def fail_fetch(args, **kwargs):
    if args[:2] == ["git", "fetch"]:
      return subprocess.CompletedProcess(args, 1, "", "offline")
    return original(args, **kwargs)

  monkeypatch.setattr(subprocess, "run", fail_fetch)
  rc, output, target = prepare_git_pull(str(device))
  assert rc != 0 and not target, output
  assert (device / ".git/config").read_bytes() == before


@pytest.mark.parametrize("api", ["job", "sync"])
def test_pull_refuses_divergence_without_merging_other_history(web_dispatcher, api):
  dispatcher, device, _ = web_dispatcher
  git(device, "config", "user.name", "Local change")
  git(device, "config", "user.email", "test@example.invalid")
  (device / "local.txt").write_text("local commit\n")
  git(device, "add", "local.txt")
  git(device, "commit", "-qm", "local commit")
  before = git(device, "rev-parse", "HEAD")
  result = dispatch(dispatcher, api, "git_pull")
  assert not result["ok"], result
  assert git(device, "rev-parse", "HEAD") == before


FETCH_ALL = ["git", "fetch", "--all", "--prune"]


def shallow_layout(device):
  """Depth-1 device on carrot-wip; upstream then adds a merge, a long side line and branches on/ahead of the new tip."""
  seed, remote = device.parent / "seed", device.parent / "origin.git"
  git(device, "config", "--replace-all", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")

  def commit(name):
    (seed / f"{name}.txt").write_text(f"{name}\n")
    git(seed, "add", f"{name}.txt")
    git(seed, "commit", "-qm", name)

  git(seed, "checkout", "-q", "-b", "long-line", "HEAD~1")
  for i in range(30):
    commit(f"long{i}")
  git(seed, "checkout", "-q", "-b", "feature", "carrot-wip")
  commit("feature")
  git(seed, "checkout", "-q", "carrot-wip")
  git(seed, "merge", "-q", "--no-ff", "-m", "merge feature", "feature")
  # Fetched with --depth=1 these two would be marked shallow and cut HEAD off the tracked tip.
  git(seed, "branch", "same-as-tip")
  git(seed, "branch", "mid", "HEAD~1")
  git(seed, "checkout", "-q", "-b", "ahead")
  commit("ahead")
  git(seed, "checkout", "-q", "carrot-wip")
  git(seed, "push", "-q", str(remote), "--all")
  fork = device.parent / "fork.git"
  git(device.parent, "clone", "-q", "--bare", str(remote), str(fork))
  git(device, "remote", "add", "fork", fork.as_uri())
  return seed, {"origin": remote, "fork": fork}, device


def run_steps(device, steps):
  for argv in steps:
    proc = subprocess.run(argv, cwd=device, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, (argv, proc.stdout + proc.stderr)


def has_ref(device, ref):
  return git(device, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0


def missing_objects(device, seed, *branches):
  shas = "".join(git(seed, "rev-parse", branch) + "\n" for branch in branches)
  proc = subprocess.run(["git", "cat-file", "--batch-check"], cwd=device, input=shas, capture_output=True, text=True)
  return all(line.endswith(" missing") for line in proc.stdout.splitlines())


def push_commit(seed, remote, name):
  (seed / f"{name}.txt").write_text(f"{name}\n")
  git(seed, "add", f"{name}.txt")
  git(seed, "commit", "-qm", name)
  git(seed, "push", "-q", str(remote), "carrot-wip")


FOREIGN = ("long-line", "feature", "same-as-tip", "mid", "ahead")


def test_fetch_all_commands_keep_full_clone_command(tmp_path):
  _, remote, _ = checkout(tmp_path)
  full = tmp_path / "full"
  git(tmp_path, "clone", "-q", remote.as_uri(), str(full))
  for command in (FETCH_ALL, ["git", "fetch", "origin", "--prune", "--force"]):
    assert list(fetch_all_commands(str(full), command)) == [command]
  assert list(fetch_branch_commands(str(full), "origin", "never-fetched")) == []
  assert shallow_remote_refs(str(full)) is None


@pytest.mark.parametrize("upstream", ["origin", "fork", "detached"])
def test_fetch_all_commands_shallow_clone_fetches_only_tracked_upstreams(tmp_path, upstream):
  # 12-08 device: even depth-1 tips of the old foreign branches were 210 MB and timed out; none may be downloaded.
  _, _, device = checkout(tmp_path)
  seed, remotes, _ = shallow_layout(device)
  head = git(device, "rev-parse", "HEAD")
  for name in remotes:
    git(device, "update-ref", f"refs/remotes/{name}/gone", head)
  if upstream == "detached":
    git(device, "checkout", "-q", "--detach")
  else:
    git(device, "config", "branch.carrot-wip.remote", upstream)

  run_steps(device, fetch_all_commands(str(device), FETCH_ALL))

  for name in remotes:
    assert not has_ref(device, f"refs/remotes/{name}/gone")
    assert not any(has_ref(device, f"refs/remotes/{name}/{foreign}") for foreign in FOREIGN)
  assert missing_objects(device, seed, "long-line", "ahead")
  tracked = "origin" if upstream == "detached" else upstream
  assert git(device, "rev-parse", f"refs/remotes/{tracked}/carrot-wip") == git(seed, "rev-parse", "carrot-wip")
  if upstream == "detached":
    assert git(device, "rev-parse", "HEAD") == head
    return
  git(device, "merge", "-q", "--ff-only", "@{upstream}")
  assert git(device, "rev-parse", "HEAD") == git(seed, "rev-parse", "carrot-wip")
  push_commit(seed, remotes[upstream], "next")
  git(device, "pull", "-q", "--ff-only")
  assert git(device, "rev-parse", "HEAD") == git(seed, "rev-parse", "carrot-wip")


@pytest.mark.parametrize("api", ["job", "sync"])
def test_web_branch_list_on_shallow_clone_lists_ls_remote_without_download(web_dispatcher, api, monkeypatch):
  from openpilot.selfdrive.carrot.server.services import branch_catalog
  dispatcher, device, commands = web_dispatcher
  seed, remotes, _ = shallow_layout(device)
  monkeypatch.setattr(branch_catalog, "UPSTREAM_URL", remotes["origin"].as_uri())
  monkeypatch.setattr(branch_catalog, "FORK_URL", remotes["fork"].as_uri())
  result = dispatch(dispatcher, api, "git_branch_list")
  assert result["ok"], result
  assert FETCH_ALL not in commands
  advertised = {f"{name}/{line.split(chr(9))[1].removeprefix('refs/heads/')}"
                for name in remotes for line in git(device, "ls-remote", "--heads", name).splitlines()}
  assert len(advertised) == 12
  # FMS labels the fixed second source by its owner regardless of the configured Git remote alias.
  assert set(result["branches"]) == {ref.replace("fork/", "fullmetalsonic/", 1) for ref in advertised} | {"carrot-wip"}
  assert result["remote_errors"] == {}
  assert not has_ref(device, "refs/remotes/origin/long-line") and not has_ref(device, "refs/remotes/fork/ahead")
  assert missing_objects(device, seed, "long-line", "ahead")
  result = dispatch(dispatcher, api, "git_pull")
  assert result["ok"], result
  assert git(device, "rev-parse", "HEAD") == git(seed, "rev-parse", "carrot-wip")


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("branch", ["ahead", "same-as-tip"])
def test_web_checkout_never_fetched_branch_on_shallow_clone(web_dispatcher, api, branch, monkeypatch):
  from openpilot.selfdrive.carrot.server.services import branch_catalog
  dispatcher, device, _ = web_dispatcher
  seed, remotes, _ = shallow_layout(device)
  monkeypatch.setattr(branch_catalog, "UPSTREAM_URL", remotes["origin"].as_uri())
  monkeypatch.setattr(branch_catalog, "FORK_URL", remotes["fork"].as_uri())
  result = dispatch(dispatcher, api, "git_checkout", branch=f"origin/{branch}", kind="remote", remote="origin", name=branch)
  assert result["ok"], result
  assert git(device, "branch", "--show-current") == branch
  assert git(device, "rev-parse", "HEAD") == git(seed, "rev-parse", branch)
  assert git(device, "rev-parse", "--abbrev-ref", "@{upstream}") == f"origin/{branch}"
  assert missing_objects(device, seed, "long-line")
  shallow = (device / ".git/shallow").read_text()
  if branch == "ahead":
    assert git(device, "rev-list", "--count", "HEAD") == "1"
  else:
    # Its commit was already complete (tracked tip): a depth-1 fetch would have cut carrot-wip's pull below.
    assert git(device, "rev-parse", "HEAD") not in shallow

  push_commit(seed, remotes["origin"], "while-away")
  result = dispatch(dispatcher, api, "git_checkout", branch="carrot-wip", kind="local", name="carrot-wip")
  assert result["ok"], result
  result = dispatch(dispatcher, api, "git_pull")
  assert result["ok"], result
  assert git(device, "rev-parse", "HEAD") == git(seed, "rev-parse", "carrot-wip")


@pytest.mark.parametrize("api", ["job", "sync"])
def test_web_repo_fetch_on_shallow_clone_restores_tracked_upstream(web_dispatcher, api):
  dispatcher, device, _ = web_dispatcher
  seed, remotes, _ = shallow_layout(device)
  git(device, "config", f"url.{remotes['origin'].as_uri()}.insteadOf", "https://github.com/ajouatom/openpilot.git")
  git(device, "update-ref", "-d", "refs/remotes/origin/carrot-wip")
  git(device, "update-ref", "refs/remotes/origin/gone", "HEAD")
  result = dispatch(dispatcher, api, "git_reset_repo_fetch")
  assert result["ok"], result
  assert git(device, "rev-parse", "refs/remotes/origin/carrot-wip") == git(seed, "rev-parse", "carrot-wip")
  assert not has_ref(device, "refs/remotes/origin/gone") and not has_ref(device, "refs/remotes/origin/long-line")
  assert missing_objects(device, seed, "long-line", "ahead")
  result = dispatch(dispatcher, api, "git_pull")
  assert result["ok"], result
  assert git(device, "rev-parse", "HEAD") == git(seed, "rev-parse", "carrot-wip")


def test_fetch_all_commands_switch_away_and_back_keeps_pull_working(tmp_path):
  # Review 12-08: on X, a fetch-all took origin/carrot-wip at depth 1 and the left-behind carrot-wip could no longer ff.
  seed, remote, device = checkout(tmp_path)
  git(device, "config", "--replace-all", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
  git(seed, "checkout", "-q", "-b", "X")
  (seed / "x.txt").write_text("x\n")
  git(seed, "add", "x.txt")
  git(seed, "commit", "-qm", "x")
  git(seed, "push", "-q", str(remote), "X")
  git(seed, "checkout", "-q", "carrot-wip")

  run_steps(device, fetch_all_commands(str(device), FETCH_ALL))
  assert not has_ref(device, "refs/remotes/origin/X")
  git(device, "merge", "-q", "--ff-only", "origin/carrot-wip")
  run_steps(device, fetch_branch_commands(str(device), "origin", "X"))
  git(device, "switch", "-q", "-c", "X", "--track", "origin/X")
  (seed / "version.txt").write_text("newer\n")
  git(seed, "commit", "-qam", "upstream moves while the device is on X")
  git(seed, "push", "-q", str(remote), "carrot-wip")
  run_steps(device, fetch_all_commands(str(device), FETCH_ALL))
  git(device, "switch", "-q", "carrot-wip")
  git(device, "merge", "-q", "--ff-only", "origin/carrot-wip")
  assert git(device, "rev-parse", "HEAD") == git(seed, "rev-parse", "carrot-wip")


@pytest.mark.parametrize("api", ["job", "sync"])
def test_web_repo_reset_on_shallow_clone_lists_server_branches_and_uses_current_tips(web_dispatcher, api):
  # Review 12-08: the reset list came from `git branch -r` (only fetched refs) and a stale foreign ref reset to an old commit.
  dispatcher, device, _ = web_dispatcher
  seed, remotes, _ = shallow_layout(device)
  git(device, "config", f"url.{remotes['origin'].as_uri()}.insteadOf", "https://github.com/ajouatom/openpilot.git")
  result = dispatch(dispatcher, api, "git_reset_repo_fetch")
  assert result["ok"], result
  server = {line.split("\t")[1].removeprefix("refs/heads/") for line in git(device, "ls-remote", "--heads", "origin").splitlines()}
  assert set(result["branches"]) == server
  git(device, "update-ref", "refs/remotes/origin/mid", git(device, "rev-parse", "HEAD"))  # left over, older than the server's mid
  for branch in ("ahead", "mid"):
    result = dispatch(dispatcher, api, "git_reset_repo_checkout", branch=branch)
    assert result["ok"], result
    assert git(device, "rev-parse", "HEAD") == git(seed, "rev-parse", branch)


@pytest.fixture
def web_pull_api(web_dispatcher, monkeypatch):
  from openpilot.selfdrive.carrot.server.services import git_status

  dispatcher, device, commands = web_dispatcher
  name = dispatcher.__package__ + ".routes"
  spec = importlib.util.spec_from_file_location(name, Path(dispatcher.__file__).with_name("routes.py"))
  routes = importlib.util.module_from_spec(spec)
  monkeypatch.setitem(sys.modules, name, routes)
  spec.loader.exec_module(routes)
  flags = {"IsOffroad"}
  monkeypatch.setattr(dispatcher, "Params", lambda: types.SimpleNamespace(get_bool=flags.__contains__))
  monkeypatch.setattr(dispatcher, "PULL_POLL_SECONDS", 0.01)
  monkeypatch.setattr(dispatcher.jobs, "_loaded", True)
  monkeypatch.setattr(dispatcher.jobs, "persist_now", lambda: None)
  monkeypatch.setattr(git_status, "REPO_DIR", str(device))
  monkeypatch.setattr(git_status, "_cache", None)
  monkeypatch.setattr(git_status, "_lock", None)

  async def click():
    async def body():
      return {"action": "git_pull"}
    response = await routes.api_tools_start(types.SimpleNamespace(json=body))
    return routes.jobs.jobs()[json.loads(response.body)["job_id"]]

  return routes, device, commands, flags, click


async def wait_for_pull(job, *, waiting=False):
  async def reached():
    while job["status"] == "running" and not (waiting and "Waiting for the build" in job["log"]):
      await asyncio.sleep(0.01)
  await asyncio.wait_for(reached(), 10)
  assert (job["status"] == "running") == waiting, job


def test_web_button_waits_once_and_resumes_without_a_browser(web_pull_api):
  from openpilot.common.repo_update import repo_lock
  routes, device, commands, _, click = web_pull_api
  git(device, "remote", "rename", "origin", "fullmetalsonic")
  git(device, "remote", "add", "origin", "file:///missing/upstream")
  expected = git(device.parent / "seed", "rev-parse", "HEAD")

  async def run():
    with repo_lock():
      job = await click()
      await wait_for_pull(job, waiting=True)
      for _ in range(4):
        assert await click() is job
      snapshot = routes.jobs.snapshot(job)
      assert not snapshot["done"] and "자동" in snapshot["message"]
      assert routes.jobs._sanitize_loaded_job(snapshot)["status"] == "failed"
      assert not commands
    await wait_for_pull(job)
    assert job["status"] == "done", job
    assert git(device, "rev-parse", "HEAD") == expected
    assert len([cmd for cmd in commands if cmd[1] == "fetch"]) == 1
    assert [cmd for cmd in commands if cmd[1] == "merge"] == [["git", "merge", "--ff-only", expected]]
    assert not any(cmd[1] == "reset" for cmd in commands)
    again = await click()
    assert again is not job
    await wait_for_pull(again)
    assert again["status"] == "done" and "already up to date" in again["log"].lower()

  asyncio.run(run())


@pytest.mark.parametrize("change", ["branch", "head", "remote", "tracking", "dirty", "timeout"])
def test_waiting_button_cannot_apply_to_changed_state(web_pull_api, monkeypatch, change):
  from openpilot.common.repo_update import repo_lock
  routes, device, commands, _, click = web_pull_api
  dispatcher = sys.modules[routes.run_tool_job.__module__]

  async def run():
    with repo_lock():
      if change == "timeout":
        monkeypatch.setattr(dispatcher, "PULL_WAIT_SECONDS", 0.05)
      job = await click()
      await wait_for_pull(job, waiting=True)
      if change == "branch":
        git(device, "switch", "-c", "other")
      elif change == "head":
        git(device, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-qm", "other")
      elif change == "remote":
        git(device, "remote", "set-url", "origin", "file:///another")
      elif change == "tracking":
        git(device, "config", "branch.carrot-wip.merge", "refs/heads/other")
      elif change == "dirty":
        (device / "version.txt").write_text("mine")
      else:
        await wait_for_pull(job)
        assert job["error_code"] == "GIT_BUSY"
    await wait_for_pull(job)
    assert job["status"] == "failed"
    assert not any(cmd[1] in ("fetch", "reset", "merge") for cmd in commands)
    if change == "dirty":
      assert (device / "version.txt").read_text() == "mine"

  asyncio.run(run())


@pytest.mark.parametrize("state", ["ignition_on", "onroad_while_waiting", "unknown", "engaged", "after_fetch"])
def test_web_button_uses_git_state_independently_of_vehicle_flags(web_pull_api, monkeypatch, state):
  from openpilot.common.repo_update import repo_lock
  routes, device, commands, flags, click = web_pull_api
  expected = git(device.parent / "seed", "rev-parse", "HEAD")

  def ignition_on():
    flags.discard("IsOffroad")
    flags.add("IsOnroad")

  def fetch(repo):
    result = prepare_git_pull(repo)
    assert result[0] == 0
    if state == "after_fetch":
      ignition_on()
    return result

  monkeypatch.setattr(sys.modules[routes.run_tool_job.__module__], "prepare_git_pull", fetch)

  async def run():
    if state == "ignition_on":
      ignition_on()
      job = await click()
    else:
      with repo_lock():
        job = await click()
        await wait_for_pull(job, waiting=True)
        if state == "onroad_while_waiting":
          ignition_on()
        elif state == "unknown":
          flags.clear()
        elif state == "engaged":
          ignition_on()
          flags.add("IsEngaged")
    await wait_for_pull(job)
    assert job["status"] == "done", job
    assert git(device, "rev-parse", "HEAD") == expected
    assert len([cmd for cmd in commands if cmd[1] == "fetch"]) == 1
    assert [cmd for cmd in commands if cmd[1] == "merge"] == [["git", "merge", "--ff-only", expected]]
    assert not any(cmd[1] == "reset" for cmd in commands)

  asyncio.run(run())


@pytest.mark.parametrize("change", ["dirty", "tracking"])
def test_web_button_preserves_changes_during_download(web_pull_api, monkeypatch, change):
  routes, device, commands, _, click = web_pull_api
  original = git(device, "rev-parse", "HEAD")

  def fetch(repo):
    result = prepare_git_pull(repo)
    assert result[0] == 0
    if change == "dirty":
      (device / "version.txt").write_text("mine")
    else:
      git(device, "config", "branch.carrot-wip.merge", "refs/heads/other")
    return result

  monkeypatch.setattr(sys.modules[routes.run_tool_job.__module__], "prepare_git_pull", fetch)

  async def run():
    job = await click()
    await wait_for_pull(job)
    assert job["status"] == "failed"
    assert git(device, "rev-parse", "HEAD") == original
    assert any(cmd[1] == "fetch" for cmd in commands)
    assert not any(cmd[1] in ("reset", "merge") for cmd in commands)
    if change == "dirty":
      assert (device / "version.txt").read_text() == "mine"

  asyncio.run(run())


def test_background_status_does_not_fetch_or_hold_checkout_during_network(web_pull_api, monkeypatch):
  from openpilot.common.repo_update import repo_lock
  from openpilot.selfdrive.carrot.server.services import git_status
  _, device, _, _, click = web_pull_api
  expected = git(device.parent / "seed", "rev-parse", "HEAD")
  original = git(device, "rev-parse", "@{u}")
  read = git_status._git
  checking, resume = asyncio.Event(), asyncio.Event()

  async def slow(args, **kwargs):
    assert args[0] != "fetch"
    if args[0] == "ls-remote":
      assert args[-1] == "refs/heads/carrot-wip"
      with repo_lock():
        checking.set()
      await resume.wait()
    return await read(args, **kwargs)

  async def run():
    status = await git_status.get_git_status(force=True)
    assert status["comparison_pending"] and status["target_head"] == expected and not status["behind"]
    assert git(device, "rev-parse", "@{u}") == original
    assert git(device, "cat-file", "-e", expected, check=False).returncode
    monkeypatch.setattr(git_status, "_git", slow)
    in_flight = asyncio.create_task(git_status.get_git_status(force=True))
    await asyncio.wait_for(checking.wait(), 5)
    job = await click()
    await wait_for_pull(job)
    assert job["status"] == "done", job
    resume.set()
    assert not (await in_flight)["available"]
    fresh = await git_status.get_git_status()
    assert fresh["head"] == expected and not fresh["comparison_pending"] and not fresh["behind"]

  asyncio.run(run())


def test_unreachable_status_cannot_trigger_an_update(web_pull_api):
  from openpilot.selfdrive.carrot.server.services import auto_update, git_status
  _, device, _, _, _ = web_pull_api
  git(device, "fetch", "origin")
  known = asyncio.run(git_status.get_git_status())
  assert known["behind"] == 1 and not known["comparison_pending"]
  git(device, "remote", "set-url", "origin", "file:///unavailable")
  failed = asyncio.run(git_status.get_git_status(force=True))
  assert not failed["available"] and failed["state"] == "fetch_error"
  assert auto_update._verified_update_target(failed) == (0, "")
  assert git_status._cache is None


def test_button_releases_own_lock_while_index_is_in_use(web_pull_api):
  from openpilot.common.repo_update import repo_lock
  _, device, commands, _, click = web_pull_api
  lock = device / ".git/index.lock"

  async def run():
    lock.write_bytes(b"in use")
    job = await click()
    await wait_for_pull(job, waiting=True)
    with repo_lock():
      assert lock.read_bytes() == b"in use"
      assert not any(cmd[1] == "fetch" for cmd in commands)
      lock.unlink()  # Simulate the other Git process finishing.
    await wait_for_pull(job)
    assert job["status"] == "done", job
    assert len([cmd for cmd in commands if cmd[1] == "merge"]) == 1

  asyncio.run(run())


@pytest.mark.parametrize("change", ["divergent", "remote_advanced"])
def test_auto_update_verifies_advertised_tip_before_reset(web_pull_api, monkeypatch, change):
  from openpilot.selfdrive.carrot.server.services import auto_update, git_status
  _, device, commands, _, _ = web_pull_api
  if change == "divergent":
    git(device, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-qm", "fork")
  old = git(device, "rev-parse", "HEAD")
  status = asyncio.run(git_status.get_git_status())
  assert status["comparison_pending"]
  if change == "remote_advanced":
    seed = device.parent / "seed"
    git(seed, "commit", "--allow-empty", "-qm", "advanced")
    git(seed, "push", str(device.parent / "origin.git"), "carrot-wip")

  async def run_git(args, timeout):  # noqa: ASYNC109 -- matches the production Git adapter
    return await git_status._git(args, timeout=timeout)

  monkeypatch.setattr(auto_update, "_git", run_git)
  monkeypatch.setattr(auto_update, "_last_pull_at", float("-inf"))
  assert asyncio.run(auto_update._attempt_update(types.SimpleNamespace(ready=lambda: True))) == (False, False, "")
  assert any(cmd[1] == "fetch" for cmd in commands)
  assert not any(cmd[1] in ("merge", "reset") for cmd in commands)
  assert git(device, "rev-parse", "HEAD") == old
