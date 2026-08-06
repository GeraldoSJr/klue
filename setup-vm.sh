#!/bin/bash

# Script to prepare a fresh Ubuntu/Debian VM to run KLUE emulations.
# Usage: ./setup-vm.sh [--ko-repo REPO] [--go-version VERSION] [--k3d-version VERSION]
#
# Installs everything an emulation needs (Docker, kubectl, Helm, k3d, Go, tmux and the Python
# dependencies), initializes the submodules and leaves the VM ready for a run of several days.
# It does not create the cluster and does not start an emulation: the next steps are printed at
# the end. Running it again on a VM that is already prepared is safe.

# Exit if any command fails
set -euo pipefail

# Karpenter is built from source by kwok-karpenter-install/setup.sh, and its go.mod requires 1.23.0.
# The Go of the distribution is older than that on every Ubuntu LTS, so it is installed from the
# tarball of the release.
GO_VERSION="${GO_VERSION:-1.24.5}"
GO_MINIMUM_VERSION="1.23.0"
K3D_VERSION="${K3D_VERSION:-v5.8.3}"

# Registry that `ko` publishes the Karpenter image to. Without it the build of the emulation has
# nowhere to push, so it is exported in the profile of the user when given.
KO_REPO="${KO_DOCKER_REPO:-}"

# Directory where the toolchain of Karpenter puts the envtest binaries. It is created here so that
# hack/toolchain.sh does not have to fall back to sudo in the middle of the setup.
KUBEBUILDER_ASSETS="/usr/local/kubebuilder/bin"

YELLOW='\033[0;33m'
NC='\033[0m' # No Color

usage() {
    echo "Usage: $0 [--ko-repo REPO] [--go-version VERSION] [--k3d-version VERSION] [-h | --help]"
    echo ""
    echo "Options:"
    echo "  --ko-repo REPO        Registry the Karpenter image is pushed to (e.g. docker.io/user)."
    echo "                        Exported as KO_DOCKER_REPO in ~/.bashrc."
    echo "  --go-version VERSION  Go version to install (default: $GO_VERSION, minimum: $GO_MINIMUM_VERSION)"
    echo "  --k3d-version VERSION k3d version to install (default: $K3D_VERSION)"
    echo "  -h, --help            Show this message"
    exit 1
}

while [[ $# -gt 0 ]]; do
    case $1 in
        --ko-repo)
            KO_REPO="$2"
            shift 2
            ;;
        --go-version)
            GO_VERSION="$2"
            shift 2
            ;;
        --k3d-version)
            K3D_VERSION="$2"
            shift 2
            ;;
        -h|--help)
            usage
            ;;
        *)
            echo "Invalid option: $1"
            usage
            ;;
    esac
done

log() {
    echo "[SETUP VM] [INFO] $1"
}

warn() {
    echo "[SETUP VM] [WARN] $1"
}

command_exists() {
    command -v "$1" >/dev/null 2>&1
}

# Returns success when the first version is greater than or equal to the second one.
version_at_least() {
    [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]
}

check_prerequisites() {
    if ! command_exists apt-get; then
        echo "[SETUP VM] [ERROR] This script only supports Ubuntu/Debian VMs (apt-get not found)."
        exit 1
    fi

    if ! sudo -n true 2>/dev/null; then
        warn "sudo will ask for a password during the installation."
    fi
}

# 1. Packages of the distribution.
#
# tmux is here because an emulation of several days has to survive the ssh session it was started
# from, and rsync because the traces and the collected metrics are copied in and out of the VM.
install_apt_packages() {
    log "Installing packages of the distribution."
    sudo DEBIAN_FRONTEND=noninteractive apt-get update
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
        ca-certificates \
        curl \
        gnupg \
        git \
        jq \
        unzip \
        tmux \
        rsync \
        python3-venv \
        python3-pip
}

# 2. Docker. k3d runs the cluster inside it, and the Karpenter image is built and pushed with it.
install_docker() {
    if command_exists docker; then
        log "Docker is already installed."
    else
        log "Installing Docker."
        sudo install -m 0755 -d /etc/apt/keyrings
        curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
        sudo chmod a+r /etc/apt/keyrings/docker.gpg
        echo \
          "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
          $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
          sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
        sudo DEBIAN_FRONTEND=noninteractive apt-get update
        sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
            docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    fi

    sudo groupadd -f docker
    sudo usermod -aG docker "${USER}"

    # The cluster and the images survive a reboot of the VM only if the daemon comes back with it.
    sudo systemctl enable --now docker
}

# 3. kubectl
install_kubectl() {
    if command_exists kubectl; then
        log "kubectl is already installed."
        return
    fi

    log "Installing kubectl."
    local version
    version=$(curl -L -s https://dl.k8s.io/release/stable.txt)
    curl -sLO "https://dl.k8s.io/release/${version}/bin/linux/amd64/kubectl"
    sudo install -o root -g root -m 0755 kubectl /usr/local/bin/kubectl
    rm kubectl
}

# 4. Helm. Karpenter and the Cluster Autoscaler are installed from their charts.
install_helm() {
    if command_exists helm; then
        log "Helm is already installed."
        return
    fi

    log "Installing Helm."
    curl -fsSL -o get_helm.sh https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3
    chmod 700 get_helm.sh
    ./get_helm.sh
    rm get_helm.sh
}

# 5. k3d, which is what creates the cluster of the emulation.
install_k3d() {
    if command_exists k3d; then
        log "k3d is already installed ($(k3d version | head -1))."
        return
    fi

    log "Installing k3d $K3D_VERSION."
    curl -s https://raw.githubusercontent.com/k3d-io/k3d/main/install.sh | TAG="$K3D_VERSION" bash
}

# 6. Go, used to build Karpenter and the custom scheduler.
install_go() {
    if command_exists go; then
        local current
        current=$(go version | awk '{print $3}' | sed 's/^go//')
        if version_at_least "$current" "$GO_MINIMUM_VERSION"; then
            log "Go $current is already installed."
            return
        fi
        warn "Go $current is older than the $GO_MINIMUM_VERSION required by Karpenter. Installing $GO_VERSION."
    else
        log "Installing Go $GO_VERSION."
    fi

    curl -sLO "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz"
    sudo rm -rf /usr/local/go
    sudo tar -C /usr/local -xzf "go${GO_VERSION}.linux-amd64.tar.gz"
    rm "go${GO_VERSION}.linux-amd64.tar.gz"

    # The toolchain of Karpenter installs ko and the other tools into the "bin" of the Go workspace,
    # so both directories have to be in the PATH of every shell, including the ones of the setup.
    echo 'export PATH=$PATH:/usr/local/go/bin:$HOME/go/bin' | sudo tee /etc/profile.d/go.sh > /dev/null
    sudo chmod 0644 /etc/profile.d/go.sh
    export PATH=$PATH:/usr/local/go/bin:$HOME/go/bin
}

# 7. Directory of the envtest binaries.
prepare_kubebuilder_assets() {
    if [ -d "$KUBEBUILDER_ASSETS" ] && [ -w "$KUBEBUILDER_ASSETS" ]; then
        log "Directory of the envtest binaries is ready."
        return
    fi

    log "Creating $KUBEBUILDER_ASSETS for the toolchain of Karpenter."
    sudo mkdir -p "$KUBEBUILDER_ASSETS"
    sudo chown "$(whoami)" "$KUBEBUILDER_ASSETS"
}

# 8. Submodules: Karpenter, the Cluster Autoscaler and kube-prometheus.
init_submodules() {
    log "Initializing the submodules."
    git submodule update --init --recursive
}

# 9. Python dependencies of the tracer and of the collector.
install_python_deps() {
    if [ ! -f requirements.txt ]; then
        warn "requirements.txt not found. Skipping the Python dependencies."
        return
    fi

    if [ ! -d venv ]; then
        log "Creating the Python virtual environment in ./venv"
        python3 -m venv venv
    else
        log "Using the existing Python virtual environment in ./venv"
    fi

    log "Installing the Python dependencies."
    ./venv/bin/pip install --quiet --upgrade pip
    ./venv/bin/pip install --quiet -r requirements.txt
}

# 10. Registry of the Karpenter image.
configure_ko_repo() {
    if [ -z "$KO_REPO" ]; then
        warn "No registry given (--ko-repo). Export KO_DOCKER_REPO before running an emulation with --use-karpenter."
        return
    fi

    if grep -q "^export KO_DOCKER_REPO=" "$HOME/.bashrc" 2>/dev/null; then
        sed -i "s|^export KO_DOCKER_REPO=.*|export KO_DOCKER_REPO=$KO_REPO|" "$HOME/.bashrc"
    else
        echo "export KO_DOCKER_REPO=$KO_REPO" >> "$HOME/.bashrc"
    fi

    log "KO_DOCKER_REPO=$KO_REPO exported in ~/.bashrc"
}

# 11. Automatic reboots.
#
# An emulation of several days does not survive the reboot of the VM: the cluster comes back with
# Docker, but the process of the emulation does not, and the run restarts from zero.
disable_automatic_reboot() {
    if [ ! -d /etc/apt/apt.conf.d ]; then
        log "This VM does not use apt configuration files. Nothing to disable."
        return
    fi

    # apt reads the files of the directory in lexicographic order and the last value of an option is
    # the one that wins, so a file that sorts after 50unattended-upgrades disables the reboot
    # whatever the configuration of the image is, without editing a file managed by the distribution.
    log "Disabling the automatic reboot of the unattended upgrades."
    sudo tee /etc/apt/apt.conf.d/99klue-no-automatic-reboot > /dev/null <<'EOF'
// An emulation does not survive a reboot of the VM: the cluster comes back with Docker, but the
// process of the emulation does not, and a run of several days restarts from zero.
Unattended-Upgrade::Automatic-Reboot "false";
Unattended-Upgrade::Automatic-Reboot-WithUsers "false";
EOF
}

verify() {
    log "Versions installed:"
    for tool in docker kubectl helm k3d go tmux git jq; do
        if command_exists "$tool"; then
            printf '  %-10s %s\n' "$tool" "$($tool version 2>/dev/null | head -1 || $tool --version 2>/dev/null | head -1)"
        else
            printf '  %-10s %s\n' "$tool" "MISSING"
        fi
    done
}

next_steps() {
    echo ""
    echo -e "${YELLOW}--- NEXT STEPS ---${NC}"
    echo ""
    echo "1. Open a new session so that the group of Docker and the PATH of Go are applied:"
    echo "     exit  # and ssh into the VM again"
    echo ""
    echo "2. Log into the registry that the Karpenter image is pushed to:"
    echo "     docker login"
    echo ""
    echo "3. Copy the trace of the emulation into the VM, from your machine:"
    echo "     rsync -avP ~/emulation-data/ $USER@<vm>:~/emulation-data/"
    echo ""
    echo "4. Create the cluster:"
    echo "     k3d cluster create my-cluster"
    echo ""
    echo "5. Activate the Python environment and start the emulation inside tmux, so that it"
    echo "   survives the ssh session:"
    echo "     tmux new -s klue"
    echo "     source venv/bin/activate"
    echo "     ./execute-emulation.sh --sim --use-cluster my-cluster --data-path ~/emulation-data/<trace> \\"
    echo "         --use-karpenter --nodepool-path ~/emulation-data/<trace>/nodepool.yaml \\"
    echo "         --skip-infra --skip-setup 2>&1 | tee ~/klue-run.log"
    echo ""
    echo "   Detach with Ctrl-b d, come back with 'tmux attach -t klue'."
    echo ""
    echo "6. During the emulation, check that a collection lands every 12h:"
    echo "     ls -la output_csv_*.zip"
    echo "--------------------------------"
}

main() {
    check_prerequisites
    install_apt_packages
    install_docker
    install_kubectl
    install_helm
    install_k3d
    install_go
    prepare_kubebuilder_assets
    init_submodules
    install_python_deps
    configure_ko_repo
    disable_automatic_reboot
    verify
    next_steps
}

main "$@"
