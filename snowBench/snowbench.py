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
    "Windows": "https://downloads.rclone.org/v1.69.1/rclone-v1.69.1-windows-amd64.zip",
    "Linux": "https://downloads.rclone.org/v1.69.1/rclone-v1.69.1-linux-amd64.zip"
}
S5CMD_URLS = {
    "Windows": "https://github.com/peak/s5cmd/releases/download/v2.2.2/s5cmd_2.2.2_Windows-64bit.zip",
    "Linux": "https://github.com/peak/s5cmd/releases/download/v2.2.2/s5cmd_2.2.2_Linux-64bit.tar.gz"
}
JRE_URLS = {
    "Windows": "https://github.com/adoptium/temurin25-binaries/releases/download/jdk-25.0.2%2B10/OpenJDK25U-jdk_x64_windows_hotspot_25.0.2_10.zip",
    "Linux": "https://github.com/adoptium/temurin25-binaries/releases/download/jdk-25.0.2%2B10/OpenJDK25U-jdk_x64_linux_hotspot_25.0.2_10.tar.gz"
}

class BenchmarkingApp:
    def __init__(self):
        self.config = {}
        self.os_type = platform.system()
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
        
        # Ensure directories exist
        TOOLS_DIR.mkdir(exist_ok=True)
        SNOWPLOW_DIR.mkdir(exist_ok=True)
        SNOWCOPY_DIR.mkdir(exist_ok=True)
        REPORTS_DIR.mkdir(exist_ok=True)

    def load_config(self):
        if CONFIG_FILE.exists():
            with open(CONFIG_FILE, 'r') as f:
                self.config = json.load(f)
            return True
        return False

    def save_config(self):
        with open(CONFIG_FILE, 'w') as f:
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

        target_dir = TOOLS_DIR / name
        if target_dir.exists() and any(target_dir.iterdir()):
            return target_dir

        target_dir.mkdir(exist_ok=True)
        print(f"Downloading {name} from {url}...")
        import urllib.request
        try:
            filename = TOOLS_DIR / f"{name}_download"
            # Using a more robust download (with headers if needed, though here simple should work)
            opener = urllib.request.build_opener()
            opener.addheaders = [('User-agent', 'Mozilla/5.0')]
            urllib.request.install_opener(opener)
            urllib.request.urlretrieve(url, filename)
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
        
        return target_dir

    def ensure_tool(self, tool_key, urls, exe_name):
        # Try to use an already downloaded tool first
        tool_dir = TOOLS_DIR / tool_key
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
                # Pick primary as first (shortest filename)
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
        rclone_conf = BASE_DIR / "rclone.conf"
        with open(rclone_conf, 'w') as f:
            f.write(f"[{RCLONE_CONFIG_NAME}]\n")
            f.write("type = s3\n")
            f.write("provider = Ceph\n")
            f.write(f"access_key_id = {self.config['s3_access_key']}\n")
            f.write(f"secret_access_key = {self.config['s3_secret_key']}\n")
            f.write(f"endpoint = {self.config['s3_url']}\n")
            f.write(f"region = {self.config['s3_region']}\n")
        self.rclone_config_path = str(rclone_conf.absolute())
        
        # Save config for s5cmd to environment variables
        self.env = os.environ.copy()
        self.env['S3_ENDPOINT_URL'] = self.config['s3_url']
        self.env['AWS_REGION'] = self.config['s3_region']
        self.env['AWS_ACCESS_KEY_ID'] = self.config['s3_access_key']
        self.env['AWS_SECRET_ACCESS_KEY'] = self.config['s3_secret_key']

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
        print(f"Purging bucket {bucket}...")
        rclone_bin = self.tools_paths.get('rclone')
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

    def ensure_selected_datasets(self):
        """Ensure that all user-selected datasets exist locally; generate missing ones.

        Uses `java TestHelper.java <n>` for sets 1..4. Creates testData2_x3 by copying testData2.
        """
        selected = self._ensure_dataset_choices(saved_only=False) or []

        # Helper to run TestHelper.java with a given set number
        def run_java_set(n: int) -> bool:
            java_path = Path(self.tools_paths.get("java", ""))
            if not java_path or not java_path.exists():
                print("Error: JDK not available. Cannot find 'java'.")
                return False
            candidates = [
                BASE_DIR / "snowbench" / "TestHelper.java",
                BASE_DIR / "TestHelper.java",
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
            for name in failures:
                gen = ds_map[name][1]
                if questionary.confirm(f"Retry generation of {name}?").ask():
                    try:
                        gen()
                    except Exception:
                        # Final failure is just reported silently as before
                        pass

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
            BASE_DIR / "TestHelper.java",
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

    def run(self):
        if not self.load_config():
            self.prompt_config()
        # Ensure we have a deployment-specific bucket suffix available
        self.ensure_bucket_suffix()
        
        self.setup_tools()
        # Ensure dataset selection is captured and generate selected datasets as needed
        self._ensure_dataset_choices(saved_only=False)

        if not self.check_snowplow_tools(prompt_user=False):
            # We can still proceed if the user wants to benchmark rclone/s5cmd
            pass

        self.configure_tools()
        # Prepare datasets per selection (uses TestHelper.java for sets 1..4)
        self.generate_test_data()

        # Choose operation mode first
        self.operation_mode = questionary.select(
            "What do you want to benchmark?",
            choices=["Upload", "Download", "Correctness"],
            default="Upload",
        ).ask().lower()

        # If downloading, ask user to choose one or more buckets and target directories
        download_target_dir = None  # kept for backward compatibility in later logic (not used now)
        if self.operation_mode == "download":
            # Inform the user that bucket discovery can take a moment
            print("\nFetching buckets (this may take a few seconds)...")
            buckets = self.list_buckets()
            if not buckets:
                print("No buckets detected or unable to list buckets via rclone. Please ensure credentials are correct.")
                return
            # Build choices with size info per bucket (sorted alphabetically)
            choices = []
            for b in sorted(buckets):
                bytes_val, count_val = self.get_bucket_size(b)
                if bytes_val is None:
                    title = f"{b} — size: unknown"
                else:
                    size_str = self.human_readable_size(bytes_val)
                    count_str = f", {count_val} objects" if isinstance(count_val, int) else ""
                    title = f"{b} — {size_str}{count_str}"
                # Use Choice to show title but keep raw bucket name as value
                try:
                    choice = questionary.Choice(title=title, value=b)  # type: ignore[attr-defined]
                except Exception:
                    # Fallback: plain string (value will equal title) — include raw bucket at start
                    choice = title
                choices.append(choice)
            # Allow selecting multiple buckets (like multiple test datasets in upload mode)
            answers = questionary.checkbox(
                "Select bucket(s) to download:",
                choices=choices,
                validate=lambda x: True if len(x) > 0 else "You must select at least one bucket",
            ).ask()
            # Normalize answers if we had to fall back to plain strings
            selected_buckets = []
            for ans in (answers or []):
                if isinstance(ans, str) and ' — ' in ans and ans not in buckets:
                    ans = ans.split(' — ', 1)[0]
                selected_buckets.append(ans)
            # Persist the last-selected bucket for any code relying on it
            self.selected_download_bucket = selected_buckets[-1] if selected_buckets else None
            # Prepare per-bucket target directories (default to downloads/<bucket>)
            self._download_targets = {}
            for b in selected_buckets:
                default_dir = (self.download_base_dir / b).absolute()
                try:
                    default_dir.mkdir(parents=True, exist_ok=True)
                except Exception as e:
                    print(f"Failed to create download directory '{default_dir}': {e}")
                    return
                self._download_targets[b] = str(default_dir)

            # Optional: allow overriding the download target base folder (e.g., a RAM disk)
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
                    try:
                        base_path.mkdir(parents=True, exist_ok=True)
                    except Exception as e:
                        print(f"Failed to create base download folder '{base_path}': {e}")
                        return
                    # Set per-bucket target as a subfolder inside the chosen base
                    for b in list(self._download_targets.keys()):
                        target = base_path / b
                        try:
                            target.mkdir(parents=True, exist_ok=True)
                        except Exception as e:
                            print(f"Failed to create download folder '{target}': {e}")
                            return
                        self._download_targets[b] = str(target)

        # Selection of tools
        if self.operation_mode == "download":
            # For download, allow tools that support download
            available_tools = ["rclone", "s5cmd"]
            if "snowplowGo" in self.tools_paths:
                available_tools.append("snowplowGo")
            if "snowplowRust" in self.tools_paths:
                available_tools.append("snowplowRust")
            if "snowcopy" in self.tools_paths:
                available_tools.append("snowcopy")
            # Explicitly do NOT add snowplowJava here
        elif self.operation_mode == "upload":
            available_tools = ["rclone", "s5cmd"]
            if "snowplowGo" in self.tools_paths: available_tools.append("snowplowGo")
            if "snowplowRust" in self.tools_paths: available_tools.append("snowplowRust")
            if "snowplowJava" in self.tools_paths: available_tools.append("snowplowJava")
            if "snowcopy" in self.tools_paths: available_tools.append("snowcopy")
        else:
            # correctness mode: allow tools that can participate in correctness checks
            # Include snowplowGo and snowplowRust (Java still excluded for now)
            available_tools = ["rclone", "s5cmd"]
            if "snowplowGo" in self.tools_paths:
                available_tools.append("snowplowGo")
            if "snowplowRust" in self.tools_paths:
                available_tools.append("snowplowRust")
            if "snowcopy" in self.tools_paths:
                available_tools.append("snowcopy")

        def _tool_choice_items(keys):
            items = []
            for k in keys:
                label = k
                if k in self.tool_display_names:
                    label = f"{k} — {self.tool_display_names[k]}"
                try:
                    items.append(questionary.Choice(title=label, value=k))  # type: ignore[attr-defined]
                except Exception:
                    items.append(label)
            return items

        # Expand SnowPlow base tools into per-variant choices
        def _expand_variants(keys):
            items = []
            for k in keys:
                if k in ("snowplowGo", "snowplowRust", "snowplowJava", "snowcopy") and self.tools_variants.get(k):
                    for v in self.tools_variants[k]:
                        title = f"{k} — {v['filename']}"
                        try:
                            items.append(questionary.Choice(title=title, value=v["value"]))  # type: ignore[attr-defined]
                        except Exception:
                            items.append(title)
                else:
                    # Non-SnowPlow tools (rclone, s5cmd) remain as base keys
                    title = k
                    try:
                        items.append(questionary.Choice(title=title, value=k))  # type: ignore[attr-defined]
                    except Exception:
                        items.append(title)
            return items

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

        # If snowplowRust or snowcopy is among selections, optionally allow the user to define
        # additional parameterized runs (e.g., "-r 40") that will be executed as
        # separate hyperfine commands alongside the default one.
        try:
            bases = [getattr(self, 'resolve_base', lambda x: x)(t) for t in (selected_tools or [])]
            
            # Handle snowplowRust
            if any(b == 'snowplowRust' for b in bases):
                want_params = questionary.confirm(
                    "Add one or more extra parameter sets for snowplowRust?",
                    default=False,
                ).ask()
                # Reset any previous session's choices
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
            
            # Handle snowcopy
            if any(b == 'snowcopy' for b in bases):
                want_params = questionary.confirm(
                    "Add one or more extra parameter sets for snowcopy?",
                    default=False,
                ).ask()
                # Reset any previous session's choices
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
            # If interactive prompts fail (e.g., non-TTY), fall back to defaults
            pass

        # Selection of tests depends on operation mode
        if self.operation_mode in ("upload", "correctness"):
            tests = {
                "s3_singleMedium": str(TEST_DATA_DIR / "medium" / "RandomSizeFile-10.bin"),
                "s3_testdata2": str(TEST_DATA_DIR),
                "s3_testdata2_x3": str(TEST_DATA_DIR_X3),
                "s3_bigfile1": str(TEST_DATA_DIR / "BigFile-1.bin"),
                "s3_small": str(TEST_DATA_DIR / "small"),
                "s3_tiny": str(TEST_DATA_DIR / "tiny")
            }
            # If optional testData3 has been generated, make it available as an upload dataset
            try:
                if TEST_DATA3_DIR.exists() and any(TEST_DATA3_DIR.iterdir()):
                    tests["s3_testdata3"] = str(TEST_DATA3_DIR)
            except Exception:
                # If checking the directory fails for any reason, just skip adding it
                pass
            # If optional testData1 has been generated, make it available as an upload dataset
            try:
                if TEST_DATA1_DIR.exists() and any(TEST_DATA1_DIR.iterdir()):
                    tests["s3_testdata1"] = str(TEST_DATA1_DIR)
            except Exception:
                pass
            # If optional testData4 has been generated, make it available as an upload dataset
            try:
                if TEST_DATA4_DIR.exists() and any(TEST_DATA4_DIR.iterdir()):
                    tests["s3_testdata4"] = str(TEST_DATA4_DIR)
            except Exception:
                pass
            # Known (static) stats for each upload testset to avoid recomputing every run
            # Values are derived from prior measurements (du -sh / find) and used for display only.
            precomputed_stats = {
                # key: (file_count, human_size)
                "s3_singleMedium": (1, "220 MB"),
                "s3_testdata2": (2106, "67 GB"),
                "s3_testdata2_x3": (6318, "200 GB"),
                "s3_bigfile1": (1, "9.8 GB"),
                "s3_small": (1000, "5.6 GB"),
                "s3_tiny": (1000, "52 MB"),
                "s3_testdata3": (50000, "2.4 GB"),
                # Approximate stats based on TestHelper.java generators
                "s3_testdata1": (1201, "16.7 GB"),
                "s3_testdata4": (1, "100 GB"),
            }

            # Build checkbox choices with file counts and sizes in the title (sorted alphabetically by dataset key)
            upload_choices = []
            for key in sorted(tests.keys()):
                path_str = tests[key]
                if key in precomputed_stats:
                    file_count, size_hr = precomputed_stats[key]
                    file_word = "file" if file_count == 1 else "files"
                    title = f"{key} — {file_count} {file_word}, {size_hr}"
                else:
                    # Fallback: compute on the fly if not in precomputed list
                    total_bytes, file_count = self.get_local_path_stats(path_str)
                    if total_bytes is None or file_count is None:
                        title = f"{key} — stats unavailable"
                    else:
                        size_hr = self.human_readable_size(total_bytes)
                        # Use singular/plural appropriately
                        file_word = "file" if file_count == 1 else "files"
                        title = f"{key} — {file_count} {file_word}, {size_hr}"
                try:
                    # Prefer rich Choice objects when available
                    choice = questionary.Choice(title=title, value=key)
                except Exception:
                    # Fallback to plain string
                    choice = title
                upload_choices.append(choice)

            if self.operation_mode == "correctness":
                # Single dataset for correctness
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
                # If rich Choice was used, answer is a list of raw keys. If fallback to strings, parse before ' — '.
                selected_tests = []
                for item in (answer or []):
                    if isinstance(item, str) and " — " in item and item not in tests:
                        item = item.split(" — ", 1)[0]
                    selected_tests.append(item)

            # Optional: choose a different folder to upload from (staging). We will copy the dataset
            # into this folder before each run and clean it up after the test completes.
            if self.operation_mode == "upload":
                try:
                    use_stage = questionary.confirm(
                        "Use a different folder to upload from (staging)?",
                        default=False,
                    ).ask()
                except Exception:
                    use_stage = False
                if use_stage:
                    # Suggest /dev/shm on Linux (tmpfs) as a fast RAM-backed staging area if available.
                    try:
                        linux_shm = Path("/dev/shm")
                        if getattr(self, "os_type", platform.system()) == "Linux" and linux_shm.exists():
                            # Default to a dedicated subfolder under /dev/shm for staging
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
                        try:
                            stage_path.mkdir(parents=True, exist_ok=True)
                        except Exception as e:
                            print(f"Failed to create staging folder '{stage_path}': {e}")
                            return
                        self.upload_staging_dir = stage_path
        else:
            # For download mode, benchmark downloading the selected buckets into their default directories
            tests = {}
            for b, target_dir in getattr(self, "_download_targets", {}).items():
                tests[f"download_{b}"] = target_dir
            # Run all chosen download tests (one per selected bucket)
            selected_tests = list(tests.keys())

        if self.operation_mode == "correctness":
            mtime_comparison = questionary.confirm(
                "Also include modified time comparisons for correctness test?",
                default=False,
            ).ask()

        # Optional per-program timeout (Linux only) — not offered in correctness mode
        if self.os_type == "Linux":
            if self.operation_mode == "correctness":
                # Ensure no timeout is applied during correctness testing
                self.max_runtime_seconds = None
            else:
                wants_timeout = questionary.confirm(
                    "Do you want to set a maximum runtime per program?",
                    default=False,
                ).ask()
                if wants_timeout:
                    t_str = questionary.text(
                        "Maximum runtime in seconds (per program). Leave empty or 0 for no limit:",
                        default="0",
                    ).ask()
                    try:
                        t_val = int(t_str) if t_str is not None and str(t_str).strip() != "" else 0
                    except Exception:
                        t_val = 0
                    self.max_runtime_seconds = t_val if t_val > 0 else None
                else:
                    self.max_runtime_seconds = None

        if self.operation_mode != "correctness":
            warmup = int(questionary.text("Warmup runs:", default="3").ask())
            runs = int(questionary.text("Benchmark runs:", default="10").ask())
        else:
            warmup = runs = 0  # not used

        # Logical folder structure for reports
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        run_reports_dir = REPORTS_DIR / timestamp
        run_reports_dir.mkdir(parents=True, exist_ok=True)

        if self.operation_mode == "correctness":
            # Execute correctness check for the single selected dataset and tool
            if not selected_tests:
                print("No dataset selected for correctness test.")
                return
            dataset_key = selected_tests[0]
            source_path = tests.get(dataset_key)
            if not source_path:
                print("Invalid dataset selection.")
                return
            tool = selected_tools[0] if selected_tools else None
            if not tool:
                print("No tool selected for correctness test.")
                return

            # Prepare bucket
            self.purge_bucket()

            # Upload
            _bucket = self.get_bucket_name()
            print(f"Uploading '{dataset_key}' with {tool} to bucket {_bucket}...")
            # Time the upload step
            try:
                import time
                _up_start = time.perf_counter()
            except Exception:
                _up_start = None
            if not self.exec_single_upload(tool, source_path, _bucket):
                print("Upload failed; aborting correctness test.")
                return
            # Print upload elapsed time
            if _up_start is not None:
                try:
                    import time
                    _up_elapsed = time.perf_counter() - _up_start
                    print(f"Upload completed in {_up_elapsed:.3f} seconds.")
                except Exception:
                    pass

            # Brief pause to ensure object store consistency before starting download
            try:
                print("Upload completed. Waiting 2 seconds before starting download to ensure consistency...")
                import time
                time.sleep(2)
            except Exception:
                pass

            # Download into the standard downloads folder (same convention as Download mode)
            download_dir = self.download_base_dir / _bucket
            try:
                # Ensure a clean destination to avoid stale files affecting the comparison
                if download_dir.exists():
                    shutil.rmtree(download_dir)
                download_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                print(f"Failed to prepare download dir '{download_dir}': {e}")
                return

            print(f"Downloading from bucket {_bucket} with {tool} into '{download_dir}'...")
            # Time the download step
            try:
                import time
                _dl_start = time.perf_counter()
            except Exception:
                _dl_start = None
            if not self.exec_single_download(tool, _bucket, str(download_dir)):
                print("Download failed; aborting correctness test.")
                return
            # Print download elapsed time
            if _dl_start is not None:
                try:
                    import time
                    _dl_elapsed = time.perf_counter() - _dl_start
                    print(f"Download completed in {_dl_elapsed:.3f} seconds.")
                except Exception:
                    pass

            # Determine whether the selected dataset is a single file or a directory
            src_path = Path(source_path)

            if src_path.is_file():
                # Compare a single file: expect it to be downloaded at the bucket root with the same name
                dst_file = download_dir / src_path.name
                # Print the exact files being compared to aid debugging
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
                # Directory vs directory comparison
                src_compare_dir = src_path
                # Print the exact directories being compared to aid debugging
                try:
                    print(
                        f"Comparing directories for correctness...\n"
                        f"  Source:     {src_compare_dir.resolve()}\n"
                        f"  Downloaded: {download_dir.resolve()}"
                    )
                except Exception:
                    # Fallback to non-resolved paths if .resolve() fails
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
            # Leave the downloaded folder for inspection; no cleanup here
            return
        else:
            all_successful = True
            for test_name in selected_tests:
                source_path = tests[test_name]
                # Only purge the upload bucket when benchmarking uploads
                if self.operation_mode == "upload":
                    self.purge_bucket()
                # Determine the correct bucket per test.
                # In download mode we run one test per selected bucket and must pass that specific bucket,
                # not a single global/last-selected bucket.
                if self.operation_mode == "download":
                    # Tests are created as keys like "download_<bucket>"
                    if isinstance(test_name, str) and test_name.startswith("download_"):
                        per_test_bucket = test_name[len("download_") :]
                    else:
                        # Fallback: use last-selected if naming doesn't match (shouldn't happen)
                        per_test_bucket = self.selected_download_bucket
                else:
                    per_test_bucket = self.get_bucket_name()

                if not self.run_benchmark(
                    test_name,
                    source_path,
                    selected_tools,
                    warmup,
                    runs,
                    run_reports_dir,
                    self.operation_mode,
                    bucket=per_test_bucket,
                ):
                    all_successful = False

            if all_successful:
                print(f"\nBenchmarks completed. Reports are available in {run_reports_dir.absolute()}")
            else:
                print(f"\nBenchmarks finished with errors. Some reports might be missing in {run_reports_dir.absolute()}")

    # -------------------- Tool resolution helpers --------------------
    def resolve_base(self, tool_value: str) -> str:
        """Return the logical base tool for a selected value.

        If the value corresponds to a specific SnowPlow variant, map to its base (e.g., 'snowplowGo').
        Otherwise, return the value itself (e.g., 'rclone', 's5cmd').
        """
        return self.tool_value_to_base.get(tool_value, tool_value)

    def resolve_path(self, tool_value: str) -> str | None:
        """Return the absolute path to the executable/JAR for the selected tool value.

        For SnowPlow variants, use the mapped path. For non-variants, fall back to tools_paths.
        """
        if tool_value in self.tool_value_to_path:
            return self.tool_value_to_path[tool_value]
        return self.tools_paths.get(tool_value)

    def run_benchmark(self, test_name, source, tools, warmup, runs, report_dir, mode, bucket=None):
        print(f"\n--- Running Benchmark: {test_name} ---")
        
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
                    raw = f'"{self.tools_paths[tool]}" --config "{self.rclone_config_path}" copy --transfers 50 --s3-upload-concurrency 50 --s3-disable-checksum --s3-disable-http2 --multi-thread-streams 50 "{effective_source}" {RCLONE_CONFIG_NAME}:{bucket}'
                    if self.os_type == "Windows":
                        raw = "& " + raw
                    commands.append(raw)
                elif base == "snowcopy":
                    # Build one or more commands: default and/or custom parameterized variants
                    config_path = SNOWCOPY_DIR / "config.json"
                    param_sets = getattr(self, 'snowcopy_param_sets', []) or []
                    include_default = getattr(self, 'include_default_snowcopy', True)
                    if not param_sets or include_default:
                        raw = f'"{resolved_path}" --config "{config_path}" "{effective_source}" lumio:{bucket}'
                        if self.os_type == "Windows":
                            raw = "& " + raw
                        commands.append(raw)
                    for extra in param_sets:
                        raw = f'"{resolved_path}" --config "{config_path}" {extra} "{effective_source}" lumio:{bucket}'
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
                    raw = f'"{self.tools_paths[tool]}" --config "{self.rclone_config_path}" copy {RCLONE_CONFIG_NAME}:{bucket} "{source}" --transfers 50 --s3-disable-http2 --multi-thread-streams 50'
                    if self.os_type == "Windows":
                        raw = "& " + raw
                    commands.append(raw)
                elif base == "snowcopy":
                    config_path = SNOWCOPY_DIR / "config.json"
                    raw = f'"{resolved_path}" --config "{config_path}" lumio:{bucket} "{source}"'
                    if self.os_type == "Windows":
                        raw = "& " + raw
                    commands.append(raw)
                elif base in ("snowplowJava",):
                    print(f"Info: {tool} does not support download mode; skipping for download.")

        # Hyperfine command
        report_md = report_dir / f"{test_name}.md"
        report_json = report_dir / f"{test_name}.json"
        
        # Configure prepare/cleanup per mode
        if mode == "upload":
            if self.upload_staging_dir is not None:
                # Stage once per test-selection (not per run). Do this immediately before hyperfine.
                one_time_stage_cmd = self.build_prepare_upload_cmd(source, str(self.upload_staging_dir), "")
                if self.os_type == "Windows":
                    # Run via powershell to support the '&' operator and quoted paths
                    stage_result = subprocess.run(['powershell', '-NoProfile', '-Command', one_time_stage_cmd], env=self.env)
                else:
                    stage_result = subprocess.run(one_time_stage_cmd, shell=True, env=self.env)
                if stage_result.returncode != 0:
                    print("Error: one-time staging failed; aborting this test.")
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
            self.tools_paths['hyperfine'],
            "-i",  # ignore command failures so benchmark can continue and reports are still generated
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

        try:
            result = subprocess.run(hyperfine_cmd, env=self.env)
            return result.returncode == 0
        except Exception as e:
            print(f"Error running hyperfine: {e}")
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
                cmd = f'"{self.tools_paths[tool]}" --config "{self.rclone_config_path}" copy --transfers 40 --s3-upload-concurrency 50 "{source}" {RCLONE_CONFIG_NAME}:{bucket}'
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base == "snowcopy":
                config_path = SNOWCOPY_DIR / "config.json"
                cmd = f'"{resolved_path}" --config "{config_path}" "{source}" lumio:{bucket}'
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
                cmd = f'"{self.tools_paths[tool]}" --config "{self.rclone_config_path}" copy {RCLONE_CONFIG_NAME}:{bucket} "{dest_dir}" --transfers 40'
                result = self._run_with_cred_retry(cmd, env=self.env, shell=True)
                return result.returncode == 0
            elif base == "snowcopy":
                config_path = SNOWCOPY_DIR / "config.json"
                cmd = f'"{resolved_path}" --config "{config_path}" lumio:{bucket} "{dest_dir}"'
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

if __name__ == "__main__":
    # Internal helper mode used by hyperfine --prepare/--cleanup.
    # Keeps bucket cleanup logic in Python so we can suppress expected 404s and control retries.
    if len(sys.argv) > 1:
        if sys.argv[1] == "--purge-bucket":
            app = BenchmarkingApp()
            if not app.load_config():
                print(f"Error: Missing {CONFIG_FILE}. Run the benchmark once to configure S3 access first.")
                sys.exit(1)
            # Ensure bucket suffix is present to derive the correct bucket name
            app.ensure_bucket_suffix()
            app.setup_tools()
            app.configure_tools()
            app.purge_bucket()
            sys.exit(0)
        elif sys.argv[1] == "--prepare-download-dir":
            # Delete and recreate the given directory
            if len(sys.argv) < 3:
                print("Error: --prepare-download-dir requires a path argument")
                sys.exit(2)
            target = Path(sys.argv[2])
            try:
                if target.exists():
                    shutil.rmtree(target)
                target.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                print(f"Error preparing download directory '{target}': {e}")
                sys.exit(3)
            sys.exit(0)
        elif sys.argv[1] == "--cleanup-dir":
            if len(sys.argv) < 3:
                print("Error: --cleanup-dir requires a path argument")
                sys.exit(2)
            target = Path(sys.argv[2])
            try:
                if target.exists():
                    shutil.rmtree(target)
                target.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                print(f"Error cleaning directory '{target}': {e}")
                sys.exit(3)
            sys.exit(0)
        elif sys.argv[1] == "--prepare-upload":
            # Usage: --prepare-upload <src_path> <staging_dir> <bucket>
            if len(sys.argv) < 5:
                print("Error: --prepare-upload requires <src_path> <staging_dir> <bucket>")
                sys.exit(2)
            src = Path(sys.argv[2])
            staging = Path(sys.argv[3])
            bucket_name = sys.argv[4]
            # Announce staging start
            try:
                print(f"Starting staging: copying data from '{src.resolve()}' to '{staging.resolve()}'...")
            except Exception:
                # Fallback if resolve() fails
                print(f"Starting staging: copying data from '{src}' to '{staging}'...")
            # 1) Optionally purge the bucket (if provided)
            if bucket_name:
                app = BenchmarkingApp()
                if not app.load_config():
                    print(f"Error: Missing {CONFIG_FILE}. Run the benchmark once to configure S3 access first.")
                    sys.exit(1)
                app.ensure_bucket_suffix()
                app.setup_tools()
                app.configure_tools()
                # Override derived bucket with provided one if it differs (for download mode bucket selection)
                try:
                    app.purge_bucket()
                except Exception as e:
                    print(f"Warning: purge step failed or unavailable: {e}")
            # 2) Clean staging folder
            try:
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                print(f"Error preparing staging directory '{staging}': {e}")
                sys.exit(3)
            # 3) Copy data from src to staging
            try:
                if src.is_file():
                    shutil.copy2(src, staging / src.name)
                elif src.is_dir():
                    # Copy contents of src into staging (not the top directory itself)
                    for item in src.iterdir():
                        dst_item = staging / item.name
                        if item.is_dir():
                            shutil.copytree(item, dst_item)
                        else:
                            shutil.copy2(item, dst_item)
                else:
                    print(f"Error: source path '{src}' does not exist")
                    sys.exit(4)
                # Announce staging completion
                print("Staging completed.")
            except Exception as e:
                print(f"Error staging upload data from '{src}' to '{staging}': {e}")
                sys.exit(5)
            sys.exit(0)

    app = BenchmarkingApp()
    app.run()
