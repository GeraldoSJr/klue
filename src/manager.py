"""
Manager class is responsible for managing Kubernetes resources and orchestrating the setup and execution
of a trace emulation process. It interacts with the Kubernetes API to manage namespaces, deployments,
nodeclaims, and other resources, while also handling custom logic for scaling and disruption times.
"""

import subprocess
from pods_mapping import PodsMapping
from collector import Collector
from workload.manager import WorkloadManager
from infrastructure.manager import InfrastructureManager
from util import provisioners
import threading

class Manager:
    """
    Manager class is responsible for managing Kubernetes resources and orchestrating the setup and execution
    of a trace emulation process. It interacts with the Kubernetes API to manage namespaces, deployments,
    nodeclaims, and other resources, while also handling custom logic for scaling and disruption times.
    Attributes:
        input_step (int): Time step interval for processing trace entries.
        data_path (string): The path of the JSON with the objects that will be applied by broker.
    """

    def __init__(self, data_path='/tmp', provisioner=provisioners.KARPENTER, infrastructure=None, workload=None, skip_infra=False, skip_setup=False, speed_by=1):
        """
        Initializes the Manager class.
        """
        self.infrastructure = infrastructure
        self.workload = workload
        self.skip_infra = skip_infra
        self.skip_setup = skip_setup

        if not self.skip_infra:
            self.infrastructure_manager = InfrastructureManager(f"{data_path}/infrastructure_description.json", provisioner, infrastructure, speed_by)
        self.workload_manager = WorkloadManager(f"{data_path}/workload_description.json", workload, speed_by)

        self.pods_mapping = PodsMapping(provisioner)
        self.collector = Collector(step=30)

    def log(self, message):
        """
        Logs a message with a "[BROKER]" prefix.
        """
        print(f"[BROKER] {message}")

    def start_mapping_and_scheduler(self):
        """
        Starts the process of mapping pods and running the scheduler.

        This method performs the following actions:
        1. Executes the `run` method of the `pods_mapping` object to initiate pod mapping.
        2. Runs the `build-scheduler.sh` script using a subprocess call to set up the scheduler.
        """
        self.pods_mapping.run()
        subprocess.run(["bash", "src/build-scheduler.sh"], check=True)

    def run(self):
        """
        Executes the main workflow of the Broker.

        This method orchestrates the entire lifecycle of the Broker's operation.
        """
        self.log("[INFO] Starting Broker.")
        self.log("[INFO] Preparing to start emulation.")
        if not self.skip_infra:
            self.infrastructure_manager.before_setup()
        self.workload_manager.before_setup()

        self.log("[INFO] Executing setup of infrastructure and workload.")
        if not self.skip_infra:
            self.infrastructure_manager.setup()
        self.workload_manager.setup()

        # The custom scheduler only exists to pin the setup pods to the nodes they were running
        # on in the trace. Without setup there is nothing to pin: the pods are scheduled by the
        # default scheduler, which is what marks them as unschedulable and makes Karpenter
        # provision the nodes.
        if not self.skip_setup:
            self.start_mapping_and_scheduler()

        self.workload_manager.before_emulation()
        if not self.skip_infra:
            self.infrastructure_manager.before_emulation()

        # The collection runs while the emulation is going on, and not only at its end, because the
        # Prometheus of kube-prometheus keeps 24h of data: in an emulation of several days the first
        # days would already have been deleted by the time a single collection at the end ran.
        subprocess.run(["bash", "src/port-forward.sh"], check=True)
        self.collector.check_metrics_available()

        self.log("[INFO] Starting emulation.")

        self.collector.start_periodic_collection()

        # 1. Criar as threads para os métodos de emulação
        workload_emulation_thread = threading.Thread(
            target=self.workload_manager.emulation,
            name="WorkloadEmulationThread"
        )

        if not self.skip_infra:
            infra_emulation_thread = threading.Thread(
                target=self.infrastructure_manager.emulation,
                name="InfraEmulationThread"
            )
            self.log("[INFO] Starting emulation thread for InfrastructureManager.")
            infra_emulation_thread.start()

        self.log("[INFO] Starting emulation thread for WorkloadManager.")
        workload_emulation_thread.start()

        if not self.skip_infra:
            infra_emulation_thread.join()
            self.log("[INFO] InfrastructureManager emulation thread completed.")
        workload_emulation_thread.join()
        self.log("[INFO] WorkloadManager emulation thread completed.")

        self.collector.stop_periodic_collection()

        self.log("[INFO] Emulation completed. Tearing down workload and temp files.")
        if not self.skip_infra:
            self.infrastructure_manager.tear_down()
        self.workload_manager.tear_down()
