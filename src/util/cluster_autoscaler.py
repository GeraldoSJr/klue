"""
ClusterAutoscaler wraps the operations the emulation performs on the Cluster Autoscaler installed
by kwok-karpenter-install/setup.sh: applying the configuration of its kwok cloud provider and
controlling when it is allowed to run.
"""

import subprocess

class ClusterAutoscaler:
    # Namespace and name given to the deployment by setup.sh (fullnameOverride of the chart)
    NAMESPACE = "kube-system"
    DEPLOYMENT = "cluster-autoscaler"

    PROVIDER_CONFIG_PATH = "kwok-karpenter-install/configuration-files/cluster-autoscaler/kwok-provider-config.yaml"
    ROLLOUT_TIMEOUT = "300s"

    def log(self, message):
        """
        Logs a message with a "[CLUSTER AUTOSCALER]" prefix.
        """
        print(f"[CLUSTER AUTOSCALER] {message}")

    def apply(self, manifest_path):
        """
        Applies a manifest of the Cluster Autoscaler configuration to the cluster.
        """
        subprocess.run(["kubectl", "apply", "-f", manifest_path], check=True)

    def apply_provider_config(self):
        """
        Applies the kwok-provider-config ConfigMap.

        It is applied on every emulation because the chart installs a default configuration that
        groups the nodes by another label, and because the grouping key has to stay in sync with
        the label used by the generated templates.
        """
        self.log("[INFO] Applying the kwok provider configuration.")
        self.apply(self.PROVIDER_CONFIG_PATH)

    def apply_templates(self, templates_path):
        """
        Applies the kwok-provider-templates ConfigMap with the template nodes of the emulation.
        """
        self.log(f"[INFO] Applying the kwok provider templates from {templates_path}.")
        self.apply(templates_path)

    def restart(self):
        """
        Restarts the Cluster Autoscaler and waits for it to be ready again.

        The kwok cloud provider reads the templates only when it starts, so it has to be restarted
        after the templates of the emulation are applied.
        """
        self.log("[INFO] Restarting to load the applied configuration.")
        subprocess.run(
            ["kubectl", "rollout", "restart", "deployment", self.DEPLOYMENT, "-n", self.NAMESPACE],
            check=True
        )
        self.wait_rollout()

    def scale(self, replicas):
        """
        Scales the Cluster Autoscaler deployment, which is how the emulation stops and resumes the
        autoscaling of the cluster.
        """
        self.log(f"[INFO] Scaling the deployment to {replicas} replica(s).")
        subprocess.run(
            ["kubectl", "scale", "deployment", self.DEPLOYMENT, "-n", self.NAMESPACE, f"--replicas={replicas}"],
            check=True
        )

        if replicas > 0:
            self.wait_rollout()

    def wait_rollout(self):
        """
        Waits until the deployment finishes rolling out.
        """
        subprocess.run(
            ["kubectl", "rollout", "status", "deployment", self.DEPLOYMENT,
             "-n", self.NAMESPACE, f"--timeout={self.ROLLOUT_TIMEOUT}"],
            check=True
        )
