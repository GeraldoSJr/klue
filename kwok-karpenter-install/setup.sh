if [ $# -lt 1 ]; then
	echo "Uso: $0 <karpenter|cluster-autoscaler|none>"
	exit 1
fi

PROVISIONER="$1"

# Compatibilidade com os valores antigos da flag
case "$PROVISIONER" in
	karpenter-on) PROVISIONER="karpenter" ;;
	karpenter-off) PROVISIONER="none" ;;
esac

# O Cluster Autoscaler roda no mesmo namespace do Karpenter, que é o namespace onde o Prometheus
# do kube-prometheus já tem permissão para coletar métricas.
CLUSTER_AUTOSCALER_NAMESPACE="kube-system"
CLUSTER_AUTOSCALER_DEPLOYMENT="cluster-autoscaler"
CLUSTER_AUTOSCALER_CHART_VERSION="9.59.0"
# Mesma versão do commit fixado no submódulo cluster-autoscaler-code (cluster-autoscaler-1.35.2)
CLUSTER_AUTOSCALER_IMAGE_TAG="v1.35.2"
CLUSTER_AUTOSCALER_MAX_NODES="100000"
# The Kubernetes client of the Cluster Autoscaler defaults to 5 QPS / 10 burst, which an emulation
# with thousands of pods exhausts: the autoscaler then waits ~200ms before each call (visible as
# "client-side throttling" in its log), and since the events it records share the limiter with the
# calls that provision nodes, the provisioning latency measured by the emulation stops being the
# latency of the autoscaler and becomes the latency of its rate limiter.
CLUSTER_AUTOSCALER_CLIENT_QPS="50"
CLUSTER_AUTOSCALER_CLIENT_BURST="100"

MONITORING_NAMESPACE="monitoring"

install_karpenter() {
	go install github.com/google/ko@latest
	export PATH=$PATH:~/go/bin
	source ~/.bashrc

	docker login

	cd karpenter-code

	make toolchain
	make build
	make install-kwok
	make apply
	# make gen_instance_types

	cd ..

	kubectl apply -f configuration-files/karpenter-servicemonitor.yml
}

install_cluster_autoscaler() {
	# O provider kwok já vem compilado na imagem oficial do Cluster Autoscaler, então aqui
	# apenas instalamos o chart. O submódulo cluster-autoscaler-code fixa a versão do código
	# que corresponde à imagem instalada.
	helm repo add autoscaler https://kubernetes.github.io/autoscaler
	helm repo update autoscaler

	helm upgrade --install "$CLUSTER_AUTOSCALER_DEPLOYMENT" autoscaler/cluster-autoscaler \
		--version "$CLUSTER_AUTOSCALER_CHART_VERSION" \
		--namespace "$CLUSTER_AUTOSCALER_NAMESPACE" \
		--set cloudProvider=kwok \
		--set autoDiscovery.clusterName=klue \
		--set fullnameOverride="$CLUSTER_AUTOSCALER_DEPLOYMENT" \
		--set image.tag="$CLUSTER_AUTOSCALER_IMAGE_TAG" \
		--set maxNodesTotal="$CLUSTER_AUTOSCALER_MAX_NODES" \
		--set extraArgs.kube-client-qps="$CLUSTER_AUTOSCALER_CLIENT_QPS" \
		--set extraArgs.kube-client-burst="$CLUSTER_AUTOSCALER_CLIENT_BURST" \
		--set serviceMonitor.enabled=true \
		--set serviceMonitor.namespace="$CLUSTER_AUTOSCALER_NAMESPACE" \
		--wait

	# O chart instala um kwok-provider-config que agrupa os nós pelo label kwok-nodegroup.
	# O nosso agrupa por node.kubernetes.io/instance-type, que é a granularidade usada pelo
	# gerador de templates da emulação.
	kubectl apply -f configuration-files/cluster-autoscaler/kwok-provider-config.yaml

	# O provider kwok lê os templates apenas na inicialização.
	kubectl rollout restart deployment "$CLUSTER_AUTOSCALER_DEPLOYMENT" -n "$CLUSTER_AUTOSCALER_NAMESPACE"
	kubectl rollout status deployment "$CLUSTER_AUTOSCALER_DEPLOYMENT" -n "$CLUSTER_AUTOSCALER_NAMESPACE" --timeout=300s
}

# Raises the resources of the monitoring stack. The limits that come with kube-prometheus are sized
# for a small cluster, and under an emulation its containers spend most of their CPU periods being
# throttled, starting with the proxies in front of kube-state-metrics, which is where every kube_*
# metric collected by the emulation comes from.
tune_monitoring_resources() {
	kubectl patch deployment kube-state-metrics -n "$MONITORING_NAMESPACE" \
		--patch-file configuration-files/monitoring/kube-state-metrics-resources.yaml
	kubectl patch deployment prometheus-operator -n "$MONITORING_NAMESPACE" \
		--patch-file configuration-files/monitoring/prometheus-operator-resources.yaml
	kubectl patch daemonset node-exporter -n "$MONITORING_NAMESPACE" \
		--patch-file configuration-files/monitoring/node-exporter-resources.yaml
	kubectl patch deployment blackbox-exporter -n "$MONITORING_NAMESPACE" \
		--patch-file configuration-files/monitoring/blackbox-exporter-resources.yaml

	tune_config_reloaders
}

# Replaces flags of the prometheus-operator deployment, keeping the ones that come from the release.
# Each argument is a whole flag, in the --flag=value form. The operator rolls the StatefulSets it
# manages once it restarts with the new flags.
patch_operator_flags() {
	local deployment patch
	deployment=$(mktemp)
	patch=$(mktemp)

	kubectl get deployment prometheus-operator -n "$MONITORING_NAMESPACE" -o json > "$deployment"

	# The script itself arrives on the standard input of python, so the deployment is read from a
	# file instead of from a pipe.
	if python3 - "$deployment" "$patch" "$@" <<'PYTHON'
import json
import sys

deployment_path, patch_path = sys.argv[1:3]
flags = sys.argv[3:]

with open(deployment_path, encoding="utf-8") as f:
    deployment = json.load(f)

containers = deployment["spec"]["template"]["spec"]["containers"]
operator = next(c for c in containers if c["name"] == "prometheus-operator")

# A strategic merge patch replaces the whole args list, so the flags of the release are read back
# and only the ones given here are replaced.
names = tuple(flag.split("=", 1)[0] for flag in flags)
kept = [a for a in operator.get("args", []) if not a.startswith(names)]

json.dump(
    {"spec": {"template": {"spec": {"containers": [{"name": "prometheus-operator", "args": kept + flags}]}}}},
    open(patch_path, "w", encoding="utf-8"),
)
PYTHON
	then
		kubectl patch deployment prometheus-operator -n "$MONITORING_NAMESPACE" --patch-file "$patch"
		rm -f "$deployment" "$patch"
	else
		rm -f "$deployment" "$patch"
		return 1
	fi
}

# The config-reloader sidecars of Prometheus and Alertmanager are not declared in any manifest: the
# operator injects them, with a 10m CPU limit that leaves them throttled ~75% of their periods. They
# are configured through the flags of the operator, where a limit of 0 means no limit.
tune_config_reloaders() {
	patch_operator_flags --config-reloader-cpu-limit=0 \
		|| echo "[SETUP] [WARN] Could not read the flags of the prometheus-operator. Config reloaders keep the limits of the release."
}

# Keeps the fake nodes of the emulation out of the scrape targets of Prometheus.
#
# The kubelet targets are an Endpoints object that the operator keeps in sync with the nodes of the
# cluster, one target per node, so every node the provisioner creates adds a target that fails every
# 30s: an emulation was seen with 988 kubelet targets down out of 1496. The selector of the operator
# filters the nodes that go into that object, and node-exporter is kept off those nodes by its own
# patch. Both are matched by the kwok.x-k8s.io/node label that every fake node carries.
exclude_fake_nodes_from_scraping() {
	patch_operator_flags '--kubelet-selector=!kwok.x-k8s.io/node' \
		|| echo "[SETUP] [WARN] Could not read the flags of the prometheus-operator. Prometheus will try to scrape the kubelet of every fake node."

	kubectl patch daemonset node-exporter -n "$MONITORING_NAMESPACE" \
		--patch-file configuration-files/monitoring/node-exporter-fake-nodes.yaml
}

# Setup Prometheus and Grafana

kubectl create namespace monitoring

kubectl apply --server-side -f kube-prometheus/manifests/setup
kubectl wait \
	--for condition=Established \
	--all CustomResourceDefinition \
	--namespace=monitoring
kubectl apply -f kube-prometheus/manifests/

tune_monitoring_resources
exclude_fake_nodes_from_scraping

if [ "$PROVISIONER" = "karpenter" ]; then
	install_karpenter
elif [ "$PROVISIONER" = "cluster-autoscaler" ]; then
	install_cluster_autoscaler
fi

./install-kwok.sh

while [[ $(kubectl get pod prometheus-k8s-0 -n monitoring -o jsonpath='{.status.phase}') != "Running" ]]; do
  sleep 5
done
