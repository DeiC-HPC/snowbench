import os
import sys
import unittest
import tempfile
import json
from pathlib import Path
from unittest.mock import patch, MagicMock

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "snowBench"))

from snowBench.snowbench import (
    BenchmarkingApp,
    build_parser,
    is_non_interactive,
    handle_internal_helpers,
)


class TestSnowbenchCLI(unittest.TestCase):
    def setUp(self):
        self.parser = build_parser()

    def test_interactive_mode_detection_defaults(self):
        """No args or only config/s3 args or partial args should default to interactive flow."""
        args = self.parser.parse_args([])
        self.assertFalse(is_non_interactive(args))

        args = self.parser.parse_args(["--config", "bench_config.json"])
        self.assertFalse(is_non_interactive(args))

        args = self.parser.parse_args(["--s3-url", "https://s3.example.com", "--s3-region", "us-east-1"])
        self.assertFalse(is_non_interactive(args))

        args = self.parser.parse_args(["--interactive", "--tools", "rclone"])
        self.assertFalse(is_non_interactive(args))

        # Partial arguments should also evaluate to interactive (so prompts trigger for missing params)
        args = self.parser.parse_args(["--tools", "rclone"])
        self.assertFalse(is_non_interactive(args))

        args = self.parser.parse_args(["--mode", "upload", "--tools", "rclone"])
        self.assertFalse(is_non_interactive(args))

    def test_non_interactive_mode_detection_triggers(self):
        """Full testrun arguments or explicit non-interactive flags should trigger non-interactive flow."""
        triggers = [
            ["--non-interactive"],
            ["-y"],
            ["--mode", "upload", "--tools", "rclone", "--tests", "s3_testdata1", "--warmup", "3", "--runs", "10"],
            ["--mode", "download", "--tools", "rclone", "--buckets", "bucket1", "--warmup", "3", "--runs", "10"],
            ["--mode", "correctness", "--tools", "rclone", "--tests", "s3_testdata1"],
        ]
        for arg_list in triggers:
            with self.subTest(arg_list=arg_list):
                args = self.parser.parse_args(arg_list)
                self.assertTrue(is_non_interactive(args), f"Failed for args: {arg_list}")

    def test_parsing_tools_and_tests_lists(self):
        """Test multi-arg and comma-separated lists for tools and tests."""
        args = self.parser.parse_args([
            "--tools", "rclone", "s5cmd",
            "--tests", "s3_testdata1", "s3_testdata2",
            "--warmup", "2",
            "--runs", "8",
        ])
        self.assertEqual(args.tools, ["rclone", "s5cmd"])
        self.assertEqual(args.tests, ["s3_testdata1", "s3_testdata2"])
        self.assertEqual(args.warmup, 2)
        self.assertEqual(args.runs, 8)

    def test_parsing_extra_parameters(self):
        """Test rust params, snowcopy params, and default flags."""
        args = self.parser.parse_args([
            "--tools", "snowplowRust", "snowcopy",
            "--rust-params", "-r 40",
            "--rust-params", "-r 80",
            "--no-default-rust",
            "--snowcopy-params", "--concurrency 100",
            "--include-default-snowcopy",
        ])
        self.assertEqual(args.rust_params, ["-r 40", "-r 80"])
        self.assertFalse(args.include_default_rust)
        self.assertEqual(args.snowcopy_params, ["--concurrency 100"])
        self.assertTrue(args.include_default_snowcopy)

    def test_reproduction_command_generation_upload(self):
        """Test generating reproduction command for upload mode."""
        app = BenchmarkingApp()
        cmd = app.generate_reproduction_command(
            mode="upload",
            tools=["rclone", "snowplowRust"],
            tests=["s3_testdata1", "s3_testdata2"],
            warmup=3,
            runs=10,
            staging_dir=Path("/dev/shm/stage"),
            timeout=300,
            rust_param_sets=["-r 40"],
            include_default_rust=False,
        )
        self.assertIn("python run_snowbench.py", cmd)
        self.assertNotIn("python -m snowbench", cmd)
        self.assertIn("--mode upload", cmd)
        self.assertIn("--tools rclone snowplowRust", cmd)
        self.assertIn("--tests s3_testdata1 s3_testdata2", cmd)
        self.assertIn("--warmup 3", cmd)
        self.assertIn("--runs 10", cmd)
        self.assertIn("--timeout 300", cmd)
        self.assertIn('--rust-params "-r 40"', cmd)
        self.assertIn("--no-default-rust", cmd)

    def test_reproduction_command_generation_download(self):
        """Test generating reproduction command for download mode."""
        app = BenchmarkingApp()
        cmd = app.generate_reproduction_command(
            mode="download",
            tools=["rclone", "s5cmd"],
            tests=["download_my-bucket-1", "download_my-bucket-2"],
            warmup=2,
            runs=5,
        )
        self.assertIn("python run_snowbench.py", cmd)
        self.assertIn("--mode download", cmd)
        self.assertIn("--tools rclone s5cmd", cmd)
        self.assertIn("--buckets my-bucket-1 my-bucket-2", cmd)
        self.assertIn("--warmup 2", cmd)
        self.assertIn("--runs 5", cmd)

    def test_reproduction_command_generation_correctness(self):
        """Test generating reproduction command for correctness mode."""
        app = BenchmarkingApp()
        cmd = app.generate_reproduction_command(
            mode="correctness",
            tools=["snowplowRust"],
            tests=["s3_testdata1"],
            warmup=0,
            runs=0,
            mtime_comparison=True,
        )
        self.assertIn("python run_snowbench.py", cmd)
        self.assertIn("--mode correctness", cmd)
        self.assertIn("--tools snowplowRust", cmd)
        self.assertIn("--tests s3_testdata1", cmd)
        self.assertIn("--mtime", cmd)
        self.assertNotIn("--warmup", cmd)

    def test_summary_report_generation(self):
        """Test write_summary_report produces only summary.md with repro command."""
        with tempfile.TemporaryDirectory() as tmpdir:
            report_dir = Path(tmpdir)
            app = BenchmarkingApp()
            app.config["bucket_suffix"] = "testrun1"
            
            summary_path = app.write_summary_report(
                report_dir=report_dir,
                mode="upload",
                tools=["rclone", "s5cmd"],
                tests=["s3_testdata1"],
                warmup=3,
                runs=10,
            )
            self.assertTrue(summary_path.exists())
            self.assertFalse((report_dir / "README.md").exists())
            self.assertEqual(list(report_dir.iterdir()), [summary_path])
            
            content = summary_path.read_text(encoding="utf-8")
            self.assertIn("# Benchmark Run Summary", content)
            self.assertIn("## Reproduction Command", content)
            self.assertIn("python run_snowbench.py --mode upload", content)
            self.assertNotIn("python -m snowbench", content)
            self.assertIn("bench-test-testrun1", content)


    def test_missing_s3_config_non_interactive(self):
        """Missing S3 credentials in non-interactive mode should fail without prompting."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "empty_config.json"
            app = BenchmarkingApp(config_file=cfg_file)
            ret = app.run(["--tools", "rclone", "--tests", "s3_testdata1", "--non-interactive", "--config", str(cfg_file)])
            self.assertEqual(ret, 1)

    def test_cli_s3_config_overrides(self):
        """Passing S3 flags via CLI should override/populate config without prompting."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            app = BenchmarkingApp(config_file=cfg_file)
            with patch.object(app, "setup_tools"), \
                 patch.object(app, "check_snowplow_tools"), \
                 patch.object(app, "configure_tools"), \
                 patch.object(app, "ensure_selected_datasets"), \
                 patch.object(app, "execute_test_run", return_value=True) as mock_exec:
                app.tools_paths = {"rclone": "/bin/rclone"}
                ret = app.run([
                    "--mode", "upload",
                    "--tools", "rclone",
                    "--tests", "s3_testdata1",
                    "--warmup", "3",
                    "--runs", "10",
                    "--s3-access-key", "MYACCESSKEY",
                    "--s3-secret-key", "MYSECRETKEY",
                    "--s3-url", "https://s3.example.com",
                    "--s3-region", "eu-central-1",
                    "--bucket-suffix", "customsfx",
                    "--config", str(cfg_file),
                ])
                self.assertEqual(ret, 0)
                self.assertEqual(app.config["s3_access_key"], "MYACCESSKEY")
                self.assertEqual(app.config["s3_secret_key"], "MYSECRETKEY")
                self.assertEqual(app.config["s3_url"], "https://s3.example.com")
                self.assertEqual(app.config["s3_region"], "eu-central-1")
                self.assertEqual(app.config["bucket_suffix"], "customsfx")
                mock_exec.assert_called_once()

    def test_non_interactive_upload_flow_mocked(self):
        """Non-interactive upload run should resolve tools and execute benchmark."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "s3_region": "us-east-1",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")
            app = BenchmarkingApp(config_file=cfg_file)
            with patch.object(app, "setup_tools"), \
                 patch.object(app, "check_snowplow_tools"), \
                 patch.object(app, "configure_tools"), \
                 patch.object(app, "ensure_selected_datasets"), \
                 patch.object(app, "execute_test_run", return_value=True) as mock_exec:
                app.tools_paths = {"rclone": "/bin/rclone", "s5cmd": "/bin/s5cmd"}
                ret = app.run([
                    "--mode", "upload",
                    "--tools", "rclone,s5cmd",
                    "--tests", "s3_testdata1",
                    "--warmup", "2",
                    "--runs", "4",
                    "--config", str(cfg_file),
                ])
                self.assertEqual(ret, 0)
                mock_exec.assert_called_once()
                call_args = mock_exec.call_args[1] if mock_exec.call_args[1] else mock_exec.call_args[0]
                self.assertEqual(mock_exec.call_args.kwargs["mode"], "upload")
                self.assertEqual(mock_exec.call_args.kwargs["selected_tools"], ["rclone", "s5cmd"])
                self.assertEqual(mock_exec.call_args.kwargs["selected_tests"], ["s3_testdata1"])
                self.assertEqual(mock_exec.call_args.kwargs["warmup"], 2)
                self.assertEqual(mock_exec.call_args.kwargs["runs"], 4)

    def test_non_interactive_download_flow_mocked(self):
        """Non-interactive download run should configure bucket targets."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")
            app = BenchmarkingApp(config_file=cfg_file)
            dl_dir = Path(tmpdir) / "downloads"
            with patch.object(app, "setup_tools"), \
                 patch.object(app, "check_snowplow_tools"), \
                 patch.object(app, "configure_tools"), \
                 patch.object(app, "execute_test_run", return_value=True) as mock_exec:
                app.tools_paths = {"rclone": "/bin/rclone"}
                ret = app.run([
                    "--mode", "download",
                    "--tools", "rclone",
                    "--buckets", "bucket-a", "bucket-b",
                    "--warmup", "1",
                    "--runs", "3",
                    "--download-dir", str(dl_dir),
                    "--config", str(cfg_file),
                ])
                self.assertEqual(ret, 0)
                self.assertEqual(mock_exec.call_args.kwargs["mode"], "download")
                self.assertIn("download_bucket-a", mock_exec.call_args.kwargs["selected_tests"])
                self.assertIn("download_bucket-b", mock_exec.call_args.kwargs["selected_tests"])

    def test_non_interactive_correctness_flow_mocked(self):
        """Non-interactive correctness run should execute single tool/test."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")
            app = BenchmarkingApp(config_file=cfg_file)
            with patch.object(app, "setup_tools"), \
                 patch.object(app, "check_snowplow_tools"), \
                 patch.object(app, "configure_tools"), \
                 patch.object(app, "ensure_selected_datasets"), \
                 patch.object(app, "execute_test_run", return_value=True) as mock_exec:
                app.tools_paths = {"rclone": "/bin/rclone"}
                ret = app.run([
                    "--mode", "correctness",
                    "--tools", "rclone",
                    "--tests", "s3_testdata1",
                    "--mtime",
                    "--config", str(cfg_file),
                ])
                self.assertEqual(ret, 0)
                self.assertEqual(mock_exec.call_args.kwargs["mode"], "correctness")
                self.assertEqual(mock_exec.call_args.kwargs["selected_tools"], ["rclone"])
                self.assertEqual(mock_exec.call_args.kwargs["selected_tests"], ["s3_testdata1"])
                self.assertTrue(mock_exec.call_args.kwargs["mtime_comparison"])

    def test_partial_args_interactive_flow_mocked(self):
        """Partial CLI args should be used directly and missing args should be prompted."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")
            app = BenchmarkingApp(config_file=cfg_file)
            
            # Case 1: mode & tools provided on CLI, but tests, warmup, runs are omitted
            # We mock questionary prompts for tests, warmup, runs
            with patch.object(app, "setup_tools"), \
                 patch.object(app, "check_snowplow_tools"), \
                 patch.object(app, "configure_tools"), \
                 patch.object(app, "generate_test_data"), \
                 patch.object(app, "ensure_selected_datasets"), \
                 patch.object(app, "get_available_upload_tests", return_value={"s3_testdata1": Path("/data/testdata1")}), \
                 patch.object(app, "execute_test_run", return_value=True) as mock_exec, \
                 patch("questionary.checkbox") as mock_checkbox, \
                 patch("questionary.text") as mock_text:

                app.tools_paths = {"rclone": "/bin/rclone"}
                # Checkbox for tests selection returns ["s3_testdata1"]
                mock_checkbox.return_value.ask.return_value = ["s3_testdata1"]
                
                # Mock text asks for warmup ("5") and runs ("12")
                mock_text.side_effect = [
                    MagicMock(ask=MagicMock(return_value="5")),   # warmup
                    MagicMock(ask=MagicMock(return_value="12")),  # runs
                ]

                # Run with only mode and tools passed
                ret = app.run([
                    "--mode", "upload",
                    "--tools", "rclone",
                    "--config", str(cfg_file),
                ])
                self.assertEqual(ret, 0)
                self.assertEqual(mock_exec.call_args.kwargs["mode"], "upload")
                self.assertEqual(mock_exec.call_args.kwargs["selected_tools"], ["rclone"])
                self.assertEqual(mock_exec.call_args.kwargs["selected_tests"], ["s3_testdata1"])
                self.assertEqual(mock_exec.call_args.kwargs["warmup"], 5)
                self.assertEqual(mock_exec.call_args.kwargs["runs"], 12)

            # Case 2: tests, warmup, runs provided on CLI, but mode and tools are omitted
            with patch.object(app, "setup_tools"), \
                 patch.object(app, "check_snowplow_tools"), \
                 patch.object(app, "configure_tools"), \
                 patch.object(app, "generate_test_data"), \
                 patch.object(app, "get_available_upload_tests", return_value={"s3_testdata1": Path("/data/testdata1")}), \
                 patch.object(app, "ensure_selected_datasets"), \
                 patch.object(app, "execute_test_run", return_value=True) as mock_exec, \
                 patch("questionary.select") as mock_select, \
                 patch("questionary.checkbox") as mock_checkbox:

                app.tools_paths = {"rclone": "/bin/rclone"}
                # Mode selection prompt returns "Upload"
                mock_select.return_value.ask.return_value = "Upload"
                # Tool checkbox prompt returns ["rclone"]
                mock_checkbox.return_value.ask.return_value = ["rclone"]

                ret = app.run([
                    "--tests", "s3_testdata1",
                    "--warmup", "4",
                    "--runs", "7",
                    "--config", str(cfg_file),
                ])
                self.assertEqual(ret, 0)
                self.assertEqual(mock_exec.call_args.kwargs["mode"], "upload")
                self.assertEqual(mock_exec.call_args.kwargs["selected_tools"], ["rclone"])
                self.assertEqual(mock_exec.call_args.kwargs["selected_tests"], ["s3_testdata1"])
                self.assertEqual(mock_exec.call_args.kwargs["warmup"], 4)
                self.assertEqual(mock_exec.call_args.kwargs["runs"], 7)

            # Case 3: Download mode with bucket prompted
            with patch.object(app, "setup_tools"), \
                 patch.object(app, "check_snowplow_tools"), \
                 patch.object(app, "configure_tools"), \
                 patch.object(app, "list_buckets", return_value=["bucket-x", "bucket-y"]), \
                 patch.object(app, "get_bucket_size", return_value=(1024, 2)), \
                 patch.object(app, "execute_test_run", return_value=True) as mock_exec, \
                 patch("questionary.checkbox") as mock_checkbox, \
                 patch("questionary.text") as mock_text:

                app.tools_paths = {"rclone": "/bin/rclone"}
                mock_checkbox.return_value.ask.return_value = ["bucket-x"]
                mock_text.side_effect = [
                    MagicMock(ask=MagicMock(return_value="1")),   # warmup
                    MagicMock(ask=MagicMock(return_value="2")),   # runs
                ]

                ret = app.run([
                    "--mode", "download",
                    "--tools", "rclone",
                    "--config", str(cfg_file),
                ])
                self.assertEqual(ret, 0)
                self.assertEqual(mock_exec.call_args.kwargs["mode"], "download")
                self.assertEqual(mock_exec.call_args.kwargs["selected_tools"], ["rclone"])
                self.assertEqual(mock_exec.call_args.kwargs["selected_tests"], ["download_bucket-x"])
                self.assertEqual(mock_exec.call_args.kwargs["warmup"], 1)
                self.assertEqual(mock_exec.call_args.kwargs["runs"], 2)

    def test_questionary_ask_ctrl_c_cancellation(self):
        """When KeyboardInterrupt occurs during questionary prompt, it should print cancelled message and exit."""
        import io
        import sys
        from questionary.question import Question

        mock_app = MagicMock()
        mock_app.run.side_effect = KeyboardInterrupt
        q = Question(mock_app)

        captured_out = io.StringIO()
        old_stdout = sys.stdout
        try:
            sys.stdout = captured_out
            with self.assertRaises(SystemExit) as cm:
                q.ask()
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("Cancelled by user", captured_out.getvalue())
        finally:
            sys.stdout = old_stdout

    def test_interactive_flow_keyboard_interrupt(self):
        """KeyboardInterrupt during interactive flow should end cleanly with exit code 1."""
        from snowBench.__main__ import main
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")
            app = BenchmarkingApp(config_file=cfg_file)

            with patch.object(app, "setup_tools"), \
                 patch.object(app, "check_snowplow_tools"), \
                 patch.object(app, "configure_tools"), \
                 patch("questionary.select", side_effect=KeyboardInterrupt):

                ret = app.run(["--config", str(cfg_file)])
                self.assertEqual(ret, 1)

    def test_all_upload_tests_offered_in_interactive_mode(self):
        """Interactive test selection prompt should present all tests from get_available_upload_tests."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")
            app = BenchmarkingApp(config_file=cfg_file)

            with patch.object(app, "setup_tools"), \
                 patch.object(app, "check_snowplow_tools"), \
                 patch.object(app, "configure_tools"), \
                 patch.object(app, "ensure_selected_datasets") as mock_ensure_ds, \
                 patch.object(app, "execute_test_run", return_value=True), \
                 patch("questionary.select") as mock_select, \
                 patch("questionary.checkbox") as mock_checkbox, \
                 patch("questionary.confirm") as mock_confirm, \
                 patch("questionary.text") as mock_text:

                app.tools_paths = {"rclone": "/bin/rclone"}
                # Mode selection -> Upload
                mock_select.return_value.ask.return_value = "Upload"
                mock_confirm.return_value.ask.return_value = False
                mock_text.side_effect = [
                    MagicMock(ask=MagicMock(return_value="1")),  # warmup
                    MagicMock(ask=MagicMock(return_value="2")),  # runs
                ]

                # First checkbox call: tools selection -> ["rclone"]
                # Second checkbox call: tests selection
                captured_test_choices = []
                def checkbox_side_effect(*args, **kwargs):
                    msg = args[0] if args else kwargs.get("message", "")
                    if "tests" in msg.lower():
                        captured_test_choices.extend(kwargs.get("choices", []))
                        return MagicMock(ask=MagicMock(return_value=["s3_testdata1", "s3_testdata3"]))
                    return MagicMock(ask=MagicMock(return_value=["rclone"]))

                mock_checkbox.side_effect = checkbox_side_effect

                ret = app.run(["--config", str(cfg_file)])
                self.assertEqual(ret, 0)

                # Check all recognized tests are present in choices
                choice_values = [getattr(c, "value", c) for c in captured_test_choices]
                expected_tests = list(app.get_available_upload_tests().keys())
                for expected in expected_tests:
                    self.assertIn(expected, choice_values, f"Expected {expected} to be in choices: {choice_values}")

                # Check ensure_selected_datasets was called with the needed datasets for s3_testdata1 and s3_testdata3
                mock_ensure_ds.assert_any_call(specific_datasets=["testData1", "testData3"], allow_prompt=False)

    def test_non_interactive_upload_generates_needed_datasets(self):
        """Non-interactive upload run should ensure needed datasets are generated."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")
            app = BenchmarkingApp(config_file=cfg_file)

            with patch.object(app, "setup_tools"), \
                 patch.object(app, "check_snowplow_tools"), \
                 patch.object(app, "configure_tools"), \
                 patch.object(app, "ensure_selected_datasets") as mock_ensure_ds, \
                 patch.object(app, "execute_test_run", return_value=True):

                app.tools_paths = {"rclone": "/bin/rclone"}
                ret = app.run([
                    "--mode", "upload",
                    "--tools", "rclone",
                    "--tests", "s3_testdata4",
                    "--warmup", "1",
                    "--runs", "2",
                    "--config", str(cfg_file),
                ])
                self.assertEqual(ret, 0)
                mock_ensure_ds.assert_called_with(specific_datasets=["testData4"], allow_prompt=False)

    def test_dry_run_flag_parsing(self):
        """Test --dry-run CLI argument parsing."""
        args = self.parser.parse_args(["--dry-run"])
        self.assertTrue(args.dry_run)

        args = self.parser.parse_args(["--mode", "upload", "--tools", "rclone", "--tests", "s3_testdata1", "--dry-run"])
        self.assertTrue(args.dry_run)

    def test_reproduction_command_with_dry_run(self):
        """Reproduction command should include --dry-run when dry_run=True."""
        app = BenchmarkingApp(dry_run=True)
        cmd = app.generate_reproduction_command(
            mode="upload",
            tools=["rclone"],
            tests=["s3_testdata1"],
            warmup=1,
            runs=2,
            dry_run=True,
        )
        self.assertIn("--dry-run", cmd)
        self.assertIn("python run_snowbench.py --mode upload", cmd)

        cmd_no_dry = app.generate_reproduction_command(
            mode="upload",
            tools=["rclone"],
            tests=["s3_testdata1"],
            warmup=1,
            runs=2,
            dry_run=False,
        )
        self.assertNotIn("--dry-run", cmd_no_dry)

    def test_dry_run_non_interactive_upload(self):
        """Dry-run non-interactive upload should simulate execution and not write reports or invoke subprocesses."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")
            
            reports_dir = Path(tmpdir) / "reports"
            with patch("snowBench.snowbench.REPORTS_DIR", reports_dir), \
                 patch("subprocess.run") as mock_subproc:
                app = BenchmarkingApp(config_file=cfg_file)
                
                import io
                captured_out = io.StringIO()
                old_stdout = sys.stdout
                try:
                    sys.stdout = captured_out
                    ret = app.run([
                        "--mode", "upload",
                        "--tools", "rclone", "s5cmd",
                        "--tests", "s3_testdata1",
                        "--warmup", "1",
                        "--runs", "2",
                        "--dry-run",
                        "--config", str(cfg_file),
                    ])
                finally:
                    sys.stdout = old_stdout

                self.assertEqual(ret, 0)
                mock_subproc.assert_not_called()
                output = captured_out.getvalue()
                self.assertIn("[DRY-RUN]", output)
                self.assertIn("python run_snowbench.py --mode upload", output)
                self.assertIn("--dry-run", output)
                # Ensure no reports created
                self.assertFalse(reports_dir.exists())

    def test_dry_run_non_interactive_download(self):
        """Dry-run non-interactive download should simulate download without creating folders or running tools."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")

            dl_dir = Path(tmpdir) / "downloads"
            with patch("subprocess.run") as mock_subproc:
                app = BenchmarkingApp(config_file=cfg_file)
                
                import io
                captured_out = io.StringIO()
                old_stdout = sys.stdout
                try:
                    sys.stdout = captured_out
                    ret = app.run([
                        "--mode", "download",
                        "--tools", "rclone",
                        "--buckets", "bench-sample-bucket",
                        "--download-dir", str(dl_dir),
                        "--warmup", "1",
                        "--runs", "2",
                        "--dry-run",
                        "--config", str(cfg_file),
                    ])
                finally:
                    sys.stdout = old_stdout

                self.assertEqual(ret, 0)
                mock_subproc.assert_not_called()
                output = captured_out.getvalue()
                self.assertIn("[DRY-RUN]", output)
                self.assertIn("--mode download", output)
                self.assertIn("--buckets bench-sample-bucket", output)
                self.assertIn("--dry-run", output)
                self.assertFalse((dl_dir / "bench-sample-bucket").exists())

    def test_dry_run_non_interactive_correctness(self):
        """Dry-run non-interactive correctness test should simulate verification and print repro command."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")

            with patch("subprocess.run") as mock_subproc:
                app = BenchmarkingApp(config_file=cfg_file)
                
                import io
                captured_out = io.StringIO()
                old_stdout = sys.stdout
                try:
                    sys.stdout = captured_out
                    ret = app.run([
                        "--mode", "correctness",
                        "--tools", "snowplowRust",
                        "--tests", "s3_testdata1",
                        "--mtime",
                        "--dry-run",
                        "--config", str(cfg_file),
                    ])
                finally:
                    sys.stdout = old_stdout

                self.assertEqual(ret, 0)
                mock_subproc.assert_not_called()
                output = captured_out.getvalue()
                self.assertIn("[DRY-RUN]", output)
                self.assertIn("Correctness test simulation completed successfully", output)
                self.assertIn("--mode correctness", output)
                self.assertIn("--mtime", output)
                self.assertIn("--dry-run", output)

    def test_dry_run_cli_flag_in_interactive_mode(self):
        """Passing --dry-run on CLI in interactive mode should activate dry-run mode without questionnaire asking for it."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "test_config.json"
            cfg_file.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")
            
            app = BenchmarkingApp(config_file=cfg_file)
            with patch("questionary.select") as mock_select, \
                 patch("questionary.checkbox") as mock_checkbox, \
                 patch("questionary.confirm") as mock_confirm, \
                 patch("questionary.text") as mock_text, \
                 patch("subprocess.run") as mock_subproc:

                # Confirmations:
                # 1. Use staging? -> False
                # 2. Add extra rust params? -> False
                mock_confirm.return_value.ask.side_effect = [False, False]
                mock_select.return_value.ask.return_value = "Upload"
                mock_checkbox.return_value.ask.side_effect = [
                    ["rclone"],  # tools
                    ["s3_testdata1"],  # tests
                ]
                mock_text.return_value.ask.side_effect = ["1", "2"]  # warmup, runs

                ret = app.run(["--config", str(cfg_file), "--dry-run", "--interactive"])
                self.assertEqual(ret, 0)
                self.assertTrue(app.dry_run)
                mock_subproc.assert_not_called()

    def test_dry_run_zero_files_or_dirs_created(self):
        """Confirm that no files or directories are created during a dry run."""
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_base = Path(tmpdir) / "snowbench_run"
            temp_base.mkdir()

            dummy_cfg = temp_base / "bench_config.json"
            dummy_cfg.write_text(json.dumps({
                "s3_access_key": "AKEY",
                "s3_secret_key": "SKEY",
                "s3_url": "https://s3.example.com",
                "bucket_suffix": "testrunsfx",
            }), encoding="utf-8")

            # Track initial items inside temp_base
            initial_items = set(temp_base.iterdir())

            with patch("snowBench.snowbench.BASE_DIR", temp_base), \
                 patch("snowBench.snowbench.TOOLS_DIR", temp_base / "tools"), \
                 patch("snowBench.snowbench.SNOWPLOW_DIR", temp_base / "snowplow"), \
                 patch("snowBench.snowbench.SNOWCOPY_DIR", temp_base / "snowcopy"), \
                 patch("snowBench.snowbench.REPORTS_DIR", temp_base / "reports"), \
                 patch("subprocess.run"):

                app = BenchmarkingApp(config_file=dummy_cfg)
                ret = app.run([
                    "--mode", "upload",
                    "--tools", "rclone", "s5cmd",
                    "--tests", "s3_testdata1",
                    "--warmup", "1",
                    "--runs", "2",
                    "--dry-run",
                    "--config", str(dummy_cfg),
                ])
                self.assertEqual(ret, 0)

            # Check that nothing new was written to temp_base
            after_items = set(temp_base.iterdir())
            self.assertEqual(initial_items, after_items)

    def test_rclone_variants_normalization(self):
        """Test normalization of rclone flavour names."""
        app = BenchmarkingApp()
        app.tools_paths["rclone"] = "/path/to/rclone"

        self.assertEqual(app.normalize_tool_name("rcloneVanilla"), "rcloneVanilla")
        self.assertEqual(app.normalize_tool_name("rclone-vanilla"), "rcloneVanilla")
        self.assertEqual(app.normalize_tool_name("rclone_vanilla"), "rcloneVanilla")
        self.assertEqual(app.normalize_tool_name("rcloneConcurrency"), "rcloneConcurrency")
        self.assertEqual(app.normalize_tool_name("rclone-concurrency"), "rcloneConcurrency")
        self.assertEqual(app.normalize_tool_name("rclone_concurrency"), "rcloneConcurrency")
        self.assertEqual(app.normalize_tool_name("rclone"), "rclone")

    def test_rclone_variants_benchmark_commands(self):
        """Verify distinct command parameters for rcloneVanilla vs rcloneConcurrency / rclone."""
        app = BenchmarkingApp()
        app.tools_paths["rclone"] = "/path/to/rclone"
        app.rclone_config_path = "/path/to/rclone.conf"
        app.os_type = "Linux"

        with patch("subprocess.run") as mock_subproc:
            mock_subproc.return_value.returncode = 0

            # Upload benchmark
            app.run_benchmark(
                test_name="test_upload",
                source="/tmp/src",
                tools=["rcloneVanilla", "rcloneConcurrency"],
                warmup=0,
                runs=1,
                report_dir=Path("/tmp"),
                mode="upload",
                bucket="test-bucket"
            )

            cmd_args = mock_subproc.call_args[0][0]
            # Verify vanilla command parameters
            vanilla_cmd = next(c for c in cmd_args if "--transfers 40" in c)
            self.assertIn("--s3-upload-concurrency 50", vanilla_cmd)
            self.assertNotIn("--s3-disable-checksum", vanilla_cmd)
            self.assertNotIn("--s3-disable-http2", vanilla_cmd)
            self.assertNotIn("--multi-thread-streams", vanilla_cmd)

            # Verify concurrency command parameters
            concurrent_cmd = next(c for c in cmd_args if "--s3-disable-checksum" in c)
            self.assertIn("--transfers 50", concurrent_cmd)
            self.assertIn("--s3-upload-concurrency 50", concurrent_cmd)
            self.assertIn("--s3-disable-http2", concurrent_cmd)
            self.assertIn("--multi-thread-streams 50", concurrent_cmd)

            # Download benchmark
            mock_subproc.reset_mock()
            app.run_benchmark(
                test_name="test_download",
                source="/tmp/dst",
                tools=["rcloneVanilla", "rcloneConcurrency"],
                warmup=0,
                runs=1,
                report_dir=Path("/tmp"),
                mode="download",
                bucket="test-bucket"
            )

            dl_cmd_args = mock_subproc.call_args[0][0]
            dl_vanilla = next(c for c in dl_cmd_args if "--transfers 40" in c)
            self.assertNotIn("--s3-disable-http2", dl_vanilla)
            self.assertNotIn("--multi-thread-streams", dl_vanilla)

            dl_concurrent = next(c for c in dl_cmd_args if "--multi-thread-streams 50" in c)
            self.assertIn("--transfers 50", dl_concurrent)
            self.assertIn("--s3-disable-http2", dl_concurrent)

    def test_rclone_variants_reproduction_command(self):
        """Verify reproduction command preserves rcloneVanilla and rcloneConcurrency tool names."""
        app = BenchmarkingApp()
        app.tools_paths["rclone"] = "/path/to/rclone"
        app._register_rclone_variants()

        cmd = app.generate_reproduction_command(
            mode="upload",
            tools=["rcloneVanilla", "rcloneConcurrency"],
            tests=["s3_testdata1"],
            warmup=1,
            runs=3,
        )

        self.assertIn("--tools rcloneVanilla rcloneConcurrency", cmd)

    def test_rclone_variants_single_exec(self):
        """Verify exec_single_upload and exec_single_download with rclone flavours."""
        app = BenchmarkingApp()
        app.tools_paths["rclone"] = "/path/to/rclone"
        app.rclone_config_path = "/path/to/rclone.conf"

        with patch.object(app, "_run_with_cred_retry") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)

            # Single upload with vanilla
            app.exec_single_upload("rcloneVanilla", "/tmp/src", "test-bucket")
            cmd_vanilla_up = mock_run.call_args[0][0]
            self.assertIn("--transfers 40", cmd_vanilla_up)
            self.assertNotIn("--s3-disable-checksum", cmd_vanilla_up)

            # Single upload with concurrency
            app.exec_single_upload("rcloneConcurrency", "/tmp/src", "test-bucket")
            cmd_concurrent_up = mock_run.call_args[0][0]
            self.assertIn("--transfers 50", cmd_concurrent_up)
            self.assertIn("--s3-disable-checksum", cmd_concurrent_up)

            # Single download with vanilla
            app.exec_single_download("rcloneVanilla", "test-bucket", "/tmp/dst")
            cmd_vanilla_dl = mock_run.call_args[0][0]
            self.assertIn("--transfers 40", cmd_vanilla_dl)
            self.assertNotIn("--s3-disable-http2", cmd_vanilla_dl)

            # Single download with concurrency
            app.exec_single_download("rcloneConcurrency", "test-bucket", "/tmp/dst")
            cmd_concurrent_dl = mock_run.call_args[0][0]
            self.assertIn("--transfers 50", cmd_concurrent_dl)
            self.assertIn("--s3-disable-http2", cmd_concurrent_dl)

    def test_snowcopy_benchmark_and_single_exec_commands(self):
        """Verify explicit 'cp' command is used in snowcopy upload and download operations."""
        app = BenchmarkingApp()
        app.tools_paths["snowcopy"] = "/path/to/snowcopy"
        app.os_type = "Linux"

        with patch("subprocess.run") as mock_subproc:
            mock_subproc.return_value.returncode = 0

            # Upload benchmark
            app.snowcopy_param_sets = ["--concurrency 50"]
            app.include_default_snowcopy = True
            app.run_benchmark(
                test_name="test_snowcopy_upload",
                source="/tmp/src",
                tools=["snowcopy"],
                warmup=0,
                runs=1,
                report_dir=Path("/tmp"),
                mode="upload",
                bucket="test-bucket"
            )

            cmd_args = mock_subproc.call_args[0][0]
            default_cmd = next(c for c in cmd_args if 'cp "/tmp/src" lumio:test-bucket' in c)
            self.assertIn('"/path/to/snowcopy"', default_cmd)
            self.assertIn('--config', default_cmd)
            param_cmd = next(c for c in cmd_args if 'cp --concurrency 50 "/tmp/src" lumio:test-bucket' in c)
            self.assertIn('"/path/to/snowcopy"', param_cmd)

            # Download benchmark
            mock_subproc.reset_mock()
            app.run_benchmark(
                test_name="test_snowcopy_download",
                source="/tmp/dst",
                tools=["snowcopy"],
                warmup=0,
                runs=1,
                report_dir=Path("/tmp"),
                mode="download",
                bucket="test-bucket"
            )

            dl_cmd_args = mock_subproc.call_args[0][0]
            dl_cmd = next(c for c in dl_cmd_args if 'cp lumio:test-bucket "/tmp/dst"' in c)
            self.assertIn('"/path/to/snowcopy"', dl_cmd)
            self.assertIn('--config', dl_cmd)

        with patch.object(app, "_run_with_cred_retry") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)

            # Single upload
            app.exec_single_upload("snowcopy", "/tmp/src", "test-bucket")
            cmd_up = mock_run.call_args[0][0]
            self.assertIn('cp "/tmp/src" lumio:test-bucket', cmd_up)

            # Single download
            app.exec_single_download("snowcopy", "test-bucket", "/tmp/dst")
            cmd_dl = mock_run.call_args[0][0]
            self.assertIn('cp lumio:test-bucket "/tmp/dst"', cmd_dl)

    def test_purge_bucket_with_snowcopy(self):
        """Verify purge_bucket uses snowcopy rm when snowcopy is available."""
        app = BenchmarkingApp()
        app.tools_paths["snowcopy"] = "/path/to/snowcopy"
        app.tools_paths["rclone"] = "/path/to/rclone"
        app.config["bucket_suffix"] = "testsuffix"

        with patch.object(app, "_run_with_cred_retry") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            app.purge_bucket()

            self.assertTrue(mock_run.called)
            cmd_args = mock_run.call_args[0][0]
            self.assertEqual(cmd_args[0], "/path/to/snowcopy")
            self.assertIn("rm", cmd_args)
            self.assertEqual(cmd_args[-1], f"lumio:{app.get_bucket_name()}")

    def test_purge_bucket_fallback_to_rclone(self):
        """Verify purge_bucket falls back to rclone purge when snowcopy is not available."""
        app = BenchmarkingApp()
        app.tools_paths["snowcopy"] = None
        app.tools_paths["rclone"] = "/path/to/rclone"
        app.rclone_config_path = "/path/to/rclone.conf"
        app.config["bucket_suffix"] = "testsuffix"

        with patch.object(app, "bucket_exists", return_value=True), \
             patch.object(app, "_run_with_cred_retry") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            app.purge_bucket()

            self.assertTrue(mock_run.called)
            cmd_args = mock_run.call_args[0][0]
            self.assertEqual(cmd_args[0], "/path/to/rclone")
            self.assertIn("purge", cmd_args)
            self.assertEqual(cmd_args[-1], f"lumio:{app.get_bucket_name()}")


if __name__ == "__main__":
    unittest.main()
