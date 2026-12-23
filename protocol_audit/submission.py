"""Read submitted source files and one numbered RFC section."""

import hashlib
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .index_agent import python_functions
from .source_segments import source_segments

# 目录扫描只纳入支持的源码扩展名，并排除常见的构建、缓存和结果目录。
SOURCE_SUFFIXES = {".py", ".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx"}
IGNORED_DIRS = {".git", ".venv", "__pycache__", "build", "dist", "results"}
STOP = set("the and any are can has have this that from with must should may will for when then shall into only not".split())
HEADER = re.compile(r"(?m)^([0-9]+(?:\.[0-9]+)*)\.?[ \t]+([A-Za-z][^\r\n]*)")
RFC_ID = re.compile(r"(?:Request for Comments:\s*|\bRFC[ -]?)(\d+)", re.IGNORECASE)
MAX_FILE_SIZE = 1_000_000
MAX_SOURCE_FILES = 300
MAX_SECTION_SIZE = 16_000


def fingerprint(text: str) -> str:
    # 对 UTF-8 文本计算 SHA-256，用于追踪源码、候选文件或 RFC 小节的版本。
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def resolve_review(workspace: Path, run_path: Path) -> Path:
    # 验证和重试都从指定工作区的 reviews 目录读取一次运行的产物。
    run_path = run_path.resolve()
    if run_path.parent != (workspace / "reviews").resolve():
        raise ValueError("Use the review directory in the selected output workspace.")
    return run_path


@dataclass(frozen=True)
class RfcSection:
    # 保存 RFC 编号、小节编号、正文和标题在原文中的行号，供模型与报告引用。
    number: str
    section: str
    heading: str
    text: str
    line: int

    @property
    def rule_id(self) -> str:
        return f"rfc{self.number}:{self.section}"

    def model_context(self) -> dict:
        return {"reference": self.rule_id, "heading": self.heading, "text": self.text}


@dataclass(frozen=True)
class SourceWindow:
    # 记录当前片段在原文件中的起止行、相关性分数和匹配词。
    id: str
    file: str
    start: int
    end: int
    score: int
    terms: tuple[str, ...]

    def summary(self) -> dict:
        return vars(self).copy()


def read_section(path: Path, section: str) -> RfcSection:
    # 先从 RFC 文本开头识别编号，再用文件名作为备用来源。
    text = path.read_text(encoding="utf-8-sig")
    identifier = RFC_ID.search(text[:8000]) or RFC_ID.search(path.stem)
    if identifier is None:
        raise ValueError("The RFC file must identify its RFC number in its header or filename.")
    # 过滤带省略号的目录项，同号标题重复出现时取最后一个。
    headers = [match for match in HEADER.finditer(text) if "..." not in match[2]]
    selected = [i for i, match in enumerate(headers) if match[1] == section]
    if not selected:
        raise ValueError(f"Section {section} was not found in {path.name}.")

    index = selected[-1]
    heading = headers[index]
    # 保留所选小节的下级小节，读到下一条不属于它的标题时结束。
    stops = (match.start() for match in headers[index + 1:] if not match[1].startswith(section + "."))
    excerpt = text[heading.start():next(stops, len(text))].strip()
    if len(excerpt) > MAX_SECTION_SIZE:
        raise ValueError("Select a smaller numbered subsection.")
    return RfcSection(identifier[1], section, heading[2].strip(), excerpt,
                      text.count("\n", 0, heading.start()) + 1)


def read_sources(path: Path) -> dict[str, str]:
    # 单文件以其所在目录为根。提交目录时递归枚举，并限制文件数量。
    path = path.resolve()
    if path.is_file():
        candidates = [path]
        root = path.parent.resolve()
    elif path.is_dir():
        root = path.resolve()
        candidates = []
        for directory, subdirs, files in os.walk(root):
            subdirs[:] = sorted(name for name in subdirs if name not in IGNORED_DIRS and not name.startswith("."))
            candidates.extend(Path(directory) / name for name in sorted(files)
                              if Path(name).suffix.lower() in SOURCE_SUFFIXES)
            if len(candidates) > MAX_SOURCE_FILES:
                raise ValueError(f"Select a source subdirectory with at most {MAX_SOURCE_FILES} files.")
    else:
        raise ValueError(f"Source path does not exist: {path}")

    sources = {}
    for file in candidates:
        # 读取前核对类型、实际路径和文件大小，报告中统一保存相对路径。
        if file.suffix.lower() not in SOURCE_SUFFIXES:
            raise ValueError(f"Unsupported source extension: {file.suffix}")
        if not file.resolve().is_relative_to(root):
            raise ValueError(f"Source entry is outside the selected directory: {file.name}")
        if file.stat().st_size > MAX_FILE_SIZE:
            raise ValueError(f"Source file exceeds {MAX_FILE_SIZE} bytes: {file.name}")
        sources[file.relative_to(root).as_posix()] = file.read_bytes().decode("utf-8")
    if not sources or not any(content.strip() for content in sources.values()):
        raise ValueError("No nonempty Python or C/C++ source files were found.")
    return sources


def terms(text: str) -> list[str]:
    # 统一大小写，提取可匹配的词，并排除常见停用词。
    return [word for word in re.findall(r"[a-z][a-z0-9]{2,}", text.lower()) if word not in STOP]


def build_review_index(sources: dict[str, str], rfc: RfcSection, protocol: str) -> tuple[dict, list[SourceWindow]]:
    # 用 RFC 正文、标题和协议名生成匹配词表，后两者在片段评分时权重更高。
    key_terms = set(terms(rfc.heading + " " + protocol))
    words = key_terms | set(terms(rfc.text))
    inventory = []
    windows = []

    for file, source in sources.items():
        lines = source.splitlines()
        file_data = {"file": file, "lines": len(lines), "source_sha256": fingerprint(source)}
        # Python AST 仅用于补充函数元数据，三种语言的切分统一由语法索引负责。
        if Path(file).suffix.lower() == ".py":
            try:
                file_data["functions"] = python_functions(file, source)
            except (SyntaxError, RecursionError):
                file_data["parse_status"] = "unparsed"
        info, ranges = source_segments(file, lines)
        file_data.update(info)
        file_data["segments"] = []
        inventory.append(file_data)

        # 范围按源文件顺序记录，排序与原有词频评分逻辑保持独立。
        for start, end, kind in ranges:
            snippet = "\n".join(lines[start:end])
            if not snippet.strip():
                continue
            matches = Counter(word for word in terms(file + " " + snippet) if word in words)
            score = sum(min(value, 4) * (3 if word in key_terms else 1) for word, value in matches.items())
            hints = tuple(word for word, _ in matches.most_common(8))
            window = SourceWindow(f"w{len(windows) + 1}", file, start + 1, end, score, hints)
            windows.append(window)
            file_data["segments"].append({"id": window.id, "start": window.start, "end": end, "kind": kind})

    # 先按相关性降序排列，同分时按文件与起始行排序，保持候选顺序稳定。
    return {"files": inventory, "windows": len(windows)}, sorted(windows, key=lambda w: (-w.score, w.file, w.start))


def indexed_source(submission: dict, index: dict, name: str) -> str:
    source_root = Path(submission["source_path"]).resolve()
    source = (source_root / name).resolve() if source_root.is_dir() else source_root
    if not source.is_relative_to(source_root) or (source_root.is_file() and name != source_root.name):
        raise ValueError("The original file does not belong to the submitted source.")
    original = source.read_bytes()
    indexed = next((row["source_sha256"] for row in index["files"] if row["file"] == name), None)
    if hashlib.sha256(original).hexdigest() != indexed:
        raise ValueError("The original source changed. Submit a new review.")
    return original.decode("utf-8")
