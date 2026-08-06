# KWOK repository
KWOK_REPO=kubernetes-sigs/kwok
# Get latest
KWOK_LATEST_RELEASE=$(curl "https://api.github.com/repos/${KWOK_REPO}/releases/latest" | jq -r '.tag_name')

KWOK_NAMESPACE="kube-system"
KWOK_CONFIGMAP="kwok"
KWOK_CONFIG_KEY="kwok.yaml"
KWOK_DEPLOYMENT="kwok-controller"
KWOK_OPTIONS_FILE="configuration-files/kwok/kwok-options.yaml"
KWOK_RESOURCES_PATCH="configuration-files/kwok/kwok-controller-resources.yaml"

# Raises the parallelism and the resources of the KWOK controller, so that it keeps up with the
# amount of fake nodes and pods of an emulation.
#
# The configuration of the controller lives in a single string inside a ConfigMap, so it cannot be
# merged by kubectl: the released configuration is read back, the options of kwok-options.yaml are
# merged into it and the result is written back. Doing it this way keeps whatever the installed
# release ships in that file, instead of pinning a copy of it that goes stale on the next release.
tune_kwok_controller() {
    local released_config merged_patch
    released_config=$(mktemp)
    merged_patch=$(mktemp)

    kubectl get configmap "$KWOK_CONFIGMAP" -n "$KWOK_NAMESPACE" \
        -o "jsonpath={.data.${KWOK_CONFIG_KEY//./\\.}}" > "$released_config"

    if ! python3 - "$released_config" "$KWOK_OPTIONS_FILE" "$merged_patch" "$KWOK_CONFIG_KEY" <<'PYTHON'
import json
import sys
import yaml

released_path, options_path, patch_path, config_key = sys.argv[1:5]

with open(released_path, encoding="utf-8") as f:
    config = yaml.safe_load(f)

# Writing back a configuration built from scratch would drop the options the release relies on
# (which nodes KWOK manages, which CRDs are enabled), so an empty read is an error, not a default.
if not config:
    print("[INSTALL KWOK] [ERROR] The KwokConfiguration of the release could not be read. Not tuning the controller.")
    sys.exit(1)

with open(options_path, encoding="utf-8") as f:
    tuning = yaml.safe_load(f)

options = config.setdefault("options", {})
for option, value in tuning.get("options", {}).items():
    print(f"[INSTALL KWOK] [INFO] {option}: {options.get(option, 'default of the binary')} -> {value}")
    options[option] = value

patch = {"data": {config_key: yaml.safe_dump(config, default_flow_style=False, sort_keys=False)}}

with open(patch_path, "w", encoding="utf-8") as f:
    json.dump(patch, f)
PYTHON
    then
        rm -f "$released_config" "$merged_patch"
        return 1
    fi

    kubectl patch configmap "$KWOK_CONFIGMAP" -n "$KWOK_NAMESPACE" --type merge --patch-file "$merged_patch"
    kubectl patch deployment "$KWOK_DEPLOYMENT" -n "$KWOK_NAMESPACE" --patch-file "$KWOK_RESOURCES_PATCH"

    # The configuration is mounted with subPath, which Kubernetes never updates in a running
    # container, so the controller has to be restarted to read it.
    kubectl rollout restart deployment "$KWOK_DEPLOYMENT" -n "$KWOK_NAMESPACE"
    kubectl rollout status deployment "$KWOK_DEPLOYMENT" -n "$KWOK_NAMESPACE" --timeout=300s

    rm -f "$released_config" "$merged_patch"
}

kubectl apply -f "https://github.com/${KWOK_REPO}/releases/download/${KWOK_LATEST_RELEASE}/kwok.yaml"

kubectl apply -f "https://github.com/${KWOK_REPO}/releases/download/${KWOK_LATEST_RELEASE}/stage-fast.yaml"
kubectl apply -f "https://github.com/${KWOK_REPO}/releases/download/${KWOK_LATEST_RELEASE}/metrics-usage.yaml"

tune_kwok_controller
