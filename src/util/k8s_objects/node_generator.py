from util.unique_reference import UniqueReferenceGenerator

class NodeGenerator:
    """
    A class responsible for generating Kubernetes Node objects,
    particularly for use with Kwok, based on instance data.
    """
    # Default versions and names as per the target YAML

    # Annotation the KWOK controller looks for to take over the lifecycle of a node
    KWOK_NODE_ANNOTATION = "kwok.x-k8s.io/node"
    # Annotation the kwok cloud provider of the Cluster Autoscaler uses to track which nodegroup
    # a node belongs to
    NODEGROUP_ANNOTATION = "cluster-autoscaler.kwok.nodegroup/name"

    def __init__(self):
        """
        Initializes the NodeGenerator.
        """
        self.reference_generator = UniqueReferenceGenerator()

        self.KWOK_DEFAULT_KUBE_VERSION = "kwok-v0.7.0"

    def find_instance(self, instance_type: str, instance_data: list) -> dict:
        """
        Returns the entry of instance_data that describes instance_type, or None when the
        instance type is not declared in the instance types file.
        """
        return next((item for item in instance_data if item["name"] == instance_type), None)

    def build_labels(self, instance_type: str, instance_info: dict, hostname: str = None) -> dict:
        """
        Builds the labels of a node of the given instance type.

        The hostname label is only set when a hostname is given: the Cluster Autoscaler copies
        its template nodes verbatim into every node of a nodegroup, so a hostname there would
        end up duplicated across nodes.
        """
        architecture = self.get_architecture(instance_info)
        os_type = self.get_operating_system(instance_info)
        offerings = instance_info.get("offerings", [])

        labels = {
            "eks-node-viewer/instance-price": str(next((o["Price"] for o in offerings if o["Available"]), "0")),
            "beta.kubernetes.io/arch": architecture,
            "beta.kubernetes.io/os": os_type,
            "kubernetes.io/arch": architecture,
            "kubernetes.io/os": os_type,
            "kwok.x-k8s.io/node": "true",
            "node.kubernetes.io/instance-type": instance_type,
        }

        if hostname:
            labels["kubernetes.io/hostname"] = hostname

        return labels

    def get_architecture(self, instance_info: dict) -> str:
        """
        Returns the architecture of an instance type, defaulting to amd64.
        """
        return instance_info.get("architecture", "amd64")

    def get_operating_system(self, instance_info: dict) -> str:
        """
        Returns the operating system of an instance type, defaulting to linux.
        """
        os_list = instance_info.get("operatingSystems", ["linux"])
        return os_list[0] if os_list else "linux"

    def build_capacity(self, instance_info: dict) -> dict:
        """
        Builds the capacity (and allocatable) resources of a node of the given instance type.
        """
        resources = instance_info.get("resources", {})

        return {
            "cpu": str(resources.get("cpu", "0")),
            "memory": resources.get("memory", "0Gi"),
            "pods": str(resources.get("pods", "0")),
            "ephemeral-storage": resources.get("ephemeral-storage", "0Gi")
        }

    def build_node_info(self, instance_info: dict) -> dict:
        """
        Builds the nodeInfo section of the status of a KWOK node.
        """
        return {
            "machineID": "",
            "systemUUID": "",
            "bootID": "",
            "kernelVersion": "",
            "osImage": "",
            "containerRuntimeVersion": "",
            "kubeletVersion": self.KWOK_DEFAULT_KUBE_VERSION,
            "kubeProxyVersion": self.KWOK_DEFAULT_KUBE_VERSION,
            "operatingSystem": self.get_operating_system(instance_info),
            "architecture": self.get_architecture(instance_info)
        }

    def build_taints(self) -> list:
        """
        Builds the taints of a fake node. The emulated workload tolerates this taint, which keeps
        the pods of the emulation away from the real nodes of the cluster.
        """
        return [
            {
                "key": self.KWOK_NODE_ANNOTATION,
                "effect": "NoSchedule",
                "value": "fake"
            }
        ]

    def generate_node(self,
                      instance_type: str,
                      instance_data: dict,
                      instance_name: str,
                      nodegroup: str = None,
                      ) -> dict:
        """
        Generates a Kubernetes Node object definition based on instance data.

        Args:
            instance_type (str): The name of the instance type. Expected to match
                                 instance_name["name"].
            instance_data (dict): Dictionary containing instance type details,
                                  including 'name', 'architecture', 'operatingSystems',
                                  and 'resources'.
            instance_name (str, optional): The name of the node. If None, a unique name is
                                           generated.
            nodegroup (str, optional): Nodegroup of the Cluster Autoscaler the node belongs to.
                                       When given, the node is annotated and gets the providerID
                                       the kwok cloud provider expects, so that the autoscaler
                                       accounts for it as one of the nodes of that nodegroup.

        Returns:
            dict: A dictionary representing the Node object, ready for YAML/JSON serialization.
        """

        instance_info = self.find_instance(instance_type, instance_data)

        if not instance_info:
            return None

        if instance_name == None:
            instance_name = self.reference_generator.generate_name()

        capacity_resources = self.build_capacity(instance_info)

        annotations = {
            self.KWOK_NODE_ANNOTATION: "fake"
        }

        spec = {
            "taints": self.build_taints(),
        }

        if nodegroup:
            annotations[self.NODEGROUP_ANNOTATION] = nodegroup
            spec["providerID"] = f"kwok:{instance_name}"

        metadata = {
            "name": instance_name,
            "labels": self.build_labels(instance_type, instance_info, hostname=instance_name),
            "annotations": annotations
        }

        status = {
            "capacity": capacity_resources,
            "allocatable": capacity_resources.copy(),
            "nodeInfo": self.build_node_info(instance_info),
            "phase": "Running"
        }

        node_definition = {
            "apiVersion": "v1",
            "kind": "Node",
            "metadata": metadata,
            "spec": spec,
            "status": status
        }

        return node_definition
