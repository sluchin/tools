#!/usr/bin/env python3
#
# Copyright (c) 2026 Tetsuya Higashi
#
# SPDX-License-Identifier: GPL-2.0-or-later
#
"""全リポジトリのソースの行数とコメントの行数を集計する.

ROOT の直下にある git のリポジトリごとに, 追跡しているソース (git ls-files) を
数える. 行は次の 3 つに分ける.

- コード: コードを含む行 (後ろにコメントが付いていても, コードに数える)
- コメント: コメントだけの行 (Python の docstring と Perl の POD を含む)
- 空行: 空白だけの行 (コメントの中の空行は, コメントに数える)

第三者のソース (third_party, vendor, node_modules など) は除く.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict

# 拡張子 -> (言語の名前, コメントの書き方)
#   c: // と /* */  css: /* */ だけ  hash: #  lisp: ; と #| |#
LANGS = {
    "c": ("C", "c"),
    "h": ("C/C++ Header", "c"),
    "cc": ("C++", "c"),
    "cpp": ("C++", "c"),
    "hpp": ("C/C++ Header", "c"),
    "rs": ("Rust", "c"),
    "ts": ("TypeScript", "c"),
    "tsx": ("TypeScript", "c"),
    "js": ("JavaScript", "c"),
    "mjs": ("JavaScript", "c"),
    "cjs": ("JavaScript", "c"),
    "jsx": ("JavaScript", "c"),
    "kt": ("Kotlin", "c"),
    "kts": ("Kotlin Script", "c"),
    "java": ("Java", "c"),
    "swift": ("Swift", "c"),
    "go": ("Go", "c"),
    "gradle": ("Gradle", "c"),
    "css": ("CSS", "css"),
    "py": ("Python", "hash"),
    "sh": ("Shell", "hash"),
    "bash": ("Shell", "hash"),
    "pl": ("Perl", "hash"),
    "pm": ("Perl", "hash"),
    "t": ("Perl", "hash"),
    "el": ("Emacs Lisp", "lisp"),
    "scm": ("Scheme", "lisp"),
    "lisp": ("Lisp", "lisp"),
}

# 除くパス (第三者のソースと, 生成物)
DEFAULT_EXCLUDES = [
    r"(^|/)(third_party|vendor|node_modules|dist|build|gen)/",
    r"(^|/)(fff|greatest)\.h$",
    r"\.min\.js$",
    r"(^|/)gradlew$",
]

# Rust の文字リテラル ('a', '\n', '\u{1F600}'). これに当たらない ' はライフタイム
RUST_CHAR = re.compile(r"'(\\u\{[0-9A-Fa-f]+\}|\\.|[^\\'])'")


class Counter:
    """1 つのファイルの行を, コード, コメント, 空行に分ける."""

    def __init__(self, ext, style):
        self.ext = ext
        self.style = style
        self.code = 0
        self.comment = 0
        self.blank = 0
        # 行をまたぐ状態: None, "block" (/* */ と #| |#), "pod", または閉じる引用符
        self.state = None
        self.depth = 0  # 入れ子のブロックコメントの深さ (Rust, Swift, Scheme)
        self.prev_state = None
        self.quote = None

    def count(self, lines):
        """行を数える.

        @param lines ファイルの行 (改行を除く)
        """
        for line in lines:
            if self.state == "pod":
                self.comment += 1
                if line.startswith("=cut"):
                    self.state = None
                continue
            if self.style == "hash" and self.ext in ("pl", "pm", "t") \
                    and re.match(r"=[a-zA-Z]", line) and self.state is None:
                self.comment += 1
                if not line.startswith("=cut"):
                    self.state = "pod"
                continue
            has_code, has_comment = self.scan(line)
            if has_code:
                self.code += 1
            elif has_comment or self.prev_state in ("block", "doc"):
                self.comment += 1
            elif line.strip() == "":
                self.blank += 1
            else:
                self.code += 1

    def scan(self, line):
        """1 行を走査して, コードとコメントがあるかを返す.

        @param line 行
        @return (コードがあるか, コメントがあるか)
        """
        self.prev_state = self.state  # 行の始めの状態 (コメントの中の空行を, コメントに数えるため)
        has_code = False
        has_comment = False
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            st = self.state
            if st == "block":
                has_comment = True
                close = "*/" if self.style in ("c", "css") else "|#"
                opener = "/*" if self.style in ("c", "css") else "#|"
                if line.startswith(close, i):
                    self.depth -= 1
                    i += 2
                    if self.depth == 0:
                        self.state = None
                    continue
                if self.ext in ("rs", "swift", "scm") and line.startswith(opener, i):
                    self.depth += 1
                    i += 2
                    continue
                i += 1
                continue
            if st == "doc":
                # Python の docstring (行の始めの三重引用符)
                has_comment = True
                end = line.find(self.quote, i)
                if end < 0:
                    break
                self.state = None
                i = end + 3
                continue
            if st is not None:
                # 行をまたぐ文字列 (三重引用符, テンプレートリテラル, C++ の生の文字列ではない)
                has_code = True
                i = self.skip_string(line, i, st)
                continue
            if ch in " \t\r\f\v":
                i += 1
                continue
            # コメントの始まり
            if self.style in ("c", "css") and line.startswith("/*", i):
                self.state = "block"
                self.depth = 1
                has_comment = True
                i += 2
                continue
            if self.style == "c" and line.startswith("//", i):
                has_comment = True
                break
            if self.style == "hash" and ch == "#" and self.hash_starts_comment(line, i):
                has_comment = True
                break
            if self.style == "lisp":
                if line.startswith("#|", i):
                    self.state = "block"
                    self.depth = 1
                    has_comment = True
                    i += 2
                    continue
                if line.startswith("#\\", i):
                    # Scheme の文字 (#\; や #\")
                    i += 3
                    has_code = True
                    continue
                if ch == ";":
                    has_comment = True
                    break
                if ch == "?" and self.ext == "el" and i + 1 < n:
                    # Emacs Lisp の文字 (?; や ?\")
                    i += 3 if line[i + 1] == "\\" else 2
                    has_code = True
                    continue
            # 文字列
            if self.ext == "py" and line.startswith(('"""', "'''"), i) and not has_code \
                    and line[:i].strip() == "":
                self.quote = line[i:i + 3]
                self.state = "doc"
                has_comment = True
                i += 3
                continue
            if line.startswith(('"""', "'''"), i) and self.ext in ("py", "kt", "kts", "swift"):
                q = line[i:i + 3]
                if q == '"""' or self.ext == "py":
                    self.state = q
                    has_code = True
                    i = self.skip_string(line, i + 3, q)
                    continue
            if ch == "'" and self.ext == "rs":
                m = RUST_CHAR.match(line, i)
                has_code = True
                i = m.end() if m else i + 1
                continue
            if ch == "'" and self.style == "lisp":
                has_code = True
                i += 1
                continue
            if ch in "\"'" or (ch == "`" and self.ext in ("ts", "tsx", "js", "mjs", "cjs", "jsx", "sh", "bash", "go")):
                self.state = ch
                has_code = True
                i = self.skip_string(line, i + 1, ch)
                continue
            has_code = True
            i += 1
        return has_code, has_comment

    def skip_string(self, line, i, quote):
        """文字列の終わりまで進める. 行の中で閉じなければ, 状態を残す.

        @param line 行
        @param i 文字列の中の位置
        @param quote 閉じる引用符
        @return 文字列の次の位置 (閉じなければ, 行の長さ)
        """
        n = len(line)
        while i < n:
            if line[i] == "\\" and not (self.style == "hash" and quote == "'" and self.ext in ("sh", "bash")):
                i += 2
                continue
            if line.startswith(quote, i):
                self.state = None
                return i + len(quote)
            i += 1
        # 1 文字の引用符は, C 系では行の終わりで閉じたものとする (壊れた入力で, 先を巻き込まないため)
        if len(quote) == 1 and quote in "\"'" and self.style in ("c", "css"):
            self.state = None
        elif len(quote) == 1 and quote in "\"'" and self.ext == "py":
            self.state = None
        else:
            self.state = quote
        return n

    def hash_starts_comment(self, line, i):
        """# がコメントの始まりかを返す.

        シェルと Perl では, 単語の途中の # ($#, ${#a}, a#b) はコメントではない.
        """
        if self.ext == "py":
            return True
        if i == 0:
            return True
        return line[i - 1] in " \t;|&("


def repos_under(root):
    """ROOT の直下にある git のリポジトリを, 名前の順に返す."""
    out = []
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if os.path.isdir(os.path.join(path, ".git")) or os.path.isfile(os.path.join(path, ".git")):
            out.append(name)
    return out


def source_files(repo, excludes):
    """リポジトリが追跡しているソースを, (パス, 拡張子) で返す."""
    res = subprocess.run(["git", "-C", repo, "ls-files", "-z"], capture_output=True, check=True)
    for rel in res.stdout.decode("utf-8", "replace").split("\0"):
        if not rel or any(p.search(rel) for p in excludes):
            continue
        ext = rel.rsplit(".", 1)[-1].lower() if "." in os.path.basename(rel) else ""
        if ext not in LANGS:
            continue
        path = os.path.join(repo, rel)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        yield path, ext


def count_file(path, ext):
    """1 つのファイルを数えて, (コード, コメント, 空行) を返す."""
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    c = Counter(ext, LANGS[ext][1])
    c.count(lines)
    return c.code, c.comment, c.blank


def ratio(comment, code):
    """コメントの割合 (コメント / (コード + コメント)) を百分率で返す."""
    total = code + comment
    return 100.0 * comment / total if total else 0.0


def print_table(title, rows, total):
    """表を出す. rows は (名前, ファイル数, コード, コメント, 空行)."""
    width = max([len(title)] + [len(r[0]) for r in rows] + [5])
    head = f"{title:<{width}} {'files':>7} {'code':>9} {'comment':>9} {'blank':>9} {'comment%':>9}"
    print(head)
    print("-" * len(head))
    for name, files, code, comment, blank in rows:
        print(f"{name:<{width}} {files:>7,} {code:>9,} {comment:>9,} {blank:>9,} {ratio(comment, code):>8.1f}%")
    print("-" * len(head))
    name, files, code, comment, blank = total
    print(f"{name:<{width}} {files:>7,} {code:>9,} {comment:>9,} {blank:>9,} {ratio(comment, code):>8.1f}%")


def main():
    ap = argparse.ArgumentParser(description="全リポジトリのソースの行数とコメントの行数を集計する")
    ap.add_argument("root", nargs="?", default=os.path.expanduser("~/src"),
                    help="リポジトリを置いたディレクトリ (既定: ~/src)")
    ap.add_argument("-r", "--repo", action="append", default=[],
                    help="数えるリポジトリ (くり返して指定できる. 既定: 全て)")
    ap.add_argument("-x", "--exclude-repo", action="append", default=[],
                    help="除くリポジトリ (くり返して指定できる)")
    ap.add_argument("-e", "--exclude", action="append", default=[],
                    help="除くパスの正規表現 (リポジトリからの相対パス. くり返して指定できる)")
    ap.add_argument("-l", "--by-lang", action="store_true", help="言語ごとの表も出す")
    ap.add_argument("-f", "--files", action="store_true", help="ファイルごとの数も出す")
    ap.add_argument("--json", action="store_true", help="JSON で出す")
    args = ap.parse_args()

    excludes = [re.compile(p) for p in DEFAULT_EXCLUDES + args.exclude]
    names = args.repo or repos_under(args.root)
    names = [n for n in names if n not in args.exclude_repo]
    if not names:
        print(f"no git repository under {args.root}", file=sys.stderr)
        return 1

    by_repo = {}
    by_lang = defaultdict(lambda: [0, 0, 0, 0])
    per_file = []
    for name in names:
        repo = os.path.join(args.root, name)
        if not os.path.isdir(repo):
            print(f"{name}: not found", file=sys.stderr)
            continue
        acc = [0, 0, 0, 0]
        try:
            files = list(source_files(repo, excludes))
        except subprocess.CalledProcessError:
            print(f"{name}: git ls-files failed", file=sys.stderr)
            continue
        for path, ext in files:
            code, comment, blank = count_file(path, ext)
            lang = LANGS[ext][0]
            for a in (acc, by_lang[lang]):
                a[0] += 1
                a[1] += code
                a[2] += comment
                a[3] += blank
            per_file.append((os.path.relpath(path, args.root), lang, code, comment, blank))
        by_repo[name] = acc

    total = [sum(v[i] for v in by_repo.values()) for i in range(4)]

    if args.json:
        def item(v):
            return {"files": v[0], "code": v[1], "comment": v[2], "blank": v[3],
                    "comment_ratio": round(ratio(v[2], v[1]), 2)}
        out = {"repos": {k: item(v) for k, v in by_repo.items()}, "total": item(total)}
        if args.by_lang:
            out["languages"] = {k: item(v) for k, v in sorted(by_lang.items())}
        if args.files:
            out["files"] = [{"path": p, "language": l, "code": c, "comment": m, "blank": b}
                            for p, l, c, m, b in per_file]
        json.dump(out, sys.stdout, ensure_ascii=False, indent=2)
        print()
        return 0

    if args.files:
        rows = [(p, 1, c, m, b) for p, _, c, m, b in per_file]
        print_table("file", rows, ("total", *total))
        print()
    print_table("repository", [(k, *v) for k, v in by_repo.items()], ("total", *total))
    if args.by_lang:
        print()
        rows = sorted(((k, *v) for k, v in by_lang.items()), key=lambda r: -r[2])
        print_table("language", rows, ("total", *total))
    return 0


if __name__ == "__main__":
    sys.exit(main())
