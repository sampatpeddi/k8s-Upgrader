"""Read-only kubectl access, using whatever credentials the cloud adapter provides."""
import json
import shutil
import subprocess
import tempfile


class KubeError(RuntimeError):
    pass


class Kube:
    def __init__(self, provider):
        self.provider = provider
        self.dir = tempfile.mkdtemp(prefix="k8sup-")

    def _kubectl(self, *args):
        flags, env = self.provider.kube_access(self.dir)  # fresh token on every call
        p = subprocess.run(["kubectl", *flags, *args], env=env, capture_output=True,
                           text=True, timeout=180)
        if p.returncode:
            raise KubeError(f"kubectl {args[0]} failed: {p.stderr.strip()[-400:]}")
        return p.stdout

    def items(self, resource, namespaced=True):
        args = ["get", resource, "-o", "json"] + (["-A"] if namespaced else [])
        return json.loads(self._kubectl(*args))["items"]

    def raw(self, path):
        return self._kubectl("get", "--raw", path)

    def snapshot(self):
        return {
            "nodes": self.items("nodes", namespaced=False),
            "deployments": self.items("deployments"),
            "statefulsets": self.items("statefulsets"),
            "pdbs": self.items("pdb"),
            "pods": self.items("pods"),
        }

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)
