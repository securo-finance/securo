"""Run with python3 .github/ci/test_helm_strategy.py; needs helm on PATH
(or HELM=/path/to/helm).

The backend, worker, beat and MCP server pods mount the same claims. Under
RollingUpdate a ReadWriteOnce claim strands the new pod on another node,
waiting for a volume the old pod still holds, until `helm upgrade --wait`
times out (#2187). The chart picks Recreate for those pods unless the claims
are all ReadWriteMany or off, and keeps a strategy set in the values as given.
Each case is linted and rendered, and the `strategy` block of every
Deployment is read back from the manifest.
"""

import os
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CHART = str(REPO / "charts" / "securo")
HELM = os.environ.get("HELM", "helm")

# Template, values key. The MCP server is off by default, so every case
# turns it on to reach its Deployment.
DEPLOYMENTS = {
    "templates/backend/deployment.yaml": "backend",
    "templates/worker/deployment.yaml": "celeryWorker",
    "templates/beat/deployment.yaml": "celeryBeat",
    "templates/mcp-server/deployment.yaml": "mcpServer",
}
BASE = ["--set", "mcpServer.enabled=true"]

RECREATE = ["type: Recreate", "rollingUpdate: null"]
ROLLING = ["type: RollingUpdate"]
ALL_RWX = [
    "--set", "persistence.attachments.accessMode=ReadWriteMany",
    "--set", "persistence.backups.accessMode=ReadWriteMany",
    "--set", "persistence.agentKnowledge.accessMode=ReadWriteMany",
    "--set", "persistence.agentEmbeddingModels.accessMode=ReadWriteMany",
]


def helm(*args: str) -> str:
    result = subprocess.run(
        [HELM, *args], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise AssertionError(f"helm {' '.join(args)} failed:\n{result.stderr}")
    return result.stdout


def strategies(*values: str) -> dict[str, list[str]]:
    """The `spec.strategy` lines of each Deployment, de-indented."""
    helm("lint", CHART, *BASE, *values)
    found = {}
    for template, key in DEPLOYMENTS.items():
        manifest = helm(
            "template", "securo-test", CHART, "--show-only", template,
            *BASE, *values,
        )
        lines = manifest.splitlines()
        start = lines.index("  strategy:")
        block = []
        for line in lines[start + 1:]:
            if not line.startswith("    "):
                break
            block.append(line[4:])
        found[key] = block
    return found


class DeploymentStrategy(unittest.TestCase):
    def assert_all(self, found: dict[str, list[str]], expected: list[str]):
        for key, block in found.items():
            with self.subTest(key=key):
                self.assertEqual(block, expected)

    def test_default_readwriteonce_recreates(self):
        self.assert_all(strategies(), RECREATE)

    def test_readwritemany_rolls(self):
        self.assert_all(strategies(*ALL_RWX), ROLLING)

    def test_persistence_off_rolls(self):
        self.assert_all(
            strategies("--set", "persistence.attachments.enabled=false"),
            ROLLING,
        )

    def test_one_readwriteonce_claim_is_enough(self):
        # Attachments on RWX, but managed backups on a RWO claim: the pods
        # that mount backups recreate, the MCP server (no backups) rolls.
        found = strategies(
            "--set", "persistence.attachments.accessMode=ReadWriteMany",
            "--set", "persistence.backups.enabled=true",
        )
        for key in ("backend", "celeryWorker", "celeryBeat"):
            self.assertEqual(found[key], RECREATE, key)
        self.assertEqual(found["mcpServer"], ROLLING)

    def test_agent_volumes_count_only_with_agents_on(self):
        rwx_attachments = [
            "--set", "persistence.attachments.accessMode=ReadWriteMany",
        ]
        self.assert_all(strategies(*rwx_attachments), ROLLING)
        self.assert_all(
            strategies(*rwx_attachments, "--set", "config.agentsEnabled=true"),
            RECREATE,
        )

    def test_explicit_strategy_is_kept(self):
        args = []
        for key in DEPLOYMENTS.values():
            args += [
                "--set", f"{key}.strategy.type=RollingUpdate",
                "--set", f"{key}.strategy.rollingUpdate.maxSurge=0",
                "--set", f"{key}.strategy.rollingUpdate.maxUnavailable=1",
            ]
        self.assert_all(
            strategies(*args),
            [
                "rollingUpdate:",
                "  maxSurge: 0",
                "  maxUnavailable: 1",
                "type: RollingUpdate",
            ],
        )

    def test_explicit_recreate_on_readwritemany_is_kept(self):
        args = list(ALL_RWX)
        for key in DEPLOYMENTS.values():
            args += ["--set", f"{key}.strategy.type=Recreate"]
        self.assert_all(strategies(*args), ["type: Recreate"])


if __name__ == "__main__":
    unittest.main()
