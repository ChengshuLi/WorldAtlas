from contextlib import closing
from functools import partial
from pathlib import Path
import subprocess
import threading
import tempfile
import unittest
from unittest.mock import patch

from worldatlas.map_build.execution.journal import journal_anchor, verify_anchor
from worldatlas.map_build.execution.runtime import (
    Checkpoints,
    RunFilePins,
    RunLock,
    open_run_attempt,
    repository_identity,
    task_scratch,
)
from worldatlas.map_build.execution.timing import Timing
from worldatlas.shared.files import file_stamp, json_bytes, pin_file, read_json


class RepositoryIdentityTests(unittest.TestCase):
    def test_records_commit_and_local_changes_in_a_source_checkout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / 'src' / 'worldatlas'
            package.mkdir(parents=True)

            def git(*args):
                return subprocess.run(
                    ['git', '-C', str(root), *args],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()

            git('init')
            self.assertEqual(
                repository_identity(package),
                {'commit': '', 'working_changes': None},
            )
            setup = root / 'environment.yml'
            setup.write_text('name: original\n')
            git('add', setup.name)
            git(
                '-c', 'user.name=WorldAtlas Test', '-c', 'user.email=test@example.invalid',
                '-c', 'core.hooksPath=/dev/null', 'commit', '--no-gpg-sign', '-m', 'Initial setup',
            )
            setup.write_text('name: changed\n')
            identity = repository_identity(package)
            self.assertEqual(identity['commit'], git('rev-parse', 'HEAD'))
            self.assertIn('+name: changed', identity['working_changes'])
            self.assertNotIn('setup', identity)


class FilePinsTests(unittest.TestCase):
    def test_missing_source_checks_during_cleanup_preserves_build_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                closing(RunLock(root / 'run.lock')) as lock,
                self.assertRaisesRegex(ValueError, 'build failed'),
                open_run_attempt(root, resume=False, run_lock=lock) as attempt,
            ):
                attempt.checkpoints.source_checks.rmdir()
                raise ValueError('build failed')

    def test_missing_configured_source_directory_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source'
            source.write_bytes(b'input')
            pins = RunFilePins(root / 'missing')
            with self.assertRaises(FileNotFoundError):
                pins.source_digest(source)

    def test_workers_only_share_checks_for_unchanged_sources_in_one_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source'
            source.write_bytes(b'first')
            first = pin_file(source)['sha256']
            checks = root / 'checks'
            checks.mkdir()
            self.assertEqual(RunFilePins(checks).source_digest(source), first)
            with patch(
                'worldatlas.map_build.execution.runtime.sha256_file'
            ) as hash_file:
                self.assertEqual(RunFilePins(checks).source_digest(source), first)
                hash_file.assert_not_called()
            (record,) = checks.iterdir()
            record.write_bytes(b'partial')
            self.assertEqual(RunFilePins(checks).source_digest(source), first)
            self.assertEqual(record.read_bytes().hex(), first)
            replacement = root / 'different'
            replacement.write_bytes(b'other')
            replacement.replace(source)
            self.assertEqual(
                RunFilePins(checks).source_digest(source), pin_file(source)['sha256']
            )
            self.assertEqual(len(list(checks.iterdir())), 2)

    def test_replacement_during_publication_cannot_inherit_the_download_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checks = root / "checks"
            checks.mkdir()
            source = root / "source"
            source.write_bytes(b"first")
            stamp = file_stamp(source.stat())
            digest = pin_file(source)["sha256"]
            replacement = root / "replacement"
            replacement.write_bytes(b"other")
            replacement.replace(source)
            pins = RunFilePins(checks)
            with self.assertRaisesRegex(ValueError, "source changed during publication"):
                pins.record_published_source(source, stamp, digest)
            actual = pin_file(source)["sha256"]
            self.assertEqual(pins.source_digest(source), actual)
            self.assertEqual(RunFilePins(checks).source_digest(source), actual)

    def test_changed_source_never_publishes_an_incorrect_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source'
            source.write_bytes(b'first')
            checks = root / 'checks'
            checks.mkdir()
            pins = RunFilePins(checks)

            def change(path):
                path.write_bytes(b'new')
                return pin_file(path)

            with patch.object(pins, 'pin', side_effect=change):
                with self.assertRaisesRegex(
                    ValueError, "source changed during verification"
                ):
                    pins.source_digest(source)
            (record,) = checks.iterdir()
            self.assertEqual(record.read_bytes(), b'')

    def test_layer_pins_the_selected_row_index_runs_and_report_in_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pins = RunFilePins()
            for index in ('rows.u32le', 'row-window.u32le'):
                with self.subTest(index=index):
                    files = [root / name for name in (index, 'runs.u32le', 'report.json')]
                    for path in files:
                        path.write_text(path.name)
                    self.assertEqual(pins.layer(root), [pin_file(path) for path in files])
                    files[0].unlink()

    def test_only_stable_files_receive_pins(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'source'
            pins = RunFilePins()
            with self.assertRaisesRegex(ValueError, 'not a file'):
                pins.pin(Path(directory))
            path.write_bytes(b'original')
            original = pin_file(path)

            def edit_while_hashing(file):
                file.write_bytes(b'changed during read')
                return original['sha256']

            with patch('worldatlas.map_build.execution.runtime.sha256_file', side_effect=edit_while_hashing):
                with self.assertRaisesRegex(ValueError, 'file changed while hashing'):
                    pins.pin(path)
            self.assertEqual(pins.pin(path), pin_file(path))


class FunctionCheckpointTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'source.txt'
        self.source.write_text('input')
        self.output = self.root / 'output'
        self.checkpoints = Checkpoints(self.root / 'checkpoints', 'attempt')
        self.timing = Timing(self.root / 'timing-events.jsonl')
        self.addCleanup(self.timing.close)

    def call(self, action):
        return self.checkpoints.run_function(
            'calculate',
            'water',
            action,
            timing=self.timing,
            inputs=[pin_file(self.source)],
            outputs=[self.output],
        )

    def test_temporary_work_cleans_up_interruptions_and_abandoned_files(self):
        abandoned = self.output.with_name(".output-work")
        abandoned.mkdir()
        (abandoned / "previous").write_text("abandoned")
        with self.assertRaises(KeyboardInterrupt):
            with task_scratch(self.output) as work:
                self.assertEqual(list(work.iterdir()), [])
                (work / "index").write_text("temporary data")
                raise KeyboardInterrupt
        self.assertFalse(abandoned.exists())
        with task_scratch(self.output) as work:
            (work / "new").write_text("temporary data")
        self.assertFalse(abandoned.exists())

    def calculate(self):
        self.output.mkdir()
        (self.output / 'result').write_text(self.source.read_text())
        return {'result': str(self.output / 'result')}

    def test_resume_trusts_function_changes_and_preserves_the_output_record(self):
        first = self.call(self.calculate)
        checkpoint_dir = self.root / 'checkpoints/calculate'
        completion = read_json(checkpoint_dir / 'complete.json')
        self.assertEqual(completion['result'], first)
        self.assertEqual(completion['outputs'], [pin_file(self.output / 'result')])
        self.assertEqual(list(checkpoint_dir.iterdir()), [checkpoint_dir / 'complete.json'])

        def changed_function():
            self.fail('a completed calculation was repeated')

        self.assertEqual(self.call(changed_function), first)
        self.assertEqual(Path(first['result']).read_text(), 'input')

    def test_resume_rejects_an_older_completion_record(self):
        result = self.call(self.calculate)
        checkpoint_dir = self.root / 'checkpoints/calculate'
        path = checkpoint_dir / 'complete.json'
        path.write_bytes(json_bytes({'schema': 'worldatlas-command-checkpoint-v1'}))
        (checkpoint_dir / 'result.json').write_bytes(json_bytes(result))
        with self.assertRaisesRegex(ValueError, 'original checkpoint format'):
            self.checkpoints.verify_resume_journal()

    def test_stage_accepts_explicit_keyword_inputs(self):
        def calculate(*, suffix):
            result = self.calculate()
            result['suffix'] = suffix
            return result

        result = self.checkpoints.run_function(
            'calculate',
            'water',
            partial(calculate, suffix='selected'),
            timing=self.timing,
            inputs=[pin_file(self.source)],
            outputs=[self.output],
        )
        self.assertEqual(result['suffix'], 'selected')

    def test_changed_data_or_output_is_rejected(self):
        self.call(self.calculate)
        (self.output / 'result').write_text('tampered')
        with self.assertRaisesRegex(ValueError, 'output changed'):
            self.call(self.calculate)
        (self.output / 'result').write_text('input')
        self.source.write_text('new input')
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            self.call(self.calculate)

    def test_failed_calculation_retains_partial_files_and_can_restart(self):
        def interrupted():
            self.output.mkdir()
            (self.output / 'partial').write_text('partial')
            raise InterruptedError('interrupted')

        with self.assertRaises(InterruptedError):
            self.call(interrupted)
        partial_output = self.output / 'partial'
        self.assertEqual(partial_output.read_text(), 'partial')
        checkpoint_dir = self.root / 'checkpoints/calculate'
        self.assertFalse((checkpoint_dir / 'complete.json').exists())
        failed_attempt, = checkpoint_dir.glob('attempt-*')
        admission = read_json(failed_attempt / 'admitted.json')
        self.assertEqual(admission['invocation']['inputs'], [pin_file(self.source)])
        self.assertNotIn('inputs', admission)
        self.assertIn('InterruptedError', (failed_attempt / 'error.log').read_text())
        self.source.write_text('changed input')
        with self.assertRaisesRegex(ValueError, 'checkpoint/input hash mismatch'):
            self.checkpoints.run_function(
                'calculate', 'water', self.calculate, timing=self.timing,
                inputs=admission['invocation']['inputs'], outputs=[self.output],
            )
        self.assertEqual(partial_output.read_text(), 'partial')
        self.source.write_text('input')
        self.assertEqual(self.checkpoints.verify_resume_journal(), [])
        restarted = self.call(self.calculate)
        self.assertEqual(list(checkpoint_dir.glob('attempt-*')), [failed_attempt])
        for receipt in self.checkpoints.verify_resume_journal():
            self.checkpoints.verify_checkpoint_files(receipt)
        self.assertEqual(self.call(self.calculate), restarted)
        self.assertFalse(partial_output.exists())
        self.assertFalse((self.root / 'preserved').exists())
        self.assertIn('InterruptedError', (failed_attempt / 'error.log').read_text())
        self.assertEqual((self.output / 'result').read_text(), 'input')

    def test_checkpoint_rejects_external_results_and_unsafe_names(self):
        outside = self.root.parent / 'outside'
        for name, output, message in (
            ('../calculate', self.output, 'unsafe checkpoint name'),
            ('calculate', outside, 'stage output outside run'),
            ('calculate', self.root, 'replaces run root'),
        ):
            with self.subTest(name=name, output=output):
                with self.assertRaisesRegex(ValueError, message):
                    self.checkpoints.run_function(
                        name,
                        'water',
                        self.calculate,
                        timing=self.timing,
                        inputs=[pin_file(self.source)],
                        outputs=[output],
                    )
        self.assertFalse(self.output.exists())

    def test_inventory_never_follows_linked_or_missing_outputs(self):
        link = self.root / 'linked'
        link.symlink_to(self.source)
        for path, message in (
            (link, 'symlink checkpoint output'),
            (self.output, 'missing or non-regular checkpoint output'),
        ):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, message):
                    RunFilePins().inventory([path])

    def test_retry_checks_all_output_paths_before_deleting_any(self):
        self.output.write_text('partial output')
        with tempfile.TemporaryDirectory() as temp:
            outside = Path(temp) / 'unrelated'
            outside.write_text('leave in place')
            with self.assertRaisesRegex(ValueError, 'stage output outside run'):
                self.checkpoints.run_function(
                    'calculate', 'water', self.calculate, timing=self.timing,
                    inputs=[pin_file(self.source)], outputs=[self.output, outside],
                )
            self.assertEqual(outside.read_text(), 'leave in place')
        self.assertEqual(self.output.read_text(), 'partial output')
        self.call(self.calculate)
        self.assertEqual((self.output / 'result').read_text(), 'input')

class TimingJournalTests(unittest.TestCase):
    def test_timing_prefix_cannot_be_sealed_if_the_file_shrinks_while_reading(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'timing-events.jsonl'
            path.write_text('original output')
            normal_open = Path.open

            def opening(file, mode='r', *args, **kwargs):
                if file == path and mode == 'rb':
                    with normal_open(path, 'wb'):
                        pass
                return normal_open(file, mode, *args, **kwargs)

            with patch.object(Path, 'open', new=opening), self.assertRaisesRegex(
                ValueError, 'timing journal shortened while sealing prefix',
            ):
                journal_anchor(path)

    def test_empty_timing_write_has_no_effect(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'timing-events.jsonl'
            timing = Timing(path)
            self.addCleanup(timing.close)
            old_data = path.read_bytes()
            timing.events([])
            self.assertEqual(path.read_bytes(), old_data)
            self.assertIsNone(repository_identity(Path(temp)))

    def test_report_rejects_an_end_event_before_its_start(self):
        with tempfile.TemporaryDirectory() as temp:
            timing = Timing(Path(temp) / 'timing-events.jsonl')
            self.addCleanup(timing.close)
            for name, stamp in (('start', 2), ('complete', 1)):
                timing.event(
                    dict(event=name, group='land', id='work', token='unit', monotonic_seconds=stamp)
                )
            with self.assertRaisesRegex(ValueError, 'non-monotonic processing interval'):
                timing.interval_details('land')

    def test_checkpoint_pin_checks_prefix_and_allows_ordinary_appends(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'timing-events.jsonl'
            path.write_bytes(b'{"event":"attempt"}\n')
            pinned = journal_anchor(path)
            self.assertEqual(set(pinned), {'bytes', 'sha256'})
            with path.open('ab') as stream:
                stream.write(b'{"event":"complete"}\n')
            verify_anchor(pinned, path)
            verify_anchor(dict(pinned, path='old/timing-events.jsonl'), path)
            for length in (-1, True, 1.5, None):
                with self.subTest(length=length), self.assertRaisesRegex(
                    ValueError, 'invalid timing journal anchor',
                ):
                    verify_anchor(dict(pinned, bytes=length), path)
            path.write_bytes(b'{"event":"altered"}\n')
            with self.assertRaisesRegex(ValueError, 'checkpoint prefix changed'):
                verify_anchor(pinned, path)

    def test_resume_rejects_corruption_before_last_entry(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'timing-events.jsonl'
            raw = b'not JSON\n{"event":"attempt"}\n'
            path.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, 'invalid timing journal before final line'):
                Timing(path, resume=True)
            self.assertEqual(path.read_bytes(), raw)

    def test_heartbeat_preserves_a_lower_bound_for_interrupted_work(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'timing-events.jsonl'
            heartbeat = threading.Event()
            timing = Timing(path, heartbeat_seconds=0.01)
            original = timing.events

            def observed(events):
                original(events)
                if any(event['event'] == 'heartbeat' for event in events):
                    heartbeat.set()

            try:
                with patch.object(timing, 'events', side_effect=observed):
                    started = {'event': 'start', 'id': 'work', 'group': 'physical',
                               'token': 'unit', 'monotonic_seconds': 0.0}
                    timing.event(started)
                    timing.event(dict(started, event='progress'))
                    with timing.lock:
                        timing.active['unit'] = started
                    self.assertTrue(heartbeat.wait(timeout=3))
                intervals, details = timing.interval_details('physical')
                self.assertEqual(details[0]['id'], 'work')
                self.assertEqual(details[0]['last_recorded_event'], 'heartbeat')
                self.assertGreater(intervals[timing.attempt][0][1], 0)
            finally:
                timing.close()


if __name__ == '__main__':
    unittest.main()
