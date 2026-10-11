"""Accept the shipped Linux bundle without opening hardware or transmitting RF."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def _execute(executable: Path, arguments: list[str], env: dict, timeout=60):
    completed = subprocess.run(
        [str(executable), *arguments], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env=env, timeout=timeout, check=False,
    )
    if completed.returncode:
        raise RuntimeError(
            f"Frozen command {arguments[0]} failed ({completed.returncode}):\n"
            + completed.stdout.decode("utf-8", errors="replace")
        )


def run(executable: Path, report_directory: Path):
    executable = executable.resolve(strict=True)
    bundle = executable.parent / "_internal"
    for relative in ("ardop/libguardian_ardop.so", "jpegxl/cjxl", "jpegxl/djxl",
                     "guardian-build.json"):
        if not (bundle / relative).is_file():
            raise RuntimeError(f"Missing bundled {relative}")
    manifest = json.loads((bundle / "guardian-build.json").read_text(encoding="utf-8"))
    report_directory.mkdir(parents=True, exist_ok=True)
    report_directory = report_directory.resolve()
    # Isolate config/mail state even when this acceptance script is run by an
    # operator with an existing Guardian installation.
    with tempfile.TemporaryDirectory(prefix="state-", dir=report_directory) as state:
        env = {**os.environ, "GUARDIAN_STATE_DIR": state, "QT_QPA_PLATFORM": "offscreen"}
        for name in ("qt", "compression", "ardop"):
            report = report_directory / f"{name}.txt"
            report.unlink(missing_ok=True)
            _execute(executable, [f"--{name}-self-test",
                     f"--{name}-self-test-report", str(report)], env)
            if not report.is_file() or not report.read_text(encoding="utf-8").startswith("PASS\n"):
                raise RuntimeError(f"Missing or failed frozen {name} report: {report}")
            print(report.read_text(encoding="utf-8"), end="")

        identity_path = report_directory / "identity.json"
        identity_path.unlink(missing_ok=True)
        _execute(executable, ["--lab", "identity", "--output", str(identity_path)], env)
        identity = json.loads(identity_path.read_text(encoding="utf-8"))
        if not identity.get("frozen") or identity.get("version") != manifest["version"]:
            raise RuntimeError("Frozen LAB CLI version/identity differs from bundled provenance")
        if identity.get("revision") != manifest["revision"]:
            raise RuntimeError("Frozen LAB revision differs from bundled provenance")
        if "bundle/ardop/libguardian_ardop.so" not in identity.get("files", {}):
            raise RuntimeError("Frozen identity omits the packaged native ARDOP library")

        template_path = report_directory / "template.json"
        template_path.unlink(missing_ok=True)
        _execute(executable, ["--lab", "template", "--output", str(template_path)], env)
        template = json.loads(template_path.read_text(encoding="utf-8"))
        if template.get("schema_version") != 1 or set(template.get("endpoints", {})) != {"a", "b"}:
            raise RuntimeError("Frozen LAB template CLI failed its schema contract")

        lab_path = report_directory / "lab.json"
        lab_path.unlink(missing_ok=True)
        _execute(executable, ["--lab", "self-test", "--output", str(lab_path)], env, timeout=180)
        lab = json.loads(lab_path.read_text(encoding="utf-8"))
        if not lab.get("passed") or lab.get("rf_started") is not False:
            raise RuntimeError("Frozen LAB no-hardware parity self-test failed")
        if lab.get("fingerprint") != identity.get("fingerprint"):
            raise RuntimeError("Frozen LAB self-test and CLI have different runtime identities")
        print("PASS LAB: CLI identity/template and two isolated production processes, no RF.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", type=Path,
                        default=ROOT / "dist/linux/Guardian/Guardian")
    parser.add_argument("--report-directory", type=Path,
                        default=ROOT / ".build-temp/frozen-tests-linux")
    args = parser.parse_args()
    run(args.executable, args.report_directory)


if __name__ == "__main__":
    main()
