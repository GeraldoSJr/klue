"""
This class processes Kubernetes pod metrics for emulations driven by the Cluster Autoscaler.

The pipeline is the same one used for Karpenter (the workload is provisioner agnostic and the
node churn during the emulation belongs to the autoscaler, not to the trace), so this class only
changes how the infrastructure of the setup phase is described: the Cluster Autoscaler has no
NodeClaim, its nodes are plain KWOK Node objects annotated with the nodegroup they belong to.
"""

import json
from util import provisioners
from util.k8s_object_generator import K8SObjectGenerator
from tracer.tracer_karpenter import TracerKarpenter

class TracerClusterAutoscaler(TracerKarpenter):
    """
    Processes Kubernetes pod and node data to generate a trace for an emulation driven by the
    Cluster Autoscaler.

    Parameters are the same as TracerKarpenter, minus the nodepool: the Cluster Autoscaler groups
    nodes by instance type (see KwokProviderTemplatesGenerator), so there is no nodepool to assign
    the pods to.
    """

    # The trace keeps a nodepool column because it is part of the pipeline shared with Karpenter,
    # but it plays no role in an emulation driven by the Cluster Autoscaler.
    NODEPOOL_NAME = provisioners.NONE

    def __init__(self, kube_pod_container_resource_requests_path, pods_state_path, kube_pod_owner_path, kube_replicaset_owner_path, instance_types_path, skip_setup=False):
        """
        Initializes the Tracer class with the paths to various Kubernetes-related data files.
        """
        super().__init__(
            kube_pod_container_resource_requests_path,
            pods_state_path,
            kube_pod_owner_path,
            kube_replicaset_owner_path,
            instance_types_path,
            skip_setup=skip_setup,
            nodepool_name=self.NODEPOOL_NAME
        )

        self.k8s_objects_generator = K8SObjectGenerator(
            provisioner=provisioners.CLUSTER_AUTOSCALER,
            custom_scheduler=not skip_setup
        )

    def generate_infrastructure_objects(self):
        """
        Generates the KWOK nodes of the setup phase, one for each node of the trace that was
        running pods at the first timestamp.

        Each node is annotated with the nodegroup of its instance type, so that the Cluster
        Autoscaler accounts for it as one of the nodes of that nodegroup instead of treating it as
        a node outside of its control. The emulation list is left empty on purpose: from the first
        timestamp on it is the autoscaler, not the trace, that creates and deletes nodes.
        """
        infrastructure_objects = {'setup': [], 'emulation': []}

        df_unique = self.df_pods_allocation.drop_duplicates(subset=['node', 'instance_type']).reset_index(drop=True)
        df_unique.to_csv("/tmp/nodes.csv", index=False)

        with open(self.instance_types_path, encoding="utf-8") as f:
            instance_data = json.load(f)

        if not self.skip_setup:
            for _, row in df_unique.iterrows():
                instance_type = row['instance_type']
                node = self.k8s_objects_generator.generate_node(
                    instance_type,
                    instance_data,
                    row['node'],
                    nodegroup=instance_type
                )
                if node:
                    infrastructure_objects['setup'].append(node)

        return infrastructure_objects
