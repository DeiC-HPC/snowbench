import base64
import io
import textwrap
import zipfile
from pathlib import Path


ROOT_DIR = Path(__file__).parent
PACKAGE_DIR = ROOT_DIR / "snowbench"
if not PACKAGE_DIR.exists() and (ROOT_DIR / "snowBench").exists():
    PACKAGE_DIR = ROOT_DIR / "snowBench"
OUT_FILE = ROOT_DIR / "deploy_script.py"


TEMPLATE = """import argparse
import base64
import io
import os
import runpy
import shutil
import sys
import zipfile
from pathlib import Path


# Self-extracting, single-file deploy script.
# Contains an embedded ZIP payload with the `snowbench` package (incl. vendored deps).


PAYLOAD_B64 = r'''\
__PAYLOAD_B64__
'''


README_MD = r'''# Snowbench (Snowflow-Benchmark)

This folder is a **self-contained benchmarking bundle** for comparing S3 upload performance across:

- `rclone`
- `s5cmd`
- `snowcopy` (your binary)
- `snowplowGo` (your binary)
- `snowplowRust` (your binary)
- `snowplowJava` (your JAR)

The benchmark runner is the Python script: `snowbench/snowbench.py`.

For convenience, this bundle also contains a **root-level launcher**: `run_snowbench.py`.

## Quick start

1) **Enter this folder** (the extracted directory)

- Linux/macOS:
  ```
  cd snowbench_deploy
  ```
- Windows (PowerShell):
  ```
  cd .\\snowbench_deploy
  ```

2) **Place SnowPlow and Snowcopy tools** into their respective folders

- `snowplow/snowplowGo` (or `snowplowGo.exe` on Windows)
- `snowplow/snowplowRust` (or `snowplowRust.exe` on Windows)
- `snowplow/SnowPlow-1.0-SNAPSHOT-jar-with-dependencies.jar`
- `snowcopy/snowcopy` (or `snowcopy.exe` on Windows)

3) **Run the benchmark UI**

Recommended (works from any current directory):

- Linux/macOS:
  ```
  python3 run_snowbench.py
  ```
- Windows:
  ```
  python run_snowbench.py
  ```

Alternative (directly run the benchmark script):

- Linux/macOS:
  ```
  python3 snowbench/snowbench.py
  ```
- Windows:
  ```
  python snowbench\\snowbench.py
  ```

Then follow the prompts:

1. Enter S3 credentials + endpoint URL + region (only needed the first time)
2. Select tools to benchmark (must select at least 1)
3. Select tests to run (must select at least 1)
4. Select warmups and benchmark runs

## Running another benchmark later

Just run the launcher again:

- `python3 run_snowbench.py` (Linux/macOS)
- `python run_snowbench.py` (Windows)

You can also run it from **any working directory** by calling the launcher via an absolute path, e.g.:

- Linux/macOS:
  ```
  python3 /path/to/snowbench_deploy/run_snowbench.py
  ```
- Windows (PowerShell):
  ```
  python C:\\path\\to\\snowbench_deploy\\run_snowbench.py
  ```

Notes:

- Your S3 config is saved in `bench_config.json`, so you will **not** be prompted again unless you delete that file.
- Reports are saved under `reports/<timestamp>/` as `<test>.md` and `<test>.json`, alongside a top-level `summary.md` with the reproduction command.

## Non-interactive flow (CLI arguments)

You can run benchmarks non-interactively by providing arguments directly:

- Upload benchmark:
  `python run_snowbench.py --mode upload --tools rclone s5cmd --tests s3_testdata1 s3_testdata2 --warmup 3 --runs 10`
- Download benchmark:
  `python run_snowbench.py --mode download --tools rclone s5cmd --buckets my-bucket`
- Correctness verification:
  `python run_snowbench.py --mode correctness --tools snowplowRust --tests s3_testdata1 --mtime`
- Dry-run simulation (no S3 operations or report files created):
  `python run_snowbench.py --mode upload --tools rclone s5cmd --tests s3_testdata1 --warmup 1 --runs 2 --dry-run`

## What the script is doing (high level)

On each run, `snowbench/snowbench.py` will:

1. **Create/ensure local folders** exist:
   - `tools/` (downloaded helper tools)
   - `snowplow/` (where you place your SnowPlow binaries/JAR)
   - `snowcopy/` (where you place your Snowcopy binaries)
   - `reports/` (benchmark reports)

2. **Ask for S3 configuration** (only on first run) and store it in `bench_config.json`.

3. **Download required tools** into `tools/` if they are missing:
   - `hyperfine` (benchmark harness)
   - `rclone`
   - `s5cmd`
   - a local Java runtime (Temurin/OpenJDK 25)

4. **Write tool config files** based on your S3 settings:
   - `snowplow/config.json` next to `snowplowGo` / `snowplowRust`
   - `snowplow/SnowPlow.properties` next to the Java JAR
   - `snowcopy/config.json` next to `snowcopy`
   - `rclone.conf` in the bundle root with a Ceph S3 remote named `lumio`
   - environment variables for `s5cmd`

5. **Generate selected test data** (only if missing):
   - On first run, you'll be prompted to select which local datasets to manage: `testData1`, `testData2`, `testData2_x3`, `testData3`, `testData4`.
   - For sets 1, 2, 3, and 4, the app uses `java TestHelper.java <set>` to generate the data when missing.
   - `testData2_x3` is prepared by creating three copies of `testData2` as subfolders.
   - Generation can take a while (sometimes **10s of minutes**) depending on machine/disk.

6. **Run hyperfine benchmarks** for the tools/tests you selected.

### About bucket handling (`bench-bucket`)

For fair runs:

- Before each hyperfine run (warmup/measurement), the script purges the bucket so the benchmark starts from a clean slate.
- After each run, it purges again so the environment is clean.
- The bucket is expected to be created by the tool under test.
- `s5cmd` does not create buckets, so the benchmark command for `s5cmd` includes a bucket creation step.

## Troubleshooting

- **Permission denied for `snowplowGo` / `snowplowRust` on Linux**: ensure the binaries are executable (`chmod +x snowplow/snowplowGo snowplow/snowplowRust`). The script will try to fix this automatically.
- **S3 config wrong**: edit or delete `bench_config.json` and re-run.
- **Need tool output for debugging**: hyperfine hides tool output by default. If you need to debug a failing tool, re-run after temporarily enabling `--show-output` in the script.
'''


def _decode_payload() -> bytes:
    return base64.b64decode(PAYLOAD_B64.encode("ascii"))


def extract_to(target_dir: Path, force: bool) -> None:
    target_dir = Path(target_dir)
    if target_dir.exists():
        if not force:
            raise FileExistsError(
                "Target directory already exists: "
                + str(target_dir)
                + ". Use --force to overwrite."
            )
        shutil.rmtree(target_dir)

    target_dir.mkdir(parents=True, exist_ok=True)

    payload_bytes = _decode_payload()
    with zipfile.ZipFile(io.BytesIO(payload_bytes), "r") as zf:
        zf.extractall(target_dir)

    for d in ("snowplow", "snowcopy", "tools", "reports"):
        (target_dir / d).mkdir(parents=True, exist_ok=True)

    # Write a usage README into the root of the deployed folder.
    # Note: This code is executed at deploy-time (not inside deploy_script.py), so use a real newline.
    (target_dir / "README.md").write_text(README_MD + "", encoding="utf-8")

    # Write a root-level launcher so the bundle can be started from any current directory
    # without having to refer to `snowbench/snowbench.py` explicitly.
    launcher = r'''#!/usr/bin/env python3
import os
import runpy
import sys
from pathlib import Path


def main() -> int:
    try:
        root = Path(__file__).resolve().parent
        sys.path.insert(0, str(root))
        os.chdir(root)
        # Forward all args to the Snowbench app.
        sys.argv = ["snowbench"] + sys.argv[1:]
        runpy.run_module("snowbench", run_name="__main__")
        return 0
    except KeyboardInterrupt:
        print("\\nCancelled by user\\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
'''
    launcher_path = target_dir / "run_snowbench.py"
    # Write a trailing newline at EOF for the launcher (real newline).
    launcher_path.write_text(launcher, encoding="utf-8")

    # Best-effort: mark executable on POSIX.
    try:
        launcher_path.chmod(0o755)
    except Exception:
        pass


def run_benchmark(extracted_root: Path, argv: list[str]) -> None:
    try:
        extracted_root = Path(extracted_root).absolute()
        sys.path.insert(0, str(extracted_root))
        os.chdir(extracted_root)
        sys.argv = ["snowbench"] + argv
        runpy.run_module("snowbench", run_name="__main__")
    except KeyboardInterrupt:
        print("\\nCancelled by user\\n")
        sys.exit(1)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Self-extracting deploy script for Snowflow-Benchmark."
    )
    parser.add_argument(
        "--target",
        default="snowbench_deploy",
        help="Directory to extract into (default: ./snowbench_deploy)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite --target if it already exists.",
    )
    parser.add_argument(
        "--no-run",
        action="store_true",
        help="Only extract, do not start the benchmark UI.",
    )
    parser.add_argument(
        "snowbench_args",
        nargs=argparse.REMAINDER,
        help="Arguments forwarded to the benchmark app (after a --).",
    )
    args = parser.parse_args()

    target_dir = Path(args.target)
    extract_to(target_dir, force=args.force)
    print("Extracted benchmark bundle to: " + str(target_dir.absolute()))

    if args.no_run:
        return 0

    forwarded = args.snowbench_args
    if forwarded and forwarded[0] == "--":
        forwarded = forwarded[1:]
    run_benchmark(target_dir, forwarded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def build_payload_b64() -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(
        buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        for p in PACKAGE_DIR.rglob("*"):
            if p.is_file():
                rel = p.relative_to(ROOT_DIR).as_posix()
                if rel.startswith("snowBench/"):
                    rel = "snowbench/" + rel[len("snowBench/"):]
                zf.write(p, rel)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return "\n".join(textwrap.wrap(b64, 120))


def main() -> None:
    if not PACKAGE_DIR.exists():
        raise SystemExit(f"Missing package directory: {PACKAGE_DIR}")

    payload = build_payload_b64()
    OUT_FILE.write_text(TEMPLATE.replace("__PAYLOAD_B64__", payload), encoding="utf-8")
    print(f"Wrote {OUT_FILE} ({OUT_FILE.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
