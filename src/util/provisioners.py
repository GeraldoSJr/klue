"""
Identifiers of the node provisioners supported by the emulation. The provisioner decides who
creates the nodes during an emulation: Karpenter, the Cluster Autoscaler, or KLUE itself (none),
in which case the nodes come from the infrastructure trace.
"""

KARPENTER = "karpenter"
CLUSTER_AUTOSCALER = "cluster-autoscaler"
NONE = "none"

ALL = (KARPENTER, CLUSTER_AUTOSCALER, NONE)

# Values accepted by the previous versions of execute-emulation.sh and setup.sh
LEGACY_VALUES = {
    "karpenter-on": KARPENTER,
    "karpenter-off": NONE,
    "": NONE,
}


def parse(value):
    """
    Normalizes a provisioner name coming from the command line.

    Raises:
        ValueError: if the value does not name a supported provisioner.
    """
    provisioner = LEGACY_VALUES.get(value, value)

    if provisioner not in ALL:
        raise ValueError(f"Unknown provisioner '{value}' (expected one of {', '.join(ALL)}).")

    return provisioner
