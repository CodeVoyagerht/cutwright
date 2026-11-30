#!/usr/bin/env python3
"""把 cutwright 技能装到各家的 skill 目录。

各家读的位置不一样（而且 Codex 与 Gemini 更认 ``.agents/skills``），所以做法是
**一份真源、多处落地**：本目录永远是唯一真源，安装只是一次复制（默认）或软链。

    python scripts/install.py                 # 装到本机所有已知位置
    python scripts/install.py --target claude # 只装 Claude Code
    python scripts/install.py --link          # 用软链（仅 POSIX / 开了开发者模式的 Windows）
    python scripts/install.py --dir D:/skills # 装到自定义目录的父级
    python scripts/install.py --dry-run       # 只看会写哪

设计取舍：Windows 上默认**复制**而不是软链。软链要管理员或开发者模式，
一个"装不上"的技能比"装了两份、要记得重新同步"的技能更糟。
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(HERE)          # .../skills/cutwright
SKILL_NAME = os.path.basename(SKILL_DIR)
PRESET_ID = "cutwright"     # 预设目录名必须等于这个 id，由代码兜住
HOME = os.path.expanduser("~")

# (键, 说明, 目标父目录)。同一份技能可能被多处读，重复装不冲突。
TARGETS = [
    ("dsh", "DeepSeek Harness（配合 preset/ 里的「剪匠」预设）",
     os.path.join(HOME, ".dsh", "skills")),
    ("agents", "通用 .agents（Cursor / Codex / Gemini 原生识别）",
     os.path.join(HOME, ".agents", "skills")),
    ("claude", "Claude Code", os.path.join(HOME, ".claude", "skills")),
    ("cursor", "Cursor", os.path.join(HOME, ".cursor", "skills")),
    ("codex", "Codex", os.path.join(HOME, ".codex", "skills")),
    ("gemini", "Gemini CLI", os.path.join(HOME, ".gemini", "skills")),
]


def _is_our_skill(path: str) -> bool:
    """目标目录是不是**这个**技能的一份安装。

    覆盖前必须问这一句：用户可能把 ``--dir`` 指到自己的代码目录，而那里正好有个
    叫 ``cutwright`` 的项目。``rmtree`` 一个同名目录是不可撤销的，宁可拒绝。
    """
    skill_md = os.path.join(path, "SKILL.md")
    if not os.path.isfile(skill_md):
        return False
    try:
        with open(skill_md, encoding="utf-8") as handle:
            text = handle.read(2048)
    except OSError:
        return False
    match = re.search(r"^name:\s*(.+?)\s*$", text, re.M)
    if not match:
        return False
    return match.group(1).strip().strip("\"'") == SKILL_NAME


def _install_one(dest_root: str, *, link: bool, dry: bool,
                 force: bool, force_any: bool = False) -> str:
    dest = os.path.join(dest_root, SKILL_NAME)
    if os.path.exists(dest):
        if not force:
            return f"跳过（已存在）: {dest}"
        if not dry:
            if not force_any and not _is_our_skill(dest):
                return (f"拒绝覆盖: {dest}（里面没有 SKILL.md，或 name 不是 "
                        f"{SKILL_NAME}）——确认是你想删的目录后加 --force-any")
            try:
                shutil.rmtree(dest)
            except OSError as exc:
                return f"删不掉旧目录（{exc}）: {dest}"
    if dry:
        return f"会写入: {dest}"
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if link:
        try:
            os.symlink(SKILL_DIR, dest, target_is_directory=True)
            return f"已软链: {dest} → {SKILL_DIR}"
        except OSError as exc:            # 权限不足就诚实退回复制
            print(f"软链失败（{exc}），改为复制。", file=sys.stderr)
    shutil.copytree(SKILL_DIR, dest,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".tmp"))
    return f"已复制: {dest}"


def _preset_dirs(home: str) -> list:
    """DSH 的 agent-presets 目录：每个 profile 一份，装之前先看有没有。"""
    base = os.path.join(home, ".dsh", "profiles")
    if not os.path.isdir(base):
        return []
    found = []
    for name in sorted(os.listdir(base)):
        candidate = os.path.join(base, name, "agent-presets")
        if os.path.isdir(candidate):
            found.append(candidate)
    return found


def _preset_ok(path: str) -> bool:
    """目录看起来是不是「剪匠」预设：两个文件都在，preset.yml 里有 name。"""
    yml = os.path.join(path, "preset.yml")
    cordis = os.path.join(path, "agent.cordis.yml")
    if not (os.path.isfile(yml) and os.path.isfile(cordis)):
        return False
    try:
        with open(yml, encoding="utf-8") as handle:
            return re.search(r"^name:\s*\S+", handle.read(4096), re.M) is not None
    except OSError:
        return False


def _install_preset(home: str, *, dry: bool, force: bool) -> list:
    """把 preset/ 装成 DSH 的 agent-preset，并补一个 .agent-presets 入口。

    DSH 读的是 ``~/.dsh/profiles/<profile>/agent-presets/<id>``，而
    ``~/.dsh/.agent-presets/<id>`` 是给人看/给旧路径用的入口——两边都要有，
    否则「装好了但没有这个预设」会很难查。目录名必须等于预设 id，这里
    由代码决定，不靠人记。
    """
    repo = os.path.dirname(os.path.dirname(SKILL_DIR))
    source = os.path.join(repo, "preset")
    if not _preset_ok(source):
        return ["跳过预设: 没找到 %s（要先在仓库里跑）" % source]

    lines = []
    targets = _preset_dirs(home)
    if not targets:
        lines.append("跳过预设: %s 下没有 profiles/*/agent-presets" % os.path.join(home, ".dsh"))
    for root in targets:
        dest = os.path.join(root, PRESET_ID)
        if os.path.exists(dest):
            if not force:
                lines.append("跳过（已存在）: %s" % dest)
                continue
            if not dry:
                if not _preset_ok(dest):
                    lines.append("拒绝覆盖: %s（里面不像「剪匠」预设，先自己看一眼）" % dest)
                    continue
                shutil.rmtree(dest)
        if dry:
            lines.append("会写入: %s" % dest)
            continue
        shutil.copytree(source, dest)
        lines.append("已复制: %s" % dest)

    entry = os.path.join(home, ".dsh", ".agent-presets", PRESET_ID)
    if not os.path.exists(entry) and targets and not dry:
        os.makedirs(os.path.dirname(entry), exist_ok=True)
        try:
            os.symlink(os.path.join(targets[0], PRESET_ID), entry,
                       target_is_directory=True)
            lines.append("已链接: %s → %s" % (entry, os.path.join(targets[0], PRESET_ID)))
        except OSError:
            shutil.copytree(source, entry)
            lines.append("已复制（软链不可用）: %s" % entry)
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="安装 cutwright 技能")
    ap.add_argument("--target", default="all",
                    help="all | " + " | ".join(k for k, _, _ in TARGETS)
                         + " | preset（DSH 预设） | dir")
    ap.add_argument("--dir", help="--target dir 时的父目录")
    ap.add_argument("--link", action="store_true", help="用软链代替复制")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的安装")
    ap.add_argument("--force-any", action="store_true",
                    help="连同名但不是技能的目录也删（危险，先自己确认）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if not os.path.exists(os.path.join(SKILL_DIR, "SKILL.md")):
        print(f"这里不是技能目录: {SKILL_DIR}", file=sys.stderr)
        return 1

    if args.target == "dir":
        if not args.dir:
            print("--target dir 需要同时给 --dir", file=sys.stderr)
            return 2
        roots = [("custom", "自定义目录", os.path.abspath(args.dir))]
    elif args.target == "preset":
        roots = []
    elif args.target == "all":
        roots = TARGETS
    else:
        roots = [t for t in TARGETS if t[0] == args.target]
        if not roots:
            print(f"未知 target: {args.target}", file=sys.stderr)
            return 2

    print(f"真源: {SKILL_DIR}")
    count = 0
    for _key, label, root in roots:
        print(f"\n{label}")
        print("  " + _install_one(root, link=args.link, dry=args.dry_run,
                                  force=args.force, force_any=args.force_any))
        count += 1
    if args.target in ("all", "preset"):
        print("\nDSH 预设「剪匠」")
        for line in _install_preset(HOME, dry=args.dry_run, force=args.force):
            print("  " + line)
        count += 1
    print(f"\n{count} 个位置处理完毕"
          + ("（dry-run，未真正写入）" if args.dry_run else "") + "。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
