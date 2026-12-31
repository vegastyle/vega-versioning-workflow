"""Run the checked-in commit collection and CLI invocation in Bash."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_branch_policy import VERSION


INSPECT_JOB = VERSION["jobs"]["check-commit-message"]
COLLECT = next(step for step in INSPECT_JOB["steps"] if step.get("id") == "get_commit_messages")
RUN = next(step for step in VERSION["jobs"]["update-semantic-version"]["steps"] if step.get("name") == "Run script")
BASH = shutil.which("bash")
GIT = shutil.which("git")


@unittest.skipUnless(BASH and GIT, "Bash and Git are required")
class CommitTransportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def run_shell(self, script, **variables):
        self.assertNotIn("${{", script, "Expressions must be passed through env, not shell source")
        path = self.root / "step.sh"
        path.write_text(script, encoding="utf-8", newline="\n")
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-eo", "pipefail", path.as_posix()],
            cwd=self.root, env={**os.environ, **variables}, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return result.stdout

    def git(self, *arguments):
        return subprocess.run(
            [GIT, "-c", "user.name=CI Test", "-c", "user.email=ci@example.invalid", *arguments],
            cwd=self.root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15,
        ).stdout

    def commit(self, subject, body=""):
        message_file = self.root / "message.txt"
        message_file.write_text(f"{subject}\n\n{body}\n", encoding="utf-8", newline="\n")
        self.git("commit", "--allow-empty", "--no-gpg-sign", "--cleanup=verbatim", "-F", "message.txt")
        return self.git("rev-parse", "HEAD").decode().strip()

    def collect(self, before, after):
        output = self.root / "github output"
        output.write_bytes(b"")
        self.run_shell(COLLECT["run"], BEFORE=before, AFTER=after, GITHUB_OUTPUT=str(output))
        # Decode the runner's multiline output format: the newline immediately
        # before each delimiter belongs to the protocol, not the value.
        lines = iter(output.read_bytes().split(b"\n")[:-1])
        values = {}
        for header in lines:
            key, delimiter = header.split(b"<<", 1)
            value = []
            for line in lines:
                if line == delimiter:
                    break
                value.append(line)
            else:
                self.fail(f"Missing closing delimiter for {key!r}")
            values[key.decode()] = b"\n".join(value).decode("utf-8")
        return values

    def assert_cli_args(self, *, subject, description):
        # Stub only the executable so the checked-in shell command itself is tested.
        stub = '''update_semantic_version() {
          "$TEST_PYTHON" -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@"
        }
        '''
        paths = {
            "PYPROJECT_PATH": "release dir/pyproject.toml",
            "REACT_PACKAGE_PATH": 'literal "quotes"/$HOME/package.json',
            "DOCKERFILE_PATH": "$(touch unexpected)/Dockerfile",
            "CARGO_PATH": "--option-like/Cargo.toml",
        }
        result = self.run_shell(stub + RUN["run"], TEST_PYTHON=sys.executable,
                                COMMIT_SUBJECT=subject, COMMIT_DESCRIPTION=description, **paths)
        self.assertEqual(json.loads(result), [
            f"--subject={subject}", f"--description={description}", "--changelog_path", "CHANGELOG.md",
            f'--pyproject_path={paths["PYPROJECT_PATH"]}', f'--react_package_path={paths["REACT_PACKAGE_PATH"]}',
            f'--dockerfile_path={paths["DOCKERFILE_PATH"]}', f'--cargo_path={paths["CARGO_PATH"]}',
            "--github_env", "--verbose",
        ])
        self.assertFalse((self.root / "unexpected").exists())

    def test_multi_commit_push_preserves_original_text_and_delimiter_lines(self):
        self.git("init", "-q")
        base = self.commit("outside the push")
        first_body = "#added literal $FAKE_APM_REMOTES\nEOF\n#minor"
        self.commit("First commit", first_body)
        second_subject = 'Logs "native tool" timings'
        second_body = (
            '#added logs "still running after H:MM:SS" every 30 seconds\n'
            "#changed literal $(touch unexpected) and `touch unexpected` — not code\n"
            "\nCo-Authored-By: CI Test <ci@example.invalid>\n#patch"
        )
        head = self.commit(second_subject, second_body)
        outputs = self.collect(base, head)
        self.assertEqual(outputs, {
            "subject": f"{second_subject}\nFirst commit",
            "description": f"{second_body}\n\n{first_body}\n",
        })
        self.assert_cli_args(**outputs)

    def test_new_branch_collects_only_the_pushed_head_including_empty_body(self):
        self.git("init", "-q")
        self.commit("older commit", "#patch")
        head = self.commit("--option-looking subject")
        self.commit("not the pushed head", "#minor")
        outputs = self.collect("0" * 40, head)
        self.assertEqual(outputs, {"subject": "--option-looking subject", "description": ""})
        self.assert_cli_args(**outputs)

    def test_sha256_new_branch_collects_only_the_pushed_head(self):
        self.git("init", "-q", "--object-format=sha256")
        self.commit("older commit", "#patch")
        head = self.commit("--option-looking subject")
        self.commit("not the pushed head", "#minor")
        self.assertEqual(len(head), 64)
        outputs = self.collect("0" * 64, head)
        self.assertEqual(outputs, {"subject": "--option-looking subject", "description": ""})
        self.assert_cli_args(**outputs)

    def test_sha256_existing_branch_collects_only_the_push_range(self):
        self.git("init", "-q", "--object-format=sha256")
        base = self.commit("outside the push", "#major")
        self.commit("First pushed commit", "#patch")
        head = self.commit("Second pushed commit", "#minor")
        self.commit("not the pushed head", "#major")
        outputs = self.collect(base, head)
        self.assertEqual(outputs, {
            "subject": "Second pushed commit\nFirst pushed commit",
            "description": "#minor\n\n#patch\n",
        })
        self.assert_cli_args(**outputs)

    def test_workflow_passes_inputs_as_environment_values(self):
        self.assertEqual(COLLECT["env"], {"BEFORE": "${{ github.event.before }}", "AFTER": "${{ github.event.after }}"})
        self.assertEqual(INSPECT_JOB["outputs"], {
            "head-commit-subject": "${{ steps.get_commit_messages.outputs.subject }}",
            "head-commit-description": "${{ steps.get_commit_messages.outputs.description }}",
        })
        self.assertEqual(RUN["env"], {
            "COMMIT_SUBJECT": "${{ needs.check-commit-message.outputs.head-commit-subject }}",
            "COMMIT_DESCRIPTION": "${{ needs.check-commit-message.outputs.head-commit-description }}",
            "PYPROJECT_PATH": "${{ inputs.pyproject_path || 'pyproject.toml' }}",
            "REACT_PACKAGE_PATH": "${{ inputs.react_package_path || 'package.json' }}",
            "DOCKERFILE_PATH": "${{ inputs.dockerfile_path || 'Dockerfile' }}",
            "CARGO_PATH": "${{ inputs.cargo_path || 'Cargo.toml' }}",
        })
