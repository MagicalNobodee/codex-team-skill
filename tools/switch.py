#!/usr/bin/env python3
"""Safe, read-only-by-default switcher and rollback tool for the Team skill.

Uses Python standard library only. Never modifies files unless --apply is passed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import stat
import sys
from contextlib import contextmanager
import fcntl
from pathlib import Path
from typing import Callable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CANDIDATE = PROJECT_ROOT / "skills" / "team"
DEFAULT_TARGET = Path.home() / ".codex" / "skills" / "team"
DEFAULT_BASELINE_MANIFEST = PROJECT_ROOT / "baseline" / "MANIFEST.json"
DEFAULT_BACKUP_ROOT = PROJECT_ROOT / "baseline" / "backups"

def get_forbidden_exact_paths(allow_skills_parent: bool = False) -> set[Path]:
    home = Path.home().resolve()
    paths = {
        Path("/"),
        Path("/Users"),
        Path("/tmp"),
        Path("/private/tmp"),
        Path("/var"),
        Path("/etc"),
        home,
        home / ".codex",
        PROJECT_ROOT,
    }
    if not allow_skills_parent:
        paths.add(home / ".codex" / "skills")
    return paths


MACOS_SYSTEM_ROOT_LINKS = {Path("/tmp"), Path("/var"), Path("/etc")}


class SwitchError(RuntimeError):
    """Raised when safety, symlink, or manifest checks fail."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def is_ignored_runtime_cache(rel_parts: tuple[str, ...]) -> bool:
    if "__pycache__" in rel_parts:
        return True
    if rel_parts and rel_parts[-1].endswith((".pyc", ".pyo")):
        return True
    return False


def assert_no_symlink_in_chain(path: Path, label: str, allow_skills_parent: bool = False) -> Path:
    if not path.is_absolute():
        raise SwitchError(f"{label} 必须为绝对路径: {path}")
    if ".." in path.parts:
        raise SwitchError(f"{label} 包含非法 '..' 路径段: {path}")
    if path.exists() or path.is_symlink():
        if stat.S_ISLNK(os.lstat(path).st_mode):
            raise SwitchError(f"{label} 本身是符号链接，拒绝操作: {path}")
    cur = Path(path.anchor)
    for part in path.parts[1:]:
        cur = cur / part
        if cur in MACOS_SYSTEM_ROOT_LINKS:
            continue
        if cur.exists() or cur.is_symlink():
            st = os.lstat(cur)
            if stat.S_ISLNK(st.st_mode):
                raise SwitchError(f"{label} 路径链中包含符号链接: {cur}")
    resolved = path.resolve()
    if resolved in get_forbidden_exact_paths(allow_skills_parent=allow_skills_parent):
        raise SwitchError(f"{label} 指向受保护的顶层路径，拒绝操作: {resolved}")
    return resolved


def assert_non_overlapping(a: Path, b: Path, label_a: str, label_b: str) -> None:
    if a == b or a in b.parents or b in a.parents:
        raise SwitchError(f"{label_a} ({a}) 与 {label_b} ({b}) 路径重叠或包含，拒绝操作")


def assert_path_not_symlink(path: Path, label: str) -> None:
    assert_no_symlink_in_chain(path, label)
    if path.exists() or path.is_symlink():
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise SwitchError(f"{label} 是符号链接，拒绝操作: {path}")


def atomic_write_json(path: Path, payload: dict, label: str) -> None:
    assert_path_not_symlink(path, label)
    parent = path.parent
    assert_no_symlink_in_chain(parent, f"{label}父目录")
    parent.mkdir(parents=True, exist_ok=True)
    tmp_path = parent / f".{path.name}.tmp.{os.getpid()}"
    assert_path_not_symlink(tmp_path, f"{label}临时文件")
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


@contextmanager
def acquire_switch_locks(lock_dirs: list[Path]):
    fds: list[int] = []
    seen: set[Path] = set()
    try:
        for d in sorted(lock_dirs, key=lambda p: str(p)):
            assert_no_symlink_in_chain(d, "锁目录", allow_skills_parent=True)
            d.mkdir(parents=True, exist_ok=True)
            lock_file = d / ".team_switch.lock"
            if lock_file in seen:
                continue
            seen.add(lock_file)
            assert_path_not_symlink(lock_file, "互斥锁文件")
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(lock_file, flags, 0o600)
            except OSError as exc:
                raise SwitchError(f"无法安全打开互斥锁文件 {lock_file}: {exc}") from exc
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                raise SwitchError(f"检测到并发切换正在进行（锁占用: {lock_file}），拒绝操作") from exc
            fds.append(fd)
        yield
    finally:
        for fd in reversed(fds):
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def scan_directory(root: Path, label: str) -> dict[str, dict[str, int | str]]:
    assert_no_symlink_in_chain(root, label)
    if not root.exists():
        raise SwitchError(f"{label} 不存在: {root}")
    st_root = os.lstat(root)
    if stat.S_ISLNK(st_root.st_mode) or not stat.S_ISDIR(st_root.st_mode):
        raise SwitchError(f"{label} 不是普通目录: {root}")

    records: dict[str, dict[str, int | str]] = {}
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir_parts = cur_dir.relative_to(root).parts if cur_dir != root else ()
        for dname in list(dirnames):
            dpath = cur_dir / dname
            dst = os.lstat(dpath)
            if stat.S_ISLNK(dst.st_mode):
                raise SwitchError(f"{label} 内发现目录符号链接: {dpath}")
            if is_ignored_runtime_cache(rel_dir_parts + (dname,)):
                dirnames.remove(dname)
        dirnames.sort()
        for fname in sorted(filenames):
            fpath = cur_dir / fname
            rel_parts = rel_dir_parts + (fname,)
            fst = os.lstat(fpath)
            if stat.S_ISLNK(fst.st_mode):
                raise SwitchError(f"{label} 内发现文件符号链接: {fpath}")
            if not stat.S_ISREG(fst.st_mode):
                raise SwitchError(f"{label} 内发现非常规文件: {fpath}")
            if is_ignored_runtime_cache(rel_parts):
                continue
            rel_posix = "/".join(rel_parts)
            records[rel_posix] = {
                "path": rel_posix,
                "bytes": fst.st_size,
                "sha256": sha256_file(fpath),
            }
    if not records:
        raise SwitchError(f"{label} 为空目录，拒绝操作: {root}")
    return records


def normalize_rel_path(raw: str, prefix: str = "team/") -> str:
    rel = raw.strip().lstrip("./")
    if rel.startswith(prefix):
        rel = rel[len(prefix) :]
    if not rel or ".." in Path(rel).parts or rel.startswith("/"):
        raise SwitchError(f"清单中包含非法相对路径: {raw}")
    return rel


def load_manifest(manifest_path: Path, label: str) -> dict[str, str]:
    assert_no_symlink_in_chain(manifest_path, label)
    if not manifest_path.is_file():
        raise SwitchError(f"{label} 不存在: {manifest_path}")
    text = manifest_path.read_text(encoding="utf-8")
    stripped = text.lstrip()
    expected: dict[str, str] = {}
    if stripped.startswith("{"):
        data = json.loads(text)
        files = data.get("files")
        if not isinstance(files, list) or not files:
            raise SwitchError(f"{label} 缺少非空 files 列表: {manifest_path}")
        for item in files:
            rel = normalize_rel_path(str(item["path"]))
            sha = str(item["sha256"]).strip().lower()
            if len(sha) != 64:
                raise SwitchError(f"{label} 中 {rel} 的 sha256 无效")
            expected[rel] = sha
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) != 2:
                raise SwitchError(f"{label} 格式错误: {line}")
            sha_part, path_part = parts
            sha, raw_path = sha_part.strip().lower(), path_part.strip().lstrip("*")
            rel = normalize_rel_path(raw_path)
            expected[rel] = sha
    if not expected:
        raise SwitchError(f"{label} 解析结果为空: {manifest_path}")
    return expected


def diff_against_manifest(
    actual: dict[str, dict[str, int | str]],
    expected: dict[str, str],
) -> dict[str, list[str]]:
    actual_keys = set(actual.keys())
    expected_keys = set(expected.keys())
    added = sorted(actual_keys - expected_keys)
    missing = sorted(expected_keys - actual_keys)
    modified = sorted(
        k for k in (actual_keys & expected_keys) if actual[k]["sha256"] != expected[k]
    )
    return {
        "added": added,
        "missing": missing,
        "modified": modified,
        "matches": not (added or missing or modified),
    }


def assert_matches_manifest(
    actual: dict[str, dict[str, int | str]],
    expected: dict[str, str],
    subject_label: str,
    manifest_label: str,
) -> dict[str, list[str]]:
    diff = diff_against_manifest(actual, expected)
    if not diff["matches"]:
        raise SwitchError(
            f"{subject_label} 与 {manifest_label} 不一致（拒绝覆盖并行修改或未知文件）: "
            f"新增={diff['added']}, 缺失={diff['missing']}, 修改={diff['modified']}"
        )
    return diff


def populate_fresh_tree(
    src: Path,
    fresh_dst: Path,
    expected_records: dict[str, dict[str, int | str]],
    label: str,
    mid_copy_hook: Callable[[Path], None] | None = None,
) -> None:
    assert_path_not_symlink(fresh_dst, label)
    if fresh_dst.exists():
        raise SwitchError(f"{label} 已存在，拒绝覆盖: {fresh_dst}")
    fresh_dst.mkdir(parents=True, exist_ok=False)
    items = sorted(expected_records.items())
    half = max(1, len(items) // 2)
    for idx, (rel, _meta) in enumerate(items):
        sfile = src / rel
        st = os.lstat(sfile)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise SwitchError(f"源文件非法或为符号链接: {sfile}")
        dfile = fresh_dst / rel
        dfile.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sfile, dfile)
        if idx + 1 == half and mid_copy_hook is not None:
            mid_copy_hook(fresh_dst)
    post = scan_directory(fresh_dst, label)
    expected_hashes = {k: str(v["sha256"]) for k, v in expected_records.items()}
    assert_matches_manifest(post, expected_hashes, label, "预期写入清单")


def atomic_stage_and_swap(
    src_dir: Path,
    target_res: Path,
    expected_src_records: dict[str, dict[str, int | str]],
    expected_target_hashes: dict[str, str],
    stamp: str,
    snapshot_dst: Path | None = None,
    hooks: dict[str, Callable[[], None]] | None = None,
) -> None:
    """Stage full candidate into a sibling temp dir, move target aside, re-verify moved target,
    and only then swap staged dir into place. Never deletes unknown files in target_res.
    """
    hooks = hooks or {}
    parent = target_res.parent
    assert_no_symlink_in_chain(parent, "目标父目录", allow_skills_parent=True)
    staging_dir = parent / f".{target_res.name}.staging.{stamp}"
    moved_old_dir = parent / f".{target_res.name}.old.{stamp}"
    assert_path_not_symlink(staging_dir, "同级暂存目录")
    assert_path_not_symlink(moved_old_dir, "同级原目录移出路径")
    if staging_dir.exists() or moved_old_dir.exists():
        raise SwitchError(f"同级暂存路径已存在，拒绝操作: {staging_dir} / {moved_old_dir}")

    mid_stage_hook = hooks.get("mid_staging")
    try:
        populate_fresh_tree(
            src_dir,
            staging_dir,
            expected_src_records,
            "同级暂存目录",
            mid_copy_hook=(lambda _d: mid_stage_hook()) if mid_stage_hook else None,
        )
    except Exception:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    if "after_precheck_before_move" in hooks:
        hooks["after_precheck_before_move"]()

    os.rename(target_res, moved_old_dir)
    swapped = False
    try:
        if "after_move_before_reverify" in hooks:
            hooks["after_move_before_reverify"]()

        reverified_old = scan_directory(moved_old_dir, "移出后原目标目录二次校验")
        assert_matches_manifest(
            reverified_old,
            expected_target_hashes,
            "移出后原目标目录二次校验",
            "预检快照（检测到预检后注入的并行变化，已原样恢复原目录）",
        )

        if snapshot_dst is not None:
            populate_fresh_tree(moved_old_dir, snapshot_dst, reverified_old, "持久快照目录")

        if "before_final_swap" in hooks:
            hooks["before_final_swap"]()

        os.rename(staging_dir, target_res)
        swapped = True

        if "after_final_swap" in hooks:
            hooks["after_final_swap"]()

        final_records = scan_directory(target_res, "切换后目标目录")
        expected_src_hashes = {k: str(v["sha256"]) for k, v in expected_src_records.items()}
        assert_matches_manifest(final_records, expected_src_hashes, "切换后目标目录", "预期新版本清单")
    except Exception as exc:
        # Always restore moved_old_dir back to target_res without deleting any unknown files
        try:
            if swapped and target_res.exists():
                os.rename(target_res, staging_dir)
                swapped = False
            if not target_res.exists() and moved_old_dir.exists():
                os.rename(moved_old_dir, target_res)
        except Exception as restore_exc:
            raise SwitchError(
                f"切换异常且自动移回原目录失败，原目录完整保留在 {moved_old_dir}: {exc} (恢复错误: {restore_exc})"
            ) from exc
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            if snapshot_dst is not None and snapshot_dst.exists():
                shutil.rmtree(snapshot_dst, ignore_errors=True)
        raise

    # Only after new target_res is verified in place and persistent snapshot is verified, remove moved_old_dir
    shutil.rmtree(moved_old_dir)


def build_manifest_payload(root: Path, records: dict[str, dict[str, int | str]]) -> dict:
    return {
        "generated_at": dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds"),
        "source_dir": str(root),
        "total_files": len(records),
        "total_bytes": sum(int(v["bytes"]) for v in records.values()),
        "files": [records[k] for k in sorted(records.keys())],
    }


def cmd_manifest(args: argparse.Namespace) -> dict:
    source = Path(args.source).expanduser().resolve()
    records = scan_directory(source, "清单源目录")
    payload = build_manifest_payload(source, records)
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        assert_path_not_symlink(out_path, "清单输出路径")
        if any(p in out_path.parents for p in (Path("/tmp"), Path("/private/tmp"))):
            raise SwitchError(f"持久清单不得存放在临时目录: {out_path}")
        if args.apply:
            atomic_write_json(out_path, payload, "清单输出路径")
    return {
        "action": "manifest",
        "dry_run": not args.apply,
        "output": str(Path(args.output).expanduser().resolve()) if args.output else None,
        "manifest": payload,
    }


def cmd_check(args: argparse.Namespace) -> dict:
    target = Path(args.target).expanduser()
    candidate = Path(args.candidate).expanduser()
    base_manifest_path = Path(args.expected_target_manifest).expanduser()
    cand_manifest_path = Path(args.candidate_manifest).expanduser() if args.candidate_manifest else None

    target_records = scan_directory(target, "当前目标目录")
    cand_records = scan_directory(candidate, "候选目录")
    assert_non_overlapping(target.resolve(), candidate.resolve(), "当前目标目录", "候选目录")

    base_expected = load_manifest(base_manifest_path, "基线清单")
    target_vs_base = diff_against_manifest(target_records, base_expected)
    cand_vs_base = diff_against_manifest(cand_records, base_expected)
    cand_vs_cand_manifest = None
    if cand_manifest_path:
        cand_expected = load_manifest(cand_manifest_path, "候选清单")
        cand_vs_cand_manifest = diff_against_manifest(cand_records, cand_expected)

    return {
        "action": "check",
        "dry_run": True,
        "target": str(target.resolve()),
        "candidate": str(candidate.resolve()),
        "target_matches_baseline": target_vs_base["matches"],
        "target_vs_baseline": target_vs_base,
        "candidate_matches_baseline": cand_vs_base["matches"],
        "candidate_vs_baseline": cand_vs_base,
        "candidate_vs_candidate_manifest": cand_vs_cand_manifest,
    }


def cmd_install(args: argparse.Namespace, hooks: dict[str, Callable[[], None]] | None = None) -> dict:
    target = Path(args.target).expanduser()
    candidate = Path(args.candidate).expanduser()
    expected_target_manifest_path = Path(args.expected_target_manifest).expanduser()
    cand_manifest_path = Path(args.candidate_manifest).expanduser()
    backup_root = Path(args.backup_root).expanduser()

    target_res = assert_no_symlink_in_chain(target, "目标目录")
    cand_res = assert_no_symlink_in_chain(candidate, "候选目录")
    backup_root_res = assert_no_symlink_in_chain(backup_root, "持久备份根目录")

    in_tmp = any(
        p in backup_root_res.parents or backup_root_res == p for p in (Path("/tmp"), Path("/private/tmp"))
    )
    if in_tmp and os.environ.get("TEAM_SWITCH_TEST_SANDBOX") != "1":
        raise SwitchError(f"持久备份目录禁止放在 /tmp 下: {backup_root_res}")

    assert_non_overlapping(target_res, cand_res, "目标目录", "候选目录")
    assert_non_overlapping(target_res, backup_root_res, "目标目录", "持久备份根目录")
    assert_non_overlapping(cand_res, backup_root_res, "候选目录", "持久备份根目录")

    target_records = scan_directory(target, "目标目录")
    cand_records = scan_directory(candidate, "候选目录")

    expected_target = load_manifest(expected_target_manifest_path, "预期目标清单")
    expected_cand = load_manifest(cand_manifest_path, "候选清单")

    assert_matches_manifest(target_records, expected_target, "目标目录", "预期目标清单")
    assert_matches_manifest(cand_records, expected_cand, "候选目录", "候选清单")

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"_{os.getpid()}"
    backup_dir = backup_root_res / stamp
    snapshot_dir = backup_dir / "snapshot"

    if args.apply:
        with acquire_switch_locks([target_res.parent, backup_root_res]):
            assert_path_not_symlink(backup_dir, "本次备份目录")
            assert_path_not_symlink(backup_root_res / "latest_backup.json", "备份索引文件")
            backup_dir.mkdir(parents=True, exist_ok=False)
            try:
                atomic_stage_and_swap(
                    src_dir=cand_res,
                    target_res=target_res,
                    expected_src_records=cand_records,
                    expected_target_hashes=expected_target,
                    stamp=stamp,
                    snapshot_dst=snapshot_dir,
                    hooks=hooks,
                )
                pre_manifest = build_manifest_payload(target_res, target_records)
                inst_manifest = build_manifest_payload(cand_res, cand_records)
                meta = {
                    "backup_id": stamp,
                    "created_at": pre_manifest["generated_at"],
                    "target_dir": str(target_res),
                    "candidate_dir": str(cand_res),
                    "snapshot_dir": str(snapshot_dir),
                    "pre_install_manifest": pre_manifest,
                    "installed_manifest": inst_manifest,
                }
                atomic_write_json(backup_dir / "backup_meta.json", meta, "备份元数据文件")
                atomic_write_json(
                    backup_root_res / "latest_backup.json",
                    {"latest_backup_id": stamp, "backup_dir": str(backup_dir)},
                    "备份索引文件",
                )
            except Exception:
                if backup_dir.exists() and not (backup_dir / "backup_meta.json").exists():
                    shutil.rmtree(backup_dir, ignore_errors=True)
                raise

    return {
        "action": "install",
        "dry_run": not args.apply,
        "target": str(target_res),
        "candidate": str(cand_res),
        "backup_dir": str(backup_dir),
        "files_count": len(cand_records),
        "status": "installed" if args.apply else "ready_to_install",
    }


def cmd_rollback(args: argparse.Namespace, hooks: dict[str, Callable[[], None]] | None = None) -> dict:
    target = Path(args.target).expanduser()
    backup_root = Path(args.backup_root).expanduser()
    target_res = assert_no_symlink_in_chain(target, "目标目录")
    backup_root_res = assert_no_symlink_in_chain(backup_root, "持久备份根目录")
    assert_non_overlapping(target_res, backup_root_res, "目标目录", "持久备份根目录")

    if args.backup_id:
        backup_dir = backup_root_res / args.backup_id
    else:
        latest_file = backup_root_res / "latest_backup.json"
        assert_path_not_symlink(latest_file, "备份索引文件")
        if not latest_file.is_file():
            raise SwitchError(f"未找到安装备份索引: {latest_file}")
        latest_data = json.loads(latest_file.read_text(encoding="utf-8"))
        backup_dir = Path(latest_data["backup_dir"])

    backup_dir_res = assert_no_symlink_in_chain(backup_dir, "备份目录")
    meta_file = backup_dir_res / "backup_meta.json"
    snapshot_dir = backup_dir_res / "snapshot"
    assert_path_not_symlink(meta_file, "备份元数据文件")
    assert_path_not_symlink(snapshot_dir, "安装前快照目录")
    if not meta_file.is_file() or not snapshot_dir.is_dir():
        raise SwitchError(f"备份目录不完整，缺少 backup_meta.json 或 snapshot/: {backup_dir_res}")

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    if Path(meta["target_dir"]).resolve() != target_res:
        raise SwitchError(
            f"备份记录的目标目录 ({meta['target_dir']}) 与当前指定目标 ({target_res}) 不一致，拒绝回退"
        )

    pre_expected = {
        normalize_rel_path(item["path"]): str(item["sha256"]).lower()
        for item in meta["pre_install_manifest"]["files"]
    }
    installed_expected = {
        normalize_rel_path(item["path"]): str(item["sha256"]).lower()
        for item in meta["installed_manifest"]["files"]
    }

    snapshot_records = scan_directory(snapshot_dir, "安装前快照目录")
    assert_matches_manifest(snapshot_records, pre_expected, "安装前快照目录", "备份元数据")

    target_records = scan_directory(target_res, "当前目标目录")
    assert_matches_manifest(
        target_records,
        installed_expected,
        "当前目标目录",
        "已安装候选版清单（检测到安装后存在并行修改或未知文件，拒绝覆盖回退）",
    )

    if args.apply:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"_{os.getpid()}"
        with acquire_switch_locks([target_res.parent, backup_root_res]):
            atomic_stage_and_swap(
                src_dir=snapshot_dir,
                target_res=target_res,
                expected_src_records=snapshot_records,
                expected_target_hashes=installed_expected,
                stamp=stamp,
                snapshot_dst=None,
                hooks=hooks,
            )

    return {
        "action": "rollback",
        "dry_run": not args.apply,
        "target": str(target_res),
        "restored_from_snapshot": str(snapshot_dir),
        "backup_id": meta["backup_id"],
        "restored_files_count": len(snapshot_records),
        "status": "rolled_back" if args.apply else "ready_to_rollback",
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only-by-default manifest checker, installer, and snapshot rollback tool."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="只读核对目标目录、候选目录与清单差异")
    p_check.add_argument("--target", default=str(DEFAULT_TARGET))
    p_check.add_argument("--candidate", default=str(DEFAULT_CANDIDATE))
    p_check.add_argument("--expected-target-manifest", default=str(DEFAULT_BASELINE_MANIFEST))
    p_check.add_argument("--candidate-manifest", default=None)

    p_manifest = sub.add_parser("manifest", help="扫描目录生成精确 SHA-256 清单（默认只读输出）")
    p_manifest.add_argument("--source", default=str(DEFAULT_CANDIDATE))
    p_manifest.add_argument("--output", default=None)
    p_manifest.add_argument("--apply", action="store_true", help="显式写入 --output 清单文件")

    p_install = sub.add_parser("install", help="校验清单、持久保存安装前快照并切换版本（默认只读预检）")
    p_install.add_argument("--target", default=str(DEFAULT_TARGET))
    p_install.add_argument("--candidate", default=str(DEFAULT_CANDIDATE))
    p_install.add_argument("--expected-target-manifest", default=str(DEFAULT_BASELINE_MANIFEST))
    p_install.add_argument("--candidate-manifest", required=True, help="必须提供候选版校验清单")
    p_install.add_argument("--backup-root", default=str(DEFAULT_BACKUP_ROOT))
    p_install.add_argument("--apply", action="store_true", help="显式执行持久备份与安装写入")

    p_rb = sub.add_parser("rollback", help="校验无并行改动后精确恢复到安装前持久快照（默认只读预检）")
    p_rb.add_argument("--target", default=str(DEFAULT_TARGET))
    p_rb.add_argument("--backup-root", default=str(DEFAULT_BACKUP_ROOT))
    p_rb.add_argument("--backup-id", default=None)
    p_rb.add_argument("--apply", action="store_true", help="显式执行快照回退写入")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            res = cmd_check(args)
        elif args.command == "manifest":
            res = cmd_manifest(args)
        elif args.command == "install":
            res = cmd_install(args)
        elif args.command == "rollback":
            res = cmd_rollback(args)
        else:
            raise SwitchError(f"未知子命令: {args.command}")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except SwitchError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
