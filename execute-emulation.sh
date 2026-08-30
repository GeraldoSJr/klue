#!/bin/bash

# Função para exibir a ajuda
usage() {
    echo "Uso: $0 [--dev | --sim] [--use-cluster CONTEXT] [--data-path PATH] [--nodepool-path PATH] [--use-karpenter] [--use-cluster-autoscaler] [--templates-path PATH] [--skip-tracer] [--skip-infra] [--skip-setup] [--skip-install] [--static-infra] [--static-workload] [--speed-by FACTOR] [-h | --help]"
    echo ""
    echo "Opções:"
    echo "  --dev                 Criar ambiente de desenvolvimento"
    echo "  --sim                 Criar ambiente de emulação"
    echo "  --use-cluster CONTEXT Usar um cluster existente (passe o nome do contexto)"
    echo "  --data-path PATH      Especificar o caminho do trace a ser usado na emulação"
    echo "  --nodepool-path PATH  Especificar o caminho do nodepool a ser usado na emulação"
    echo "  --use-karpenter       Ativar o Karpenter para gerenciamento de nós"
    echo "  --use-cluster-autoscaler"
    echo "                        Ativar o Cluster Autoscaler para gerenciamento de nós"
    echo "                        (mutuamente exclusivo com --use-karpenter)"
    echo "  --templates-path PATH Usar um kwok-provider-templates pronto em vez de gerá-lo a"
    echo "                        partir do instance_types.json do trace (só com --use-cluster-autoscaler)"
    echo "  --skip-tracer         Pular a execução do tracer"
    echo "  --skip-infra          Pular setup e emulação de infraestrutura (apenas workload)"
    echo "  --skip-setup          Gerar trace sem objetos de setup (setup vazio nos JSONs gerados)"
    echo "  --skip-install        Pular a instalação do ambiente (KWOK, provisionador e monitoramento)"
    echo "                        Use em execuções repetidas, quando o cluster já está preparado"
    echo "  --static-infra        Usar infraestrutura estática na emulação"
    echo "  --static-workload     Usar workload estático na emulação"
    echo "  --speed-by FACTOR     Acelerar a emulação dividindo o tempo entre ações do trace por"
    echo "                        FACTOR (um número >= 1, padrão: 1, sem aceleração)"
    echo "  -h, --help            Exibir esta mensagem de ajuda"
    exit 1
}

# Função para configurar um cluster existente
use_existing_cluster() {
    local context=$1
    echo "Usando o cluster existente: $context"
    kubectl config use-context "$context"
}

# Parsing das flags
ENVIRONMENT=""
CLUSTER_ACTION=""
CLUSTER_CONTEXT=""
TRACE_PATH=""
NODEPOOL_PATH=""
TEMPLATES_PATH=""
TRACER="no-skip"
USE_KARPENTER="no"
USE_CLUSTER_AUTOSCALER="no"
PROVISIONER="none"
INFRASTRUCTURE="dynamic"
WORKLOAD="dynamic"
SKIP_INFRA="no-skip-infra"
SKIP_SETUP="no-skip-setup"
SKIP_INSTALL="no-skip-install"
SPEED_BY="1"

while [[ $# -gt 0 ]]; do
    case $1 in
        --dev)
            ENVIRONMENT="development"
            shift
            ;;
        --sim)
            ENVIRONMENT="emulation"
            shift
            ;;
        --use-cluster)
            CLUSTER_ACTION="use"
            CLUSTER_CONTEXT="$2"
            shift 2
            ;;
        --data-path)
            TRACE_PATH="$2"
            shift 2
            ;;
        --nodepool-path)
            NODEPOOL_PATH="$2"
            shift 2
            ;;
        --templates-path)
            TEMPLATES_PATH="$2"
            shift 2
            ;;
        --use-karpenter)
            USE_KARPENTER="yes"
            shift
            ;;
        --use-cluster-autoscaler)
            USE_CLUSTER_AUTOSCALER="yes"
            shift
            ;;
        --skip-tracer)
            TRACER="skip-tracer"
            shift
            ;;
        --skip-infra)
            SKIP_INFRA="skip-infra"
            shift
            ;;
        --skip-setup)
            SKIP_SETUP="skip-setup"
            shift
            ;;
        --skip-install)
            SKIP_INSTALL="skip-install"
            shift
            ;;
        --static-infra)
            INFRASTRUCTURE="static"
            shift
            ;;
        --static-workload)
            WORKLOAD="static"
            shift
            ;;
        --speed-by)
            SPEED_BY="$2"
            shift 2
            ;;
        -h|--help)
            usage
            ;;
        *)
            echo "Opção inválida: $1"
            usage
            ;;
    esac
done

# Validação das flags
if [[ -z $ENVIRONMENT ]]; then
    echo "Erro: É necessário especificar --dev ou --sim."
    usage
fi

if [[ $CLUSTER_ACTION == "use" && -z $CLUSTER_CONTEXT ]]; then
    echo "Erro: O nome do contexto é necessário ao usar --use-cluster."
    usage
fi

if [[ $ENVIRONMENT == "emulation" && -z $TRACE_PATH ]]; then
    echo "Erro: É necessário especificar --data-path ao usar --sim."
    usage
fi

if [[ $USE_KARPENTER == "yes" && $USE_CLUSTER_AUTOSCALER == "yes" ]]; then
    echo "Erro: --use-karpenter e --use-cluster-autoscaler são mutuamente exclusivos."
    usage
fi

if [[ $USE_KARPENTER == "yes" ]]; then
    PROVISIONER="karpenter"
elif [[ $USE_CLUSTER_AUTOSCALER == "yes" ]]; then
    PROVISIONER="cluster-autoscaler"
fi

if [[ $ENVIRONMENT == "emulation" && $PROVISIONER == "karpenter" && -z $NODEPOOL_PATH ]]; then
    echo "Erro: É necessário especificar --nodepool-path ao usar --sim com --use-karpenter."
    usage
fi

if [[ -n $TEMPLATES_PATH && $PROVISIONER != "cluster-autoscaler" ]]; then
    echo "Erro: --templates-path só pode ser usado com --use-cluster-autoscaler."
    usage
fi

if ! [[ $SPEED_BY =~ ^[0-9]+(\.[0-9]+)?$ ]] || ! awk -v v="$SPEED_BY" 'BEGIN { exit !(v >= 1) }'; then
    echo "Erro: --speed-by precisa ser um número >= 1."
    usage
fi

# Configuração do ambiente
install_environment() {
    if [[ $SKIP_INSTALL == "skip-install" ]]; then
        echo "Pulando a instalação do ambiente (KWOK, provisionador e monitoramento)."
        return
    fi

    (cd kwok-karpenter-install && ./setup.sh "$PROVISIONER")
}

if [[ $ENVIRONMENT == "development" ]]; then
    echo "Configurando ambiente de desenvolvimento..."
    install_environment
elif [[ $ENVIRONMENT == "emulation" ]]; then
    echo "Configurando ambiente de emulação..."
    install_environment
    python3 src/main.py "$TRACE_PATH" "$NODEPOOL_PATH" "$PROVISIONER" "$TRACER" "$INFRASTRUCTURE" "$WORKLOAD" "$SKIP_INFRA" "$SKIP_SETUP" "$TEMPLATES_PATH" "$SPEED_BY"
fi
