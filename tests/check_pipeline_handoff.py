"""Exactly three offline handoff cases on synthetic temporary files; no subcases."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'tools' / 'pipeline_handoff.py'
BASE, HEAD, OTHER = 'a' * 40, 'b' * 40, 'c' * 40
DIFF = (b'diff --git a/sample.py b/sample.py\n--- a/sample.py\n+++ b/sample.py\n'
        b'@@ -1 +1 @@\n-before\n+after\n')


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, indent=2) + '\n').encode()


def compass():
    return {'exit_code': 1, 'input': {'revision': HEAD, 'permission': 'unknown'},
            'output': {'workflow': {'kind': 'inspect'}}}


class PipelineHandoff(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.run_dir, self.out_dir = self.root / 'run', self.root / 'out'
        self.run_dir.mkdir()
        self.out_dir.mkdir()
        self.receipt = self.root / 'original-receipt.json'

        # Same keys as dual_review.prepare. The target does not exist: it must not be read.
        plan = {'schema_version': '1.0', 'target': str(self.root / 'absent-target'),
                'base_sha': BASE, 'head_sha': HEAD, 'diff_sha256': sha256(DIFF),
                'paths': ['sample.py'],
                'skill_revision': 'c1c8a8c1471069fb0e188eeaff69b8e8db6564a8',
                'lanes': {'alibaba': 'PENDING', 'cloudflare': 'PENDING'},
                'review_quality_accepted': False, 'merge_authorized': False}
        evidence = {'status': 'inspect', 'action': 'request independent review',
                    'permission': 'unknown', 'revision': HEAD, 'limit': 1,
                    'tests': {'count': 1, 'passed': 1, 'failed': 0, 'skipped': 0,
                              'exit_code': 0},
                    'proof': {'exit_code': 0, 'lean_version': '4.19.0'},
                    'compass': compass()}
        receipt = {'revision': HEAD, 'provider': 'antigravity',
                   'model': 'gemini-4-neon-high', 'independent': True,
                   'status': 'pass', 'axioms': 'pass', 'match': 'pass', 'negative': 'pass'}
        evidence_bytes, receipt_bytes = encode(evidence), encode(receipt)
        decision_bytes = encode({
            'status': 'inspect', 'action': 'human decision', 'permission': 'unknown',
            'revision': HEAD, 'evidence_sha256': sha256(evidence_bytes),
            'receipt_sha256': sha256(receipt_bytes), 'receipt': receipt,
            'compass': compass()})

        (self.run_dir / 'plan.json').write_bytes(encode(plan))
        (self.run_dir / 'change.diff').write_bytes(DIFF)
        (self.out_dir / 'evidence.json').write_bytes(evidence_bytes)
        (self.out_dir / 'decision.json').write_bytes(decision_bytes)
        self.receipt.write_bytes(receipt_bytes)
        self.digest, self.decision_digest = sha256(evidence_bytes), sha256(decision_bytes)

    def files(self):
        return {str(path.relative_to(self.root)): path.read_bytes()
                for path in self.root.rglob('*') if path.is_file()}

    def handoff(self, head=HEAD):
        """Run the CLI once; whatever it decides, it may not write or change a file."""
        self.assertTrue(SCRIPT.is_file(), 'tools/pipeline_handoff.py is missing')
        before = self.files()
        result = subprocess.run(
            [sys.executable, '-IB', str(SCRIPT), '--run', str(self.run_dir),
             '--out', str(self.out_dir), '--receipt', str(self.receipt),
             '--base', BASE, '--head', head, '--diff-sha256', sha256(DIFF),
             '--digest', self.digest, '--decision-digest', self.decision_digest],
            cwd=self.root, env={}, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=30, check=False)
        self.assertEqual(self.files(), before)
        return result

    def test_consistent_inputs_are_bound_but_not_accepted(self):
        result = self.handoff()
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['status'], 'BOUND_NOT_ACCEPTED')
        self.assertEqual(report['head_sha'], HEAD)
        self.assertIs(report['merge_authorized'], False)
        self.assertIs(report['review_quality_accepted'], False)
        self.assertFalse((self.run_dir / 'alibaba.json').exists())
        self.assertFalse((self.run_dir / 'cloudflare.json').exists())

    def test_wrong_expected_head_is_refused(self):
        result = self.handoff(head=OTHER)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'REJECTED')

    def test_changed_evidence_bytes_with_original_digest_are_refused(self):
        # Still the same JSON value: only the byte digest can notice the change.
        path = self.out_dir / 'evidence.json'
        path.write_bytes(path.read_bytes() + b'\n')
        result = self.handoff()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'REJECTED')


if __name__ == '__main__':
    unittest.main(verbosity=1)
