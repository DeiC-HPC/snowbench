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


if __name__ == "__main__":
    unittest.main()
