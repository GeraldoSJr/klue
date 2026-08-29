"""
This class is responsible for running a trace emulation process. It applies a Kubernetes 
node pool configuration, initializes a tracer to process trace data, and runs a broker 
to handle the emulation steps. The script interacts with Kubernetes and processes trace 
files to simulate cluster behavior.
"""
import sys
import os
import json
import subprocess
import yaml
from tracer.tracer_karpenter import TracerKarpenter
from tracer.tracer_kwok import TracerKWOKOnly
from tracer.tracer_cluster_autoscaler import TracerClusterAutoscaler
from manager import Manager
from util import provisioners
from util.cluster_autoscaler import ClusterAutoscaler
from util.k8s_objects.kwok_provider_templates_generator import KwokProviderTemplatesGenerator

def parse_speed_by(value):
    """
    Normalizes a --speed-by value coming from the command line.

    An empty/missing value means the emulation runs at the speed of the original trace.

    Raises:
        ValueError: if the value is not a number, or is not >= 1.
    """
    if value in (None, ""):
        return 1.0

    try:
        speed_by = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Invalid --speed-by '{value}': expected a number.") from error

    if speed_by < 1:
        raise ValueError(f"Invalid --speed-by '{value}': expected a number >= 1.")

    return speed_by


class Main:
    INFRASTRUCTURE_DESCRIPTION_PATH = "/tmp/infrastructure_description.json"
    TEMPLATES_OUTPUT_PATH = "/tmp/kwok-provider-templates.yaml"

    def __init__(self, trace_path, nodepool_path, provisioner, tracer_skip, infrastructure, workload, skip_infra, skip_setup=False, templates_path=None, speed_by=1.0):
        self.trace_path = trace_path
        self.nodepool_path = nodepool_path
        self.provisioner = provisioner
        self.tracer_skip = tracer_skip
        self.infrastructure = infrastructure
        self.workload = workload
        self.skip_infra = skip_infra
        self.skip_setup = skip_setup
        self.templates_path = templates_path
        self.speed_by = speed_by

    def log(self, message):
        """
        Logs a message with a "[MAIN]" prefix.
        """
        print(f"[MAIN] {message}")

    def apply_nodepool(self):
        """
        Applies the Kubernetes node pool configuration using kubectl apply.
        
        This method runs the command `kubectl apply -f <nodepool_path>` to apply the 
        specified node pool configuration to the Kubernetes cluster.
        """
        
        subprocess.run(["kubectl", "apply", "-f", self.nodepool_path])

    def get_nodepool_name(self):
        """
        Reads the name of the NodePool declared in the nodepool manifest.

        It is used by the tracer when the trace has no karpenter_pods_state metric, since the
        nodepool of the emulation cluster is the only one the pods can be assigned to.
        """
        try:
            with open(self.nodepool_path, encoding="utf-8") as f:
                for document in yaml.safe_load_all(f):
                    if document and document.get("kind") == "NodePool":
                        return document["metadata"]["name"]
            print(f"[MAIN] [WARN] No NodePool found in {self.nodepool_path}. Using 'default'.")
        except (OSError, KeyError, yaml.YAMLError) as error:
            print(f"[MAIN] [WARN] Could not read the nodepool name from {self.nodepool_path} ({error}). Using 'default'.")

        return "default"

    def run_tracer(self):
        tracer = None
        if self.provisioner == provisioners.KARPENTER:
            tracer = TracerKarpenter(
                os.path.join(self.trace_path, "kube_pod_container_resource_requests.csv"),
                os.path.join(self.trace_path, "karpenter_pods_state.csv"),
                os.path.join(self.trace_path, "kube_pod_owner.csv"),
                os.path.join(self.trace_path, "kube_replicaset_owner.csv"),
                os.path.join(self.trace_path, "instance_types.json"),
                skip_setup=self.skip_setup,
                nodepool_name=self.get_nodepool_name()
            )
        elif self.provisioner == provisioners.CLUSTER_AUTOSCALER:
            tracer = TracerClusterAutoscaler(
                os.path.join(self.trace_path, "kube_pod_container_resource_requests.csv"),
                os.path.join(self.trace_path, "karpenter_pods_state.csv"),
                os.path.join(self.trace_path, "kube_pod_owner.csv"),
                os.path.join(self.trace_path, "kube_replicaset_owner.csv"),
                os.path.join(self.trace_path, "instance_types.json"),
                skip_setup=self.skip_setup
            )
        else:
            tracer = TracerKWOKOnly(
                os.path.join(self.trace_path, "kube_pod_container_resource_requests.csv"),
                os.path.join(self.trace_path, "container_cpu_usage_seconds_total.csv"),
                os.path.join(self.trace_path, "kube_pod_owner.csv"),
                os.path.join(self.trace_path, "kube_pod_status_phase.csv"),
                os.path.join(self.trace_path, "kube_replicaset_owner.csv"),
                os.path.join(self.trace_path, "instance_types.json"),
                skip_setup=self.skip_setup
            )

        # Executa o tracer.py
        if not self.tracer_skip:
            tracer.run()

    def run_manager(self):
        """
        Initializes and runs the Manager to handle the emulation process.
        This method creates an instance of the Manager class with the provided
        parameters and calls its run method to start the emulation.
        """
        # Executa o broker.py
        manager = Manager(provisioner=self.provisioner, infrastructure=self.infrastructure, workload=self.workload, skip_infra=self.skip_infra, skip_setup=self.skip_setup, speed_by=self.speed_by)
        manager.run()

    def count_setup_nodes_by_instance_type(self):
        """
        Counts, by instance type, the nodes of the setup phase generated by the tracer.

        The Cluster Autoscaler keeps the size of each nodegroup in a counter initialized from the
        desired-count annotation of the template, so it has to start knowing about the nodes KLUE
        creates for the setup phase. Without it the autoscaler would consider the nodegroups empty
        and provision nodes the emulation already has.
        """
        desired_counts = {}

        try:
            with open(self.INFRASTRUCTURE_DESCRIPTION_PATH, encoding="utf-8") as f:
                infrastructure = json.load(f)
        except (OSError, json.JSONDecodeError) as error:
            self.log(f"[WARN] Could not read {self.INFRASTRUCTURE_DESCRIPTION_PATH} ({error}). Every nodegroup will start empty.")
            return desired_counts

        for node in infrastructure.get('setup', []):
            instance_type = node.get('metadata', {}).get('labels', {}).get(KwokProviderTemplatesGenerator.NODEGROUP_LABEL)
            if instance_type:
                desired_counts[instance_type] = desired_counts.get(instance_type, 0) + 1

        return desired_counts

    def apply_cluster_autoscaler_config(self):
        """
        Applies the configuration of the kwok cloud provider of the Cluster Autoscaler and restarts
        it so that it provisions the instance types of the trace.

        The templates are generated from the instance_types.json of the trace, unless a ready made
        kwok-provider-templates manifest was given with --templates-path.
        """
        cluster_autoscaler = ClusterAutoscaler()
        cluster_autoscaler.apply_provider_config()

        templates_path = self.templates_path
        if templates_path:
            self.log(f"[INFO] Using the kwok provider templates given in {templates_path}.")
        else:
            generator = KwokProviderTemplatesGenerator(os.path.join(self.trace_path, "instance_types.json"))
            templates_path = generator.write_configmap(
                self.TEMPLATES_OUTPUT_PATH,
                desired_counts=self.count_setup_nodes_by_instance_type()
            )

        cluster_autoscaler.apply_templates(templates_path)
        cluster_autoscaler.restart()

    def run(self):
        """
        Executes the emulation process in the order the chosen provisioner requires.

        Karpenter needs its nodepool applied before the tracer, which reads the nodepool from the
        cluster to generate the nodeclaims of the setup phase. The Cluster Autoscaler is the
        opposite: its templates are generated from the output of the tracer, so its configuration
        is applied afterwards.
        """
        if self.provisioner == provisioners.KARPENTER:
            self.apply_nodepool()
            self.run_tracer()
        elif self.provisioner == provisioners.CLUSTER_AUTOSCALER:
            self.run_tracer()
            self.apply_cluster_autoscaler_config()
        else:
            self.run_tracer()

        self.run_manager()

if __name__ == "__main__":
    """
    Main function to execute the trace emulation process.

    This function performs the following steps:
    1. Validates the command-line arguments to ensure the required paths and options are provided.
    2. Applies the configuration of the chosen provisioner (the nodepool of Karpenter or the kwok
       provider configuration of the Cluster Autoscaler).
    3. Initializes and runs the appropriate Tracer to process trace files.
    4. Optionally skips the tracer step based on user input.
    5. Initializes and runs the Manager to handle the emulation process.
    """
    if len(sys.argv) < 3:
        print(f"Uso: {sys.argv[0]} <data_path> <nodepool_path> <{'/'.join(provisioners.ALL)}> <skip-tracer/no-skip> <infrastructure> <workload> <skip-infra/no-skip-infra> [skip-setup/no-skip-setup] [templates_path] [speed_by]")
        sys.exit(1)

    trace_path = sys.argv[1]
    nodepool_path = sys.argv[2]
    provisioner = provisioners.parse(sys.argv[3])
    tracer_skip = True if (sys.argv[4] == "skip-tracer") else False
    infrastructure = sys.argv[5]
    workload = sys.argv[6]
    skip_infra = True if (len(sys.argv) > 7 and sys.argv[7] == "skip-infra") else False
    skip_setup = True if (len(sys.argv) > 8 and sys.argv[8] == "skip-setup") else False
    templates_path = sys.argv[9] if len(sys.argv) > 9 and sys.argv[9] else None
    speed_by = parse_speed_by(sys.argv[10] if len(sys.argv) > 10 else None)

    main_instance = Main(trace_path, nodepool_path, provisioner, tracer_skip, infrastructure, workload, skip_infra, skip_setup, templates_path, speed_by)

    main_instance.run()
