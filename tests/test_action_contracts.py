import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
ACTIONS = ROOT / "actions"
WORKFLOWS = ROOT / ".github/workflows"


def load(path):
    return yaml.load(path.read_text(), Loader=yaml.BaseLoader)


def action(name):
    return load(ACTIONS / name / "action.yml")


def step(name, step_id):
    return next(s for s in action(name)["runs"]["steps"] if s.get("id") == step_id)


class Contracts(unittest.TestCase):
    def execute(self, script, *, fixture=None, stub=None, files=None, **extra_env):
        with tempfile.TemporaryDirectory() as path:
            work = Path(path)
            output = work / "output"
            summary = work / "summary"
            args = work / "args"
            env = dict(os.environ, GITHUB_OUTPUT=str(output),
                       GITHUB_STEP_SUMMARY=str(summary), ARG_LOG=str(args),
                       PATH=f"{work}{os.pathsep}{os.environ['PATH']}", **extra_env)
            if fixture is not None:
                (work / "test.sarif").write_text(fixture)
            for name, contents in (files or {}).items():
                target = work / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(contents)
            if stub:
                name, script_body = stub
                exe = work / name
                exe.write_text("#!/bin/sh\n" + script_body)
                exe.chmod(0o755)
            proc = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script],
                                  cwd=work, env=env, text=True, capture_output=True)
            return proc, output.read_text() if output.exists() else "", (
                args.read_text().splitlines() if args.exists() else []
            )

    def test_scan_classification(self):
        def sarif(*results):
            return json.dumps({"version": "2.1.0", "runs": [{
                "tool": {"driver": {"name": "Trivy"}}, "results": list(results)
            }]})

        finding = {"ruleId": "TEST-FINDING", "level": "warning",
                   "message": {"text": "Synthetic policy finding"}}
        cases = [
            ("clean", sarif(), "success", "success", True),
            ("finding", sarif(finding), "success", "failed", True),
            ("scanner error with partial report", sarif(finding), "failure", "error", False),
            ("missing", None, "success", "error", False),
            ("malformed", '{"runs":', "success", "error", False),
            ("wrong schema", '{"version":"2.1.0","runs":[]}', "success", "error", False),
            ("invalid result shape", sarif(None), "success", "error", False),
        ]
        for label, fixture, outcome, expected, upload in cases:
            with self.subTest(case=label):
                proc, output, _ = self.execute(
                    step("docker-security-scan", "scan-status")["run"],
                    fixture=fixture, TRIVY_OUTCOME=outcome, IMAGE_REF="fixture:test",
                    SEVERITY="HIGH,CRITICAL", REPORT_NAME="test",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(output.splitlines(), [
                    f"result={expected}", f"sarif-file={'test.sarif' if upload else ''}",
                ])

    def test_scan_gate_keeps_uploads(self):
        steps = action("docker-security-scan")["runs"]["steps"]
        scanner = step("docker-security-scan", "trivy-scan")
        self.assertEqual(scanner["with"].get("format"), "sarif")
        self.assertEqual(scanner["with"].get("scanners"), "vuln")
        self.assertEqual(scanner["with"].get("limit-severities-for-sarif"), "true")
        self.assertEqual(scanner["with"].get("exit-code"), "0")
        self.assertEqual(steps[-1]["if"], "inputs.fail-on-error == 'true' && steps.scan-status.outputs.result != 'success'")
        self.assertTrue(all(s["if"].startswith("always()") for s in steps if s["name"].startswith("Upload")))

    def test_playwright_preserves_exit_code_and_output(self):
        script = step("playwright-test", "run-tests")["run"]
        for code, browser, headed, expected, cli in [
            (0, "all", "false", "success", ["run", "--", "test:e2e"]),
            (17, "chromium", "true", "failed", ["run", "--", "test:e2e", "--project=chromium", "--headed"]),
        ]:
            with self.subTest(exit_code=code):
                # Render the old inline expressions with the same ordinary
                # fixture inputs, so red tests reproduce bash fail-fast.
                rendered = script
                for key, value in {"browser": browser, "headed": headed,
                                   "test-command": "test:e2e"}.items():
                    rendered = rendered.replace("$" + "{{ inputs." + key + " }}", value)
                proc, output, args = self.execute(rendered,
                    stub=("pnpm", 'printf "%s\\n" "$@" > "$ARG_LOG"\n' + f"exit {code}\n"),
                    TEST_COMMAND="test:e2e", PW_BROWSER=browser, PW_HEADED=headed)
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertEqual(output, f"status={expected}\n")
                self.assertEqual(args, cli)

    def test_node_cache_defaults_and_explicit_override(self):
        node = action("setup-node")
        self.assertEqual(node["inputs"].get("cache", {}).get("default"), "auto")
        setup = [s for s in node["runs"]["steps"] if s["name"].startswith("Setup Node")]
        for s in setup:
            self.assertIn("inputs.install-deps == 'true'", s["with"]["cache"])
            self.assertIn("inputs.cache == 'true'", s["with"]["cache"])
            self.assertEqual(s["with"]["package-manager-cache"], "false")
        self.assertEqual(len(setup), 2)

    def test_cleanup_is_scoped_and_errors_propagate(self):
        workflow = load(WORKFLOWS / "cleanup-cache.yml")
        cleanup = workflow["jobs"]["cleanup"]["steps"][-1]
        for number, result, invokes in [("", 0, False), ("42", 0, True), ("42", 9, True)]:
            with self.subTest(number=number, result=result):
                proc, _, args = self.execute(cleanup["run"],
                    stub=("gh", 'printf "%s\\n" "$@" > "$ARG_LOG"\n' + f"exit {result}\n"),
                    PR_NUMBER=number, GH_REPO="dallay/fixture")
                self.assertEqual(proc.returncode, result, proc.stderr)
                self.assertEqual(args, [
                    "cache", "delete", "--all", "--ref", "refs/pull/42/merge",
                    "--succeed-on-no-caches",
                ] if invokes else [])

    def test_alias_delegates_to_canonical(self):
        alias = load(WORKFLOWS / "semantic-pull-request.yml")
        canonical = load(WORKFLOWS / "semantic-pr.yml")
        self.assertEqual(alias["on"]["workflow_call"], canonical["on"]["workflow_call"])
        job, = alias["jobs"].values()
        self.assertEqual(job.get("uses"), "./.github/workflows/semantic-pr.yml")
        self.assertEqual(job["secrets"]["github-token"], "${{ secrets.github-token }}")

    def test_shell_steps_do_not_interpolate_workflow_expressions(self):
        paths = [ACTIONS / name / "action.yml" for name in
                 ("playwright-test", "docker-security-scan", "docker-build-push", "setup-node", "codecov")]
        for path in paths:
            for index, item in enumerate(load(path)["runs"]["steps"]):
                with self.subTest(action=path.parent.name, step=index):
                    self.assertNotIn("$" + "{{", item.get("run", ""))

    def test_dependabot_noop_has_no_token_permissions(self):
        workflow = load(WORKFLOWS / "dependabot-auto-merge.yml")
        self.assertEqual(workflow["jobs"]["noop"].get("permissions"), {})
        self.assertEqual(workflow["jobs"]["auto-merge"]["permissions"],
                         {"contents": "write", "pull-requests": "write"})


    def test_release_ref_and_command_validated_before_app_token(self):
        caller = load(WORKFLOWS / "release.yml")["jobs"]["release"]
        self.assertIn("github.ref == 'refs/heads/main'", caller["if"])
        job = load(WORKFLOWS / "semantic-release.yml")["jobs"]["release"]
        self.assertIn("github.event.repository.default_branch", job["if"])
        steps = job["steps"]
        self.assertEqual(steps[0]["name"], "Verify exact default branch")
        for branch, ref, valid in [("main", "refs/heads/main", True), ("main", "refs/heads/Main", False), ("main", "refs/tags/main", False), ("master", "refs/heads/master", True), ("", "refs/heads/", False)]:
            with self.subTest(branch=branch, ref=ref):
                proc, _, _ = self.execute(steps[0]["run"], DEFAULT_BRANCH=branch, GITHUB_REF_VALUE=ref)
                self.assertEqual(proc.returncode == 0, valid)
        self.assertEqual(steps[1]["name"], "Validate release command")
        for command, valid in [("pnpm exec semantic-release", True), ("pnpm exec semantic-release; echo injected", False), ("$(echo injected)", False), ("npx semantic-release", False)]:
            with self.subTest(command=command):
                proc, _, _ = self.execute(steps[1]["run"], RELEASE_COMMAND=command)
                self.assertEqual(proc.returncode == 0, valid)
                self.assertNotIn("injected", proc.stdout)
        run = next(s for s in steps if s.get("id") == "semantic")
        script = run["with"]["command"]
        self.assertNotIn("eval", script)
        self.assertNotIn("$" + "{{", script)
        files = {
            "node_modules/semantic-release/package.json": json.dumps({"type": "module", "exports": "./index.js"}),
            "node_modules/semantic-release/index.js": """
export default async ({dryRun}) => {
  if (dryRun !== (process.env.DRY_RUN === 'true' ? true : undefined)) throw Error('bad dry-run option');
  if (process.env.FIXTURE === 'none') return false;
  if (process.env.FIXTURE === 'invalid') return {nextRelease: {version: '1.2.3', gitTag: 'v1\\ninvalid'}};
  return {nextRelease: {version: '1.2.3', gitTag: 'v1.2.3', gitHead: 'a'.repeat(40)}};
};
""",
        }
        git_stub = ("git", """case "$1" in
for-each-ref) if [ "$FIXTURE" = existing ]; then printf 'refs/tags/v1.2.3\\n'; fi ;;
show-ref) case "$FIXTURE" in published|existing|mismatch) exit 0 ;; *) exit 1 ;; esac ;;
rev-parse) if [ "$FIXTURE" = mismatch ]; then printf '%040d\\n' 0; else printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\n'; fi ;;
*) exit 2 ;;
esac
""")
        keys = ["new_release_published", "new_release_version", "new_release_major_version", "new_release_minor_version", "new_release_patch_version", "new_release_git_tag"]
        for dry, scenario, expected in [("false", "published", ["true", "1.2.3", "1", "2", "3", "v1.2.3"]), ("false", "none", ["false", "", "", "", "", ""]), ("true", "published", ["false", "", "", "", "", ""]), ("false", "config-dry-run", ["false", "", "", "", "", ""]), ("false", "existing", ["false", "", "", "", "", ""])]:
            with self.subTest(dry=dry, scenario=scenario):
                proc, output, _ = self.execute(script, files=files, stub=git_stub, DRY_RUN=dry, FIXTURE=scenario)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(output.splitlines(), [f"{key}={value}" for key, value in zip(keys, expected)])
        for scenario in ["invalid", "mismatch"]:
            proc, output, _ = self.execute(script, files=files, stub=git_stub, DRY_RUN="false", FIXTURE=scenario)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(output, "")
        summary = next(s for s in steps if s["name"] == "Release Summary")
        self.assertNotIn("$" + "{{", summary["run"])
        self.assertIn("steps.semantic.outputs.new_release_git_tag", summary["env"]["RELEASE_TAG"])
        token = next(s for s in steps if s.get("id") == "app-token")["with"]
        self.assertEqual(token["permission-contents"], "write")
        self.assertEqual(token["permission-issues"], "write")
        self.assertEqual(token["permission-pull-requests"], "write")

    def test_dependabot_private_key_is_never_read_from_variables(self):
        path = WORKFLOWS / "dependabot-auto-merge.yml"
        self.assertNotIn("vars.APP_PRIVATE_KEY", path.read_text())
        token = next(s for s in load(path)["jobs"]["auto-merge"]["steps"] if s.get("id") == "app-token")["with"]
        self.assertEqual(token["private-key"], "$" + "{{ secrets.APP_PRIVATE_KEY }}")
        self.assertEqual(token["permission-contents"], "write")
        self.assertEqual(token["permission-pull-requests"], "write")

    def test_dependabot_readme_example_matches_contract(self):
        readme = (ROOT / "README.md").read_text()
        section_match = re.search(
            r"### `dependabot-auto-merge\.yml`.*?(?=\n---|\n### |\Z)",
            readme,
            re.DOTALL,
        )
        self.assertIsNotNone(section_match, "README missing dependabot-auto-merge.yml section")
        section = section_match.group(0)

        self.assertIn("vars.APP_ID", section)
        self.assertIn("secrets.APP_ID", section)
        self.assertIn("secrets.APP_PRIVATE_KEY", section)
        self.assertIn("secrets.token", section)
        self.assertIn("github.token", section)
        self.assertNotIn("vars.APP_PRIVATE_KEY", section)

        yaml_match = re.search(r"```yaml\n(.*?)\n```", section, re.DOTALL)
        self.assertIsNotNone(yaml_match, "README dependabot-auto-merge.yml section missing yaml snippet")
        example = yaml.load(yaml_match.group(1), Loader=yaml.BaseLoader)

        triggers = example["on"]
        self.assertIn("pull_request", triggers)
        self.assertNotIn("workflow_call", triggers)
        self.assertEqual(triggers["pull_request"]["types"], ["opened", "synchronize", "reopened"])

        job = example["jobs"]["auto-merge"]
        self.assertTrue(
            job["uses"].startswith("dallay/common-actions/.github/workflows/dependabot-auto-merge.yml@")
        )
        self.assertEqual(job["permissions"], {"contents": "write", "pull-requests": "write"})
        for actor in ("dependabot[bot]", "renovate[bot]", "dependabot-preview[bot]"):
            self.assertIn(actor, job["if"])
        self.assertEqual(job["with"], {"target": "squash", "approve": "true"})
        self.assertEqual(job["secrets"], "inherit")

    def test_private_deploy_permissions_concurrency_and_auth_mode(self):
        workflow = load(WORKFLOWS / "private-deploy.yml")
        self.assertEqual(workflow.get("permissions"), {})

        concurrency = workflow["concurrency"]
        expected_group = (
            "private-deploy-${{ github.repository }}-${{ github.workflow }}-${{ github.ref }}"
        )
        self.assertEqual(concurrency["group"], expected_group)
        self.assertEqual(concurrency["cancel-in-progress"], "false")
        self.assertNotIn("secrets.", concurrency["group"])
        self.assertNotIn("deployment-url", concurrency["group"])

        jobs = workflow["jobs"]
        self.assertEqual(jobs["deploy-oidc"]["needs"], "validate-auth-mode")
        self.assertEqual(jobs["deploy-oidc"]["if"], "${{ inputs.tailscale-auth-mode == 'oidc' }}")
        self.assertEqual(jobs["deploy-oidc"]["permissions"], {"id-token": "write"})

        self.assertEqual(jobs["deploy-oauth"]["needs"], "validate-auth-mode")
        self.assertEqual(jobs["deploy-oauth"]["if"], "${{ inputs.tailscale-auth-mode == 'oauth' }}")
        self.assertEqual(jobs["deploy-oauth"]["permissions"], {})

        validate_step = jobs["validate-auth-mode"]["steps"][0]
        for mode, valid in [
            ("oidc", True),
            ("oauth", True),
            ("", False),
            ("invalid", False),
            ("OIDC", False),
            ("OAUTH", False),
        ]:
            with self.subTest(tailscale_auth_mode=mode):
                proc, _, _ = self.execute(validate_step["run"], TAILSCALE_AUTH_MODE=mode)
                self.assertEqual(proc.returncode == 0, valid, proc.stderr)
                if not valid:
                    self.assertIn("::error::", proc.stderr)

    def test_private_deploy_readme_matches_workflow_contract(self):
        workflow = load(WORKFLOWS / "private-deploy.yml")
        readme = (ROOT / "README.md").read_text()
        self.assertNotIn("node --test", readme)

        match = re.search(
            r"### `private-deploy\.yml`.*?(?=\n## |\Z)",
            readme,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(match, "README.md must document private-deploy.yml")
        section = match.group(0)

        yaml_blocks = re.findall(r"```yaml\n(.*?)\n```", section, flags=re.DOTALL)
        self.assertGreaterEqual(len(yaml_blocks), 2)

        examples_by_mode = {}
        for block in yaml_blocks:
            parsed = yaml.load(block, Loader=yaml.BaseLoader)
            deploy_job = parsed["jobs"]["deploy"]
            mode = deploy_job["with"]["tailscale-auth-mode"]
            examples_by_mode[mode] = deploy_job

        self.assertEqual(set(examples_by_mode), {"oidc", "oauth"})
        required_permissions = workflow["jobs"]["deploy-oidc"]["permissions"]
        for mode, deploy_job in examples_by_mode.items():
            with self.subTest(example_mode=mode):
                self.assertEqual(deploy_job.get("permissions"), required_permissions)

        normalized = re.sub(r"\s+", " ", section).lower()
        self.assertIn("repository, caller workflow, and ref", normalized)
        self.assertNotIn("repository, caller workflow, ref, and target url", normalized)

        sh_blocks = re.findall(r"```sh\n(.*?)\n```", section, flags=re.DOTALL)
        self.assertTrue(sh_blocks, "private-deploy.yml section must include local verification commands")
        verification_block = sh_blocks[-1]
        self.assertIn("python3 -m unittest discover -s tests -v", verification_block)
        self.assertIn("actionlint .github/workflows/private-deploy.yml", verification_block)

    def test_all_checkout_steps_disable_persist_credentials(self):
        checkout_re = re.compile(r"^actions/checkout(?:@|/|$)")
        yaml_paths = sorted(
            path
            for base in (WORKFLOWS, ACTIONS)
            for pattern in ("*.yml", "*.yaml")
            for path in base.rglob(pattern)
        )
        self.assertTrue(yaml_paths, "Expected workflow and action YAML files")

        checked = 0
        for path in yaml_paths:
            doc = load(path) or {}
            rel = path.relative_to(ROOT)
            step_groups = []
            for job_name, job in (doc.get("jobs") or {}).items():
                if isinstance(job, dict) and job.get("steps"):
                    step_groups.append((f"job '{job_name}'", job["steps"]))
            runs = doc.get("runs")
            if isinstance(runs, dict) and runs.get("steps"):
                step_groups.append(("runs.steps", runs["steps"]))

            for location, steps in step_groups:
                for index, item in enumerate(steps):
                    if not isinstance(item, dict):
                        continue
                    uses = item.get("uses", "")
                    if not checkout_re.match(uses):
                        continue
                    checked += 1
                    with self.subTest(file=str(rel), location=location, step=index):
                        with_block = item.get("with") or {}
                        self.assertEqual(
                            with_block.get("persist-credentials"),
                            "false",
                            f"{rel} ({location}, step {index}) must set persist-credentials: false",
                        )

        self.assertGreater(checked, 0, "Expected at least one actions/checkout step to validate")

    def test_cache_maintenance_skips_checkout_and_requests_actions_write_only(self):
        checkout_re = re.compile(r"^actions/checkout(?:@|/|$)")
        workflow = load(WORKFLOWS / "cache-maintenance.yml")
        self.assertEqual(workflow.get("permissions"), {"actions": "write"})
        for job_name, job in (workflow.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            self.assertIsNone(
                job.get("permissions"),
                f"cache-maintenance.yml job '{job_name}' should not override permissions",
            )
            for index, item in enumerate(job.get("steps") or []):
                uses = item.get("uses", "") if isinstance(item, dict) else ""
                self.assertIsNone(
                    checkout_re.match(uses),
                    f"cache-maintenance.yml job '{job_name}' step {index} must not run actions/checkout",
                )


if __name__ == "__main__":
    unittest.main()
