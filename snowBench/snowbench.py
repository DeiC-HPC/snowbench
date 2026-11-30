import argparse
import os
import sys
import json
import subprocess
import shutil
import zipfile
import platform
import datetime
from pathlib import Path
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.request
import urllib.error
import tarfile
import io
import re
import ssl

# Add current directory to path for questionary (bundled)
sys.path.insert(0, str(Path(__file__).parent))

import questionary

# Constants
# Anchor all paths to the bundle root (parent of this `snowBench/` package) so behavior is
# stable regardless of the current working directory.
BASE_DIR = Path(__file__).resolve().parent.parent

CONFIG_FILE = BASE_DIR / "bench_config.json"
TOOLS_DIR = BASE_DIR / "tools"
TEST_DATA1_DIR = BASE_DIR / "testData1"
TEST_DATA_DIR = BASE_DIR / "testData2"
TEST_DATA_DIR_X3 = BASE_DIR / "testData2_x3"
TEST_DATA3_DIR = BASE_DIR / "testData3"
TEST_DATA4_DIR = BASE_DIR / "testData4"
REPORTS_DIR = BASE_DIR / "reports"
# Local copy of everything uploaded to the results bucket, same layout as the bucket:
# <machine>/<test>/<timestamp>/<files> + manifest.json. Used by `--mode reupload`.
UPLOAD_ARCHIVE_DIR = BASE_DIR / "uploaded_results"
RESULTS_BUCKET = "snowplow-complete-benchmarks"
SNOWPLOW_DIR = BASE_DIR / "snowplow"
SNOWCOPY_DIR = BASE_DIR / "snowcopy"
# Default bucket base for tests; actual bucket name is computed per-deployment as
# "bench-test-<suffix>" using a suffix stored in config (prompted on first run).
# Note: keep a constant for the prefix only; do not hardcode full bucket names.
BUCKET_PREFIX = "bench-test-"

# Tool specific details
RCLONE_CONFIG_NAME = "lumio"

# URL for downloading (placeholders for now, will refine)
HYPERFINE_URLS = {
    "Windows": "https://github.com/sharkdp/hyperfine/releases/download/v1.19.0/hyperfine-v1.19.0-x86_64-pc-windows-msvc.zip",
    "Linux": "https://github.com/sharkdp/hyperfine/releases/download/v1.19.0/hyperfine-v1.19.0-x86_64-unknown-linux-musl.tar.gz"
}
RCLONE_URLS = {
    "Windows": "https://downloads.rclone.org/v1.75.2/rclone-v1.75.2-windows-amd64.zip",
    "Linux": "https://downloads.rclone.org/v1.75.2/rclone-v1.75.2-linux-amd64.zip"
}
S5CMD_URLS = {
    "Windows": "https://github.com/peak/s5cmd/releases/download/v2.2.2/s5cmd_2.2.2_Windows-64bit.zip",
    "Linux": "https://github.com/peak/s5cmd/releases/download/v2.2.2/s5cmd_2.2.2_Linux-64bit.tar.gz"
}
JRE_URLS = {
    "Windows": "https://github.com/adoptium/temurin25-binaries/releases/download/jdk-25.0.2%2B10/OpenJDK25U-jdk_x64_windows_hotspot_25.0.2_10.zip",
    "Linux": "https://github.com/adoptium/temurin25-binaries/releases/download/jdk-25.0.2%2B10/OpenJDK25U-jdk_x64_linux_hotspot_25.0.2_10.tar.gz"
}

# Snowcopy releases API
SNOWCOPY_RELEASES_API = "https://api.github.com/repos/DeiC-HPC/Snowcopy/releases"

class BenchmarkingApp:
    def __init__(self, config_file: Path | None = None, dry_run: bool = False):
        self.dry_run = dry_run
        self.config_file = Path(config_file) if config_file else CONFIG_FILE
        self.config = {}
        self.os_type = platform.system()
        self.env = os.environ.copy()
        self.tools_paths = {}
        # Optional: per-program timeout (Linux only)
        self.max_runtime_seconds: int | None = None
        # Store the actual binary/JAR filenames detected for display in UI
        self.tool_display_names = {}
        # Store all discovered variants per SnowPlow tool and selection mappings
        # Example: tools_variants["snowplowGo"] = [
        #   {"value": "snowplowGo@@ab12cd34", "path": "/abs/path/snowplowGo-old", "filename": "snowplowGo-old"}, ...]
        self.tools_variants = {}
        self.tool_value_to_path = {}
        self.tool_value_to_base = {}
        self.operation_mode = "upload"  # 'upload' or 'download'
        self.selected_download_bucket = None
        self.download_base_dir = BASE_DIR / "downloads"
        self.correctness_tmp_base = BASE_DIR / "correctness_tmp"
        # Optional staging directory to upload from (e.g., RAM disk)
        self.upload_staging_dir: Path | None = None
        # Customization for snowplowRust: a list of extra parameter strings to append to the
        # command line for additional runs, and whether to also include the default run.
        self.snowplow_rust_param_sets: list[str] = []
        self.include_default_snowplow_rust: bool = True
        # Customization for snowcopy: extra parameter strings and include default run
        self.snowcopy_param_sets: list[str] = []
        self.include_default_snowcopy: bool = True
        # Internal: store last constructed benchmark commands per test so we can include them in metadata/uploads
        self._last_commands: list[str] | None = None
        self._last_test_name: str | None = None
        self._last_report_dir: Path | None = None
        self._last_failure_reason: str | None = None

    # ---------------------- Snowcopy releases handling ----------------------
    def _http_get_json(self, url: str) -> list[dict] | dict | None:
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "snowbench/1.0 (+https://github.com/DeiC-HPC/Snowflow-Benchmark)",
                "Accept": "application/vnd.github+json",
            })
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
                return json.loads(data.decode("utf-8"))
        except Exception as e:
            print(f"Warning: failed to fetch {url}: {e}")
            return None

    def get_snowcopy_releases(self) -> list[dict]:
        data = self._http_get_json(SNOWCOPY_RELEASES_API)
        if not isinstance(data, list):
            return []
        # Sort releases by semantic version (newest to oldest). We parse the tag/name
        # as a semver "vMAJOR.MINOR.PATCH[-pre]" and fall back to published_at.
        def _semver_key(rel: dict) -> tuple:
            tag = (rel.get("tag_name") or rel.get("name") or "").strip()
            # Normalize like: v1.2.3, 1.2.3, refs/tags/v1.2.3, release/1.2.3
            tag_norm = tag
            # Extract last path segment if tag contains slashes
            if "/" in tag_norm:
                tag_norm = tag_norm.split("/")[-1]
            if tag_norm.startswith("v"):
                tag_norm = tag_norm[1:]
            m = re.match(r"^(\d+)\.(\d+)\.(\d+)([\-+].*)?$", tag_norm)
            if m:
                major, minor, patch = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
                # If there's a prerelease/build suffix, consider it lower priority than final
                suffix = m.group(4) or ""
                is_final = 1 if suffix == "" else 0
                return (major, minor, patch, is_final)
            # Fallback to date if available; older API already returns newest-first, but keep deterministic
            # Use published_at date as YYYY-MM-DD, convert to tuple of ints
            pub = (rel.get("published_at") or "0000-00-00")[:10]
            try:
                yyyy, mm, dd = (int(x) for x in pub.split("-"))
            except Exception:
                yyyy, mm, dd = (0, 0, 0)
            return (0, yyyy, mm, dd)

        # Sort descending (newest first)
        data_sorted = sorted(data, key=_semver_key, reverse=True)
        return data_sorted

    def _asset_matches_platform(self, asset_name: str) -> bool:
        name = asset_name.lower()
        if self.os_type == "Windows":
            # Prefer .zip or .exe for windows
            return ("windows" in name or "win" in name) and (name.endswith(".zip") or name.endswith(".exe"))
        else:
            # Linux: prefer tar.gz or plain binary tagged linux
            return ("linux" in name) and (name.endswith(".tar.gz") or not any(name.endswith(ext) for ext in (".zip", ".exe", ".dmg")))

    def select_asset_for_platform(self, release: dict) -> dict | None:
        assets = release.get("assets") or []
        # Try to find an exact match first
        for a in assets:
            if self._asset_matches_platform(a.get("name", "")):
                return a
        # Fallback: pick first asset if nothing matched
        return assets[0] if assets else None

    def _download_bytes(self, url: str) -> bytes | None:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "snowbench/1.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except Exception as e:
            print(f"Warning: failed to download {url}: {e}")
            return None

    def _write_executable(self, dest: Path, data: bytes):
        if getattr(self, "dry_run", False):
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as f:
            f.write(data)
        if self.os_type != "Windows":
            try:
                dest.chmod(0o755)
            except Exception:
                pass

    def _extract_and_find_binary(self, archive_bytes: bytes, archive_name: str) -> tuple[str, bytes] | None:
        name = archive_name.lower()
        if name.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as z:
                # Find a member that looks like snowcopy executable
                members = z.namelist()
                # Prefer exact basename
                want = "snowcopy.exe" if self.os_type == "Windows" else "snowcopy"
                chosen = None
                for m in members:
                    base = os.path.basename(m)
                    if base.lower() == want:
                        chosen = m
                        break
                if not chosen:
                    for m in members:
                        base = os.path.basename(m).lower()
                        if base.startswith("snowcopy") and (base.endswith(".exe") or "." not in base):
                            chosen = m
                            break
                if not chosen:
                    return None
                with z.open(chosen) as f:
                    return (os.path.basename(chosen), f.read())
        if name.endswith(".tar.gz") or name.endswith(".tgz"):
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as t:
                want = "snowcopy.exe" if self.os_type == "Windows" else "snowcopy"
                chosen = None
                for m in t.getmembers():
                    base = os.path.basename(m.name).lower()
                    if base == want or (base.startswith("snowcopy") and (base.endswith(".exe") or "." not in base)):
                        chosen = m
                        break
                if not chosen:
                    return None
                f = t.extractfile(chosen)
                if not f:
                    return None
                return (os.path.basename(chosen.name), f.read())
        # Not an archive; return as-is
        return (archive_name, archive_bytes)

    def ensure_latest_snowcopy_downloaded(self, auto: bool = True):
        if self.dry_run:
            return
        try:
            SNOWCOPY_DIR.mkdir(exist_ok=True)
        except Exception:
            pass
        releases = self.get_snowcopy_releases()
        if not releases:
            return
        latest = releases[0]
        tag = latest.get("tag_name") or latest.get("name") or "latest"
        tag_sanitized = tag.replace("/", "-")
        exe_suffix = ".exe" if self.os_type == "Windows" else ""
        dest = SNOWCOPY_DIR / f"snowcopy-{tag_sanitized}{exe_suffix}"
        if dest.exists():
            return
        asset = self.select_asset_for_platform(latest)
        if not asset:
            return
        url = asset.get("browser_download_url") or asset.get("url")
        if not url:
            return
        print(f"Fetching latest Snowcopy release {tag} for {self.os_type}...")
        data = self._download_bytes(url)
        if not data:
            print("Warning: could not download Snowcopy asset.")
            return
        res = self._extract_and_find_binary(data, asset.get("name", "snowcopy"))
        if not res:
            print("Warning: could not find Snowcopy binary in the downloaded asset.")
            return
        _, bin_bytes = res
        self._write_executable(dest, bin_bytes)
        print(f"Saved Snowcopy to {dest}")

    def prompt_fetch_snowcopy_versions(self):
        print("Fetching Snowcopy releases from GitHub...")
        releases = self.get_snowcopy_releases()
        if not releases:
            print("No releases found or network error.")
            return
        # Determine which versions are already downloaded locally for this platform
        def _local_versions_for_platform() -> set[str]:
            versions: set[str] = set()
            try:
                if SNOWCOPY_DIR.exists():
                    for p in SNOWCOPY_DIR.iterdir():
                        if not p.is_file():
                            continue
                        name = p.name
                        if not name.lower().startswith("snowcopy-"):
                            continue
                        # Filter by platform-specific extension
                        if self.os_type == "Windows":
                            if not name.lower().endswith(".exe"):
                                continue
                            ver = name[len("snowcopy-"):-len(".exe")]
                        else:
                            if name.lower().endswith(".exe"):
                                continue
                            ver = name[len("snowcopy-"):]
                        versions.add(ver)
            except Exception:
                pass
            return versions

        local_versions = _local_versions_for_platform()

        choices = []
        for r in releases:
            tag = r.get("tag_name") or r.get("name") or "untagged"
            published = (r.get("published_at") or "").split("T")[0]
            # Consider both raw tag and sanitized version used in filenames
            tag_sanitized = tag.replace("/", "-")
            already = (tag in local_versions) or (tag_sanitized in local_versions)
            status = "  [downloaded]" if already else ""
            title = f"{tag}  ({published}){status}"
            choices.append(questionary.Choice(title=title, value=tag))
        selected = questionary.checkbox(
            "Select Snowcopy version(s) to download:",
            choices=choices,
            validate=lambda x: True if len(x) > 0 else "Select at least one version",
        ).ask() or []
        if not selected:
            return
        # Map tag -> release
        rel_by_tag = {}
        for r in releases:
            tag = r.get("tag_name") or r.get("name") or "untagged"
            rel_by_tag[tag] = r
        for tag in selected:
            release = rel_by_tag.get(tag)
            if not release:
                continue
            asset = self.select_asset_for_platform(release)
            if not asset:
                print(f"No suitable asset found for {tag} and platform {self.os_type}")
                continue
            url = asset.get("browser_download_url") or asset.get("url")
            if not url:
                continue
            print(f"Downloading Snowcopy {tag}...")
            data = self._download_bytes(url)
            if not data:
                print(f"Failed to download {tag}")
                continue
            name = asset.get("name", f"snowcopy-{tag}")
            res = self._extract_and_find_binary(data, name)
            if not res:
                print(f"Could not extract Snowcopy binary for {tag}")
                continue
            _, bin_bytes = res
            exe_suffix = ".exe" if self.os_type == "Windows" else ""
            tag_sanitized = tag.replace("/", "-")
            dest = SNOWCOPY_DIR / f"snowcopy-{tag_sanitized}{exe_suffix}"
            self._write_executable(dest, bin_bytes)
            print(f"Saved {dest}")

    def load_config(self):
        if self.config_file.exists():
            with open(self.config_file, 'r') as f:
                self.config = json.load(f)
            return True
        return False

    def save_config(self):
        if getattr(self, "dry_run", False):
            return
        with open(self.config_file, 'w') as f:
            json.dump(self.config, f, indent=4)

    def prompt_config(self):
        print("S3 Configuration is missing. Please provide the following details:")
        self.config['s3_access_key'] = questionary.text("S3 Access Key:").ask()
        self.config['s3_secret_key'] = questionary.password("S3 Secret Key:").ask()
        self.config['s3_url'] = questionary.text("S3 URL (e.g., https://s3.example.com):").ask()
        self.config['s3_region'] = questionary.text("S3 Region:", default="us-east-1").ask()
        # Prompt for a per-deployment bucket suffix
        self._prompt_bucket_suffix()
        # During setup, ask once which datasets to manage/generate
        self._ensure_dataset_choices(saved_only=False)
        self.save_config()

    # --- Credentials helpers ---
    def prompt_update_credentials(self):
        """Prompt the user to update S3 credentials (same flow as initial setup).

        This is invoked when we detect errors like 'api error InvalidAccessKeyId'.
        """
        print("\nYour S3 credentials appear to be invalid (InvalidAccessKeyId). Let's update them.")
        # Reuse the same prompting flow as a new setup.
        self.prompt_config()
        # Re-apply tool configurations so all tools (rclone, s5cmd, SnowPlow tools) pick up new secrets.
        self.configure_tools()

    # --- Bucket helpers ---
    def _prompt_bucket_suffix(self):
        """Prompt the user for a deployment-specific bucket suffix if missing.

        The final bucket used for tests is built as f"{BUCKET_PREFIX}<suffix>".
        """
        # Generate a simple default (lowercase, 6 random hex chars) when not provided
        import secrets
        default_sfx = self.config.get('bucket_suffix')
        if not default_sfx:
            default_sfx = secrets.token_hex(3)

        while True:
            suffix = questionary.text(
                "Enter a unique suffix for your test bucket (used as '" + BUCKET_PREFIX + "<suffix>'):",
                default=str(default_sfx)
            ).ask()
            if not suffix:
                print("Suffix cannot be empty. Please try again.")
                continue
            # Normalize and validate
            sfx = str(suffix).strip().lower()
            # allow only a-z, 0-9, and hyphen
            import re
            if not re.fullmatch(r"[a-z0-9-]+", sfx):
                print("Suffix may only contain lowercase letters, numbers, and hyphens (-). Please try again.")
                continue
            # Avoid leading/trailing hyphen that could be confusing (still valid, but we restrict)
            if sfx.startswith('-') or sfx.endswith('-'):
                print("Suffix must not start or end with a hyphen (-). Please try again.")
                continue
            bucket_name = BUCKET_PREFIX + sfx
            if len(bucket_name) > 63:
                print("Resulting bucket name is too long (max 63 characters). Please choose a shorter suffix.")
                continue
            self.config['bucket_suffix'] = sfx
            break
        # Persist immediately when possible
        try:
            self.save_config()
        except Exception:
            pass

    def ensure_bucket_suffix(self):
        """Ensure bucket_suffix exists in config; prompt if missing."""
        if not self.config.get('bucket_suffix'):
            print("\nA deployment-specific test bucket suffix is required.")
            self._prompt_bucket_suffix()

    def get_bucket_name(self) -> str:
        """Return the test bucket name for this deployment."""
        sfx = self.config.get('bucket_suffix', '').strip().lower()
        # Fallback to a generic name if missing (will be corrected by ensure_bucket_suffix in run)
        if not sfx:
            return BUCKET_PREFIX + "default"
        return BUCKET_PREFIX + sfx

    def _contains_invalid_key_error(self, stdout: str, stderr: str) -> bool:
        """Detect common signatures indicating invalid access key id from tools.

        We check case-insensitively for:
        - 'invalidaccesskeyid'
        - 'invalid access key id'
        - 'api error invalidaccesskeyid'
        """
        combined = f"{stdout or ''}\n{stderr or ''}".lower()
        return (
            "invalidaccesskeyid" in combined
            or "invalid access key id" in combined
        )

    def _run_with_cred_retry(self, args, *, shell: bool = False, capture_output: bool = True, text: bool = True, env=None):
        """Run a subprocess and, on InvalidAccessKeyId, prompt to update credentials and retry once.

        Returns the CompletedProcess from the final run.
        """
        if env is None:
            env = self.env
        # First attempt
        result = subprocess.run(args, env=env, shell=shell, capture_output=capture_output, text=text)
        if self._contains_invalid_key_error(result.stdout, result.stderr):
            # Ask user to update credentials and retry once
            self.prompt_update_credentials()
            # Retry with refreshed configs/env
            result = subprocess.run(args, env=self.env, shell=shell, capture_output=capture_output, text=text)
        return result

    def download_and_extract(self, name, urls):
        url = urls.get(self.os_type)
        if not url:
            print(f"Unsupported OS for {name}: {self.os_type}")
            return None

        if self.dry_run:
            print(f"[DRY-RUN] Would download and extract {name} from {url}")
            return None

        target_dir = TOOLS_DIR / name
        # If target exists and version matches, reuse; otherwise refresh
        if target_dir.exists() and any(target_dir.iterdir()):
            version_file = target_dir / ".version"
            if version_file.exists():
                try:
                    recorded_url = version_file.read_text(encoding="utf-8").strip()
                except Exception:
                    recorded_url = ""
                if recorded_url == url:
                    return target_dir
            # Version missing or different -> remove old
            shutil.rmtree(target_dir, ignore_errors=True)

        target_dir.mkdir(exist_ok=True)
        print(f"Downloading {name} from {url}...")
        try:
            filename = TOOLS_DIR / f"{name}_download"
            if not self._download_file(url, filename):
                print(f"Failed to download {name}: see messages above.")
                if target_dir.exists(): shutil.rmtree(target_dir)
                return None
        except Exception as e:
            print(f"Failed to download {name}: {e}")
            if target_dir.exists(): shutil.rmtree(target_dir)
            return None

        print(f"Extracting {name}...")
        try:
            if url.endswith(".zip"):
                with zipfile.ZipFile(filename, 'r') as zip_ref:
                    zip_ref.extractall(target_dir)
            elif url.endswith(".tar.gz") or url.endswith(".tgz"):
                import tarfile
                with tarfile.open(filename, "r:gz") as tar_ref:
                    tar_ref.extractall(target_dir)
        except Exception as e:
            print(f"Failed to extract {name}: {e}")
            if target_dir.exists(): shutil.rmtree(target_dir)
            return None
        finally:
            if filename.exists(): filename.unlink()
        # Write version marker so future runs can detect outdated tool bundles
        try:
            (target_dir / ".version").write_text(url, encoding="utf-8")
        except Exception:
            pass

        return target_dir

    def _download_file(self, url: str, dest: Path) -> bool:
        """Download a file to dest using multiple strategies to survive wonky SSL setups.

        Order of attempts:
        1) urllib with a proper User-Agent and default SSL context
        2) On Windows, fall back to PowerShell Invoke-WebRequest (uses Windows cert store)
        """
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) snowbench/1.0",
            })
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, context=ctx, timeout=120) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
            return True
        except Exception as e1:
            msg = str(e1)
            print(f"Primary download failed (urllib): {msg}")

            # Windows PowerShell fallback uses OS cert store, which often succeeds when Python's fails
            if self.os_type == "Windows":
                try:
                    ps_cmd = [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        # Ensure TLS 1.2+ and set a UA to avoid 403s
                        (
                            "[Net.ServicePointManager]::SecurityProtocol = "
                            "[Net.SecurityProtocolType]::Tls12 -bor "
                            "[Net.SecurityProtocolType]::Tls13; "
                            "$wc = New-Object Net.WebClient; "
                            "$wc.Headers.Add('User-Agent','Mozilla/5.0 snowbench/1.0'); "
                            f"$wc.DownloadFile('{url}', '{str(dest)}')"
                        ),
                    ]
                    res = subprocess.run(ps_cmd, capture_output=True, text=True)
                    if res.returncode == 0 and dest.exists() and dest.stat().st_size > 0:
                        return True
                    print(f"PowerShell fallback failed (code {res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
                except Exception as e2:
                    print(f"PowerShell fallback error: {e2}")

        return False

    def ensure_tool(self, tool_key, urls, exe_name):
        # Try to use an already downloaded tool first
        tool_dir = TOOLS_DIR / tool_key
        # If an existing tool_dir has a mismatched version marker, force refresh
        url = urls.get(self.os_type)
        if tool_dir.exists() and any(tool_dir.iterdir()):
            version_file = tool_dir / ".version"
            needs_refresh = False
            if version_file.exists():
                try:
                    recorded_url = version_file.read_text(encoding="utf-8").strip()
                except Exception:
                    recorded_url = ""
                if recorded_url != url:
                    needs_refresh = True
            else:
                # No version marker means we cannot trust the contents when URLs bump
                if tool_key == "rclone":
                    needs_refresh = True
            if needs_refresh:
                shutil.rmtree(tool_dir, ignore_errors=True)

        exe_path = self.find_executable(tool_dir if tool_dir.exists() else None, exe_name)
        if exe_path:
            self.tools_paths[tool_key] = exe_path
            return

        # If not found, download and extract
        extracted_dir = self.download_and_extract(tool_key, urls)
        exe_path = self.find_executable(extracted_dir, exe_name)
        if exe_path:
            self.tools_paths[tool_key] = exe_path
            return

        # If the download/extract produced a folder but still no executable, retry once from scratch
        if extracted_dir and Path(extracted_dir).exists():
            shutil.rmtree(extracted_dir, ignore_errors=True)
            extracted_dir = self.download_and_extract(tool_key, urls)
            exe_path = self.find_executable(extracted_dir, exe_name)
            if exe_path:
                self.tools_paths[tool_key] = exe_path
                return

        self.tools_paths[tool_key] = None

    def setup_tools(self):
        if self.dry_run:
            print("[DRY-RUN] Skipping tool downloads and runtime checks.")
            for tool_key in ("hyperfine", "rclone", "s5cmd", "java"):
                if tool_key not in self.tools_paths:
                    ext = ".exe" if self.os_type == "Windows" else ""
                    self.tools_paths[tool_key] = str((TOOLS_DIR / f"{tool_key}{ext}").resolve())
            self._register_rclone_variants()
            return

        TOOLS_DIR.mkdir(exist_ok=True)

        # Download missing tools
        self.ensure_tool("hyperfine", HYPERFINE_URLS, "hyperfine")
        self.ensure_tool("rclone", RCLONE_URLS, "rclone")
        self.ensure_tool("s5cmd", S5CMD_URLS, "s5cmd")
        self.ensure_tool("java", JRE_URLS, "java")

        # Validate mandatory tools
        mandatory_missing = []
        if not self.tools_paths.get('hyperfine'): mandatory_missing.append("hyperfine")
        if not self.tools_paths.get('rclone'): mandatory_missing.append("rclone")
        
        if mandatory_missing:
            print(f"\nError: Mandatory tools are missing: {', '.join(mandatory_missing)}")
            print("Please ensure they can be downloaded or are present in the 'tools' folder.")
            sys.exit(1)

        self._register_rclone_variants()

    def _register_rclone_variants(self):
        rclone_path = self.tools_paths.get("rclone")
        if not rclone_path:
            return
        # Single rclone variant (concurrency-optimized). Legacy variants removed.
        self.tools_variants["rclone"] = [
            {"value": "rclone", "path": rclone_path, "filename": "rclone", "title": "rclone"},
        ]
        self.tool_value_to_path["rclone"] = rclone_path
        self.tool_value_to_base["rclone"] = "rclone"
        self.tool_display_names["rclone"] = "rclone"

    def find_executable(self, search_dir, name):
        if not search_dir: return None
        ext = ".exe" if self.os_type == "Windows" else ""
        for p in search_dir.rglob(f"{name}{ext}"):
            if self.os_type == "Windows":
                # Use an absolute path so it still works when subprocess is run with a different cwd.
                return str(p.resolve())

            if os.access(p, os.X_OK):
                # Use an absolute path so it still works when subprocess is run with a different cwd.
                return str(p.resolve())

            # Some archives/extractions may lose the executable bit; try to fix it.
            try:
                p.chmod(0o755)
            except Exception:
                pass

            if os.access(p, os.X_OK):
                # Use an absolute path so it still works when subprocess is run with a different cwd.
                return str(p.resolve())
        return None

    def check_snowplow_tools(self, prompt_user: bool = True):
        """Detect SnowPlow and Snowcopy tools by case-insensitive prefix and collect ALL variants.

        - Go: any file starting with prefix 'snowplowgo' (ignoring case)
        - Rust: any file starting with prefix 'snowplowrust' (ignoring case)
        - Java: any .jar starting with prefix 'snowplow' (ignoring case)
        - Snowcopy: any file starting with prefix 'snowcopy' (ignoring case)
        """

        def all_matches(prefix: str, want_exe: bool = True, search_dir: Path = SNOWPLOW_DIR):
            """Return all matching file paths in search_dir (recursive) whose basename
            startswith prefix (case-insensitive). If want_exe on non-Windows, also ensure X bit.
            """
            cand = []
            for p in search_dir.rglob("*"):
                if not p.is_file():
                    continue
                name_lower = p.name.lower()
                if not name_lower.startswith(prefix.lower()):
                    continue
                if self.os_type == "Windows":
                    # Prefer .exe for native binaries when requested, but accept exe and bare
                    if want_exe:
                        if p.suffix.lower() == ".exe" or "." not in p.name:
                            cand.append(p)
                        else:
                            cand.append(p)
                    else:
                        cand.append(p)
                else:
                    if want_exe:
                        # Ensure executable bit, try to set it if missing
                        if not os.access(p, os.X_OK):
                            try:
                                p.chmod(0o755)
                            except Exception:
                                pass
                        if not os.access(p, os.X_OK):
                            continue
                    cand.append(p)
            # Prefer shorter names (likely the canonical binary), then alphabetical
            cand = sorted(cand, key=lambda x: (len(x.name), x.name.lower()))
            return cand

        def all_jars_with_prefix(prefix: str):
            cand = []
            for p in SNOWPLOW_DIR.rglob("*.jar"):
                if p.name.lower().startswith(prefix.lower()):
                    cand.append(p)
            cand = sorted(cand, key=lambda x: (len(x.name), x.name.lower()))
            return cand

        if not self.dry_run:
            SNOWPLOW_DIR.mkdir(exist_ok=True)
            SNOWCOPY_DIR.mkdir(exist_ok=True)

        while True:
            # Reset state for re-scan
            for k in ("snowplowGo", "snowplowRust", "snowplowJava", "snowcopy"):
                self.tools_paths.pop(k, None)
                self.tool_display_names.pop(k, None)
                self.tools_variants.pop(k, None)
            self.tool_value_to_path.clear()
            self.tool_value_to_base.clear()

            go_paths = all_matches("snowplowgo", want_exe=True)
            rust_paths = all_matches("snowplowrust", want_exe=True)
            java_jars = all_jars_with_prefix("snowplow")
            snowcopy_paths = all_matches("snowcopy", want_exe=True, search_dir=SNOWCOPY_DIR)

            missing = []

            # Helper to register variants and choose a primary (shortest) for backward compat
            import hashlib as _hashlib
            def _register_variants(base_key: str, paths: list[Path]):
                if not paths:
                    return False
                # For snowcopy, prefer newest version first based on semver in filename
                if base_key == "snowcopy":
                    import re as _re
                    def _semver_key_from_filename(p: Path) -> tuple:
                        name = p.name
                        # Strip extension for Windows if present
                        base = name
                        if base.lower().endswith('.exe'):
                            base = base[:-4]
                        # Expected patterns: snowcopy-<ver>, snowcopy<sep><ver>
                        # Find the last segment after 'snowcopy' and optional separators
                        # Normalize possible 'v' prefix and path-like tags
                        ver = ""
                        if base.lower().startswith("snowcopy"):
                            tail = base[len("snowcopy"):]
                            # Remove common separators
                            tail = tail.lstrip("-_")
                            ver = tail
                        # Also try to extract using regex anywhere in the name
                        m = _re.search(r"(\d+)\.(\d+)\.(\d+)([\-+].*)?$", ver) or _re.search(r"(\d+)\.(\d+)\.(\d+)([\-+].*)?$", base)
                        if m:
                            major, minor, patch = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
                            suffix = m.group(4) or ""
                            is_final = 1 if suffix == "" else 0
                            return (major, minor, patch, is_final)
                        # Fallback: zero so unknown versions go last
                        return (0, 0, 0, 0)
                    # Sort descending (newest first)
                    paths = sorted(paths, key=_semver_key_from_filename, reverse=True)
                self.tools_variants[base_key] = []
                for p in paths:
                    path_str = str(p.resolve())
                    h = _hashlib.sha1(path_str.encode("utf-8")).hexdigest()[:8]
                    value = f"{base_key}@@{h}"
                    self.tool_value_to_path[value] = path_str
                    self.tool_value_to_base[value] = base_key
                    self.tools_variants[base_key].append({
                        "value": value,
                        "path": path_str,
                        "filename": p.name,
                    })
                # Pick primary as first entry in paths (newest for snowcopy, otherwise shortest filename)
                # For non-snowcopy we preserved the previous sorting (shortest name first) from all_matches
                primary = paths[0]
                self.tools_paths[base_key] = str(primary.resolve())
                self.tool_display_names[base_key] = primary.name
                return True

            if not _register_variants("snowplowGo", go_paths):
                missing.append("snowplowGo")
            if not _register_variants("snowplowRust", rust_paths):
                missing.append("snowplowRust")
            if not _register_variants("snowplowJava", java_jars):
                missing.append("snowplowJava")
            if not _register_variants("snowcopy", snowcopy_paths):
                missing.append("snowcopy")

            if not missing:
                return True

            if self.dry_run and missing:
                defaults = {
                    "snowplowGo": (SNOWPLOW_DIR / ("snowplowGo.exe" if self.os_type == "Windows" else "snowplowGo")),
                    "snowplowRust": (SNOWPLOW_DIR / ("snowplowRust.exe" if self.os_type == "Windows" else "snowplowRust")),
                    "snowplowJava": (SNOWPLOW_DIR / "SnowPlow.jar"),
                    "snowcopy": (SNOWCOPY_DIR / ("snowcopy.exe" if self.os_type == "Windows" else "snowcopy")),
                }
                for m in list(missing):
                    path = defaults[m]
                    self.tools_paths[m] = str(path.resolve())
                    self.tool_display_names[m] = path.name
                    self.tools_variants[m] = [{
                        "value": m,
                        "path": str(path.resolve()),
                        "filename": path.name,
                    }]
                    self.tool_value_to_path[m] = str(path.resolve())
                    self.tool_value_to_base[m] = m
                return True

            # If prompting is suppressed (e.g., immediately after automated setup),
            # do not open an interactive prompt. Log once and continue.
            if not prompt_user:
                print(f"\nInfo: Some SnowPlow tools are not present in {SNOWPLOW_DIR.absolute()}. Skipping interactive prompt.")
                for m in missing:
                    print(f" - {m}")
                return False

            print(f"\nWarning: The following SnowPlow tools are missing from {SNOWPLOW_DIR.absolute()}:")
            for m in missing:
                print(f" - {m}")

            action = questionary.select(
                "SnowPlow tools are missing. What would you like to do?",
                choices=[
                    "Open the folder to place the binaries",
                    "I have placed them, check again",
                    "Skip for now (some tools might not work)"
                ]
            ).ask()

            if action == "Open the folder to place the binaries":
                self.open_folder(SNOWPLOW_DIR)
            elif action == "I have placed them, check again":
                continue
            elif action == "Skip for now (some tools might not work)":
                return False

    def open_folder(self, path):
        path = Path(path).absolute()
        if self.os_type == "Windows":
            os.startfile(path)
        elif self.os_type == "Darwin":
            subprocess.run(["open", str(path)])
        else:
            subprocess.run(["xdg-open", str(path)])

    def configure_tools(self):
        # Save config for s5cmd to environment variables
        self.env = os.environ.copy()
        self.env['S3_ENDPOINT_URL'] = self.config.get('s3_url', '')
        self.env['AWS_REGION'] = self.config.get('s3_region', 'us-east-1')
        self.env['AWS_ACCESS_KEY_ID'] = self.config.get('s3_access_key', '')
        self.env['AWS_SECRET_ACCESS_KEY'] = self.config.get('s3_secret_key', '')

        rclone_conf = BASE_DIR / "rclone.conf"
        self.rclone_config_path = str(rclone_conf.absolute())

        if self.dry_run:
            print("[DRY-RUN] Skipping writing tool configuration files.")
            return

        # snowplowGo and snowplowRust: config.json next to executable(s)
        config_json = {
            "s3_access_key": self.config['s3_access_key'],
            "s3_secret_key": self.config['s3_secret_key'],
            "s3_url": self.config['s3_url']
        }
        # Write next to primary paths (back-compat)
        for tool in ["snowplowGo", "snowplowRust"]:
            if tool in self.tools_paths and self.tools_paths[tool]:
                try:
                    conf_path = Path(self.tools_paths[tool]).parent / "config.json"
                    with open(conf_path, 'w') as f:
                        json.dump(config_json, f, indent=4)
                except Exception:
                    pass
        # And write next to all discovered variants (so selected versions work out of the box)
        for tool in ["snowplowGo", "snowplowRust"]:
            for v in self.tools_variants.get(tool, []):
                try:
                    conf_path = Path(v["path"]).parent / "config.json"
                    with open(conf_path, 'w') as f:
                        json.dump(config_json, f, indent=4)
                except Exception:
                    pass

        # snowplowJava: SnowPlow.properties (primary + all variants)
        def _write_java_props(dir_path: Path):
            try:
                prop_path = dir_path / "SnowPlow.properties"
                with open(prop_path, 'w') as f:
                    f.write(f"s3.accessKey={self.config['s3_access_key']}\n")
                    f.write(f"s3.secretKey={self.config['s3_secret_key']}\n")
                    f.write(f"s3.url={self.config['s3_url']}\n")
            except Exception:
                pass

        if "snowplowJava" in self.tools_paths and self.tools_paths["snowplowJava"]:
            _write_java_props(Path(self.tools_paths["snowplowJava"]).parent)
        for v in self.tools_variants.get("snowplowJava", []):
            _write_java_props(Path(v["path"]).parent)

        # Rclone: rclone.conf
        with open(rclone_conf, 'w') as f:
            f.write(f"[{RCLONE_CONFIG_NAME}]\n")
            f.write("type = s3\n")
            f.write("provider = Ceph\n")
            f.write(f"access_key_id = {self.config['s3_access_key']}\n")
            f.write(f"secret_access_key = {self.config['s3_secret_key']}\n")
            f.write(f"endpoint = {self.config['s3_url']}\n")
            f.write(f"region = {self.config['s3_region']}\n")
        
        # Snowcopy: config.json in snowcopy/ and next to all variants
        snowcopy_config = {
            "version": 1,
            "global": {
                "s3_region": self.config.get('s3_region', 'us-east-1')
            },
            "endpoints": [
                {
                    "name": "lumio",
                    "config": {
                        "s3_access_key": self.config['s3_access_key'],
                        "s3_secret_key": self.config['s3_secret_key'],
                        "s3_url": self.config['s3_url'],
                        "s3_region": self.config.get('s3_region', 'us-east-1')
                    },
                    "settings": None
                }
            ]
        }
        # Write to the base snowcopy folder
        try:
            conf_path = SNOWCOPY_DIR / "config.json"
            with open(conf_path, 'w') as f:
                json.dump(snowcopy_config, f, indent=4)
        except Exception:
            pass
        # And write next to all discovered variants
        for v in self.tools_variants.get("snowcopy", []):
            try:
                conf_path = Path(v["path"]).parent / "config.json"
                with open(conf_path, 'w') as f:
                    json.dump(snowcopy_config, f, indent=4)
            except Exception:
                pass

    def list_buckets(self):
        """Return a list of bucket names available on the configured S3 endpoint.

        Uses rclone to list top-level buckets for the configured remote.
        """
        rclone_bin = self.tools_paths.get('rclone')
        if not rclone_bin:
            return []

        result = self._run_with_cred_retry(
            [rclone_bin, "--config", self.rclone_config_path, "lsf", f"{RCLONE_CONFIG_NAME}:", "--dirs-only"],
            env=self.env,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return []
        buckets = []
        for line in (result.stdout or "").splitlines():
            name = line.rstrip("/").strip()
            if name:
                buckets.append(name)
        return buckets

    def human_readable_size(self, num_bytes: int) -> str:
        """Convert a byte count into a human-readable string (e.g., 12.3 GB)."""
        try:
            n = float(num_bytes)
        except Exception:
            return "unknown"
        units = ["B", "KB", "MB", "GB", "TB", "PB"]
        i = 0
        while n >= 1024 and i < len(units) - 1:
            n /= 1024.0
            i += 1
        if i == 0:
            return f"{int(n)} {units[i]}"
        return f"{n:.1f} {units[i]}"

    def get_local_path_stats(self, path_str: str):
        """Return (total_bytes, file_count) for a local file or directory.

        - If path is a file: counts as 1 file, size = file size.
        - If path is a directory: walks it and sums file sizes and counts.
        - On error: returns (None, None).
        """
        try:
            p = Path(path_str)
            if not p.exists():
                return (None, None)
            if p.is_file():
                try:
                    return (p.stat().st_size, 1)
                except Exception:
                    return (None, None)
            # Directory walk
            total_bytes = 0
            file_count = 0
            for root, _dirs, files in os.walk(p):
                for fname in files:
                    fp = Path(root) / fname
                    try:
                        total_bytes += fp.stat().st_size
                        file_count += 1
                    except Exception:
                        # Skip unreadable entries but continue
                        pass
            return (total_bytes, file_count)
        except Exception:
            return (None, None)

    def get_bucket_size(self, bucket: str):
        """Return (bytes, objects) for the given bucket using rclone size --json.

        On failure, return (None, None).
        """
        rclone_bin = self.tools_paths.get('rclone')
        if not rclone_bin:
            return (None, None)
        try:
            result = self._run_with_cred_retry(
                [
                    rclone_bin,
                    "--config", self.rclone_config_path,
                    "size", f"{RCLONE_CONFIG_NAME}:{bucket}",
                    "--json",
                ],
                env=self.env,
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                return (None, None)
            data = json.loads(result.stdout or "{}")
            # rclone returns keys: {"count": <int>, "bytes": <int>}
            bytes_val = data.get("bytes")
            count_val = data.get("count")
            return (bytes_val, count_val)
        except Exception:
            return (None, None)

    def wrap_command_with_cwd(self, command: str, cwd: Path) -> str:
        """Wrap a command string so it runs with a specific working directory.

        SnowPlow tools load their config files via relative paths (e.g. `./config.json`
        or `./SnowPlow.properties`). When executed from a different directory (like the
        project root via `hyperfine`), they fail to find their config.
        """
        cwd = Path(cwd).absolute()
        if self.os_type == "Windows":
            # Escape for PowerShell single-quoted strings.
            # In PowerShell, single quotes are escaped by doubling them.
            safe_cwd = str(cwd).replace("'", "''")
            # We ensure Hyperfine uses PowerShell on Windows. Use a nested PowerShell
            # invocation to reliably set the working directory for the command.
            # Note: we keep the outer command a single string, as required by hyperfine.

            # Ensure the command uses the call operator '&' if it starts with a quote.
            cmd_payload = command.strip()
            if cmd_payload.startswith('"'):
                cmd_payload = "& " + cmd_payload

            # Escape double quotes for PowerShell when nested in a double-quoted string.
            # In PowerShell, " inside a double-quoted string can be escaped as `".
            cmd_payload = cmd_payload.replace('"', '`"')

            return (
                'powershell -NoProfile -Command '
                f'"Set-Location -LiteralPath \'{safe_cwd}\'; {cmd_payload}"'
            )

        # POSIX shell: `cd ...; <command>`
        # Use `&&` so the command won't run if `cd` fails.
        safe_cwd = str(cwd).replace('"', '\\"')
        return f'cd "{safe_cwd}" && {command}'

    def _apply_linux_timeout_to_command(self, cmd: str) -> str:
        """Place `timeout` only in front of the actual command, not the `cd` prefix.

        On Linux when a per-program timeout is configured, we want commands of the
        form:
            cd "/some/dir" && actual-command
        to become:
            cd "/some/dir" && timeout Ns actual-command

        For commands without a leading `cd ... &&`, we simply prefix `timeout`.
        On non-Linux OSes or when no timeout is configured, return the command unchanged.
        """
        if self.os_type != "Linux" or not getattr(self, "max_runtime_seconds", None):
            return cmd

        prefix = f"timeout {int(self.max_runtime_seconds)}s "
        # If the command begins with a 'cd ... &&', inject timeout after the '&&'
        if cmd.lstrip().startswith("cd "):
            and_pos = cmd.find("&&")
            if and_pos != -1:
                before = cmd[:and_pos + 2]  # includes '&&'
                after = cmd[and_pos + 2:].lstrip()
                return f"{before} {prefix}{after}"
        # Fallback: prefix the whole command
        return f"{prefix}{cmd}"

    def purge_bucket(self):
        bucket = self.get_bucket_name()
        if self.dry_run:
            print(f"[DRY-RUN] Purging bucket {bucket}...")
            return
        print(f"Purging bucket {bucket}...")
        # Prefer snowcopy if available. In some flows, tool discovery might not have
        # been called yet; in that case, probe SNOWCOPY_DIR directly.
        snowcopy_bin = self.tools_paths.get('snowcopy') or (self.resolve_path('snowcopy') if hasattr(self, 'resolve_path') else None)
        if not snowcopy_bin:
            try:
                # Try common names first
                candidates: list[Path] = []
                if self.os_type == "Windows":
                    direct = SNOWCOPY_DIR / "snowcopy.exe"
                    if direct.exists():
                        candidates.append(direct)
                # Also check bare name (Windows builds may also ship without extension)
                bare = SNOWCOPY_DIR / "snowcopy"
                if bare.exists():
                    candidates.append(bare)

                # As a last resort, scan for any file that starts with 'snowcopy'
                if not candidates and SNOWCOPY_DIR.exists():
                    for p in SNOWCOPY_DIR.rglob("*"):
                        if p.is_file() and p.name.lower().startswith("snowcopy"):
                            candidates.append(p)

                # On POSIX ensure executability (try to set X bit if needed)
                def _pick_executable(paths: list[Path]) -> str | None:
                    for p in sorted(paths, key=lambda x: (len(x.name), x.name.lower())):
                        if self.os_type != "Windows":
                            if not os.access(p, os.X_OK):
                                try:
                                    p.chmod(0o755)
                                except Exception:
                                    pass
                            if not os.access(p, os.X_OK):
                                continue
                        return str(p.resolve())
                    return None

                picked = _pick_executable(candidates)
                if picked:
                    snowcopy_bin = picked
            except Exception:
                pass
        if snowcopy_bin:
            config_path = SNOWCOPY_DIR / "config.json"
            if not config_path.exists() and Path(snowcopy_bin).parent.joinpath("config.json").exists():
                config_path = Path(snowcopy_bin).parent / "config.json"

            result = self._run_with_cred_retry(
                [
                    snowcopy_bin,
                    "--config", str(config_path),
                    "rm", f"lumio:{bucket}",
                ],
                env=self.env,
                capture_output=True,
                text=True,
            )

            if result.returncode == 0:
                return

            combined = f"{result.stdout}\n{result.stderr}".lower()
            if "nosuchbucket" in combined or "not found" in combined or "does not exist" in combined or "directory not found" in combined:
                return

            retry = self._run_with_cred_retry(
                [
                    snowcopy_bin,
                    "--config", str(config_path),
                    "rm", f"lumio:{bucket}",
                ],
                env=self.env,
                capture_output=True,
                text=True,
            )

            if retry.returncode == 0:
                return

            retry_combined = f"{retry.stdout}\n{retry.stderr}".lower()
            if "nosuchbucket" in retry_combined or "not found" in retry_combined or "does not exist" in retry_combined or "directory not found" in retry_combined:
                return

            print("Warning: Failed to purge bucket. Details:")
            if retry.stdout:
                print(retry.stdout.strip())
            if retry.stderr:
                print(retry.stderr.strip())
            return

        rclone_bin = self.tools_paths.get('rclone') or (self.resolve_path('rclone') if hasattr(self, 'resolve_path') else None)
        if rclone_bin:
            # Avoid noisy 404/NoSuchBucket output by checking whether the bucket exists first.
            if not self.bucket_exists():
                return

            # First attempt: no retries (we often hit missing-bucket situations).
            result = self._run_with_cred_retry(
                [
                    rclone_bin,
                    "--config", self.rclone_config_path,
                    "--retries", "0",
                    "--low-level-retries", "0",
                    "purge", f"{RCLONE_CONFIG_NAME}:{bucket}",
                ],
                env=self.env,
                capture_output=True,
                text=True,
            )

            if result.returncode == 0:
                return

            combined = f"{result.stdout}\n{result.stderr}".lower()
            # Accepted missing-bucket outcomes
            if "nosuchbucket" in combined or "directory not found" in combined:
                return

            # Retry once for non-missing-bucket errors.
            retry = self._run_with_cred_retry(
                [
                    rclone_bin,
                    "--config", self.rclone_config_path,
                    "--retries", "1",
                    "--low-level-retries", "1",
                    "purge", f"{RCLONE_CONFIG_NAME}:{bucket}",
                ],
                env=self.env,
                capture_output=True,
                text=True,
            )

            if retry.returncode != 0:
                print("Warning: Failed to purge bucket. Details:")
                if retry.stdout:
                    print(retry.stdout.strip())
                if retry.stderr:
                    print(retry.stderr.strip())

    def bucket_exists(self):
        """Return True if the bucket exists, False otherwise.

        This avoids printing expected 404/NoSuchBucket errors when purging a bucket that doesn't exist.
        """
        rclone_bin = self.tools_paths.get('rclone')
        if not rclone_bin:
            return False

        # List buckets on the remote; for S3 backends, the remote root corresponds to bucket listing.
        # Use --dirs-only to keep output clean and stable.
        result = self._run_with_cred_retry(
            [rclone_bin, "--config", self.rclone_config_path, "lsf", f"{RCLONE_CONFIG_NAME}:", "--dirs-only"],
            env=self.env,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            # If listing fails, be conservative and allow purge to run (caller handles retry/reporting).
            return True

        bucket_marker = f"{self.get_bucket_name()}/"
        return bucket_marker in (result.stdout or "").splitlines()

    def build_purge_cmd(self):
        """Build a shell command string that purges the bucket.

        Implemented via this script to:
        - Avoid noisy 404/NoSuchBucket output (we check existence first)
        - Avoid automatic retries for missing-bucket scenarios
        - Retry only once for other errors
        """
        python_exe = sys.executable
        script_path = str(Path(__file__).absolute())
        cmd = f'"{python_exe}" "{script_path}" --purge-bucket'
        if self.os_type == "Windows":
            cmd = "& " + cmd
        return cmd

    def generate_test_data(self):
        if self.dry_run:
            print("[DRY-RUN] Skipping test data generation.")
            return

        # Migration/compatibility: older versions generated the data under `snowplow/testData2`
        # because the generator was executed with `cwd` set to the JAR directory.
        legacy_dir = SNOWPLOW_DIR / "testData2"
        if (
            (not TEST_DATA_DIR.exists() or not any(TEST_DATA_DIR.iterdir()))
            and legacy_dir.exists()
            and any(legacy_dir.iterdir())
        ):
            try:
                print(f"Found existing test data in {legacy_dir}. Moving it to {TEST_DATA_DIR}...")
                if TEST_DATA_DIR.exists():
                    shutil.rmtree(TEST_DATA_DIR)
                shutil.move(str(legacy_dir), str(TEST_DATA_DIR))
            except Exception as e:
                print(f"Warning: Failed to move legacy test data from {legacy_dir} to {TEST_DATA_DIR}: {e}")
        # Backward-compat default behavior moved to new unified dataset flow
        self.ensure_selected_datasets()

    def _ensure_testdata3_choice(self, saved_only: bool = True):
        """Ensure we have a persisted user choice about generating testData3.

        - If the choice is already present in config, do nothing.
        - If not present and saved_only is False, ask the user once and persist.
        Returns the boolean choice value (or None if unknown/unasked).
        """
        key = "generate_testData3"
        if key in self.config:
            return self.config.get(key)
        if saved_only:
            return None
        # Warn user about large number of small files and potential slowdown
        msg = (
            "Optionally generate 'testData3' now?\n"
            "This will create ~50,000 small files and may slow down your system during generation."
        )
        choice = questionary.confirm(msg, default=False).ask()
        # Persist the choice
        self.config[key] = bool(choice)
        try:
            self.save_config()
        except Exception:
            pass
        return self.config[key]

    def _ensure_dataset_choices(self, saved_only: bool = True):
        """Persist a per-deployment selection of datasets to prepare.

        Stores list in config under key 'datasets_selected'.
        Items: 'testData1', 'testData2', 'testData2_x3', 'testData3', 'testData4'
        """
        key = "datasets_selected"
        # Back-compat migration: if an older config has only generate_testData3, derive defaults once
        if key not in self.config and "generate_testData3" in self.config:
            default = []
            # Historically testData2 was always prepared; keep it selected
            default.append("testData2")
            if self.config.get("generate_testData3"):
                default.append("testData3")
            self.config[key] = default
            try:
                self.save_config()
            except Exception:
                pass
        if key in self.config:
            return self.config[key]
        if saved_only:
            return None
        choices = [
            questionary.Choice(title="testData1 (varied mix, ~16.7 GB)", value="testData1"),  # type: ignore[attr-defined]
            questionary.Choice(title="testData2 (multi-GB, ~66.7 GB)", value="testData2"),  # type: ignore[attr-defined]
            questionary.Choice(title="testData2_x3 (3x copy of testData2)", value="testData2_x3"),  # type: ignore[attr-defined]
            questionary.Choice(title="testData3 (50k tiny files)", value="testData3"),  # type: ignore[attr-defined]
            questionary.Choice(title="testData4 (single huge ~100 GB file)", value="testData4"),  # type: ignore[attr-defined]
        ]
        print("\nSelect which local datasets this deployment should manage (generate if missing):")
        selected = questionary.checkbox("Datasets:", choices=choices).ask()
        # Ensure list type
        self.config[key] = list(selected or [])
        try:
            self.save_config()
        except Exception:
            pass
        return self.config[key]

    def ensure_selected_datasets(self, specific_datasets: list[str] | None = None, allow_prompt: bool = True):
        """Ensure that user-selected datasets exist locally; generate missing ones.

        Uses `java TestHelper.java <n>` for sets 1..4. Creates testData2_x3 by copying testData2.
        """
        if self.dry_run:
            print("[DRY-RUN] Skipping dataset generation.")
            return

        if specific_datasets is not None:
            selected = list(specific_datasets)
        else:
            selected = self._ensure_dataset_choices(saved_only=not allow_prompt) or []

        # Helper to run TestHelper.java with a given set number
        def run_java_set(n: int) -> bool:
            java_path = Path(self.tools_paths.get("java", ""))
            if not java_path or not java_path.exists():
                print("Error: JDK not available. Cannot find 'java'.")
                return False
            candidates = [
                BASE_DIR / "snowbench" / "TestHelper.java",
                BASE_DIR / "snowBench" / "TestHelper.java",
                BASE_DIR / "TestHelper.java",
                Path(__file__).resolve().parent / "TestHelper.java",
            ]
            test_helper_java = next((p for p in candidates if p.exists()), None)
            if not test_helper_java:
                print("Error: TestHelper.java not found. Cannot generate test data.")
                return False
            try:
                print(f"\nGenerating dataset {n} via 'java TestHelper.java {n}'...")
                run_cmd = [str(java_path), str(test_helper_java), str(n)]
                subprocess.run(run_cmd, check=True, cwd=str(BASE_DIR))
                return True
            except subprocess.CalledProcessError as e:
                print(f"Error generating dataset {n}: {e}")
                return False

        # Map dataset name to (directory, generator)
        ds_map = {
            "testData1": (TEST_DATA1_DIR, lambda: run_java_set(1)),
            "testData2": (TEST_DATA_DIR, lambda: run_java_set(2)),
            "testData3": (TEST_DATA3_DIR, lambda: run_java_set(3)),
            "testData4": (TEST_DATA4_DIR, lambda: run_java_set(4)),
            # testData2_x3 handled separately below
        }

        # First ensure 1,2,3,4 — now in parallel for speedup
        # Collect work items that actually need generation
        work_items: list[tuple[str, Path, callable]] = []
        for name, (folder, gen) in ds_map.items():
            if name not in selected:
                continue
            try:
                if folder.exists() and any(folder.iterdir()):
                    continue  # already present
            except Exception:
                # Fall-through to generation if probing fails
                pass
            if gen is not None:
                work_items.append((name, folder, gen))

        failures: list[str] = []
        if work_items:
            if len(work_items) == 1:
                # Keep it simple for single task (preserves original output style)
                name, _folder, gen = work_items[0]
                ok = bool(gen())
                if not ok:
                    failures.append(name)
            else:
                print("\nGenerating selected datasets in parallel for speed...")
                max_workers = min(len(work_items), os.cpu_count() or 4)
                with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="dsgen") as ex:
                    future_to_name = {ex.submit(gen): name for (name, _folder, gen) in work_items}
                    for fut in as_completed(future_to_name):
                        name = future_to_name[fut]
                        ok = False
                        try:
                            ok = bool(fut.result())
                        except Exception as e:
                            print(f"Error generating dataset {name}: {e}")
                            ok = False
                        if not ok:
                            failures.append(name)

        # Offer interactive retries for any failures (sequential to avoid prompt clashes)
        if failures:
            if allow_prompt:
                for name in failures:
                    gen = ds_map[name][1]
                    if questionary.confirm(f"Retry generation of {name}?").ask():
                        try:
                            gen()
                        except Exception:
                            # Final failure is just reported silently as before
                            pass
            else:
                for name in failures:
                    print(f"Warning: Failed to generate dataset '{name}'.")

        # Now handle testData2_x3 if selected
        if "testData2_x3" in selected:
            try:
                TEST_DATA_DIR_X3.mkdir(exist_ok=True)
                for i in range(1, 4):
                    sub_name = f"testData2_{i}"
                    dest_dir = TEST_DATA_DIR_X3 / sub_name
                    if dest_dir.exists() and any(dest_dir.iterdir()):
                        continue
                    if dest_dir.exists():
                        shutil.rmtree(dest_dir)
                    # Ensure base testData2 exists (generate if user also selected it; otherwise generate on-demand)
                    if not (TEST_DATA_DIR.exists() and any(TEST_DATA_DIR.iterdir())):
                        # Try to generate base set 2 even if not selected, since x3 depends on it
                        run_java_set(2)
                    if TEST_DATA_DIR.exists() and any(TEST_DATA_DIR.iterdir()):
                        shutil.copytree(TEST_DATA_DIR, dest_dir)
            except Exception as e:
                print(f"Warning: Failed to prepare testData2_x3 structure: {e}")

    def generate_test_data3(self):
        """Generate the optional small-files dataset testData3 using TestHelper.java set=3.

        Safe to call multiple times: skips generation if directory already exists and is non-empty.
        """
        if self.dry_run:
            print("[DRY-RUN] Skipping test data generation.")
            return

        # If already present and populated, skip
        try:
            if TEST_DATA3_DIR.exists() and any(TEST_DATA3_DIR.iterdir()):
                return
        except Exception:
            # If any unexpected error occurs while checking, fall through and attempt generation
            pass

        java_path = Path(self.tools_paths.get("java", ""))
        if not java_path or not java_path.exists():
            print("Warning: JDK/Java not available; cannot generate testData3 right now.")
            return

        # Locate TestHelper.java under the bundle
        candidates = [
            BASE_DIR / "snowbench" / "TestHelper.java",
            BASE_DIR / "snowBench" / "TestHelper.java",
            BASE_DIR / "TestHelper.java",
            Path(__file__).resolve().parent / "TestHelper.java",
        ]
        test_helper_java = next((p for p in candidates if p.exists()), None)
        if not test_helper_java:
            print("Warning: TestHelper.java not found; cannot generate testData3.")
            return

        print("\nGenerating 'testData3' (50k small files). This may take some time and can be IO intensive...")
        try:
            run_cmd = [str(java_path), str(test_helper_java), "3"]
            subprocess.run(run_cmd, check=True, cwd=str(BASE_DIR))
        except subprocess.CalledProcessError as e:
            print(f"Error generating testData3: {e}")

    def get_available_upload_tests(self) -> dict[str, Path]:
        """Return a mapping of all recognized upload/correctness test names to their Path."""
        return {
            "s3_singleMedium": TEST_DATA_DIR / "medium" / "RandomSizeFile-10.bin",
            "s3_testdata2": TEST_DATA_DIR,
            "s3_testdata2_x3": TEST_DATA_DIR_X3,
            "s3_bigfile1": TEST_DATA_DIR / "BigFile-1.bin",
            "s3_small": TEST_DATA_DIR / "small",
            "s3_tiny": TEST_DATA_DIR / "tiny",
            "s3_testdata1": TEST_DATA1_DIR,
            "s3_testdata3": TEST_DATA3_DIR,
            "s3_testdata4": TEST_DATA4_DIR,
        }

    @staticmethod
    def dataset_for_test(test_name: str) -> str | None:
        """Return the dataset name required for a given test name, or None."""
        mapping = {
            "s3_testdata1": "testData1",
            "s3_testdata2": "testData2",
            "s3_testdata2_x3": "testData2_x3",
            "s3_testdata3": "testData3",
            "s3_testdata4": "testData4",
            "s3_singleMedium": "testData2",
            "s3_bigfile1": "testData2",
            "s3_small": "testData2",
            "s3_tiny": "testData2",
        }
        return mapping.get(test_name)

    def normalize_test_name(self, name: str) -> str | None:
        """Resolve a user-provided test name string to a canonical test key."""
        avail = self.get_available_upload_tests()
        clean = name.strip()
        if clean in avail:
            return clean
        if f"s3_{clean}" in avail:
            return f"s3_{clean}"
        clean_lower = clean.lower()
        for k in avail:
            if clean_lower in (k.lower(), k.lower().replace("s3_", "")):
                return k
        return None

    def normalize_tool_name(self, name: str) -> str | None:
        """Resolve a user-provided tool string to a registered tool key or variant value."""
        self._register_rclone_variants()
        clean = name.strip()
        if clean in self.tools_paths or clean in self.tool_value_to_path:
            return clean
        clean_norm = clean.lower().replace("-", "").replace("_", "").replace(" ", "")
        # Error on any 'vanilla' rclone variant names
        if clean_norm in ("rclonevanilla", "vanillarclone", "rclonev"):
            raise ValueError("rcloneVanilla is no longer supported. Use 'rclone' instead.")
        # Map any legacy 'concurrency' rclone variant names to the single 'rclone'
        if clean_norm in ("rcloneconcurrency", "rcloneconcurrent", "concurrencyrclone", "rclonec"):
            return "rclone"
        all_bases = ["rclone", "s5cmd", "snowplowGo", "snowplowRust", "snowplowJava", "snowcopy"]
        for b in all_bases:
            if clean.lower() == b.lower():
                if b in self.tools_variants and self.tools_variants[b]:
                    # For rclone we have a single variant value equal to base
                    return self.tools_variants[b][0]["value"]
                elif b in self.tools_paths:
                    return b
        for base, variants in self.tools_variants.items():
            for v in variants:
                if clean.lower() in (v["filename"].lower(), v["value"].lower(), v.get("title", "").lower()):
                    return v["value"]
        return None

    def generate_reproduction_command(
        self,
        mode: str,
        tools: list[str],
        tests: list[str],
        warmup: int,
        runs: int,
        staging_dir: Path | None = None,
        rust_param_sets: list[str] | None = None,
        include_default_rust: bool = True,
        snowcopy_param_sets: list[str] | None = None,
        include_default_snowcopy: bool = True,
        mtime_comparison: bool = False,
        dry_run: bool | None = None,
    ) -> str:
        """Generate a non-interactive CLI command string to reproduce the exact test run."""
        parts = ["python", "run_snowbench.py", "--mode", mode]

        tool_names = []
        for t in tools:
            if t in self.tool_value_to_path:
                base = self.resolve_base(t)
                variants = self.tools_variants.get(base, [])
                if base == "rclone":
                    tool_names.append(t)
                else:
                    matched_fn = next((v["filename"] for v in variants if v["value"] == t), None)
                    fn = self.tool_display_names.get(base, t)
                    tool_names.append(matched_fn or fn)
            else:
                tool_names.append(t)

        if tool_names:
            parts.append("--tools")
            parts.extend(tool_names)

        if mode in ("upload", "correctness"):
            if tests:
                parts.append("--tests")
                parts.extend(tests)
            if staging_dir:
                parts.extend(["--staging-dir", f'"{staging_dir}"' if " " in str(staging_dir) else str(staging_dir)])
            if mode == "correctness" and mtime_comparison:
                parts.append("--mtime")
        elif mode == "download":
            buckets = []
            for t in tests:
                if isinstance(t, str) and t.startswith("download_"):
                    buckets.append(t[len("download_"):])
                else:
                    buckets.append(t)
            if buckets:
                parts.append("--buckets")
                parts.extend(buckets)

        if mode != "correctness":
            parts.extend(["--warmup", str(warmup)])
            parts.extend(["--runs", str(runs)])

        if rust_param_sets:
            for p in rust_param_sets:
                parts.extend(["--rust-params", f'"{p}"'])
            if not include_default_rust:
                parts.append("--no-default-rust")

        if snowcopy_param_sets:
            for p in snowcopy_param_sets:
                parts.extend(["--snowcopy-params", f'"{p}"'])
            if not include_default_snowcopy:
                parts.append("--no-default-snowcopy")

        is_dry = getattr(self, "dry_run", False) if dry_run is None else dry_run
        if is_dry:
            parts.append("--dry-run")

        return " ".join(parts)

    def write_summary_report(
        self,
        report_dir: Path,
        mode: str,
        tools: list[str],
        tests: list[str],
        warmup: int,
        runs: int,
        staging_dir: Path | None = None,
        rust_param_sets: list[str] | None = None,
        include_default_rust: bool = True,
        snowcopy_param_sets: list[str] | None = None,
        include_default_snowcopy: bool = True,
        mtime_comparison: bool = False,
        correctness_report: tuple[bool, str] | None = None,
    ) -> Path:
        """Write top-level summary.md report containing the reproduction command."""
        if getattr(self, "dry_run", False):
            return report_dir / "summary.md"

        repro_cmd = self.generate_reproduction_command(
            mode=mode,
            tools=tools,
            tests=tests,
            warmup=warmup,
            runs=runs,
            staging_dir=staging_dir,
            rust_param_sets=rust_param_sets,
            include_default_rust=include_default_rust,
            snowcopy_param_sets=snowcopy_param_sets,
            include_default_snowcopy=include_default_snowcopy,
            mtime_comparison=mtime_comparison,
        )

        bucket_display = self.get_bucket_name() if mode != "download" else "Multiple / per-test"
        lines = [
            "# Benchmark Run Summary",
            "",
            f"- **Timestamp**: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"- **Mode**: {mode.capitalize()}",
            f"- **Target Bucket**: `{bucket_display}`",
            f"- **Tools**: {', '.join(f'`{t}`' for t in tools)}",
            f"- **Tests / Datasets**: {', '.join(f'`{t}`' for t in tests)}",
        ]
        if mode != "correctness":
            lines.append(f"- **Warmup Runs**: {warmup}")
            lines.append(f"- **Benchmark Runs**: {runs}")
        if staging_dir:
            lines.append(f"- **Upload Staging Dir**: `{staging_dir}`")
        if rust_param_sets:
            lines.append(f"- **SnowPlow Rust Extra Params**: {', '.join(f'`{p}`' for p in rust_param_sets)} (default run: {include_default_rust})")
        if snowcopy_param_sets:
            lines.append(f"- **Snowcopy Extra Params**: {', '.join(f'`{p}`' for p in snowcopy_param_sets)} (default run: {include_default_snowcopy})")
        if mode == "correctness":
            lines.append(f"- **Modified Time Comparison**: {mtime_comparison}")

        lines.extend([
            "",
            "## Test Artifacts",
            "",
        ])

        if mode == "correctness":
            if correctness_report:
                passed, report_text = correctness_report
                status_str = "PASSED" if passed else "FAILED"
                lines.append(f"- **Status**: `{status_str}`")
                if report_text:
                    lines.extend([
                        "",
                        "```",
                        report_text,
                        "```",
                    ])
        else:
            for t in tests:
                md_file = report_dir / f"{t}.md"
                json_file = report_dir / f"{t}.json"
                lines.append(f"- `{t}`: Markdown (`{md_file.name}`), JSON (`{json_file.name}`)")

        lines.extend([
            "",
            "## Reproduction Command",
            "",
            "To run the exact same test run in non-interactive mode:",
            "",
            "```bash",
            repro_cmd,
            "```",
            "",
        ])

        summary_text = "\n".join(lines)
        summary_file = report_dir / "summary.md"
        summary_file.write_text(summary_text, encoding="utf-8")
        return summary_file

    # -------------------- Reporting & upload helpers --------------------
    def _get_machine_id(self) -> str:
        """Return the machine identifier for uploads based on the bench bucket suffix.

        Requirement: Use the test-setup's bench bucket suffix exclusively; do not
        consult environment variables, git branch, or hostname. This ensures that
        results are grouped per configured setup/machine as intended.
        """
        sfx = str(self.config.get("bucket_suffix", "")).strip().lower()
        if not sfx:
            # Keep a deterministic fallback that mirrors get_bucket_name()'s default
            sfx = "default"
        return self._sanitize_path_part(sfx)

    def _sanitize_path_part(self, s: str) -> str:
        # Replace characters that are unsafe in rclone remote paths
        return re.sub(r"[^A-Za-z0-9._-]+", "_", s.strip()) or "unknown"

    def _is_memory_mapped_dir(self, p: Path | None) -> bool:
        """Best-effort detection whether a directory is on a memory-backed FS.

        On Linux, parses /proc/mounts to detect tmpfs, ramfs, zram, overlay on tmpfs.
        On other OS: returns False.
        """
        if p is None:
            return False
        try:
            if self.os_type != "Linux":
                return False
            p = Path(p).resolve()
            mounts_file = Path("/proc/mounts")
            if not mounts_file.exists():
                return False
            mounts = []
            with mounts_file.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 3:
                        dev, mnt, fstype = parts[0], parts[1], parts[2]
                        mounts.append((Path(mnt), fstype))
            # find deepest mount point that is a prefix of p
            mounts.sort(key=lambda x: len(str(x[0])), reverse=True)
            for mnt, fstype in mounts:
                try:
                    if str(p).startswith(str(mnt)):
                        if fstype.lower() in {"tmpfs", "ramfs", "zram", "zramfs"}:
                            return True
                        # Some RAM disks might show as overlay over tmpfs; quick heuristic
                        if "tmpfs" in fstype.lower():
                            return True
                        return False
                except Exception:
                    pass
        except Exception:
            return False
        return False

    def _get_tool_versions(self, tools: list[str]) -> dict:
        """Return a mapping tool_base -> version/info string.

        Tries common flags; falls back to file hash when not executable in this context (e.g., JAR).
        """
        versions: dict[str, str] = {}
        for tool in tools:
            base = self.resolve_base(tool)
            path = self.resolve_path(tool)
            info = None
            if not path:
                versions[base] = "<not-found>"
                continue
            try:
                if base == "rclone":
                    res = subprocess.run([path, "version"], capture_output=True, text=True)
                    if res.returncode == 0:
                        info = res.stdout.strip().splitlines()[0]
                elif base == "s5cmd":
                    res = subprocess.run([path, "version"], capture_output=True, text=True)
                    if res.returncode == 0:
                        info = res.stdout.strip().splitlines()[0]
                elif base in ("snowplowGo", "snowplowRust", "snowcopy"):
                    # Try --version then -v
                    res = subprocess.run([path, "--version"], capture_output=True, text=True)
                    if res.returncode != 0 or not res.stdout.strip():
                        res = subprocess.run([path, "-v"], capture_output=True, text=True)
                    if res.returncode == 0:
                        out = (res.stdout or res.stderr or "").strip()
                        info = out.splitlines()[0] if out else None
                elif base == "snowplowJava":
                    # Use JAR filename and SHA256 as identifier
                    jar = Path(path)
                    h = self._sha256_of_file(jar)
                    info = f"jar:{jar.name} sha256:{h[:12]}" if h else f"jar:{jar.name}"
            except Exception:
                pass
            # Special handling: early snowcopy mis-version should be reported as 0.1.5
            if base == "snowcopy" and info:
                try:
                    norm = info.strip().lower()
                    if "0.1.0-alpha.1" in norm:
                        info = "snowcopy 0.1.5"
                except Exception:
                    pass
            if not info:
                try:
                    p = Path(path)
                    h = self._sha256_of_file(p)
                    if h:
                        info = f"sha256:{h[:12]}"
                except Exception:
                    pass
            versions[base] = info or "<unknown>"
        return versions

    # ---------------------- Snowcopy release verification ----------------------
    def verify_snowcopy_release(self, binary_path: str | Path) -> dict | None:
        """Check that a snowcopy binary is byte-identical to a published GitHub release asset.

        Any published (non-draft) release counts, including ones marked as pre-release on
        GitHub (all Snowcopy releases so far carry that flag). The binary's SHA-256 is
        compared with release assets: directly via the asset's `digest` when the asset is
        the bare binary, otherwise by downloading the asset and hashing the snowcopy binary
        inside it. Returns release details on a match, None otherwise.
        """
        cache = getattr(self, "_snowcopy_release_cache", None)
        if cache is None:
            cache = self._snowcopy_release_cache = {}
        p = Path(binary_path).resolve()
        if str(p) in cache:
            return cache[str(p)]

        try:
            local_sha = self._sha256_of_file(p)
        except Exception as e:
            print(f"Could not hash snowcopy binary {p}: {e}")
            return None

        releases = [r for r in self.get_snowcopy_releases() if not r.get("draft")]
        if not releases:
            print("Could not fetch Snowcopy releases from GitHub; unable to verify the snowcopy binary.")
            return None  # not cached: a network hiccup shouldn't stick for the whole session

        # If the filename names a release (snowcopy-<tag>[.exe]), only that release is checked
        stem = p.name[:-4] if p.name.lower().endswith(".exe") else p.name
        hinted_tag = stem[len("snowcopy-"):] if stem.lower().startswith("snowcopy-") else None
        if hinted_tag:
            hinted = [r for r in releases if (r.get("tag_name") or "").replace("/", "-") == hinted_tag]
            if hinted:
                releases = hinted

        result = None
        for rel in releases:
            for asset in rel.get("assets") or []:
                name = asset.get("name", "")
                matched = (asset.get("digest") or "").lower() == f"sha256:{local_sha}"
                if not matched and self._asset_matches_platform(name):
                    url = asset.get("browser_download_url")
                    data = self._download_bytes(url) if url else None
                    extracted = self._extract_and_find_binary(data, name) if data else None
                    if extracted:
                        matched = hashlib.sha256(extracted[1]).hexdigest() == local_sha
                if matched:
                    result = {
                        "tag": rel.get("tag_name"),
                        "release_url": rel.get("html_url"),
                        "published_at": rel.get("published_at"),
                        "asset": name,
                        "sha256": local_sha,
                    }
                    break
            if result:
                break

        cache[str(p)] = result
        return result

    def _check_snowcopy_releases(self, selected_tools: list[str]) -> bool:
        """Verify every selected snowcopy binary against the published releases.

        The result is recorded in each dataset's metadata (`snowcopy_release`). Unreleased
        builds are still benchmarked and uploaded; snowgraph leaves them off the website.
        Returns True when every selected snowcopy is a published release.
        """
        self._snowcopy_release_info = {}
        snowcopy_values = [t for t in selected_tools if self.resolve_base(t) == "snowcopy"]
        if not snowcopy_values:
            return True
        all_released = True
        for value in snowcopy_values:
            path = self.resolve_path(value)
            if not path:
                all_released = False
                continue
            if self.dry_run:
                print(f"[DRY-RUN] Would verify {path} against {SNOWCOPY_RELEASES_API}")
                continue
            print(f"Verifying snowcopy binary against published GitHub releases: {path}")
            info = self.verify_snowcopy_release(path)
            self._snowcopy_release_info[Path(path).name] = info or {
                "tag": None, "sha256": self._sha256_of_file(Path(path)) if Path(path).exists() else None,
            }
            if info:
                print(f"  Released build: {info['tag']} ({info['asset']}, sha256 {info['sha256'][:12]}...)")
            else:
                all_released = False
                print("  UNRELEASED build: it does not match any published Snowcopy release.\n"
                      "  Results are uploaded but marked as unreleased, and will not be shown on the website.")
        return all_released

    def _tool_binaries(self, tools: list[str]) -> list[dict]:
        """SHA-256 of every binary used in the run (selected tools plus hyperfine)."""
        cache = getattr(self, "_binary_sha_cache", None)
        if cache is None:
            cache = self._binary_sha_cache = {}
        entries: list[tuple[str, str | None]] = [(self.resolve_base(t), self.resolve_path(t)) for t in tools]
        entries.append(("hyperfine", self.tools_paths.get("hyperfine")))
        out, seen = [], set()
        for base, path in entries:
            if not path or path in seen:
                continue
            seen.add(path)
            p = Path(path)
            if path not in cache:
                try:
                    cache[path] = self._sha256_of_file(p) if p.is_file() else None
                except Exception:
                    cache[path] = None
            # File name only: full paths can reveal account/project details
            out.append({"tool": base, "file": p.name, "sha256": cache[path]})
        return out

    def _write_dataset_metadata(self,
                                report_dir: Path,
                                test_name: str,
                                mode: str,
                                bucket: str,
                                tools: list[str],
                                commands: list[str],
                                start_time: datetime.datetime,
                                end_time: datetime.datetime,
                                status: str = "completed",
                                failure_reason: str | None = None) -> Path:
        meta = {
            "test": test_name,
            "mode": mode,
            # "completed" or "failed". Failed runs are uploaded too, but never shown on the website.
            "status": status,
            "failure_reason": failure_reason,
            "bucket": bucket,
            "start": start_time.isoformat(),
            "end": end_time.isoformat(),
            "duration_sec": (end_time - start_time).total_seconds(),
            "machine": self._get_machine_id(),
            "os": {
                "platform": platform.system(),
                "release": platform.release(),
                "python": platform.python_version(),
            },
            "tools": self._get_tool_versions(tools),
            "tool_binaries": self._tool_binaries(tools),
            # Per snowcopy binary: matching GitHub release (tag None = unreleased build)
            "snowcopy_release": getattr(self, "_snowcopy_release_info", None) or None,
            "commands": commands,
            "staging_dir": str(self.upload_staging_dir) if self.upload_staging_dir else None,
            "staging_memory_based": bool(self._is_memory_mapped_dir(self.upload_staging_dir)),
        }
        meta_path = report_dir / f"{test_name}.meta.json"
        try:
            meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"Warning: failed to write metadata for {test_name}: {e}")
        return meta_path

    def _rclone_upload_files(self, files: list[Path], dest: str, always: bool = False) -> bool:
        """Copy each file to <dest>/<file name> with rclone (one call per file, like the original uploads)."""
        rclone_bin = self.tools_paths.get("rclone")
        if not rclone_bin:
            print("rclone not available; cannot upload reports.")
            return False
        cmd = [rclone_bin, "--config", self.rclone_config_path, "copy", "--s3-disable-http2"]
        if always:
            # Re-uploads must replace damaged objects even if size/modtime look unchanged
            cmd.append("--ignore-times")
        success = True
        for f in files:
            try:
                res = subprocess.run(cmd + [str(f), f"{dest}/{f.name}"], capture_output=True, text=True)
                if res.returncode != 0:
                    print(f"Upload failed for {f.name}: {res.stderr.strip() or res.stdout.strip()}")
                    success = False
            except Exception as e:
                print(f"Upload error for {f.name}: {e}")
                success = False
        return success

    def _archive_reports(self, files: list[Path], archive_dir: Path) -> None:
        """Keep a local copy of the uploaded files plus a manifest with their sha256."""
        archive_dir.mkdir(parents=True, exist_ok=True)
        manifest = {"files": {}}
        for f in files:
            shutil.copy2(f, archive_dir / f.name)
            manifest["files"][f.name] = self._sha256_of_file(archive_dir / f.name)
        (archive_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    def _record_upload_result(self, archive_dir: Path, success: bool) -> None:
        """Append an upload attempt (time + success) to the folder's manifest."""
        manifest_path = archive_dir / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest = {"files": {}}
        manifest.setdefault("uploads", []).append({
            "time": datetime.datetime.now().isoformat(timespec="seconds"),
            "success": success,
        })
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    def _upload_completed_dataset_reports(self,
                                          report_dir: Path,
                                          test_name: str,
                                          machine: str,
                                          run_timestamp: str) -> bool:
        """Upload the dataset's report artifacts to the lumi-o results bucket.

        Layout: lumio:snowplow-complete-benchmarks/<machine>/<test_name>/<run_timestamp>/
        The files are first copied to UPLOAD_ARCHIVE_DIR with the same layout, so they can
        be re-uploaded later with `--mode reupload`.
        """
        rel = Path(machine) / self._sanitize_path_part(test_name) / run_timestamp
        dest = f"{RCLONE_CONFIG_NAME}:{RESULTS_BUCKET}/{rel.as_posix()}"
        if self.dry_run:
            print(f"[DRY-RUN] Would archive reports for {test_name} in {UPLOAD_ARCHIVE_DIR / rel} and upload them to {dest}")
            return True
        src_files = [
            report_dir / f"{test_name}.json",
            report_dir / f"{test_name}.md",
            report_dir / f"{test_name}.meta.json",
        ]
        existing = [p for p in src_files if p.exists()]
        if not existing:
            print(f"No report files found for {test_name} to upload.")
            return False
        archive_dir = UPLOAD_ARCHIVE_DIR / rel
        try:
            self._archive_reports(existing, archive_dir)
        except Exception as e:
            print(f"Warning: could not archive reports locally in {archive_dir}: {e}")
        success = self._rclone_upload_files(existing, dest)
        try:
            self._record_upload_result(archive_dir, success)
        except Exception:
            pass
        if success:
            print(f"Uploaded reports for {test_name} to {dest} (local copy: {archive_dir})")
        else:
            print(f"Upload of {test_name} failed; re-upload later with: snowbench --mode reupload --archive-path {rel.as_posix()}")
        return success

    def reupload_archive(self, subpath: str | None = None) -> int:
        """Re-upload archived reports (all, or those under `subpath`) to the results bucket.

        Each archived folder is checked against its manifest first, so a damaged local copy
        is reported instead of being uploaded.
        """
        base = UPLOAD_ARCHIVE_DIR / subpath if subpath else UPLOAD_ARCHIVE_DIR
        if not base.exists():
            print(f"Nothing to re-upload: {base} does not exist.")
            return 1
        folders = sorted({m.parent for m in base.rglob("manifest.json")})
        if not folders:
            print(f"No archived uploads found under {base}.")
            return 1
        failures = 0
        for folder in folders:
            rel = folder.relative_to(UPLOAD_ARCHIVE_DIR)
            try:
                manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            except Exception as e:
                print(f"SKIP {rel.as_posix()}: unreadable manifest ({e})")
                failures += 1
                continue
            files, damaged = [], []
            for name, sha in (manifest.get("files") or {}).items():
                f = folder / name
                if not f.exists() or self._sha256_of_file(f) != sha:
                    damaged.append(name)
                files.append(f)
            if damaged:
                print(f"SKIP {rel.as_posix()}: local copy missing or changed: {', '.join(damaged)}")
                failures += 1
                continue
            dest = f"{RCLONE_CONFIG_NAME}:{RESULTS_BUCKET}/{rel.as_posix()}"
            if self.dry_run:
                print(f"[DRY-RUN] Would re-upload {len(files)} file(s) to {dest}")
                continue
            ok = self._rclone_upload_files(files, dest, always=True)
            self._record_upload_result(folder, ok)
            print(f"{'OK  ' if ok else 'FAIL'} {rel.as_posix()}")
            if not ok:
                failures += 1
        print(f"Re-upload finished: {len(folders) - failures} of {len(folders)} folder(s) uploaded.")
        return 0 if failures == 0 else 1

    def execute_test_run(
        self,
        mode: str,
        selected_tools: list[str],
        selected_tests: list[str],
        tests_map: dict[str, str],
        warmup: int,
        runs: int,
        mtime_comparison: bool = False,
        run_reports_dir: Path | None = None,
    ) -> bool:
        """Shared execution engine for benchmarks and correctness tests."""
        if not self.dry_run and run_reports_dir is None:
            timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            run_reports_dir = REPORTS_DIR / timestamp
            run_reports_dir.mkdir(parents=True, exist_ok=True)

        if mode == "correctness":
            if not selected_tests:
                print("No dataset selected for correctness test.")
                return False
            dataset_key = selected_tests[0]
            source_path = tests_map.get(dataset_key)
            if not source_path:
                print(f"Invalid dataset selection '{dataset_key}'.")
                return False
            tool = selected_tools[0] if selected_tools else None
            if not tool:
                print("No tool selected for correctness test.")
                return False

            _bucket = self.get_bucket_name()
            download_dir = self.download_base_dir / _bucket

            if self.dry_run:
                print(f"[DRY-RUN] Purging bucket '{_bucket}'...")
                print(f"[DRY-RUN] Uploading '{dataset_key}' ('{source_path}') with {tool} to bucket '{_bucket}'...")
                print(f"[DRY-RUN] Downloading from bucket '{_bucket}' with {tool} into '{download_dir}'...")
                print(f"[DRY-RUN] Comparing source '{source_path}' with '{download_dir}' (mtime: {mtime_comparison})...")
                print("\n[DRY-RUN] Correctness test simulation completed successfully.")
                repro_cmd = self.generate_reproduction_command(
                    mode="correctness",
                    tools=selected_tools,
                    tests=selected_tests,
                    warmup=0,
                    runs=0,
                    staging_dir=None,
                    rust_param_sets=[],
                    include_default_rust=True,
                    snowcopy_param_sets=[],
                    include_default_snowcopy=True,
                    mtime_comparison=mtime_comparison,
                    dry_run=True,
                )
                print(f"\nReproduction Command:\n\n```bash\n{repro_cmd}\n```\n")
                return True

            self.purge_bucket()
            print(f"Uploading '{dataset_key}' with {tool} to bucket {_bucket}...")
            try:
                import time
                _up_start = time.perf_counter()
            except Exception:
                _up_start = None
            if not self.exec_single_upload(tool, source_path, _bucket):
                print("Upload failed; aborting correctness test.")
                return False
            if _up_start is not None:
                try:
                    import time
                    _up_elapsed = time.perf_counter() - _up_start
                    print(f"Upload completed in {_up_elapsed:.3f} seconds.")
                except Exception:
                    pass

            try:
                print("Upload completed. Waiting 2 seconds before starting download to ensure consistency...")
                import time
                time.sleep(2)
            except Exception:
                pass

            try:
                if download_dir.exists():
                    shutil.rmtree(download_dir)
                download_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                print(f"Failed to prepare download dir '{download_dir}': {e}")
                return False

            print(f"Downloading from bucket {_bucket} with {tool} into '{download_dir}'...")
            try:
                import time
                _dl_start = time.perf_counter()
            except Exception:
                _dl_start = None
            if not self.exec_single_download(tool, _bucket, str(download_dir)):
                print("Download failed; aborting correctness test.")
                return False
            if _dl_start is not None:
                try:
                    import time
                    _dl_elapsed = time.perf_counter() - _dl_start
                    print(f"Download completed in {_dl_elapsed:.3f} seconds.")
                except Exception:
                    pass

            src_path = Path(source_path)
            if src_path.is_file():
                dst_file = download_dir / src_path.name
                try:
                    print(
                        f"Comparing single file for correctness...\n"
                        f"  Source:     {src_path.resolve()}\n"
                        f"  Downloaded: {dst_file.resolve()}"
                    )
                except Exception:
                    print(
                        "Comparing single file for correctness...\n"
                        f"  Source:     {src_path}\n"
                        f"  Downloaded: {dst_file}"
                    )
                ok, report = self.compare_files(src_path, dst_file, mtime_comparison)
            else:
                src_compare_dir = src_path
                try:
                    print(
                        f"Comparing directories for correctness...\n"
                        f"  Source:     {src_compare_dir.resolve()}\n"
                        f"  Downloaded: {download_dir.resolve()}"
                    )
                except Exception:
                    print(
                        "Comparing directories for correctness...\n"
                        f"  Source:     {src_compare_dir}\n"
                        f"  Downloaded: {download_dir}"
                    )
                ok, report = self.compare_directories(src_compare_dir, download_dir)

            if ok:
                if mtime_comparison:
                    print("Correctness OK: Downloaded content matches the source exactly (structure, file contents and modified time).")
                else:
                    print("Correctness OK: Downloaded content matches the source exactly (structure and file contents).")
            else:
                print("Correctness FAILED: Differences detected.")
                print(report)

            self.write_summary_report(
                run_reports_dir,
                mode="correctness",
                tools=selected_tools,
                tests=selected_tests,
                warmup=0,
                runs=0,
                staging_dir=None,
                rust_param_sets=[],
                include_default_rust=True,
                snowcopy_param_sets=[],
                include_default_snowcopy=True,
                mtime_comparison=mtime_comparison,
                correctness_report=(ok, report),
            )
            print(f"\nCorrectness test completed. Report written to {run_reports_dir.absolute()}")
            return ok

        else:
            all_successful = True
            # Recorded in the metadata; snowgraph only publishes runs with released snowcopy builds
            self._check_snowcopy_releases(selected_tools)
            for test_name in selected_tests:
                source_path = tests_map[test_name]
                # Track per-dataset start time for metadata
                _ds_start = datetime.datetime.now()
                if mode == "upload":
                    self.purge_bucket()
                if mode == "download":
                    if isinstance(test_name, str) and test_name.startswith("download_"):
                        per_test_bucket = test_name[len("download_") :]
                    else:
                        per_test_bucket = self.selected_download_bucket
                else:
                    per_test_bucket = self.get_bucket_name()

                ok = self.run_benchmark(
                    test_name,
                    source_path,
                    selected_tools,
                    warmup,
                    runs,
                    run_reports_dir,
                    mode,
                    bucket=per_test_bucket,
                )
                if not ok:
                    all_successful = False
                # Every dataset run is recorded and uploaded, failed ones included.
                # The metadata `status` marks failures; snowgraph never publishes them.
                try:
                    _ds_end = datetime.datetime.now()
                    if self._last_report_dir is None:
                        self._last_report_dir = run_reports_dir
                    if self._last_commands is None:
                        self._last_commands = []
                    self._write_dataset_metadata(
                        report_dir=self._last_report_dir,
                        test_name=test_name,
                        mode=mode,
                        bucket=per_test_bucket or "",
                        tools=selected_tools,
                        commands=self._last_commands,
                        start_time=_ds_start,
                        end_time=_ds_end,
                        status="completed" if ok else "failed",
                        failure_reason=None if ok else (self._last_failure_reason or "unknown failure"),
                    )
                    if not ok:
                        print(f"Uploading {test_name} marked as FAILED ({self._last_failure_reason}).")
                    machine = self._get_machine_id()
                    run_ts = run_reports_dir.name if run_reports_dir else datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                    self._upload_completed_dataset_reports(
                        report_dir=self._last_report_dir,
                        test_name=test_name,
                        machine=machine,
                        run_timestamp=run_ts,
                    )
                except Exception as e:
                    print(f"Warning: post-dataset upload failed for {test_name}: {e}")

            if self.dry_run:
                repro_cmd = self.generate_reproduction_command(
                    mode=mode,
                    tools=selected_tools,
                    tests=selected_tests,
                    warmup=warmup,
                    runs=runs,
                    staging_dir=self.upload_staging_dir,
                    rust_param_sets=self.snowplow_rust_param_sets,
                    include_default_rust=self.include_default_snowplow_rust,
                    snowcopy_param_sets=getattr(self, "snowcopy_param_sets", []),
                    include_default_snowcopy=getattr(self, "include_default_snowcopy", True),
                    mtime_comparison=False,
                    dry_run=True,
                )
                print("\n[DRY-RUN] Benchmark simulation completed successfully.")
                print(f"\nReproduction Command:\n\n```bash\n{repro_cmd}\n```\n")
                return True

            self.write_summary_report(
                run_reports_dir,
                mode=mode,
                tools=selected_tools,
                tests=selected_tests,
                warmup=warmup,
                runs=runs,
                staging_dir=self.upload_staging_dir,
                rust_param_sets=self.snowplow_rust_param_sets,
                include_default_rust=self.include_default_snowplow_rust,
                snowcopy_param_sets=getattr(self, "snowcopy_param_sets", []),
                include_default_snowcopy=getattr(self, "include_default_snowcopy", True),
                mtime_comparison=False,
            )

            if all_successful:
                print(f"\nBenchmarks completed. Reports are available in {run_reports_dir.absolute()}")
            else:
                print(f"\nBenchmarks finished with errors. Some reports might be missing in {run_reports_dir.absolute()}")
            return all_successful

    def run_interactive(self, parsed_args: argparse.Namespace) -> int:
        """Run the interactive questionnaire workflow, prompting only for missing parameters."""
        if getattr(parsed_args, "dry_run", False):
            self.dry_run = True

        if parsed_args.config_file:
            self.config_file = Path(parsed_args.config_file)
        if not self.load_config():
            # Apply S3 CLI overrides before prompting or validating
            if parsed_args.s3_access_key:
                self.config['s3_access_key'] = parsed_args.s3_access_key
            if parsed_args.s3_secret_key:
                self.config['s3_secret_key'] = parsed_args.s3_secret_key
            if parsed_args.s3_url:
                self.config['s3_url'] = parsed_args.s3_url
            if parsed_args.s3_region:
                self.config['s3_region'] = parsed_args.s3_region
            if parsed_args.bucket_suffix:
                self.config['bucket_suffix'] = parsed_args.bucket_suffix.strip().lower()

            if not (self.config.get('s3_access_key') and self.config.get('s3_secret_key') and self.config.get('s3_url')):
                if not self.dry_run:
                    self.prompt_config()
                else:
                    self.config.setdefault('s3_access_key', 'dryrun_access_key')
                    self.config.setdefault('s3_secret_key', 'dryrun_secret_key')
                    self.config.setdefault('s3_url', 'https://s3.example.com')
                    self.config.setdefault('s3_region', 'us-east-1')
                    self.config.setdefault('bucket_suffix', 'dryrun')
        else:
            if parsed_args.s3_access_key:
                self.config['s3_access_key'] = parsed_args.s3_access_key
            if parsed_args.s3_secret_key:
                self.config['s3_secret_key'] = parsed_args.s3_secret_key
            if parsed_args.s3_url:
                self.config['s3_url'] = parsed_args.s3_url
            if parsed_args.s3_region:
                self.config['s3_region'] = parsed_args.s3_region
            if parsed_args.bucket_suffix:
                self.config['bucket_suffix'] = parsed_args.bucket_suffix.strip().lower()

        if self.dry_run and not self.config.get('bucket_suffix'):
            self.config['bucket_suffix'] = 'dryrun'
        else:
            self.ensure_bucket_suffix()

        self.setup_tools()
        # Ensure we have the latest Snowcopy downloaded for this platform (version-suffixed)
        try:
            self.ensure_latest_snowcopy_downloaded(auto=True)
        except Exception as e:
            print(f"Note: failed to ensure latest Snowcopy: {e}")
        self.check_snowplow_tools(prompt_user=False)
        self.configure_tools()
        # Generate any pre-configured / selected datasets if defined
        if self.config.get("datasets_selected") and not self.dry_run:
            try:
                self.ensure_selected_datasets(specific_datasets=self.config.get("datasets_selected"), allow_prompt=False)
            except Exception as e:
                print(f"Warning: Failed to ensure configured datasets: {e}")

        # Mode selection
        if parsed_args.mode:
            self.operation_mode = parsed_args.mode.lower()
        else:
            self.operation_mode = questionary.select(
                "What do you want to do?",
                choices=["Upload", "Download", "Correctness", "Fetch Snowcopy versions"],
                default="Upload",
            ).ask().lower()

        # Handle dedicated Snowcopy versions fetch mode
        if self.operation_mode == "fetch snowcopy versions":
            try:
                self.prompt_fetch_snowcopy_versions()
            except Exception as e:
                print(f"Failed to fetch/download Snowcopy versions: {e}")
            return 0

        tests_map = {}
        if self.operation_mode == "download":
            if parsed_args.buckets:
                raw_buckets = []
                for b in parsed_args.buckets:
                    raw_buckets.extend([x.strip() for x in b.split(",") if x.strip()])
                selected_buckets = raw_buckets
            else:
                print("\nFetching buckets (this may take a few seconds)...")
                buckets = self.list_buckets()
                if not buckets:
                    if self.dry_run:
                        buckets = ["dryrun-bucket"]
                    else:
                        print("No buckets detected or unable to list buckets via rclone. Please ensure credentials are correct.")
                        return 1
                choices = []
                for b in sorted(buckets):
                    bytes_val, count_val = self.get_bucket_size(b)
                    if bytes_val is None:
                        title = f"{b} — size: unknown"
                    else:
                        size_str = self.human_readable_size(bytes_val)
                        count_str = f", {count_val} objects" if isinstance(count_val, int) else ""
                        title = f"{b} — {size_str}{count_str}"
                    try:
                        choice = questionary.Choice(title=title, value=b)
                    except Exception:
                        choice = title
                    choices.append(choice)
                answers = questionary.checkbox(
                    "Select bucket(s) to download:",
                    choices=choices,
                    validate=lambda x: True if len(x) > 0 else "You must select at least one bucket",
                ).ask()
                selected_buckets = []
                for ans in (answers or []):
                    if isinstance(ans, str) and ' — ' in ans and ans not in buckets:
                        ans = ans.split(' — ', 1)[0]
                    selected_buckets.append(ans)

            self.selected_download_bucket = selected_buckets[-1] if selected_buckets else None
            self._download_targets = {}

            if parsed_args.download_dir:
                base_dl = Path(parsed_args.download_dir).resolve()
                if not self.dry_run:
                    try:
                        base_dl.mkdir(parents=True, exist_ok=True)
                    except Exception as e:
                        print(f"Failed to create base download folder '{base_dl}': {e}")
                        return 1
                for b in selected_buckets:
                    target = base_dl / b
                    if not self.dry_run:
                        try:
                            target.mkdir(parents=True, exist_ok=True)
                        except Exception as e:
                            print(f"Failed to create download folder '{target}': {e}")
                            return 1
                    self._download_targets[b] = str(target)
                    tests_map[f"download_{b}"] = str(target)
            else:
                for b in selected_buckets:
                    default_dir = (self.download_base_dir / b).absolute()
                    if not self.dry_run:
                        try:
                            default_dir.mkdir(parents=True, exist_ok=True)
                        except Exception as e:
                            print(f"Failed to create download directory '{default_dir}': {e}")
                            return 1
                    self._download_targets[b] = str(default_dir)
                    tests_map[f"download_{b}"] = str(default_dir)

                try:
                    use_custom_dl = questionary.confirm(
                        "Use a different base folder to download to? (A subfolder per bucket will be created)",
                        default=False,
                    ).ask()
                except Exception:
                    use_custom_dl = False
                if use_custom_dl:
                    base_dl = questionary.text(
                        "Enter the base download folder path:",
                        default=str(self.download_base_dir.absolute()),
                    ).ask()
                    if base_dl:
                        base_path = Path(base_dl).absolute()
                        if not self.dry_run:
                            try:
                                base_path.mkdir(parents=True, exist_ok=True)
                            except Exception as e:
                                print(f"Failed to create base download folder '{base_path}': {e}")
                                return 1
                        for b in list(self._download_targets.keys()):
                            target = base_path / b
                            if not self.dry_run:
                                try:
                                    target.mkdir(parents=True, exist_ok=True)
                                except Exception as e:
                                    print(f"Failed to create download folder '{target}': {e}")
                                    return 1
                            self._download_targets[b] = str(target)
                            tests_map[f"download_{b}"] = str(target)

            selected_tests = list(tests_map.keys())

        # Available tools per mode
        if self.operation_mode == "download":
            available_tools = ["rclone", "s5cmd"]
            if "snowplowGo" in self.tools_paths: available_tools.append("snowplowGo")
            if "snowplowRust" in self.tools_paths: available_tools.append("snowplowRust")
            if "snowcopy" in self.tools_paths: available_tools.append("snowcopy")
        elif self.operation_mode == "upload":
            available_tools = ["rclone", "s5cmd"]
            if "snowplowGo" in self.tools_paths: available_tools.append("snowplowGo")
            if "snowplowRust" in self.tools_paths: available_tools.append("snowplowRust")
            if "snowplowJava" in self.tools_paths: available_tools.append("snowplowJava")
            if "snowcopy" in self.tools_paths: available_tools.append("snowcopy")
        else:
            available_tools = ["rclone", "s5cmd"]
            if "snowplowGo" in self.tools_paths: available_tools.append("snowplowGo")
            if "snowplowRust" in self.tools_paths: available_tools.append("snowplowRust")
            if "snowcopy" in self.tools_paths: available_tools.append("snowcopy")

        def _expand_variants(keys):
            self._register_rclone_variants()
            items = []
            for k in keys:
                if k in ("snowplowGo", "snowplowRust", "snowplowJava", "snowcopy", "rclone") and self.tools_variants.get(k):
                    for v in self.tools_variants[k]:
                        title = v.get("title") or f"{k} — {v['filename']}"
                        try:
                            items.append(questionary.Choice(title=title, value=v["value"]))
                        except Exception:
                            items.append(title)
                else:
                    title = k
                    try:
                        items.append(questionary.Choice(title=title, value=k))
                    except Exception:
                        items.append(title)
            return items

        if parsed_args.tools:
            raw_tools = []
            for t in parsed_args.tools:
                raw_tools.extend([x.strip() for x in t.split(",") if x.strip()])
            selected_tools = []
            for t in raw_tools:
                try:
                    norm = self.normalize_tool_name(t)
                except ValueError as e:
                    print(f"Error: {e}")
                    return 1
                if not norm:
                    print(f"Error: Tool '{t}' not found. Available tools: {list(self.tools_paths.keys())}")
                    return 1
                selected_tools.append(norm)
        else:
            if self.operation_mode == "correctness":
                selected_tool = questionary.select(
                    "Select a tool for the correctness test:",
                    choices=_expand_variants(available_tools),
                ).ask()
                selected_tools = [selected_tool] if selected_tool else []
            else:
                selected_tools = questionary.checkbox(
                    "Select tools to benchmark:",
                    choices=_expand_variants(available_tools),
                    validate=lambda x: True if len(x) > 0 else "You must select at least one tool"
                ).ask()

        if self.operation_mode == "correctness" and len(selected_tools) > 1:
            selected_tools = [selected_tools[0]]

        # Parameter sets for rust / snowcopy
        bases = [self.resolve_base(t) for t in (selected_tools or [])]
        if any(b == 'snowplowRust' for b in bases):
            if parsed_args.rust_params is not None or parsed_args.include_default_rust is not None:
                self.snowplow_rust_param_sets = parsed_args.rust_params or []
                self.include_default_snowplow_rust = True if parsed_args.include_default_rust is None else parsed_args.include_default_rust
            else:
                try:
                    want_params = questionary.confirm(
                        "Add one or more extra parameter sets for snowplowRust?",
                        default=False,
                    ).ask()
                    self.snowplow_rust_param_sets = []
                    self.include_default_snowplow_rust = True
                    if want_params:
                        while True:
                            p = questionary.text(
                                "Enter extra parameters for snowplowRust (exclude -b and path):",
                                default="",
                            ).ask()
                            if p and str(p).strip():
                                self.snowplow_rust_param_sets.append(str(p).strip())
                            add_more = questionary.confirm(
                                "Add another parameter set for snowplowRust?",
                                default=False,
                            ).ask()
                            if not add_more:
                                break
                        if self.snowplow_rust_param_sets:
                            self.include_default_snowplow_rust = questionary.confirm(
                                "Also include the default snowplowRust run without extra parameters?",
                                default=True,
                            ).ask()
                except Exception:
                    self.snowplow_rust_param_sets = []
                    self.include_default_snowplow_rust = True

        if any(b == 'snowcopy' for b in bases):
            if parsed_args.snowcopy_params is not None or parsed_args.include_default_snowcopy is not None:
                self.snowcopy_param_sets = parsed_args.snowcopy_params or []
                self.include_default_snowcopy = True if parsed_args.include_default_snowcopy is None else parsed_args.include_default_snowcopy
            else:
                try:
                    want_params = questionary.confirm(
                        "Add one or more extra parameter sets for snowcopy?",
                        default=False,
                    ).ask()
                    self.snowcopy_param_sets = []
                    self.include_default_snowcopy = True
                    if want_params:
                        while True:
                            p = questionary.text(
                                "Enter extra parameters for snowcopy (exclude --config and paths):",
                                default="",
                            ).ask()
                            if p and str(p).strip():
                                self.snowcopy_param_sets.append(str(p).strip())
                            add_more = questionary.confirm(
                                "Add another parameter set for snowcopy?",
                                default=False,
                            ).ask()
                            if not add_more:
                                break
                        if self.snowcopy_param_sets:
                            self.include_default_snowcopy = questionary.confirm(
                                "Also include the default snowcopy run without extra parameters?",
                                default=True,
                            ).ask()
                except Exception:
                    self.snowcopy_param_sets = []
                    self.include_default_snowcopy = True

        # Selection of tests for upload/correctness
        mtime_comparison = False
        if self.operation_mode in ("upload", "correctness"):
            all_known = self.get_available_upload_tests()
            if parsed_args.tests:
                raw_tests = []
                for t in parsed_args.tests:
                    raw_tests.extend([x.strip() for x in t.split(",") if x.strip()])
                selected_tests = []
                needed_datasets = []
                for t in raw_tests:
                    norm = self.normalize_test_name(t)
                    if not norm:
                        print(f"Error: Test '{t}' not recognized. Available tests: {list(all_known.keys())}")
                        return 1
                    selected_tests.append(norm)
                    ds = self.dataset_for_test(norm)
                    if ds and ds not in needed_datasets:
                        needed_datasets.append(ds)
                self.ensure_selected_datasets(specific_datasets=needed_datasets, allow_prompt=False)
                if self.operation_mode == "correctness" and len(selected_tests) > 1:
                    selected_tests = [selected_tests[0]]
                tests_map = {k: str(all_known[k]) for k in selected_tests if k in all_known}
            else:
                tests = {k: str(p) for k, p in all_known.items()}

                precomputed_stats = {
                    "s3_singleMedium": (1, "220 MB"),
                    "s3_testdata2": (2106, "67 GB"),
                    "s3_testdata2_x3": (6318, "200 GB"),
                    "s3_bigfile1": (1, "9.8 GB"),
                    "s3_small": (1000, "5.6 GB"),
                    "s3_tiny": (1000, "52 MB"),
                    "s3_testdata3": (50000, "2.4 GB"),
                    "s3_testdata1": (1201, "16.7 GB"),
                    "s3_testdata4": (1, "100 GB"),
                }
                upload_choices = []
                for key in sorted(tests.keys()):
                    path_str = tests[key]
                    if key in precomputed_stats:
                        file_count, size_hr = precomputed_stats[key]
                        file_word = "file" if file_count == 1 else "files"
                        title = f"{key} — {file_count} {file_word}, {size_hr}"
                    else:
                        total_bytes, file_count = self.get_local_path_stats(path_str)
                        if total_bytes is None or file_count is None:
                            title = f"{key} — stats unavailable"
                        else:
                            size_hr = self.human_readable_size(total_bytes)
                            file_word = "file" if file_count == 1 else "files"
                            title = f"{key} — {file_count} {file_word}, {size_hr}"
                    try:
                        choice = questionary.Choice(title=title, value=key)
                    except Exception:
                        choice = title
                    upload_choices.append(choice)

                if self.operation_mode == "correctness":
                    answer = questionary.select(
                        "Select a dataset to verify:",
                        choices=upload_choices,
                    ).ask()
                    if answer and isinstance(answer, str) and " — " in answer and answer not in tests:
                        answer = answer.split(" — ", 1)[0]
                    selected_tests = [answer] if answer else []
                else:
                    answer = questionary.checkbox(
                        "Select tests to run:",
                        choices=upload_choices,
                        validate=lambda x: True if len(x) > 0 else "You must select at least one test"
                    ).ask()
                    selected_tests = []
                    for item in (answer or []):
                        if isinstance(item, str) and " — " in item and item not in tests:
                            item = item.split(" — ", 1)[0]
                        selected_tests.append(item)

                needed_datasets = []
                for t in selected_tests:
                    ds = self.dataset_for_test(t)
                    if ds and ds not in needed_datasets:
                        needed_datasets.append(ds)
                self.ensure_selected_datasets(specific_datasets=needed_datasets, allow_prompt=False)

                tests_map = {k: str(all_known[k]) for k in selected_tests if k in all_known}

            if self.operation_mode == "upload":
                if parsed_args.staging_dir:
                    self.upload_staging_dir = Path(parsed_args.staging_dir).resolve()
                    if not self.dry_run:
                        try:
                            self.upload_staging_dir.mkdir(parents=True, exist_ok=True)
                        except Exception as e:
                            print(f"Error creating staging directory '{self.upload_staging_dir}': {e}")
                            return 1
                else:
                    try:
                        use_stage = questionary.confirm(
                            "Use a different folder to upload from (staging)?",
                            default=False,
                        ).ask()
                    except Exception:
                        use_stage = False
                    if use_stage:
                        try:
                            linux_shm = Path("/dev/shm")
                            if getattr(self, "os_type", platform.system()) == "Linux" and linux_shm.exists():
                                default_stage = str(linux_shm / "staging")
                            else:
                                default_stage = str((BASE_DIR / "upload_staging").absolute())
                        except Exception:
                            default_stage = str((BASE_DIR / "upload_staging").absolute())
                        stage_path_in = questionary.text(
                            "Enter the staging upload folder path (e.g., a RAM disk directory):",
                            default=default_stage,
                        ).ask()
                        if stage_path_in:
                            stage_path = Path(stage_path_in).absolute()
                            if not self.dry_run:
                                try:
                                    stage_path.mkdir(parents=True, exist_ok=True)
                                except Exception as e:
                                    print(f"Failed to create staging folder '{stage_path}': {e}")
                                    return 1
                            self.upload_staging_dir = stage_path

        if self.operation_mode == "correctness":
            if parsed_args.mtime is not None:
                mtime_comparison = bool(parsed_args.mtime)
            else:
                mtime_comparison = questionary.confirm(
                    "Also include modified time comparisons for correctness test?",
                    default=False,
                ).ask()

        # Timeout option removed; ensure no per-program timeout is configured in interactive mode
        self.max_runtime_seconds = None

        if self.operation_mode != "correctness":
            if parsed_args.warmup is not None:
                warmup = parsed_args.warmup
            else:
                warmup = int(questionary.text("Warmup runs:", default="3").ask())

            if parsed_args.runs is not None:
                runs = parsed_args.runs
            else:
                runs = int(questionary.text("Benchmark runs:", default="10").ask())
        else:
            warmup = runs = 0

        ok = self.execute_test_run(
            mode=self.operation_mode,
            selected_tools=selected_tools,
            selected_tests=selected_tests,
            tests_map=tests_map,
            warmup=warmup,
            runs=runs,
            mtime_comparison=mtime_comparison,
        )
        return 0 if ok else 1

    def run_non_interactive(self, parsed_args: argparse.Namespace) -> int:
        """Run the benchmarking suite non-interactively using CLI arguments."""
        if getattr(parsed_args, "dry_run", False):
            self.dry_run = True

        if parsed_args.config_file:
            self.config_file = Path(parsed_args.config_file)
        self.load_config()

        # Apply S3 CLI overrides
        if parsed_args.s3_access_key:
            self.config['s3_access_key'] = parsed_args.s3_access_key
        if parsed_args.s3_secret_key:
            self.config['s3_secret_key'] = parsed_args.s3_secret_key
        if parsed_args.s3_url:
            self.config['s3_url'] = parsed_args.s3_url
        if parsed_args.s3_region:
            self.config['s3_region'] = parsed_args.s3_region
        if parsed_args.bucket_suffix:
            self.config['bucket_suffix'] = parsed_args.bucket_suffix.strip().lower()

        # Validate S3 config
        if not (self.config.get('s3_access_key') and self.config.get('s3_secret_key') and self.config.get('s3_url')):
            if not self.dry_run:
                print("Error: S3 configuration missing. Please provide S3 credentials via bench_config.json or CLI options (--s3-access-key, --s3-secret-key, --s3-url).")
                return 1
            else:
                self.config.setdefault('s3_access_key', 'dryrun_access_key')
                self.config.setdefault('s3_secret_key', 'dryrun_secret_key')
                self.config.setdefault('s3_url', 'https://s3.example.com')
                self.config.setdefault('s3_region', 'us-east-1')

        if not self.config.get('bucket_suffix'):
            if self.dry_run:
                self.config['bucket_suffix'] = 'dryrun'
            else:
                import secrets
                self.config['bucket_suffix'] = secrets.token_hex(3)
                try:
                    self.save_config()
                except Exception:
                    pass

        self.setup_tools()
        try:
            # In non-interactive runs also ensure latest Snowcopy is available
            self.ensure_latest_snowcopy_downloaded(auto=True)
        except Exception as e:
            print(f"Note: failed to ensure latest Snowcopy: {e}")
        self.check_snowplow_tools(prompt_user=False)
        self.configure_tools()

        # Mode
        self.operation_mode = parsed_args.mode or ("download" if parsed_args.buckets else "upload")
        if self.operation_mode == "reupload":
            return self.reupload_archive(getattr(parsed_args, "archive_path", None))
        if self.operation_mode == "fetch":
            # Non-interactive fetch is treated as interactive selection for now
            self.prompt_fetch_snowcopy_versions()
            # Re-scan tools so new binaries become available immediately
            self.check_snowplow_tools(prompt_user=False)
            return 0

        # Tool parameters
        self.snowplow_rust_param_sets = parsed_args.rust_params or []
        self.include_default_snowplow_rust = True if parsed_args.include_default_rust is None else parsed_args.include_default_rust
        self.snowcopy_param_sets = parsed_args.snowcopy_params or []
        self.include_default_snowcopy = True if parsed_args.include_default_snowcopy is None else parsed_args.include_default_snowcopy

        # Timeout option removed; no configurable per-program timeout

        # Resolve tools
        if parsed_args.tools:
            raw_tools = []
            for t in parsed_args.tools:
                raw_tools.extend([x.strip() for x in t.split(",") if x.strip()])
            selected_tools = []
            for t in raw_tools:
                norm = self.normalize_tool_name(t)
                if not norm:
                    print(f"Error: Tool '{t}' not found. Available tools: {list(self.tools_paths.keys())}")
                    return 1
                selected_tools.append(norm)
        else:
            if self.operation_mode == "correctness":
                selected_tools = []
                for t in ["snowplowRust", "snowplowGo", "snowcopy", "rclone", "s5cmd"]:
                    norm = self.normalize_tool_name(t)
                    if norm:
                        selected_tools = [norm]
                        break
                if not selected_tools:
                    print("Error: No suitable tools found for correctness test.")
                    return 1
            else:
                order = ["rclone", "s5cmd", "snowplowGo", "snowplowRust", "snowcopy"] if self.operation_mode == "download" else ["rclone", "s5cmd", "snowplowGo", "snowplowRust", "snowplowJava", "snowcopy"]
                selected_tools = []
                for t in order:
                    norm = self.normalize_tool_name(t)
                    if norm:
                        selected_tools.append(norm)
                if not selected_tools:
                    print("Error: No available tools detected to benchmark.")
                    return 1

        if self.operation_mode == "correctness" and len(selected_tools) > 1:
            selected_tools = [selected_tools[0]]

        # Resolve tests and datasets
        tests_map = {}
        if self.operation_mode in ("upload", "correctness"):
            all_known = self.get_available_upload_tests()
            if parsed_args.tests:
                raw_tests = []
                for t in parsed_args.tests:
                    raw_tests.extend([x.strip() for x in t.split(",") if x.strip()])
                selected_tests = []
                needed_datasets = []
                for t in raw_tests:
                    norm = self.normalize_test_name(t)
                    if not norm:
                        print(f"Error: Test '{t}' not recognized. Available tests: {list(all_known.keys())}")
                        return 1
                    selected_tests.append(norm)
                    ds = self.dataset_for_test(norm)
                    if ds and ds not in needed_datasets:
                        needed_datasets.append(ds)
                self.ensure_selected_datasets(specific_datasets=needed_datasets, allow_prompt=False)
            else:
                configured_ds = self.config.get("datasets_selected")
                if self.operation_mode == "correctness":
                    needed_ds = ["testData2"]
                    selected_tests = ["s3_testdata2"]
                else:
                    needed_ds = list(configured_ds) if configured_ds else ["testData1", "testData2"]
                    selected_tests = [k for k in all_known if self.dataset_for_test(k) in needed_ds]
                    if not selected_tests:
                        selected_tests = ["s3_testdata2"]
                self.ensure_selected_datasets(specific_datasets=needed_ds, allow_prompt=False)

            if self.operation_mode == "correctness" and len(selected_tests) > 1:
                selected_tests = [selected_tests[0]]

            tests_map = {k: str(all_known[k]) for k in selected_tests if k in all_known}

            if parsed_args.staging_dir:
                self.upload_staging_dir = Path(parsed_args.staging_dir).resolve()
                if not self.dry_run:
                    try:
                        self.upload_staging_dir.mkdir(parents=True, exist_ok=True)
                    except Exception as e:
                        print(f"Error creating staging directory '{self.upload_staging_dir}': {e}")
                        return 1
            else:
                self.upload_staging_dir = None

        elif self.operation_mode == "download":
            if parsed_args.buckets:
                raw_buckets = []
                for b in parsed_args.buckets:
                    raw_buckets.extend([x.strip() for x in b.split(",") if x.strip()])
                selected_buckets = raw_buckets
            else:
                buckets = self.list_buckets()
                if not buckets:
                    if self.dry_run:
                        buckets = ["dryrun-bucket"]
                    else:
                        print("Error: No buckets detected or unable to list buckets via rclone.")
                        return 1
                selected_buckets = sorted(buckets)

            base_dl = Path(parsed_args.download_dir).resolve() if parsed_args.download_dir else self.download_base_dir
            self._download_targets = {}
            for b in selected_buckets:
                target = base_dl / b
                if not self.dry_run:
                    try:
                        target.mkdir(parents=True, exist_ok=True)
                    except Exception as e:
                        print(f"Error creating download folder '{target}': {e}")
                        return 1
                self._download_targets[b] = str(target)
                tests_map[f"download_{b}"] = str(target)
            selected_tests = list(tests_map.keys())

        if self.operation_mode == "correctness":
            warmup = runs = 0
            mtime_comparison = bool(parsed_args.mtime)
        else:
            warmup = parsed_args.warmup if parsed_args.warmup is not None else 3
            runs = parsed_args.runs if parsed_args.runs is not None else 10
            mtime_comparison = False

        ok = self.execute_test_run(
            mode=self.operation_mode,
            selected_tools=selected_tools,
            selected_tests=selected_tests,
            tests_map=tests_map,
            warmup=warmup,
            runs=runs,
            mtime_comparison=mtime_comparison,
        )
        return 0 if ok else 1

    def run(self, argv: list[str] | None = None) -> int:
        """Entry point for the benchmarking application."""
        if argv is None:
            argv = sys.argv[1:]

        parser = build_parser()
        try:
            parsed_args = parser.parse_args(argv)
        except SystemExit as e:
            return int(e.code) if isinstance(e.code, int) else 0

        if getattr(parsed_args, "dry_run", False):
            self.dry_run = True

        try:
            if is_non_interactive(parsed_args):
                return self.run_non_interactive(parsed_args)
            else:
                return self.run_interactive(parsed_args)
        except KeyboardInterrupt:
            print("\nCancelled by user\n")
            return 1

    # -------------------- Tool resolution helpers --------------------
    def resolve_base(self, tool_value: str) -> str:
        """Return the logical base tool for a selected value.

        If the value corresponds to a specific SnowPlow or rclone variant, map to its base (e.g., 'snowplowGo', 'rclone').
        Otherwise, return the value itself (e.g., 'rclone', 's5cmd').
        """
        if tool_value in self.tool_value_to_base:
            return self.tool_value_to_base[tool_value]
        if "rclone" in tool_value.lower():
            return "rclone"
        return tool_value

    def resolve_path(self, tool_value: str) -> str | None:
        """Return the absolute path to the executable/JAR for the selected tool value.

        For SnowPlow variants and rclone, use the mapped path. For non-variants, fall back to tools_paths.
        """
        if tool_value in self.tool_value_to_path:
            return self.tool_value_to_path[tool_value]
        base = self.resolve_base(tool_value)
        if base in self.tools_paths:
            return self.tools_paths[base]
        return self.tools_paths.get(tool_value)

    def run_benchmark(self, test_name, source, tools, warmup, runs, report_dir, mode, bucket=None):
        if not self.dry_run:
            print(f"\n--- Running Benchmark: {test_name} ---")
        # Reset per-test context so a failure never reuses the previous test's details
        self._last_failure_reason = None
        self._last_commands = []
        self._last_test_name = test_name
        self._last_report_dir = report_dir

        commands = []
        # Commands should be strings for hyperfine
        for tool in tools:
            base = getattr(self, 'resolve_base', lambda x: x)(tool)
            # Resolve binary/jar path for SnowPlow tools; for others keep tools_paths
            resolved_path = getattr(self, 'resolve_path', lambda x: self.tools_paths.get(x))(tool)
            if mode == "upload":
                # If a staging directory is configured, we will upload from there
                effective_source = str(self.upload_staging_dir) if self.upload_staging_dir else source
                if base == "snowplowGo":
                    raw = f'"{resolved_path}" -u -b {bucket} "{effective_source}"'
                    commands.append(self.wrap_command_with_cwd(raw, Path(resolved_path).parent))
                elif base == "snowplowRust":
                    # Build one or more commands: default and/or custom parameterized variants
                    param_sets = getattr(self, 'snowplow_rust_param_sets', []) or []
                    include_default = getattr(self, 'include_default_snowplow_rust', True)
                    if not param_sets or include_default:
                        raw = f'"{resolved_path}" -b {bucket} "{effective_source}"'
                        commands.append(self.wrap_command_with_cwd(raw, Path(resolved_path).parent))
                    for extra in param_sets:
                        raw = f'"{resolved_path}" -b {bucket} {extra} "{effective_source}"'
                        commands.append(self.wrap_command_with_cwd(raw, Path(resolved_path).parent))
                elif base == "snowplowJava":
                    java_path = self.tools_paths.get("java")
                    jar_path = resolved_path
                    if java_path and jar_path:
                        raw = f'"{java_path}" -jar "{jar_path}" -b {bucket} "{effective_source}"'
                        commands.append(self.wrap_command_with_cwd(raw, Path(jar_path).parent))
                    else:
                        print(f"Warning: Cannot run {tool} benchmark. java or JAR missing.")
                elif base == "s5cmd":
                    # Use s5cmd itself to create the bucket as part of the benchmark timing
                    s5_bin = self.tools_paths['s5cmd']
                    # Using ';' for cross-platform compatibility (sh/PowerShell)
                    if self.os_type == "Windows":
                        raw = f'& "{s5_bin}" mb s3://{bucket} ; & "{s5_bin}" cp --concurrency 50 "{effective_source}" s3://{bucket}'
                    else:
                        raw = f'"{s5_bin}" mb s3://{bucket} ; "{s5_bin}" cp --concurrency 50 "{effective_source}" s3://{bucket}'
                    commands.append(raw)
                elif base == "rclone":
                    # Always use concurrency-optimized parameters
                    raw = f'"{resolved_path}" --config "{self.rclone_config_path}" copy --transfers 50 --s3-upload-concurrency 50 --s3-disable-checksum --s3-disable-http2 --multi-thread-streams 50 "{effective_source}" {RCLONE_CONFIG_NAME}:{bucket}'
                    if self.os_type == "Windows":
                        raw = "& " + raw
                    commands.append(raw)
                elif base == "snowcopy":
                    # Build one or more commands: default and/or custom parameterized variants
                    config_path = SNOWCOPY_DIR / "config.json"
                    param_sets = getattr(self, 'snowcopy_param_sets', []) or []
                    include_default = getattr(self, 'include_default_snowcopy', True)
                    if not param_sets or include_default:
                        raw = f'"{resolved_path}" --config "{config_path}" cp "{effective_source}" lumio:{bucket}'
                        if self.os_type == "Windows":
                            raw = "& " + raw
                        commands.append(raw)
                    for extra in param_sets:
                        raw = f'"{resolved_path}" --config "{config_path}" cp {extra} "{effective_source}" lumio:{bucket}'
                        if self.os_type == "Windows":
                            raw = "& " + raw
                        commands.append(raw)
            else:  # download
                if base == "snowplowGo":
                    raw = f'"{resolved_path}" -d -b {bucket} "{source}"'
                    commands.append(self.wrap_command_with_cwd(raw, Path(resolved_path).parent))
                elif base == "snowplowRust":
                    param_sets = getattr(self, 'snowplow_rust_param_sets', []) or []
                    include_default = getattr(self, 'include_default_snowplow_rust', True)
                    if not param_sets or include_default:
                        raw = f'"{resolved_path}" -d -b {bucket} "{source}"'
                        commands.append(self.wrap_command_with_cwd(raw, Path(resolved_path).parent))
                    for extra in param_sets:
                        raw = f'"{resolved_path}" -d -b {bucket} {extra} "{source}"'
                        commands.append(self.wrap_command_with_cwd(raw, Path(resolved_path).parent))
                elif base == "s5cmd":
                    s5_bin = self.tools_paths['s5cmd']
                    # Use cp with wildcard to copy all objects from the bucket into the local folder
                    # Example: s5cmd cp s3://testdata2-x3/* testData2_x3
                    raw = f'"{s5_bin}" cp --concurrency 50 s3://{bucket}/* "{source}"'
                    if self.os_type == "Windows":
                        raw = "& " + raw
                    commands.append(raw)
                elif base == "rclone":
                    # Always use concurrency-optimized parameters
                    raw = f'"{resolved_path}" --config "{self.rclone_config_path}" copy {RCLONE_CONFIG_NAME}:{bucket} "{source}" --transfers 50 --s3-disable-http2 --multi-thread-streams 50'
                    if self.os_type == "Windows":
                        raw = "& " + raw
                    commands.append(raw)
                elif base == "snowcopy":
                    config_path = SNOWCOPY_DIR / "config.json"
                    raw = f'"{resolved_path}" --config "{config_path}" cp lumio:{bucket} "{source}"'
                    if self.os_type == "Windows":
                        raw = "& " + raw
                    commands.append(raw)
                elif base in ("snowplowJava",):
                    print(f"Info: {tool} does not support download mode; skipping for download.")

        # Hyperfine command
        report_md = (report_dir / f"{test_name}.md") if report_dir else Path(f"{test_name}.md")
        report_json = (report_dir / f"{test_name}.json") if report_dir else Path(f"{test_name}.json")
        
        # Configure prepare/cleanup per mode
        if mode == "upload":
            if self.upload_staging_dir is not None:
                # Stage once per test-selection (not per run). Do this immediately before hyperfine.
                one_time_stage_cmd = self.build_prepare_upload_cmd(source, str(self.upload_staging_dir), "")
                if not self.dry_run:
                    if self.os_type == "Windows":
                        # Run via powershell to support the '&' operator and quoted paths
                        stage_result = subprocess.run(['powershell', '-NoProfile', '-Command', one_time_stage_cmd], env=self.env)
                    else:
                        stage_result = subprocess.run(one_time_stage_cmd, shell=True, env=self.env)
                    if stage_result.returncode != 0:
                        print("Error: one-time staging failed; aborting this test.")
                        self._last_commands = commands[:]
                        self._last_failure_reason = f"staging failed (exit code {stage_result.returncode})"
                        return False
                # No per-run prepare for upload mode; keep cleanup after the whole benchmark
                prepare_cmd = None
                cleanup_cmd = self.build_cleanup_dir_cmd(str(self.upload_staging_dir))
            else:
                # Legacy behavior: just purge bucket before and after each run
                prepare_cmd = self.build_purge_cmd()
                cleanup_cmd = prepare_cmd
        else:
            # For download: delete the destination folder before each run and clean after complete
            prepare_cmd = self.build_prepare_download_dir_cmd(source)
            cleanup_cmd = self.build_cleanup_dir_cmd(source)

        hyperfine_cmd = [
            self.tools_paths.get('hyperfine', 'hyperfine'),
            "--warmup", str(warmup),
            "--runs", str(runs),
            "--export-markdown", str(report_md),
            "--export-json", str(report_json),
        ]
        if self.os_type == "Windows":
            # Explicitly use PowerShell on Windows to support the '&' operator and quoted paths
            # that we use in our command strings.
            hyperfine_cmd.extend(["--shell", "powershell"])

        if prepare_cmd:
            hyperfine_cmd.extend(["--prepare", prepare_cmd])
        if cleanup_cmd:
            hyperfine_cmd.extend(["--cleanup", cleanup_cmd])
        # Apply Linux timeout wrapper if requested, ensuring it is placed after any leading 'cd ... &&'
        final_commands = [self._apply_linux_timeout_to_command(c) for c in commands]

        hyperfine_cmd += final_commands

        if self.dry_run:
            print(f"\n--- [DRY-RUN] Simulating Benchmark: {test_name} ---")
            print(f"[DRY-RUN] Target bucket: {bucket}")
            if mode == "upload" and self.upload_staging_dir is not None:
                print(f"[DRY-RUN] Staging command: {one_time_stage_cmd}")
            if prepare_cmd:
                print(f"[DRY-RUN] Prepare command: {prepare_cmd}")
            for c in final_commands:
                print(f"[DRY-RUN] Benchmark command: {c}")
            if cleanup_cmd:
                print(f"[DRY-RUN] Cleanup command: {cleanup_cmd}")
            print(f"[DRY-RUN] Hyperfine execution: {' '.join(hyperfine_cmd)}")
            return True

        # Store last commands context for later metadata/report upload
        try:
            self._last_commands = final_commands[:]
            self._last_test_name = test_name
            self._last_report_dir = report_dir
        except Exception:
            pass

        try:
            result = subprocess.run(hyperfine_cmd, env=self.env)
            if result.returncode != 0:
                # When any benchmarked command exits non-zero, hyperfine will exit non-zero as well.
                # Treat this as an invalid test run and surface a clear message.
                print("Hyperfine reported a failure (non-zero exit). At least one tool command exited with an error. This run will not be counted.")
                print(f"See JSON/Markdown output (if any) for details: {report_json} / {report_md}")
                self._last_failure_reason = f"hyperfine exited with code {result.returncode} (a tool command failed)"
                return False
            return True
        except Exception as e:
            print(f"Error running hyperfine: {e}")
            self._last_failure_reason = f"could not run hyperfine: {e}"
            return False

    def build_prepare_download_dir_cmd(self, local_dir: str) -> str:
        """Build a shell command that deletes and recreates the download directory.

        Implemented via this script for cross-platform behavior and idempotency.
        """
        python_exe = sys.executable
        script_path = str(Path(__file__).absolute())
        # Quote path arguments
        cmd = f'"{python_exe}" "{script_path}" --prepare-download-dir "{local_dir}"'
        if self.os_type == "Windows":
            cmd = "& " + cmd
        return cmd

    def build_cleanup_dir_cmd(self, local_dir: str) -> str:
        """Build a shell command that empties a directory after the test completes."""
        python_exe = sys.executable
        script_path = str(Path(__file__).absolute())
        cmd = f'"{python_exe}" "{script_path}" --cleanup-dir "{local_dir}"'
        if self.os_type == "Windows":
            cmd = "& " + cmd
        return cmd

    def build_prepare_upload_cmd(self, src_path: str, staging_dir: str, bucket: str | None) -> str:
        """Build a shell command that purges the bucket and stages the upload data.

        Staging means: empty the staging folder and copy contents of src_path into it.
        """
        python_exe = sys.executable
        script_path = str(Path(__file__).absolute())
        bucket_arg = bucket if bucket is not None else ""
        cmd = f'"{python_exe}" "{script_path}" --prepare-upload "{src_path}" "{staging_dir}" "{bucket_arg}"'
        if self.os_type == "Windows":
            cmd = "& " + cmd
        return cmd

    # -------------------- Correctness helpers --------------------
    def exec_single_upload(self, tool: str, source: str, bucket: str) -> bool:
        try:
            base = self.resolve_base(tool)
            resolved_path = self.resolve_path(tool)
            if base == "snowplowGo":
                raw = f'"{resolved_path}" -u -b {bucket} "{source}"'
                cmd = self.wrap_command_with_cwd(raw, Path(resolved_path).parent)
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base == "snowplowRust":
                raw = f'"{resolved_path}" -b {bucket} "{source}"'
                cmd = self.wrap_command_with_cwd(raw, Path(resolved_path).parent)
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base == "snowplowJava":
                java_path = self.tools_paths.get("java")
                jar_path = resolved_path
                if java_path and jar_path:
                    raw = f'"{java_path}" -jar "{jar_path}" -b {bucket} "{source}"'
                    cmd = self.wrap_command_with_cwd(raw, Path(jar_path).parent)
                    result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                    return result.returncode == 0
                return False
            elif base == "s5cmd":
                s5_bin = self.tools_paths['s5cmd']
                # Create bucket and upload
                if self.os_type == "Windows":
                    # Use '&&' for cmd.exe; ';' is not a command separator in CMD.
                    cmd = f'"{s5_bin}" mb s3://{bucket} && "{s5_bin}" cp "{source}" s3://{bucket}'
                else:
                    cmd = f'"{s5_bin}" mb s3://{bucket} ; "{s5_bin}" cp "{source}" s3://{bucket}'
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base == "rclone":
                # Always use concurrency-optimized parameters
                cmd = f'"{resolved_path}" --config "{self.rclone_config_path}" copy --transfers 50 --s3-upload-concurrency 50 --s3-disable-checksum --s3-disable-http2 --multi-thread-streams 50 "{source}" {RCLONE_CONFIG_NAME}:{bucket}'
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base == "snowcopy":
                config_path = SNOWCOPY_DIR / "config.json"
                cmd = f'"{resolved_path}" --config "{config_path}" cp "{source}" lumio:{bucket}'
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
        except Exception as e:
            print(f"Error during upload with {tool}: {e}")
        return False

    def exec_single_download(self, tool: str, bucket: str, dest_dir: str) -> bool:
        try:
            base = self.resolve_base(tool)
            resolved_path = self.resolve_path(tool)
            if base == "snowplowGo":
                raw = f'"{resolved_path}" -d -b {bucket} "{dest_dir}"'
                cmd = self.wrap_command_with_cwd(raw, Path(resolved_path).parent)
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base == "snowplowRust":
                raw = f'"{resolved_path}" -d -b {bucket} "{dest_dir}"'
                cmd = self.wrap_command_with_cwd(raw, Path(resolved_path).parent)
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base == "s5cmd":
                s5_bin = self.tools_paths['s5cmd']
                cmd = f'"{s5_bin}" cp s3://{bucket}/* "{dest_dir}"'
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base == "rclone":
                # Always use concurrency-optimized parameters
                cmd = f'"{resolved_path}" --config "{self.rclone_config_path}" copy {RCLONE_CONFIG_NAME}:{bucket} "{dest_dir}" --transfers 50 --s3-disable-http2 --multi-thread-streams 50'
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base == "snowcopy":
                config_path = SNOWCOPY_DIR / "config.json"
                cmd = f'"{resolved_path}" --config "{config_path}" cp lumio:{bucket} "{dest_dir}"'
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base in ("snowplowJava",):
                print(f"Info: {tool} does not support download mode.")
                return False
        except Exception as e:
            print(f"Error during download with {tool}: {e}")
        return False

    def compare_directories(self, src_dir: Path, dst_dir: Path):
        """Compare two folders recursively.

        Returns (ok: bool, report: str). The comparison validates that:
        - The set of relative file paths is identical
        - For every file, size and SHA-256 hash match
        - The set of directories is identical
        """
        src_dir = Path(src_dir)
        dst_dir = Path(dst_dir)
        # Measure total comparison time
        try:
            import time
            _cmp_start = time.perf_counter()
        except Exception:
            _cmp_start = None
        def list_all(base: Path):
            files = {}
            dirs = set()
            for root, dirnames, filenames in os.walk(base):
                root_p = Path(root)
                for d in dirnames:
                    rel = (root_p / d).relative_to(base).as_posix()
                    dirs.add(rel)
                for f in filenames:
                    fp = root_p / f
                    rel = fp.relative_to(base).as_posix()
                    try:
                        size = fp.stat().st_size
                    except Exception:
                        size = None
                    files[rel] = (fp, size)
            return files, dirs

        src_files, src_dirs = list_all(src_dir)
        dst_files, dst_dirs = list_all(dst_dir)

        report_lines = []
        ok = True

        # Directory set compare
        only_src_dirs = sorted(src_dirs - dst_dirs)
        only_dst_dirs = sorted(dst_dirs - src_dirs)
        if only_src_dirs:
            ok = False
            report_lines.append("Directories only in source:")
            report_lines.extend([f"  {d}" for d in only_src_dirs])
        if only_dst_dirs:
            ok = False
            report_lines.append("Directories only in downloaded:")
            report_lines.extend([f"  {d}" for d in only_dst_dirs])

        # File set compare
        src_set = set(src_files.keys())
        dst_set = set(dst_files.keys())
        only_src = sorted(src_set - dst_set)
        only_dst = sorted(dst_set - src_set)
        if only_src:
            ok = False
            report_lines.append("Files only in source:")
            report_lines.extend([f"  {p}" for p in only_src])
        if only_dst:
            ok = False
            report_lines.append("Files only in downloaded:")
            report_lines.extend([f"  {p}" for p in only_dst])

        # For common files, compare size and hash
        common = sorted(src_set & dst_set)
        # First, quickly record any size mismatches and build worklist for hashing
        to_hash = []  # list of tuples (rel, src_fp, dst_fp)
        for rel in common:
            src_fp, src_size = src_files[rel]
            dst_fp, dst_size = dst_files[rel]
            if src_size != dst_size:
                ok = False
                report_lines.append(f"Size mismatch: {rel} (src={src_size}, dst={dst_size})")
            else:
                to_hash.append((rel, src_fp, dst_fp))

        # Hash the remaining files, potentially in parallel to speed up comparisons on large trees
        if to_hash:
            try:
                from concurrent.futures import ThreadPoolExecutor, as_completed
                # Allow override via environment variable; choose a conservative default
                # Default: up to 2x CPU cores, capped at 32, minimum 4
                import math
                cpu = os.cpu_count() or 4
                default_workers = max(4, min(32, cpu * 2))
                max_workers_env = os.environ.get("SNOWBENCH_HASH_WORKERS")
                max_workers = int(max_workers_env) if max_workers_env and max_workers_env.isdigit() else default_workers

                def worker(item):
                    rel, lhs, rhs = item
                    try:
                        h1 = self._sha256_of_file(lhs)
                        h2 = self._sha256_of_file(rhs)
                        if h1 != h2:
                            return (False, f"Hash mismatch: {rel}")
                        return (True, None)
                    except Exception as e:
                        return (False, f"Error hashing {rel}: {e}")

                # If very small workload, avoid thread pool overhead
                if len(to_hash) <= 2:
                    for item in to_hash:
                        ok_item, msg = worker(item)
                        if not ok_item:
                            ok = False
                            report_lines.append(msg)
                else:
                    with ThreadPoolExecutor(max_workers=max_workers) as ex:
                        futures = [ex.submit(worker, item) for item in to_hash]
                        for fut in as_completed(futures):
                            ok_item, msg = fut.result()
                            if not ok_item and msg:
                                ok = False
                                report_lines.append(msg)
            except Exception as e:
                # Fallback to sequential hashing on any unexpected executor error
                for rel, src_fp, dst_fp in to_hash:
                    try:
                        if self._sha256_of_file(src_fp) != self._sha256_of_file(dst_fp):
                            ok = False
                            report_lines.append(f"Hash mismatch: {rel}")
                    except Exception as ee:
                        ok = False
                        report_lines.append(f"Error hashing {rel}: {ee}")

        # Print elapsed time if timer was started
        if _cmp_start is not None:
            try:
                import time
                _elapsed = time.perf_counter() - _cmp_start
                # Keep it concise and always shown during correctness checks
                print(f"Directory comparison completed in {_elapsed:.3f} seconds.")
            except Exception:
                pass

        return ok, "\n".join(report_lines) if report_lines else ""

    def compare_files(self, src_file: Path, dst_file: Path, mtime_comparison: bool):
        """Compare two files by size and SHA-256 hash.

        Returns (ok: bool, report: str). Prints elapsed time similarly to directory compare.
        """
        src_file = Path(src_file)
        dst_file = Path(dst_file)
        # Measure total comparison time
        try:
            import time
            _cmp_start = time.perf_counter()
        except Exception:
            _cmp_start = None

        # Existence checks
        if not src_file.exists():
            return False, f"Source file not found: {src_file}"
        if not dst_file.exists():
            return False, f"Downloaded file not found: {dst_file}"

        ok = True
        report_lines = []

        # Size compare
        try:
            s1 = src_file.stat().st_size
        except Exception:
            s1 = None
        try:
            s2 = dst_file.stat().st_size
        except Exception:
            s2 = None
        if s1 != s2:
            ok = False
            report_lines.append(f"Size mismatch: {src_file.name} (src={s1}, dst={s2})")

        # Hash compare (only if sizes matched)
        if ok:
            try:
                if self._sha256_of_file(src_file) != self._sha256_of_file(dst_file):
                    ok = False
                    report_lines.append(f"Hash mismatch: {src_file.name}")
            except Exception as e:
                ok = False
                report_lines.append(f"Error hashing {src_file.name}: {e}")

        # Mtime compare (if previous comparisons match and mtime_comparison flag set)
        if ok:
            if mtime_comparison:
                try:
                    s1 = src_file.stat().st_mtime
                except Exception:
                    s1 = None
                try:
                    s2 = dst_file.stat().st_mtime
                except Exception:
                    s2 = None
                if s1 != s2:
                    ok = False
                    report_lines.append(f"Modified time mismatch: {src_file.name} (src={s1}, dst={s2})")

        # Print elapsed time if timer was started
        if _cmp_start is not None:
            try:
                import time
                _elapsed = time.perf_counter() - _cmp_start
                print(f"File comparison completed in {_elapsed:.3f} seconds.")
            except Exception:
                pass

        return ok, "\n".join(report_lines) if report_lines else ""

    def _sha256_of_file(self, path: Path) -> str:
        h = hashlib.sha256()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

def preprocess_argv(argv: list[str]) -> list[str]:
    """Preprocess CLI arguments so flags like --rust-params "-r 40" are converted to --rust-params=-r 40."""
    result = []
    param_flags = {
        "--rust-params",
        "--snowplow-rust-params",
        "--snowcopy-params",
    }
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in param_flags and i + 1 < len(argv):
            val = argv[i + 1]
            result.append(f"{arg}={val}")
            i += 2
        else:
            result.append(arg)
            i += 1
    return result


class SnowbenchArgumentParser(argparse.ArgumentParser):
    """Custom ArgumentParser that preprocesses arguments with leading dashes."""
    def parse_args(self, args=None, namespace=None):
        if args is None:
            args = sys.argv[1:]
        args = preprocess_argv(args)
        return super().parse_args(args, namespace)

    def parse_known_args(self, args=None, namespace=None):
        if args is None:
            args = sys.argv[1:]
        args = preprocess_argv(args)
        return super().parse_known_args(args, namespace)


def build_parser() -> argparse.ArgumentParser:
    """Build and return the argument parser for snowbench."""
    parser = SnowbenchArgumentParser(
        prog="snowbench",
        description="Snowbench - S3 benchmarking suite for SnowPlow, Snowcopy, rclone, and s5cmd.",
    )
    parser.add_argument(
        "-m", "--mode",
        choices=["upload", "download", "correctness", "fetch", "reupload"],
        type=str.lower,
        default=None,
        help="Operation mode (upload, download, correctness, fetch, reupload). 'fetch' lets you download Snowcopy releases. "
             "'reupload' uploads the local copy in uploaded_results/ to the results bucket again.",
    )
    parser.add_argument(
        "--archive-path",
        dest="archive_path",
        default=None,
        help="With --mode reupload: only re-upload this part of uploaded_results/, e.g. lyngby/s3_testdata1 "
             "or lyngby/s3_testdata1/20261130_120000.",
    )
    parser.add_argument(
        "-t", "--tools", "--tool",
        nargs="+",
        dest="tools",
        default=None,
        help="One or more tools to benchmark (e.g., rclone, s5cmd, snowplowGo, snowplowRust, snowplowJava, snowcopy, or variant filenames).",
    )
    parser.add_argument(
        "--tests", "--test", "--datasets", "--dataset",
        nargs="+",
        dest="tests",
        default=None,
        help="One or more tests or datasets to benchmark/verify (e.g., s3_testdata1, s3_testdata2, s3_testdata2_x3, s3_testdata3, s3_testdata4, s3_singleMedium, s3_bigfile1, s3_small, s3_tiny).",
    )
    parser.add_argument(
        "-b", "--buckets", "--bucket",
        nargs="+",
        dest="buckets",
        default=None,
        help="One or more S3 bucket names to download from (in download mode).",
    )
    parser.add_argument(
        "--download-dir", "--base-download-dir",
        dest="download_dir",
        default=None,
        help="Base folder path to download into (defaults to downloads/).",
    )
    parser.add_argument(
        "--staging-dir", "--upload-staging-dir",
        dest="staging_dir",
        default=None,
        help="Staging folder to upload from (e.g., RAM disk /dev/shm/staging).",
    )
    parser.add_argument(
        "-w", "--warmup",
        type=int,
        default=None,
        help="Number of warmup runs before benchmark measurements (default: 3).",
    )
    parser.add_argument(
        "-r", "--runs",
        type=int,
        default=None,
        help="Number of benchmark measurement runs (default: 10).",
    )
    parser.add_argument(
        "--rust-params", "--snowplow-rust-params",
        action="append",
        dest="rust_params",
        default=None,
        help="Extra parameter string for snowplowRust. Can be passed multiple times for multiple parameter configurations.",
    )
    parser.add_argument(
        "--include-default-rust", "--include-default-snowplow-rust",
        action="store_true",
        dest="include_default_rust",
        default=None,
        help="Include the default snowplowRust run without extra parameters.",
    )
    parser.add_argument(
        "--no-default-rust", "--no-default-snowplow-rust",
        action="store_false",
        dest="include_default_rust",
        help="Do NOT include the default snowplowRust run when extra parameter sets are provided.",
    )
    parser.add_argument(
        "--snowcopy-params",
        action="append",
        dest="snowcopy_params",
        default=None,
        help="Extra parameter string for snowcopy. Can be passed multiple times.",
    )
    parser.add_argument(
        "--include-default-snowcopy",
        action="store_true",
        dest="include_default_snowcopy",
        default=None,
        help="Include the default snowcopy run without extra parameters.",
    )
    parser.add_argument(
        "--no-default-snowcopy",
        action="store_false",
        dest="include_default_snowcopy",
        help="Do NOT include the default snowcopy run when extra parameter sets are provided.",
    )
    parser.add_argument(
        "--mtime", "--mtime-comparison",
        action="store_true",
        dest="mtime",
        default=None,
        help="Include modified time comparison for correctness test.",
    )
    parser.add_argument(
        "--no-mtime",
        action="store_false",
        dest="mtime",
        help="Disable modified time comparison for correctness test.",
    )
    parser.add_argument(
        "-c", "--config", "--config-file",
        dest="config_file",
        default=None,
        help="Path to bench_config.json configuration file.",
    )
    parser.add_argument(
        "--s3-access-key",
        dest="s3_access_key",
        default=None,
        help="S3 access key.",
    )
    parser.add_argument(
        "--s3-secret-key",
        dest="s3_secret_key",
        default=None,
        help="S3 secret key.",
    )
    parser.add_argument(
        "--s3-url",
        dest="s3_url",
        default=None,
        help="S3 endpoint URL.",
    )
    parser.add_argument(
        "--s3-region",
        dest="s3_region",
        default=None,
        help="S3 region (default: us-east-1).",
    )
    parser.add_argument(
        "--bucket-suffix",
        dest="bucket_suffix",
        default=None,
        help="Unique bucket suffix for the test bucket (used as bench-test-<suffix>).",
    )
    parser.add_argument(
        "-y", "--non-interactive", "--batch",
        action="store_true",
        dest="non_interactive",
        default=False,
        help="Run benchmarks non-interactively without prompt interview.",
    )
    parser.add_argument(
        "-i", "--interactive",
        action="store_true",
        dest="interactive",
        default=False,
        help="Force interactive flow.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        default=False,
        help="Simulate execution without modifying S3, running tools, downloading binaries, or writing reports.",
    )
    return parser


def is_non_interactive(parsed_args: argparse.Namespace) -> bool:
    """Determine whether to run in non-interactive or interactive mode.
    
    Returns True if explicit non-interactive flag was passed (-y/--non-interactive)
    or if all required information for a test run is fully provided via CLI.
    """
    if getattr(parsed_args, "interactive", False):
        return False
    if getattr(parsed_args, "non_interactive", False):
        return True

    # Check if all required parameters for a complete testrun are provided
    mode = parsed_args.mode
    if not mode:
        return False
    if mode == "reupload":
        return True

    if not parsed_args.tools:
        return False

    if mode in ("upload", "correctness"):
        if not parsed_args.tests:
            return False
    elif mode == "download":
        if not parsed_args.buckets:
            return False

    if mode != "correctness":
        if parsed_args.warmup is None or parsed_args.runs is None:
            return False

    return True


def handle_internal_helpers(argv: list[str]) -> bool:
    """Handle internal CLI helper flags used by hyperfine --prepare / --cleanup."""
    if not argv:
        return False
    first = argv[0]
    if first == "--purge-bucket":
        app = BenchmarkingApp()
        if not app.load_config():
            print(f"Error: Missing {CONFIG_FILE}. Run the benchmark once to configure S3 access first.")
            sys.exit(1)
        app.ensure_bucket_suffix()
        app.setup_tools()
        app.configure_tools()
        app.purge_bucket()
        sys.exit(0)
    elif first == "--prepare-download-dir":
        if len(argv) < 2:
            print("Error: --prepare-download-dir requires a path argument")
            sys.exit(2)
        target = Path(argv[1])
        try:
            if target.exists():
                shutil.rmtree(target)
            target.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            print(f"Error preparing download directory '{target}': {e}")
            sys.exit(3)
        sys.exit(0)
    elif first == "--cleanup-dir":
        if len(argv) < 2:
            print("Error: --cleanup-dir requires a path argument")
            sys.exit(2)
        target = Path(argv[1])
        try:
            if target.exists():
                shutil.rmtree(target)
            target.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            print(f"Error cleaning directory '{target}': {e}")
            sys.exit(3)
        sys.exit(0)
    elif first == "--prepare-upload":
        if len(argv) < 4:
            print("Error: --prepare-upload requires <src_path> <staging_dir> <bucket>")
            sys.exit(2)
        src = Path(argv[1])
        staging = Path(argv[2])
        bucket_name = argv[3]
        try:
            print(f"Starting staging: copying data from '{src.resolve()}' to '{staging.resolve()}'...")
        except Exception:
            print(f"Starting staging: copying data from '{src}' to '{staging}'...")
        if bucket_name:
            app = BenchmarkingApp()
            if not app.load_config():
                print(f"Error: Missing {CONFIG_FILE}. Run the benchmark once to configure S3 access first.")
                sys.exit(1)
            app.ensure_bucket_suffix()
            app.setup_tools()
            app.configure_tools()
            try:
                app.purge_bucket()
            except Exception as e:
                print(f"Warning: purge step failed or unavailable: {e}")
        try:
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            print(f"Error preparing staging directory '{staging}': {e}")
            sys.exit(3)
        try:
            if src.is_file():
                shutil.copy2(src, staging / src.name)
            elif src.is_dir():
                for item in src.iterdir():
                    dst_item = staging / item.name
                    if item.is_dir():
                        shutil.copytree(item, dst_item)
                    else:
                        shutil.copy2(item, dst_item)
            else:
                print(f"Error: source path '{src}' does not exist")
                sys.exit(4)
            print("Staging completed.")
        except Exception as e:
            print(f"Error staging upload data from '{src}' to '{staging}': {e}")
            sys.exit(5)
        sys.exit(0)
    return False


if __name__ == "__main__":
    try:
        if handle_internal_helpers(sys.argv[1:]):
            sys.exit(0)
        app = BenchmarkingApp()
        sys.exit(app.run() or 0)
    except KeyboardInterrupt:
        print("\nCancelled by user\n")
        sys.exit(1)
