"""Contract every cloud adapter (EKS, GKE, AKS) implements.

Normalised shapes:
  describe()  -> {"name", "version", "ok": bool, "status": str}
  step        -> {"type": "control_plane" | "addon" | "nodegroup",
                  "name", "from", "to"}
"""


class Provider:
    cloud = ""
    label = ""

    def identity(self):
        """Who the tool is acting as (written to the audit log)."""
        raise NotImplementedError

    def describe(self):
        raise NotImplementedError

    def target_versions(self):
        """Minor versions ('1.33') the cloud offers as upgrade targets, or None if unknown."""
        raise NotImplementedError

    def resolve_target(self, minor_version):
        """Full cloud-specific version string for a minor version, or None."""
        raise NotImplementedError

    def checks(self, target, resolved):
        """Cloud-specific findings and the add-on / node pool steps.
        Returns (findings, steps). The control plane step is added by the caller."""
        raise NotImplementedError

    def step_done(self, step, target):
        raise NotImplementedError

    def run_step(self, step, target, log=print):
        """Start the step and block until the cloud reports it finished. Raise on failure."""
        raise NotImplementedError

    def kube_access(self, workdir):
        """Return (kubectl flags, environment) for read-only access with fresh credentials."""
        raise NotImplementedError
