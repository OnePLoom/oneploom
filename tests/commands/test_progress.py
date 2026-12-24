import io
import os
import re
import threading
import time
import unittest
from unittest.mock import patch

from oneploom.commands.progress import Progress
from oneploom.commands.prompts import show
from oneploom.errors import Problem
from oneploom.installation.progress import TaskProgress


class Terminal(io.StringIO):
    encoding = "utf-8"

    def __init__(self):
        super().__init__()
        self.refreshed = threading.Event()
        self.fail = False

    def isatty(self):
        return True

    def fileno(self):
        return 1

    def write(self, value):
        if self.fail:
            raise OSError("private output detail")
        result = super().write(value)
        if "\r" in value:
            self.refreshed.set()
        return result


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"CI": "", "TERM": "xterm"}))
        self.enterContext(patch("os.get_terminal_size", return_value=os.terminal_size((80, 25))))

    def test_narrow_screen_preserves_paths_and_never_runs_control_sequences(self):
        output = Terminal()
        path = "  위치: C:\\긴 프로젝트\\" + "문서" * 11 + "\\AGENTS.md"
        with patch("os.get_terminal_size", return_value=os.terminal_size((28, 25))):
            show(output, path, "끝\x1b[2J")
        *lines, final = output.getvalue().splitlines()
        self.assertGreater(len(lines), 1)
        self.assertTrue(all(line.startswith("    ") for line in lines[1:]))
        self.assertEqual(lines[0] + "".join(line[4:] for line in lines[1:]), path)
        self.assertNotIn("\x1b", final)
        redirected = io.StringIO()
        show(redirected, path)
        self.assertEqual(redirected.getvalue(), path + "\n")

    def test_redirected_output_has_stage_boundaries_without_per_file_lines(self):
        output = io.StringIO()
        with Progress(output) as progress:
            for count in range(101):
                progress.update("파일 준비", count, 100)
            progress.update("파일 준비", 100, 100, finished=True)
            progress.update("최종 확인")
            progress.update("최종 확인", finished=True)
        result = output.getvalue()
        self.assertEqual(len(result.splitlines()), 4)
        self.assertIn("파일 준비: 100/100개 완료", result)
        self.assertIn("최종 확인: 완료", result)
        self.assertNotIn("\r", result)
        self.assertNotIn("\x1b", result)

    def test_live_count_and_unknown_work_stop_before_next_output(self):
        output = Terminal()
        with Progress(output) as progress:
            progress.update("파일 준비", 1, 4)
            self.assertTrue(output.refreshed.wait(2))
            self.assertIn("1/4개", output.getvalue())
            self.assertIn("[▊▊▊▊▊░░░░░░░░░░░░░░░]", output.getvalue())
            progress.update("파일 준비", 4, 4, finished=True)
            progress.update("실행 환경 확인")
            output.refreshed.clear()
            self.assertTrue(output.refreshed.wait(2))
            progress.update("실행 환경 확인", finished=True)
        output.write("사용자 질문\n")
        saved = output.getvalue()
        self.assertFalse(any(t.name == "oneploom-progress" for t in threading.enumerate()))
        self.assertTrue(saved.endswith("사용자 질문\n"))
        self.assertIn("25%", saved)
        self.assertIn("100%", saved)
        self.assertIn("파일 준비: 4/4개 완료", saved)

    def test_unknown_total_spins_without_claiming_fraction_or_remaining_time(self):
        output = Terminal()
        with Progress(output) as progress:
            progress.update("환경 생성")
            self.assertTrue(output.refreshed.wait(2))
            first = output.getvalue()
            output.refreshed.clear()
            self.assertTrue(output.refreshed.wait(2))
            self.assertIn("⠋    환경 생성", first)
            self.assertIn("⠙    환경 생성", output.getvalue())
            self.assertNotIn("[", output.getvalue())
        self.assertIn("환경 생성: 미완료", output.getvalue())
        self.assertNotIn("%", output.getvalue())
        self.assertNotIn("남은", output.getvalue())

    def test_fractional_blocks_change_at_each_percent_without_false_completion(self):
        output = Terminal()
        with patch("threading.Thread"), Progress(output) as progress:
            for percent in range(100):
                progress.update("파일 확인", percent, 100)
                progress._write()
            bars = re.findall(r"\[([^]]+)\]", output.getvalue())
            self.assertEqual(len(set(bars)), 100)
            self.assertTrue(all(len(bar) == 20 for bar in bars))
            self.assertEqual(bars[0], "░" * 20)
            self.assertEqual(bars[1], "▏" + "░" * 19)
            self.assertEqual(bars[5], "▊" + "░" * 19)
            self.assertNotEqual(bars[-1], "▊" * 20)
            progress.update("파일 확인", 100, 100)
            progress._write()
            self.assertNotIn("[" + "▊" * 20 + "]", output.getvalue())
            progress.update("파일 확인", 100, 100, finished=True)
        self.assertIn("[" + "▊" * 20 + "]", output.getvalue())

    def test_known_total_uses_actual_fraction_inside_the_integer_percentage(self):
        output = Terminal()
        with patch("threading.Thread"), Progress(output) as progress:
            progress.update("파일 확인", 100, 1000)
            progress._write()
            progress.update("파일 확인", 109, 1000)
            progress._write()
            bars = re.findall(r"\[([^]]+)\]", output.getvalue())
            self.assertNotEqual(bars[0], bars[1])
            self.assertEqual(output.getvalue().count("10%"), 2)
            progress.update("파일 확인", 1000, 1000, finished=True)

    def test_legacy_encoding_uses_ascii_without_reconfiguring_the_stream(self):
        for encoding in ("cp949", "ascii", None, "unknown-codec"):
            with self.subTest(encoding=encoding):
                output = Terminal()
                output.encoding = encoding
                with patch("threading.Thread"), Progress(output) as progress:
                    progress.update("파일 확인", 1, 4)
                    progress._write()
                    self.assertIn("[=====               ]", output.getvalue())
                    progress.update("파일 확인", 4, 4, finished=True)
                    progress.update("환경 생성")
                    progress._write()
                    progress._write()
                    self.assertIn("|    환경 생성", output.getvalue())
                    self.assertIn("/    환경 생성", output.getvalue())
                    progress.update("환경 생성", finished=True)
                self.assertEqual(output.encoding, encoding)
                self.assertFalse(any(char in output.getvalue() for char in "▊░▏⠋⠙"))
                self.assertNotIn("\x1b", output.getvalue())

    def test_zero_fast_disabled_and_never_started_do_not_delay_or_invent_work(self):
        for enabled, total in ((True, 0), (False, 4)):
            output = Terminal()
            with patch("threading.Thread") as worker:
                with Progress(output, enabled=enabled) as progress:
                    progress.update("파일 확인", 0, total, finished=total == 0)
                if not enabled:
                    worker.assert_not_called()
                    self.assertEqual(output.getvalue(), "")
                else:
                    self.assertIn("0/0개 완료", output.getvalue())
                    self.assertIn("100%", output.getvalue())
        output = Terminal()
        with Progress(output):
            pass
        self.assertEqual(output.getvalue(), "")

    def test_exception_and_keyboard_interrupt_preserve_partial_counts(self):
        for error in (RuntimeError("operation failed"), KeyboardInterrupt()):
            output = Terminal()
            with self.assertRaises(type(error)):
                with Progress(output) as progress:
                    progress.update("파일 준비", 2, 5)
                    raise error
            self.assertIn("2/5개 중단", output.getvalue())
            self.assertNotIn("완료", output.getvalue())
            self.assertFalse(any(t.name == "oneploom-progress" for t in threading.enumerate()))

    def test_missing_observations_are_not_displayed_as_complete(self):
        output = io.StringIO()
        with Progress(output) as progress:
            progress.update("파일 확인", 1, 3)
        self.assertIn("1/3개 미완료", output.getvalue())

    def test_narrow_resizing_terminal_and_control_characters(self):
        output = Terminal()
        with patch("os.get_terminal_size", return_value=os.terminal_size((15, 20))):
            with Progress(output) as progress:
                progress.update("한글\n\x1b실행 상태", 1, 5)
                self.assertTrue(output.refreshed.wait(2))
                with patch("os.get_terminal_size", return_value=os.terminal_size((5, 20))):
                    output.refreshed.clear()
                    self.assertTrue(output.refreshed.wait(2))
                progress.update("한글\n\x1b실행 상태", 5, 5, finished=True)
        result = output.getvalue()
        self.assertNotIn("\x1b", result)
        self.assertIn("한글  실행 상태: 5/5개 완료", result)
        self.assertEqual(result.count("\n"), 1)

    def test_ci_and_dumb_terminal_have_no_animation(self):
        for setting in ({"CI": "true"}, {"TERM": "dumb"}):
            with patch.dict(os.environ, setting), patch("threading.Thread") as worker:
                output = Terminal()
                with Progress(output) as progress:
                    progress.update("실행 중")
                worker.assert_not_called()
                self.assertNotIn("\r", output.getvalue())

    def test_failed_output_keeps_original_failure_and_does_not_reveal_details(self):
        output = Terminal()
        with self.assertRaises(Problem) as caught:
            with Progress(output) as progress:
                progress.update("설치")
                output.fail = True
        self.assertEqual(caught.exception.reason, "progress_output_failed")
        self.assertNotIn("private", str(caught.exception))
        with self.assertRaisesRegex(RuntimeError, "operation failed"):
            with Progress(output) as progress:
                progress.update("설치")
                raise RuntimeError("operation failed")

    def test_background_output_failure_is_reported_at_exit(self):
        output = Terminal()
        with self.assertRaises(Problem):
            with Progress(output) as progress:
                progress.update("설치")
                self.assertTrue(output.refreshed.wait(2))
                output.fail = True
                time.sleep(0.3)
        self.assertFalse(any(t.name == "oneploom-progress" for t in threading.enumerate()))

    def test_many_observations_do_not_write_at_event_frequency(self):
        output = Terminal()
        with Progress(output) as progress:
            for count in range(10001):
                progress.update("파일 확인", count, 10000)
            progress.update("파일 확인", 10000, 10000, finished=True)
        self.assertIn("10000/10000개 완료", output.getvalue())
        self.assertLess(output.getvalue().count("\r"), 20)

    def test_each_task_has_its_own_fraction_and_completes_at_100(self):
        output = Terminal()
        with Progress(output) as display:
            tasks = TaskProgress(display.update)
            tasks.update("환경 준비")
            tasks.complete()
            tasks.update("파일 확인", 58, 117)
            output.refreshed.clear()
            self.assertTrue(output.refreshed.wait(2))
            self.assertIn("49% 파일 확인: 58/117개", output.getvalue())
            tasks.update("파일 확인", 117, 117)
            tasks.complete()
            tasks.update("명령 검사", 1, 3)
            output.refreshed.clear()
            self.assertTrue(output.refreshed.wait(2))
            self.assertIn("33% 명령 검사: 1/3개", output.getvalue())
            tasks.update("명령 검사", 3, 3)
            tasks.complete()
            tasks.update("등록 확인")
            tasks.complete()
        result = output.getvalue()
        self.assertEqual(result.count("100%"), 4)
        self.assertIn("100% 환경 준비: 완료", result)
        self.assertIn("100% 파일 확인: 117/117개 완료", result)
        self.assertIn("100% 명령 검사: 3/3개 완료", result)
        self.assertIn("100% 등록 확인: 완료", result)
        self.assertFalse(any(t.name == "oneploom-progress" for t in threading.enumerate()))

    def test_unmeasured_task_does_not_inherit_previous_percentage(self):
        output = Terminal()
        with Progress(output) as display:
            tasks = TaskProgress(display.update)
            tasks.update("준비")
            tasks.complete()
            tasks.update("환경 생성")
            for _ in range(2):
                output.refreshed.clear()
                self.assertTrue(output.refreshed.wait(2))
            pending = output.getvalue()
            tasks.complete()
        self.assertEqual(pending.count("%"), 1)
        self.assertIn("환경 생성: 진행 중", pending)
        self.assertIn("100% 환경 생성: 완료", output.getvalue())

    def test_final_items_do_not_claim_task_success_on_failure_or_cancellation(self):
        for error in (RuntimeError("verification failed"), KeyboardInterrupt()):
            output = Terminal()
            with self.assertRaises(type(error)):
                with Progress(output) as display:
                    tasks = TaskProgress(display.update)
                    tasks.update("최종 확인", 3, 3)
                    self.assertTrue(output.refreshed.wait(2))
                    raise error
            self.assertIn("99% 최종 확인: 3/3개 중단", output.getvalue())
            self.assertNotIn("100%", output.getvalue())

    def test_reused_task_and_empty_items_keep_plain_output_bounded(self):
        output = io.StringIO()
        with Progress(output) as display:
            tasks = TaskProgress(display.update)
            tasks.update("기존 환경 재사용 확인")
            tasks.complete()
            tasks.update("추가 대상 확인", 0, 0)
            tasks.complete()
        result = output.getvalue()
        self.assertIn("100% 기존 환경 재사용 확인: 완료", result)
        self.assertIn("100% 추가 대상 확인: 0/0개 완료", result)
        self.assertEqual(len(result.splitlines()), 4)
        self.assertNotIn("\r", result)

    def test_invalid_completion_cannot_skip_unfinished_work(self):
        tasks = TaskProgress(None)
        with self.assertRaises(ValueError):
            tasks.complete()
        tasks.update("파일 확인", 1, 2)
        with self.assertRaises(ValueError):
            tasks.complete()
        tasks.update("파일 확인", 2, 2)
        tasks.complete()
        with self.assertRaises(ValueError):
            tasks.complete()
        with self.assertRaises(ValueError):
            Progress(io.StringIO()).update("파일 확인", 1, 2, finished=True)

    def test_new_task_does_not_complete_previous_task_without_confirmation(self):
        output = io.StringIO()
        with Progress(output) as display:
            display.update("파일 확인", 2, 2)
            display.update("다음 작업")
        self.assertIn("99% 파일 확인: 2/2개 미완료", output.getvalue())
        self.assertIn("다음 작업: 미완료", output.getvalue())
        self.assertNotIn("100%", output.getvalue())

    def test_elapsed_time_uses_seconds_minutes_and_resets_for_next_task(self):
        for elapsed, expected in ((8, "8s"), (59, "59s"), (60, "1m 0s"), (65, "1m 5s"), (120, "2m 0s")):
            with self.subTest(elapsed=elapsed), patch("time.monotonic", return_value=100) as clock:
                output = io.StringIO()
                with Progress(output) as display:
                    display.update("환경 생성")
                    clock.return_value = 100 + elapsed
                    display.update("환경 생성", finished=True)
                    display.update("패키지 설치")
                    clock.return_value += 2
                    display.update("패키지 설치", finished=True)
                self.assertIn(f"100% 환경 생성: 완료 ({expected})", output.getvalue())
                self.assertIn("100% 패키지 설치: 완료 (2s)", output.getvalue())
                self.assertNotIn("초", output.getvalue())


if __name__ == "__main__":
    unittest.main()
