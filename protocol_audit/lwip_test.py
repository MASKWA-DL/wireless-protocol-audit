"""Run the lwIP DHCPv4 and IGMP conformance suites against pinned dependencies."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

from .pipeline import write_report
from .project_verification import check_review_files, verify_review
from .submission import resolve_review

ROOT = Path(__file__).resolve().parent.parent
PROBE = ROOT / "tools" / "lwip_timer"
DEFAULT_ARCHIVE = ROOT.parent / "RFCAudit 论文样本" / "03-开源实现参考" / "lwIP-master.zip"
DEFAULT_SOURCE = ROOT / "inputs" / "lwip" / "dhcp.c"
ARCHIVE_SHA256 = "bc9c9672ab649dfd3425034c29f4271d90b1cf496b41a11c88825e72e55cfda9"
COMMIT = "777e6d40d510a3de4357a268532f6b5bcc039037"
CORE = ("def", "inet_chksum", "ip", "mem", "memp", "netif", "pbuf", "udp", "ipv4/ip4", "ipv4/ip4_addr")
CORE_FILES = [f"src/core/{name}.c" for name in CORE]
# RFC 2131 §4.4.5. Default T1 and T2 are 1/2 and 7/8 of the lease.
# The last two columns are the times explicitly supplied by the server.
EXPECTED = {
    "1h":  (1800, 3150, 3600, 1200, 2700),
    "8h":  (14400, 25200, 28800, 10800, 21600),
    "24h": (43200, 75600, 86400, 36000, 64800),
}
FIELDS = ("default_t1", "default_t2", "lease", "explicit_t1", "explicit_t2")


@dataclass(frozen=True)
class Suite:
    name: str
    rule_id: str
    filename: str
    probe: Path
    group: str
    fields: tuple[str, ...]
    expected: dict[str, tuple[int, ...]]
    unit: str = ""


DHCP = Suite("lwip.dhcp.ack", "rfc2131:4.4.5", "dhcp.c", PROBE, "DhcpAck", FIELDS, EXPECTED, " seconds")
IGMP = Suite(
    "lwip.igmp.membership", "rfc2236:6", "igmp.c", ROOT / "tools" / "lwip_igmp", "IgmpMembership",
    ("started", "idle_member", "stopped", "cleared"), {"interface_a": (1, 1, 1, 1), "interface_b": (1, 1, 1, 1)},
)
SUITES = {"DHCPv4": DHCP, "IGMP": IGMP}


def _criteria(spec: Suite) -> dict:
    # 仅将直接对应条文的测试用作规范目标，其余用例仍作为回归对照。
    if spec is DHCP:
        quote = "T1 defaults to (0.5 * duration_of_lease). T2 defaults to (0.875 * duration_of_lease)."
        targets = {}
        for period in spec.expected:
            seconds = int(period.removesuffix("h")) * 3600
            for field, reference in (("default_t1", seconds // 2), ("default_t2", seconds * 7 // 8)):
                targets[f"{spec.group}.{period}::{field}"] = {"op": "eq", "value": reference}
    else:
        quote = "The host starts in Idle Member state for that group on every interface"
        targets = {f"{spec.group}.{name}::idle_member": {"op": "eq", "value": 1} for name in spec.expected}
    return {"rule_id": spec.rule_id, "rfc_quote": quote, "targets": targets}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dependencies(archive: Path, build: Path, suite: Suite = DHCP) -> bytes:
    data = archive.read_bytes()
    if _sha(data) != ARCHIVE_SHA256:
        raise ValueError(f"Expected the pinned lwIP archive for {COMMIT}.")
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        prefix = "lwip-master/"
        for item in package.namelist():
            name = item.removeprefix(prefix)
            if name in CORE_FILES or (name.startswith("src/include/") and name.endswith(".h")):
                output = build / name
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(package.read(item))
        return package.read(prefix + "src/core/ipv4/" + suite.filename)


def _compiler() -> list[str]:
    executable = "zig.exe" if os.name == "nt" else "zig"
    local = ROOT / "results" / "toolchain" / "ziglang" / executable
    if local.is_file():
        return [str(local), "cc"]
    for name in ("cc", "clang", "gcc", "zig"):
        path = shutil.which(name)
        if path:
            return [path, "cc"] if name == "zig" else [path]
    raise ValueError("Install a C compiler or see the local Zig setup in README.md.")


def _junit(values: dict, path: Path, spec: Suite = DHCP) -> list[str]:
    if not isinstance(values, dict) or values.keys() != spec.expected.keys():
        raise ValueError("The lwIP test did not return all test groups.")
    suite = ET.Element("testsuite", name=spec.name, tests=str(len(spec.fields) * len(spec.expected)), errors="0")
    failures = []
    for period, expected in spec.expected.items():
        actual = values[period]
        if not isinstance(actual, dict) or set(actual) != set(spec.fields):
            raise ValueError(f"Incomplete results for {period}.")
        group = f"{spec.group}.{period}"
        for name, reference in zip(spec.fields, expected, strict=True):
            case = ET.SubElement(suite, "testcase", classname=group, name=name)
            value = actual[name]
            if type(value) is not int:
                raise ValueError(f"Expected an integer for {group}::{name}.")
            ET.SubElement(ET.SubElement(case, "properties"), "property", name="observed", value=str(value))
            if value != reference:
                failures.append(f"{group}::{name}")
                ET.SubElement(case, "failure", message=f"expected {reference}{spec.unit}, got {value}")
    suite.set("failures", str(len(failures)))
    ET.indent(suite)
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)
    return failures


def _run(command: list[str], build: Path, log: Path, timeout: int) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("OPENAI_")}
    env.setdefault("ZIG_GLOBAL_CACHE_DIR", str(ROOT / "results" / "zig-cache"))
    env.setdefault("ZIG_LOCAL_CACHE_DIR", str(ROOT / "results" / "zig-local"))
    with log.open("ab") as stream:
        stream.write((json.dumps(command, ensure_ascii=False) + "\n").encode())
        stream.flush()
        try:
            process = subprocess.run(command, cwd=build, env=env, timeout=timeout, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=stream)
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"Timed out after {timeout}s. See {log}") from error
        stream.write(process.stdout)
        stream.write(f"\nexit={process.returncode}\n".encode())
        if process.returncode:
            raise ValueError(f"Build or test exited with {process.returncode}. See {log}")
        return process.stdout


def _measure(build: Path, out: Path, label: str, source: bytes, cc: list[str], spec: Suite) -> dict:
    folder = build / label
    folder.mkdir()
    (folder / spec.filename).write_bytes(source)
    exe = folder / ("probe.exe" if os.name == "nt" else "probe")
    log = out / f"{label}.log"
    cmd = [*cc, "-std=c11", "-O2", "-Iprobe", "-Isrc/include", f"-I{label}",
           "probe/probe.c", *CORE_FILES, "-o", str(exe)]
    _run(cmd, build, log, 240)
    values = json.loads(_run([str(exe)], build, log, 10))
    xml = out / f"{label}.xml"
    failures = _junit(values, xml, spec)
    return {
        "source_sha256": _sha(source), "junit_sha256": _sha(xml.read_bytes()),
        "tests": len(spec.fields) * len(spec.expected), "failures": failures,
        "observed_seconds" if spec is DHCP else "observed": values,
    }


def run_lwip_tests(
    workspace: Path, *, archive: Path = DEFAULT_ARCHIVE, source: Path | None = None,
    run: Path | None = None, target: str | list[str] | None = None, protocol: str = "DHCPv4",
) -> dict:
    """Build the original, optionally compare an explicitly selected, reviewed candidate."""
    if bool(run) != bool(target) or (run and source):
        raise ValueError("Use --source alone or --run together with --target-test.")
    if protocol not in SUITES:
        raise ValueError(f"No native lwIP suite for {protocol}.")
    spec = SUITES[protocol]
    targets = [target] if isinstance(target, str) else target
    if run:
        run = resolve_review(workspace, run)
        repair = json.loads((run / "repair_report.json").read_bytes())
        audit = json.loads((run / "audit_report.json").read_bytes())
        if (Path(repair["file"]).name != spec.filename or audit["rule_id"] != spec.rule_id
                or audit["protocol"].lower() != protocol.lower()):
            raise ValueError(f"This suite covers {protocol} {spec.filename} under {spec.rule_id} only.")
        baseline = check_review_files(run, audit, repair).encode()
        candidate = run / repair["candidate_path"]
        candidate_data = candidate.read_bytes()
        if _sha(candidate_data) != repair["candidate_sha256"]:
            raise ValueError("Candidate changed before compilation.")
    cc = _compiler()
    parent = (run or workspace) / "lwip-tests"
    parent.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix=f"{spec.name.split('.')[-1]}-", dir=parent))
    report = {
        "path": str(out), "suite": spec.name, "rule_id": spec.rule_id, "protocol": protocol,
        "dependency_commit": COMMIT, "archive_sha256": ARCHIVE_SHA256, "compiler": cc,
    }
    with tempfile.TemporaryDirectory() as temp:
        build = Path(temp)
        upstream = _dependencies(archive, build, spec)
        if not run:
            local = source or (DEFAULT_SOURCE if spec is DHCP else None)
            baseline = local.read_bytes() if local else upstream
        if not run and not source and baseline != upstream:
            raise ValueError(f"Bundled {spec.filename} differs from the pinned source. Use --source for a local revision.")
        report["baseline_is_upstream"] = baseline == upstream
        for name in ("probe.c", "lwipopts.h", "arch/cc.h"):
            dest = build / "probe" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(spec.probe / name, dest)
            report.setdefault("harness_sha256", {})[name] = _sha(dest.read_bytes())
        report["compiler_version"] = _run([*cc, "--version"], build, out / "compiler.log", 30).decode(
            "utf-8", errors="replace").splitlines()[0]
        report["baseline"] = _measure(build, out, "baseline", baseline, cc, spec)
        report["status"] = "baseline_failed" if report["baseline"]["failures"] else "baseline_passed"
        write_report(out / "build_report.json", report)
        if run:
            if not set(targets).issubset(report["baseline"]["failures"]):
                result = verify_review(workspace, run, baseline_junit=out / "baseline.xml", target=targets)
                report.update(status=result["status"], archived=False, target_tests=targets,
                              confidence=result["confidence"], human_review=result["human_review"],
                              reason="原版未确认全部目标失败，未执行候选。")
                write_report(out / "build_report.json", report)
                return report
            report["candidate"] = _measure(build, out, "candidate", candidate_data, cc, spec)
            tested = build / "candidate" / spec.filename
            if _sha(tested.read_bytes()) != repair["candidate_sha256"]:
                raise ValueError("Compiled source changed during the test.")
            result = verify_review(workspace, run, tested, out / "baseline.xml", out / "candidate.xml",
                                   targets, criteria=_criteria(spec))
            report.update(status=result["status"], reason=result["reason"], archived=result["archived"], target_test=targets[0],
                          target_tests=targets, confidence=result.get("confidence"), human_review=result["human_review"])
            if "experience_agent" in result:
                report["experience_agent"] = result["experience_agent"]
            write_report(out / "build_report.json", report)
    return report
