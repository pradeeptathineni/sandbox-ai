import copy
import json
import selectors
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from harness import experiment_manifests, trials
from test_trials import make_plan


# Synchronize actual native processes at lookup/publication without timing sleeps
WRITER = r'''
import fcntl
import json
import os
import sys
from harness import experiment_manifests as manifests

lookup = manifests._manifest_by_request
lock = fcntl.flock
link = os.link
mode = sys.argv[5]

def acquire(descriptor, operation):
    """Acknowledge the actual kernel-lock boundary before waiting."""
    print("locking", flush=True)
    return lock(descriptor, operation)

def inspect(store, request):
    """Hold only an absent request after its real native lookup."""
    prior = lookup(store, request)
    print("present" if prior else "absent", flush=True)
    if mode == "hold" and prior is None:
        sys.stdin.readline()
    return prior

def publish(source, destination):
    """Expose interruption barriers around the actual immutable publication."""
    if mode == "before-publication":
        print("before-publication", flush=True)
        sys.stdin.readline()
    result = link(source, destination)
    if mode == "after-publication":
        print("after-publication", flush=True)
        sys.stdin.readline()
    return result

fcntl.flock = acquire
manifests._manifest_by_request = inspect
os.link = publish
try:
    digest = manifests.freeze_manifest(sys.argv[1], sys.argv[2], json.loads(sys.argv[3]), frozen_at=sys.argv[4])
    print(json.dumps({"digest": digest}), flush=True)
except manifests.ManifestError as exc:
    print(json.dumps({"refused": str(exc)}), flush=True)
'''


class ExperimentManifestLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "existing-trial-store"
        self.first = trials.freeze_plan(self.store, make_plan())
        other = make_plan(plan_id="synthetic-candidate-plan")
        self.second = trials.freeze_plan(self.store, other)
        self.input = {
            "title": "Two-system fixture",
            "decision": {
                "question": "Does equipment change the review?",
                "owner": "example owner",
                "consumer": "example",
            },
            "systems": [
                {
                    "system_id": "baseline-system",
                    "plan_sha256": self.first,
                    "arm": "baseline",
                    "role": "baseline",
                },
                {
                    "system_id": "candidate-system",
                    "plan_sha256": self.second,
                    "arm": "equipped",
                    "role": "candidate",
                },
            ],
        }

    def tearDown(self):
        self.tmp.cleanup()

    def writer(self, request, value, timestamp, mode="normal"):
        """Start a disposable writer and retain cleanup even if an assertion fails."""
        process = subprocess.Popen(
            [sys.executable, "-c", WRITER, str(self.store), request,
             json.dumps(value), timestamp, mode],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0,
        )
        self.addCleanup(self.close_writer, process)
        return process

    def close_writer(self, process):
        """Reap owned children and close their pipes on every failure path."""
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()

    def message(self, process):
        """Read one acknowledged barrier or fail within a bounded deadline."""
        data = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while not data.endswith(b"\n"):
                self.assertTrue(selector.select(timeout=10), "writer did not acknowledge its barrier")
                part = process.stdout.read(1)
                self.assertTrue(part, "writer exited before its expected message")
                data.extend(part)
        return data.decode().strip()

    def release(self, process):
        """Allow only the acknowledged writer to advance its held boundary."""
        process.stdin.write(b"continue\n")
        process.stdin.flush()

    def test_concurrent_exact_request_and_changed_input(self):
        """One UUID binds one manifest while another UUID can finish independently."""
        for changed in (False, True):
            with self.subTest(changed=changed):
                request = ("66666666" if changed else "77777777") + "-1111-4111-8111-111111111111"
                first = self.writer(request, self.input, "2026-11-05T01:00:00+00:00", "hold")
                self.assertEqual(self.message(first), "locking")
                self.assertEqual(self.message(first), "absent")
                other_input = copy.deepcopy(self.input)
                if changed:
                    other_input["title"] = "Different intent"
                second = self.writer(request, other_input, "2026-11-05T01:00:01+00:00")
                self.assertEqual(self.message(second), "locking")

                # A different request must finish while the first request remains held
                independent = self.writer(
                    ("88888888" if changed else "99999999") + "-1111-4111-8111-111111111111",
                    self.input, "2026-11-05T01:00:02+00:00",
                )
                self.assertEqual(self.message(independent), "locking")
                self.assertEqual(self.message(independent), "absent")
                self.assertIn("digest", json.loads(self.message(independent)))
                self.assertEqual(independent.wait(timeout=10), 0)
                self.release(first)
                original = json.loads(self.message(first))["digest"]
                self.assertEqual(first.wait(timeout=10), 0)
                self.assertEqual(self.message(second), "present")
                result = json.loads(self.message(second))
                self.assertEqual(second.wait(timeout=10), 0)
                if changed:
                    self.assertIn("different manifest input", result["refused"])
                else:
                    self.assertEqual(result["digest"], original)
                matched = [row for row in experiment_manifests.list_manifests(self.store)["manifests"]
                           if row["request_id"] == request]
                self.assertEqual(len(matched), 1)
                self.assertFalse((self.store / "attempts").exists())

    def test_process_death_before_and_after_publication(self):
        """Killed writers release their lock and leave honest exact-request readback."""
        for boundary in ("before-publication", "after-publication"):
            with self.subTest(boundary=boundary):
                request = ("aaaaaaaa" if boundary == "before-publication" else "bbbbbbbb") + "-1111-4111-8111-111111111111"
                process = self.writer(request, self.input, "2026-11-05T02:00:00+00:00", boundary)
                self.assertEqual(self.message(process), "locking")
                self.assertEqual(self.message(process), "absent")
                self.assertEqual(self.message(process), boundary)
                process.kill()
                process.wait(timeout=10)
                # Verify lock release without replaying an absent operation
                import fcntl
                with (self.store / ".manifest-locks" / request).open("r+") as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                input_digest = experiment_manifests.prepare_manifest(self.store, self.input)["input_sha256"]
                recovered = experiment_manifests.recover_request(self.store, request, input_digest)
                self.assertEqual(recovered["state"], "absent" if boundary == "before-publication" else "confirmed")
                if boundary == "before-publication":
                    self.assertIn("does not prove", recovered["qualification"])
                else:
                    # Recovery stays passive; a separate deliberate exact call returns the original
                    self.assertEqual(experiment_manifests.freeze_manifest(self.store, request, self.input),
                                     recovered["manifest_sha256"])
                self.assertFalse((self.store / "attempts").exists())

    def test_legacy_duplicate_requests_remain_ambiguous_and_inspectable(self):
        """Preserve every historical digest instead of silently selecting a winner."""
        request = "cccccccc-1111-4111-8111-111111111111"
        first = experiment_manifests.freeze_manifest(self.store, request, self.input)
        record = copy.deepcopy(experiment_manifests.show_manifest(self.store, first)["manifest"])
        record["frozen_at_utc"] = "2026-11-05T03:00:00+00:00"
        second = trials._write_record(self.store, "manifests", record)
        before = {p.name: p.read_bytes() for p in (self.store / "manifests").glob("*.json")}
        with self.assertRaisesRegex(experiment_manifests.ManifestError, "multiple frozen manifests"):
            experiment_manifests.recover_request(self.store, request, record["input_sha256"])
        with self.assertRaisesRegex(experiment_manifests.ManifestError, "multiple frozen manifests"):
            experiment_manifests.freeze_manifest(self.store, request, self.input)
        for digest in (first, second):
            self.assertEqual(experiment_manifests.show_manifest(self.store, digest)["execution"]["status"], "blocked")
        self.assertEqual({p.name: p.read_bytes() for p in (self.store / "manifests").glob("*.json")}, before)

    def test_freeze_cold_reopen_and_exact_request_recovery(self):
        before = {
            digest: (self.store / "plans" / f"{digest}.json").read_bytes()
            for digest in (self.first, self.second)
        }
        request_id = "11111111-1111-4111-8111-111111111111"
        digest = experiment_manifests.freeze_manifest(self.store, request_id, self.input, frozen_at="2026-10-28T00:00:00+00:00")
        reopened = experiment_manifests.show_manifest(self.store, digest)
        manifest = reopened["manifest"]
        self.assertEqual(manifest["format"], experiment_manifests.FORMAT)
        self.assertEqual(manifest["request_id"], request_id)
        self.assertEqual([row["system_id"] for row in reopened["systems"]], ["baseline-system", "candidate-system"])
        self.assertEqual(reopened["scope_overlap"]["common_case_ids"], ["review"])
        self.assertEqual(reopened["execution"]["status"], "blocked")
        self.assertIn("no execution capability", reopened["execution"]["reason"])
        self.assertEqual(
            experiment_manifests.freeze_manifest(self.store, request_id, self.input),
            digest,
            "same request and input resolve to the original immutable manifest",
        )
        recovery = experiment_manifests.recover_request(self.store, request_id, manifest["input_sha256"])
        self.assertEqual(recovery["state"], "confirmed")
        self.assertEqual(recovery["manifest_sha256"], digest)
        self.assertEqual(experiment_manifests.recover_request(self.store, "22222222-2222-4222-8222-222222222222", "0" * 64)["state"], "absent")
        self.assertEqual(experiment_manifests.list_manifests(self.store)["manifests"][0]["manifest_sha256"], digest)
        self.assertEqual(
            {key: (self.store / "plans" / f"{key}.json").read_bytes() for key in before},
            before,
        )
        self.assertFalse((self.store / "attempts").exists(), "manifest planning must never seal or execute attempts")

    def test_missing_authority_stays_blocked_and_missing_plan_refuses(self):
        incomplete = make_plan(plan_id="missing-authority")
        incomplete["authority"]["authorized_by"] = ""
        incomplete_sha = trials.freeze_plan(self.store, incomplete)
        manifest_input = copy.deepcopy(self.input)
        manifest_input["systems"][1]["plan_sha256"] = incomplete_sha
        digest = experiment_manifests.freeze_manifest(
            self.store,
            "33333333-3333-4333-8333-333333333333",
            manifest_input,
        )
        reopened = experiment_manifests.show_manifest(self.store, digest)
        self.assertEqual(reopened["execution"]["status"], "blocked")
        self.assertEqual(reopened["systems"][1]["authority_review"]["status"], "incomplete")
        self.assertIn("authorized_by", reopened["systems"][1]["authority_review"]["missing_fields"])

        missing = copy.deepcopy(self.input)
        missing["systems"][1]["plan_sha256"] = "f" * 64
        with self.assertRaisesRegex(experiment_manifests.ManifestError, "missing or invalid"):
            experiment_manifests.freeze_manifest(
                self.store,
                "44444444-4444-4444-8444-444444444444",
                missing,
            )
        self.assertFalse(experiment_manifests._manifest_by_request(self.store, "44444444-4444-4444-8444-444444444444"))

    def test_request_collision_and_missing_plan_on_reopen_refuse(self):
        request_id = "55555555-5555-4555-8555-555555555555"
        digest = experiment_manifests.freeze_manifest(self.store, request_id, self.input, frozen_at="2026-10-28T00:00:00+00:00")
        changed = copy.deepcopy(self.input)
        changed["title"] = "Different content"
        with self.assertRaisesRegex(experiment_manifests.ManifestError, "different manifest input"):
            experiment_manifests.freeze_manifest(self.store, request_id, changed)

        (self.store / "plans" / f"{self.second}.json").unlink()
        with self.assertRaisesRegex(experiment_manifests.ManifestError, "missing or invalid"):
            experiment_manifests.show_manifest(self.store, digest)


if __name__ == "__main__":
    unittest.main()
