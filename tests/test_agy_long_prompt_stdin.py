"""Unit tests for AntigravityCLIAgent long-prompt stream-json stdin transport and WinError 206 fallback."""

from __future__ import annotations

import errno
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Dict, List, Optional
from unittest.mock import MagicMock, patch

from bp2sw.antigravity_agent import (
    AntigravityCLIAgent,
    _AGY_MAX_CMDLINE_CHARS,
    _AGY_STREAM_STDIN_PROMPT_THRESHOLD,
    _build_stream_json_user_input,
    _extract_stream_json_envelope,
    _is_cmdline_too_long_oserror,
    _should_use_stream_json_stdin,
)
from bp2sw.config import AppConfig


def _make_fake_proc(stdout_s: str, stderr_s: str = "", returncode: int = 0) -> MagicMock:
    proc = MagicMock()
    proc.returncode = returncode
    proc.pid = 424242
    proc.poll.return_value = returncode
    proc.communicate.return_value = (stdout_s, stderr_s)
    return proc


def _make_ndjson(*events: dict) -> str:
    return "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + "\n"


class TestAgyLongPromptStdin(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_stagger = AntigravityCLIAgent._spawn_stagger_s
        self._orig_last_spawn = AntigravityCLIAgent._last_spawn_monotonic
        AntigravityCLIAgent._spawn_stagger_s = 0.0
        AntigravityCLIAgent._last_spawn_monotonic = 0.0
        AntigravityCLIAgent.reset_cancel()

    def tearDown(self) -> None:
        AntigravityCLIAgent._spawn_stagger_s = self._orig_stagger
        AntigravityCLIAgent._last_spawn_monotonic = self._orig_last_spawn
        AntigravityCLIAgent.reset_cancel()

    def test_short_prompt_uses_dash_p_and_json_format(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            agent = AntigravityCLIAgent(AppConfig(output_dir=td), ignore_global_cancel=True)
            prompt = "Analyze simple bracket"
            self.assertLess(len(prompt), _AGY_STREAM_STDIN_PROMPT_THRESHOLD)

            captured: Dict[str, object] = {}
            fake_proc = _make_fake_proc(
                json.dumps(
                    {
                        "conversation_id": "conv-short",
                        "status": "SUCCESS",
                        "structured_output": {"drawing_number": "DWG-001"},
                        "duration_seconds": 1.25,
                        "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                    }
                )
            )

            def _fake_popen(cmd: List[str], **kwargs: object) -> MagicMock:
                captured["cmd"] = list(cmd)
                captured["stdin"] = kwargs.get("stdin")
                return fake_proc

            with patch.object(agent, "resolve_cli", return_value="agy.exe"), patch(
                "bp2sw.antigravity_agent.subprocess.Popen", side_effect=_fake_popen
            ):
                result = agent._run_agy(prompt, schema, [td])

            self.assertEqual(result, {"drawing_number": "DWG-001"})
            cmd = captured["cmd"]
            assert isinstance(cmd, list)
            self.assertIn("-p", cmd)
            self.assertEqual(cmd[cmd.index("-p") + 1], prompt)
            self.assertEqual(cmd[cmd.index("--output-format") + 1], "json")
            self.assertNotIn("--input-format", cmd)
            self.assertIsNone(captured["stdin"])
            self.assertEqual(fake_proc.communicate.call_count, 1)
            self.assertNotIn("input", fake_proc.communicate.call_args.kwargs)
            self.assertGreaterEqual(fake_proc.communicate.call_args.kwargs.get("timeout", 0), 240)

            usage = agent.consume_usage()
            self.assertEqual(usage.input_tokens, 100)
            self.assertEqual(usage.output_tokens, 20)
            self.assertEqual(usage.total_tokens, 120)
            self.assertAlmostEqual(usage.duration_sec, 1.25, places=3)

    def test_long_prompt_switches_to_stream_json_stdin_and_ignores_decoy_fence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            agent = AntigravityCLIAgent(AppConfig(output_dir=td), ignore_global_cancel=True)
            prompt = "SPEC_PAYLOAD=" + ("A" * 38000) + "\n中文描述末尾"
            self.assertGreaterEqual(len(prompt), 38000)

            ndjson_out = _make_ndjson(
                {"event": "init", "conversation_id": "conv-long"},
                {
                    "event": "step_update",
                    "delta": 'Drafting...\n```json\n{"decoy": true, "bad": 999}\n```\n',
                },
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-long",
                        "status": "SUCCESS",
                        "response": '```json\n{"decoy": true}\n```',
                        "structured_output": {"drawing_number": "DWG-LONG", "ok": True},
                        "duration_seconds": 12.75,
                        "num_turns": 2,
                        "usage": {
                            "input_tokens": 5432,
                            "output_tokens": 678,
                            "thinking_tokens": 321,
                            "cache_read_tokens": 1000,
                            "total_tokens": 7431,
                        },
                    },
                },
            )
            ndjson_with_noise = "non-json diagnostic line\n{malformed json\n" + ndjson_out

            captured: Dict[str, object] = {}
            fake_proc = _make_fake_proc(ndjson_with_noise)

            def _fake_popen(cmd: List[str], **kwargs: object) -> MagicMock:
                captured["cmd"] = list(cmd)
                captured["stdin"] = kwargs.get("stdin")
                return fake_proc

            with patch.object(agent, "resolve_cli", return_value="agy.exe"), patch(
                "bp2sw.antigravity_agent.subprocess.Popen", side_effect=_fake_popen
            ):
                result = agent._run_agy(prompt, schema, [td])

            self.assertEqual(result, {"drawing_number": "DWG-LONG", "ok": True})
            self.assertNotIn("decoy", result)

            cmd = captured["cmd"]
            assert isinstance(cmd, list)
            self.assertNotIn("-p", cmd)
            self.assertEqual(cmd[cmd.index("--input-format") + 1], "stream-json")
            self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
            self.assertEqual(captured["stdin"], subprocess.PIPE)

            sent_input = fake_proc.communicate.call_args.kwargs.get("input")
            self.assertIsInstance(sent_input, str)
            assert isinstance(sent_input, str)
            self.assertTrue(sent_input.endswith("\n"))
            self.assertEqual(sent_input.count("\n"), 1)
            self.assertEqual(sent_input, _build_stream_json_user_input(prompt))
            parsed_in = json.loads(sent_input)
            self.assertEqual(parsed_in, {"event": "user", "message": {"content": prompt}})

            usage = agent.consume_usage()
            self.assertEqual(usage.input_tokens, 5432)
            self.assertEqual(usage.output_tokens, 678)
            self.assertEqual(usage.thinking_tokens, 321)
            self.assertEqual(usage.cache_read_tokens, 1000)
            self.assertEqual(usage.total_tokens, 7431)
            self.assertAlmostEqual(usage.duration_sec, 12.75, places=3)

    def test_winerror_206_and_e2big_fallback_retries_with_stream_json_stdin(self) -> None:
        win_err = OSError(errno.EINVAL, "The filename or extension is too long")
        setattr(win_err, "winerror", 206)
        e2big_err = OSError(errno.E2BIG, "Argument list too long")
        other_err = OSError(errno.ENOENT, "File not found")

        self.assertTrue(_is_cmdline_too_long_oserror(win_err))
        self.assertTrue(_is_cmdline_too_long_oserror(e2big_err))
        self.assertFalse(_is_cmdline_too_long_oserror(other_err))

        cases = [("winerror_206", win_err), ("errno_e2big", e2big_err)]
        for label, exc_to_raise in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                schema = Path(td) / "schema.json"
                schema.write_text("{}", encoding="utf-8")
                agent = AntigravityCLIAgent(AppConfig(output_dir=td), ignore_global_cancel=True)
                progress_msgs: List[str] = []
                prompt = "short prompt triggering fallback"

                seen_cmds: List[List[str]] = []
                seen_stdins: List[object] = []
                ok_proc = _make_fake_proc(
                    _make_ndjson(
                        {"event": "init", "conversation_id": f"conv-{label}"},
                        {
                            "event": "result",
                            "result": {
                                "status": "SUCCESS",
                                "structured_output": {"fallback_case": label},
                                "duration_seconds": 0.5,
                                "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
                            },
                        },
                    )
                )

                def _fake_popen(cmd: List[str], **kwargs: object) -> MagicMock:
                    seen_cmds.append(list(cmd))
                    seen_stdins.append(kwargs.get("stdin"))
                    if len(seen_cmds) == 1:
                        raise exc_to_raise
                    return ok_proc

                with patch.object(agent, "resolve_cli", return_value="agy.exe"), patch.object(
                    agent, "_wait_for_spawn_slot"
                ) as mock_slot, patch.object(
                    agent, "_sleep_interruptible"
                ) as mock_sleep, patch(
                    "bp2sw.antigravity_agent.subprocess.Popen", side_effect=_fake_popen
                ):
                    result = agent._run_agy(
                        prompt,
                        schema,
                        [td],
                        progress_cb=progress_msgs.append,
                    )

                self.assertEqual(result, {"fallback_case": label})
                self.assertEqual(len(seen_cmds), 2)
                self.assertIn("-p", seen_cmds[0])
                self.assertIsNone(seen_stdins[0])
                self.assertNotIn("-p", seen_cmds[1])
                self.assertEqual(seen_cmds[1][seen_cmds[1].index("--input-format") + 1], "stream-json")
                self.assertEqual(seen_cmds[1][seen_cmds[1].index("--output-format") + 1], "stream-json")
                self.assertEqual(seen_stdins[1], subprocess.PIPE)
                self.assertEqual(mock_slot.call_count, 1)
                mock_sleep.assert_not_called()
                self.assertTrue(any("stdin" in m for m in progress_msgs))
                self.assertEqual(len(AntigravityCLIAgent._active_procs), 0)

        # Unrelated OSError must propagate without retrying.
        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            agent = AntigravityCLIAgent(AppConfig(output_dir=td), ignore_global_cancel=True)
            with patch.object(agent, "resolve_cli", return_value="agy.exe"), patch(
                "bp2sw.antigravity_agent.subprocess.Popen", side_effect=other_err
            ) as mock_popen:
                with self.assertRaises(OSError) as ctx:
                    agent._run_agy("short", schema, [td])
            self.assertEqual(ctx.exception.errno, errno.ENOENT)
            self.assertEqual(mock_popen.call_count, 1)

    def test_stream_json_error_status_missing_result_and_nonzero_exit_record_usage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            long_prompt = "P" * (_AGY_STREAM_STDIN_PROMPT_THRESHOLD + 50)

            # 1. result event with status ERROR raises RuntimeError and records usage.
            agent = AntigravityCLIAgent(AppConfig(output_dir=td), ignore_global_cancel=True)
            err_result_stdout = _make_ndjson(
                {"event": "init", "conversation_id": "c1"},
                {
                    "event": "result",
                    "result": {
                        "status": "ERROR",
                        "error": "schema validation failed",
                        "duration_seconds": 3.0,
                        "usage": {"input_tokens": 200, "output_tokens": 30, "total_tokens": 230},
                    },
                },
            )
            with patch.object(agent, "resolve_cli", return_value="agy.exe"), patch(
                "bp2sw.antigravity_agent.subprocess.Popen",
                return_value=_make_fake_proc(err_result_stdout),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    agent._run_agy(long_prompt, schema, [td])
            self.assertIn("ERROR", str(ctx.exception))
            self.assertIn("schema validation failed", str(ctx.exception))
            u1 = agent.consume_usage()
            self.assertEqual(u1.input_tokens, 200)
            self.assertEqual(u1.output_tokens, 30)
            self.assertEqual(u1.total_tokens, 230)

            # 2. Non-zero exit code with NDJSON result event records usage.
            nz_stdout = _make_ndjson(
                {"event": "init", "conversation_id": "c2"},
                {
                    "event": "result",
                    "result": {
                        "status": "ERROR",
                        "error": "cli aborted",
                        "duration_seconds": 4.5,
                        "usage": {"input_tokens": 300, "output_tokens": 40, "total_tokens": 340},
                    },
                },
            )
            with patch.object(agent, "resolve_cli", return_value="agy.exe"), patch(
                "bp2sw.antigravity_agent.subprocess.Popen",
                return_value=_make_fake_proc(nz_stdout, stderr_s="boom", returncode=2),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    agent._run_agy(long_prompt, schema, [td])
            self.assertIn("exit 2", str(ctx.exception))
            u2 = agent.consume_usage()
            self.assertEqual(u2.input_tokens, 300)
            self.assertEqual(u2.output_tokens, 40)
            self.assertEqual(u2.total_tokens, 340)

            # 3. event="error" without result event raises RuntimeError.
            ev_err_stdout = _make_ndjson(
                {"event": "init", "conversation_id": "c3"},
                {"event": "error", "message": "transport interrupted"},
            )
            env = _extract_stream_json_envelope(ev_err_stdout)
            self.assertEqual(env, {"status": "ERROR", "error": "transport interrupted"})
            with patch.object(agent, "resolve_cli", return_value="agy.exe"), patch(
                "bp2sw.antigravity_agent.subprocess.Popen",
                return_value=_make_fake_proc(ev_err_stdout),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    agent._run_agy(long_prompt, schema, [td])
            self.assertIn("transport interrupted", str(ctx.exception))
            u3 = agent.consume_usage()
            self.assertEqual(u3.call_count, 1)
            self.assertEqual(u3.total_tokens, 0)

            # 4. init + step_update with decoy fence and NO result event raises missing-result RuntimeError.
            missing_result_stdout = _make_ndjson(
                {"event": "init", "conversation_id": "c4"},
                {
                    "event": "step_update",
                    "delta": '```json\n{"decoy": true, "usage": {"input_tokens": 999}}\n```',
                },
            )
            self.assertIsNone(_extract_stream_json_envelope(missing_result_stdout))
            with patch.object(agent, "resolve_cli", return_value="agy.exe"), patch(
                "bp2sw.antigravity_agent.subprocess.Popen",
                return_value=_make_fake_proc(missing_result_stdout),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    agent._run_agy(long_prompt, schema, [td])
            self.assertIn("未返回最终 result 事件", str(ctx.exception))
            self.assertEqual(agent.consume_usage().call_count, 0)

            # Non-zero exit missing result event must not record decoy usage either.
            agent._try_record_usage_from_stdout(missing_result_stdout, stream_json=True)
            self.assertEqual(agent.consume_usage().call_count, 0)

    def test_stream_json_response_string_fallback_without_structured_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agent = AntigravityCLIAgent(AppConfig(output_dir=td), ignore_global_cancel=True)
            ndjson = _make_ndjson(
                {"event": "init", "conversation_id": "conv-resp"},
                {"event": "step_update", "delta": '```json\n{"decoy": true}\n```'},
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-resp",
                        "status": "SUCCESS",
                        "response": 'Here is the result:\n```json\n{"drawing_number": "DWG-RESP", "qty": 4}\n```',
                        "duration_seconds": 6.4,
                        "usage": {
                            "input_tokens": 410,
                            "output_tokens": 90,
                            "total_tokens": 500,
                        },
                    },
                },
            )
            payload, usage = agent._extract_json_and_usage_from_cli_stdout(
                ndjson,
                model_name="test-model",
                stream_json=True,
            )
            self.assertEqual(payload, {"drawing_number": "DWG-RESP", "qty": 4})
            self.assertEqual(usage.input_tokens, 410)
            self.assertEqual(usage.output_tokens, 90)
            self.assertEqual(usage.total_tokens, 500)
            self.assertAlmostEqual(usage.duration_sec, 6.4, places=3)
            self.assertEqual(usage.model_used, "test-model")

    def test_cmdline_length_helper_triggers_on_long_add_dirs_even_with_short_prompt(self) -> None:
        short_prompt = "ok"
        self.assertLess(len(short_prompt), _AGY_STREAM_STDIN_PROMPT_THRESHOLD)

        base_args = ["agy.exe", "--output-format", "json", "--json-schema", "schema.json"]
        self.assertFalse(_should_use_stream_json_stdin(base_args, short_prompt))

        long_flags = list(base_args)
        while len(subprocess.list2cmdline(long_flags + ["-p", short_prompt])) < _AGY_MAX_CMDLINE_CHARS:
            long_flags.extend(["--add-dir", "C:\\fake_dir\\" + ("x" * 180)])
        self.assertTrue(_should_use_stream_json_stdin(long_flags, short_prompt))

        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            agent = AntigravityCLIAgent(AppConfig(output_dir=td), ignore_global_cancel=True)
            long_dirs = [f"C:\\fake_add_dir_{i}\\" + ("d" * 180) for i in range(70)]
            captured: Dict[str, Optional[List[str]]] = {"cmd": None}
            fake_proc = _make_fake_proc(
                _make_ndjson(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "structured_output": {"via_stdin": True},
                        },
                    }
                )
            )

            def _fake_popen(cmd: List[str], **kwargs: object) -> MagicMock:
                captured["cmd"] = list(cmd)
                self.assertEqual(kwargs.get("stdin"), subprocess.PIPE)
                return fake_proc

            with patch.object(agent, "resolve_cli", return_value="agy.exe"), patch(
                "bp2sw.antigravity_agent.os.path.isdir", return_value=True
            ), patch("bp2sw.antigravity_agent.subprocess.Popen", side_effect=_fake_popen):
                result = agent._run_agy(short_prompt, schema, long_dirs)

            self.assertEqual(result, {"via_stdin": True})
            cmd = captured["cmd"]
            assert cmd is not None
            self.assertNotIn("-p", cmd)
            self.assertEqual(cmd[cmd.index("--input-format") + 1], "stream-json")
            self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")

    def test_single_line_ndjson_result_error_and_unicode_line_separators(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agent = AntigravityCLIAgent(AppConfig(output_dir=td), ignore_global_cancel=True)
            single_result = (
                '{"event":"result","result":{"status":"SUCCESS",'
                '"structured_output":{"drawing_number":"DWG-1LINE","note":"a\u2028b\u2029c"},'
                '"duration_seconds":2.5,'
                '"usage":{"input_tokens":50,"output_tokens":15,"total_tokens":65}}}'
            )
            single_error = '{"event":"error","message":"single-line failure"}'

            for flag in (True, False):
                with self.subTest(kind="result", stream_json=flag):
                    payload, usage = agent._extract_json_and_usage_from_cli_stdout(
                        single_result,
                        model_name="m1",
                        stream_json=flag,
                    )
                    self.assertEqual(
                        payload,
                        {"drawing_number": "DWG-1LINE", "note": "a\u2028b\u2029c"},
                    )
                    self.assertEqual(usage.input_tokens, 50)
                    self.assertEqual(usage.output_tokens, 15)
                    self.assertEqual(usage.total_tokens, 65)
                    self.assertAlmostEqual(usage.duration_sec, 2.5, places=3)

                    agent._try_record_usage_from_stdout(
                        single_result, model_name="m1", stream_json=flag
                    )
                    rec = agent.consume_usage()
                    self.assertEqual(rec.total_tokens, 65)

                with self.subTest(kind="error", stream_json=flag):
                    with self.assertRaises(RuntimeError) as ctx:
                        agent._extract_json_and_usage_from_cli_stdout(
                            single_error,
                            model_name="m1",
                            stream_json=flag,
                        )
                    self.assertIn("single-line failure", str(ctx.exception))

            self.assertEqual(
                agent._extract_json_from_cli_stdout(single_result),
                {"drawing_number": "DWG-1LINE", "note": "a\u2028b\u2029c"},
            )

    def test_stream_stdin_watchdog_kills_hung_child_and_reports_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agent = AntigravityCLIAgent(AppConfig(output_dir=td), ignore_global_cancel=True)
            big_payload = _build_stream_json_user_input("X" * 200_000)

            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            t0 = time.monotonic()
            timed_out_flag = False
            raised_timeout = False
            try:
                try:
                    _out, _err, _elapsed, timed_out_flag = agent._communicate_agy_proc(
                        proc,
                        stdin_payload=big_payload,
                        timeout_s=0.4,
                        cancel_event=None,
                        use_stream_stdin=True,
                    )
                except RuntimeError as exc:
                    self.assertIn("超时", str(exc))
                    raised_timeout = True
                elapsed = time.monotonic() - t0
                self.assertTrue(raised_timeout or timed_out_flag)
                self.assertLess(elapsed, 2.5)
                self.assertIsNotNone(proc.poll())
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2)
                for s in (proc.stdin, proc.stdout, proc.stderr):
                    if s is not None:
                        try:
                            s.close()
                        except (OSError, ValueError):
                            pass

            # Verify _run_agy checks timed_out_flag before proc.returncode != 0
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            fake_proc = _make_fake_proc("", stderr_s="killed", returncode=1)
            with patch.object(agent, "resolve_cli", return_value="agy.exe"), patch(
                "bp2sw.antigravity_agent.subprocess.Popen", return_value=fake_proc
            ), patch.object(
                agent, "_communicate_agy_proc", return_value=("", "killed", 0.4, True)
            ), patch.object(
                agent, "_sleep_interruptible", return_value=True
            ) as mock_sleep:
                with self.assertRaises(RuntimeError) as ctx:
                    agent._run_agy("Y" * (_AGY_STREAM_STDIN_PROMPT_THRESHOLD + 10), schema, [td])
            self.assertIn("超时", str(ctx.exception))
            self.assertEqual(mock_sleep.call_count, 1)

            # Verify BrokenPipeError during active cancellation raises clean cancel RuntimeError
            cancel_ev = threading.Event()
            cancel_ev.set()
            pipe_proc = MagicMock()
            pipe_proc.poll.return_value = None
            pipe_proc.stdin = MagicMock()
            pipe_proc.stdout = MagicMock()
            pipe_proc.stderr = MagicMock()
            pipe_proc.communicate.side_effect = BrokenPipeError("broken pipe")
            with self.assertRaises(RuntimeError) as ctx:
                agent._communicate_agy_proc(
                    pipe_proc,
                    stdin_payload=big_payload,
                    timeout_s=5.0,
                    cancel_event=cancel_ev,
                    use_stream_stdin=True,
                )
            self.assertIn("取消", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
