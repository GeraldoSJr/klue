"""
KwokProviderTemplatesGenerator turns the instance types of a trace into the template nodes the
kwok cloud provider of the Cluster Autoscaler reads.

The provider groups the template nodes into nodegroups by the value of a label (configured in the
kwok-provider-config ConfigMap as node.kubernetes.io/instance-type), so one template node per
instance type gives one nodegroup per instance type: the same granularity Karpenter gets from the
node.kubernetes.io/instance-type requirement of its nodepool. When the autoscaler scales a
nodegroup up, it copies the template node, which is how the provisioned nodes end up with the
capacity declared in instance_types.json.
"""

import json
import yaml
from util.cluster_autoscaler import ClusterAutoscaler
from util.k8s_objects.node_generator import NodeGenerator

class BlockString(str):
    """
    A string dumped as a YAML block scalar, so that the generated templates stay readable inside
    the ConfigMap that carries them.
    """

def represent_block_string(dumper, data):
    return dumper.represent_scalar('tag:yaml.org,2002:str', data, style='|')

yaml.add_representer(BlockString, represent_block_string, Dumper=yaml.SafeDumper)

class KwokProviderTemplatesGenerator:
    CONFIGMAP_NAME = "kwok-provider-templates"
    CONFIGMAP_KEY = "templates"
    # The provider only reads ConfigMaps of the namespace of its own pod (POD_NAMESPACE)
    NAMESPACE = ClusterAutoscaler.NAMESPACE

    NODEGROUP_LABEL = "node.kubernetes.io/instance-type"
    MIN_COUNT_ANNOTATION = "cluster-autoscaler.kwok.nodegroup/min-count"
    MAX_COUNT_ANNOTATION = "cluster-autoscaler.kwok.nodegroup/max-count"
    DESIRED_COUNT_ANNOTATION = "cluster-autoscaler.kwok.nodegroup/desired-count"

    MIN_COUNT = 0
    MAX_COUNT = 100000

    # Every template travels inside a ConfigMap, and a ConfigMap cannot exceed 1MiB
    MAX_CONFIGMAP_BYTES = 1048576

    def __init__(self, instance_types_path, max_count=MAX_COUNT):
        """
        Initializes the generator with the instance types file of the trace.
        """
        self.instance_types_path = instance_types_path
        self.max_count = max_count
        self.node_generator = NodeGenerator()

    def log(self, message):
        """
        Logs a message with a "[KWOK PROVIDER TEMPLATES GENERATOR]" prefix.
        """
        print(f"[KWOK PROVIDER TEMPLATES GENERATOR] {message}")

    def load_instance_types(self):
        """
        Loads the instance types declared in the instance types file of the trace.
        """
        with open(self.instance_types_path, encoding="utf-8") as f:
            return json.load(f)

    def generate_node_template(self, instance_info, desired_count=0):
        """
        Generates the template node of the nodegroup of an instance type.

        The template carries no hostname label on purpose: the autoscaler copies the template
        verbatim into every node it creates for the nodegroup, and only overrides the node name.
        """
        instance_type = instance_info["name"]

        annotations = {
            # Makes the KWOK controller take over the nodes the autoscaler creates from this
            # template, which is what turns them into running fake nodes.
            NodeGenerator.KWOK_NODE_ANNOTATION: "fake",
            self.MIN_COUNT_ANNOTATION: str(self.MIN_COUNT),
            self.MAX_COUNT_ANNOTATION: str(self.max_count),
            self.DESIRED_COUNT_ANNOTATION: str(desired_count)
        }

        capacity = self.node_generator.build_capacity(instance_info)

        return {
            "apiVersion": "v1",
            "kind": "Node",
            "metadata": {
                "name": instance_type,
                "labels": self.node_generator.build_labels(instance_type, instance_info),
                "annotations": annotations
            },
            "spec": {
                "taints": self.node_generator.build_taints()
            },
            "status": {
                "capacity": capacity,
                "allocatable": capacity.copy(),
                "nodeInfo": self.node_generator.build_node_info(instance_info),
                "phase": "Running",
                "conditions": [
                    {
                        "type": "Ready",
                        "status": "True",
                        "reason": "KubeletReady",
                        "message": "kwok node is ready"
                    }
                ]
            }
        }

    def generate_templates(self, desired_counts=None):
        """
        Generates the template nodes of every instance type of the trace.

        Args:
            desired_counts (dict, optional): number of nodes of each instance type that already
                exist in the cluster when the autoscaler starts (the nodes of the setup phase).
                The autoscaler tracks the size of a nodegroup with a counter initialized from
                this annotation, so it has to match the nodes KLUE created for the setup.
        """
        desired_counts = desired_counts or {}

        templates = []
        for instance_info in self.load_instance_types():
            desired_count = desired_counts.get(instance_info["name"], 0)
            templates.append(self.generate_node_template(instance_info, desired_count))

        self.log(f"[INFO] Generated {len(templates)} template nodes (one nodegroup per instance type).")

        return templates

    def generate_configmap(self, desired_counts=None):
        """
        Generates the kwok-provider-templates ConfigMap with the template nodes of the trace.
        """
        templates = {
            "apiVersion": "v1",
            "kind": "List",
            "metadata": {"resourceVersion": ""},
            "items": self.generate_templates(desired_counts)
        }

        rendered_templates = yaml.safe_dump(templates, default_flow_style=False, sort_keys=False)
        self.check_size(rendered_templates, len(templates["items"]))

        return {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": self.CONFIGMAP_NAME,
                "namespace": self.NAMESPACE
            },
            "data": {
                self.CONFIGMAP_KEY: BlockString(rendered_templates)
            }
        }

    def check_size(self, rendered_templates, amount_of_templates):
        """
        Checks that the rendered templates still fit in a ConfigMap.

        Raises:
            ValueError: when the templates of the declared instance types do not fit, in which case
                the instance types of the trace have to be narrowed down to the ones the emulation
                is allowed to provision.
        """
        size = len(rendered_templates.encode("utf-8"))

        if size > self.MAX_CONFIGMAP_BYTES:
            raise ValueError(
                f"The templates of the {amount_of_templates} instance types of {self.instance_types_path} "
                f"take {size} bytes, more than the {self.MAX_CONFIGMAP_BYTES} bytes a ConfigMap holds. "
                "Keep in the instance types file only the instance types the emulation can provision."
            )

        self.log(f"[INFO] Templates take {size} bytes of the {self.MAX_CONFIGMAP_BYTES} bytes a ConfigMap holds.")

    def write_configmap(self, output_path, desired_counts=None):
        """
        Writes the kwok-provider-templates ConfigMap to output_path and returns the path, so that
        the generated templates can be inspected after (and applied to) an emulation.
        """
        configmap = self.generate_configmap(desired_counts)

        with open(output_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(configmap, f, default_flow_style=False, sort_keys=False)

        self.log(f"[INFO] Templates written to {output_path}.")

        return output_path
