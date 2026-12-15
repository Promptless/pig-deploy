"""Render actual charts and verify identities, TLS mounts, traffic and RBAC boundaries."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DIGEST = "sha256:" + "a" * 64


@pytest.fixture
def worker_values() -> dict[str, object]:
    """Supply the required manual-chart settings without changing identity defaults."""
    return {
        "image": {"digest": DIGEST},
        "pig": {
            "configHash": "test",
            "traceObjectS3Bucket": "acme-traces",
        },
        "secrets": {"existingSecretName": "pig-credentials"},
    }


def render(chart, values, tmp_path, release="acme"):
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(values))
    subprocess.run(
        ["helm", "lint", str(ROOT / "charts" / chart), "-f", str(path)], check=True, capture_output=True, text=True
    )
    output = subprocess.run(
        [
            "helm",
            "template",
            release,
            str(ROOT / "charts" / chart),
            "--namespace",
            "pig-system",
            "--include-crds",
            "-f",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return list(yaml.safe_load_all(output.stdout))


def test_manual_chart_isolates_migration_credentials_and_checks_storage_readiness(worker_values, tmp_path):
    """Rendered serving pods use app credentials and readiness distinct from liveness."""
    worker_values["secrets"] = {"existingSecretName": "pig-credentials", "migrationPostgresDsnKey": "migration-dsn"}
    docs = render("pig-trace-analyzer", worker_values, tmp_path)
    deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
    job = next(doc for doc in docs if doc["kind"] == "Job")
    serving = deployment["spec"]["template"]["spec"]["containers"][0]
    migration = job["spec"]["template"]["spec"]["containers"][0]
    serving_env = {entry["name"]: entry for entry in serving["env"]}
    migration_env = {entry["name"]: entry for entry in migration["env"]}
    assert "PIG_MIGRATION_POSTGRES_DSN" not in serving_env
    assert migration_env["PIG_MIGRATION_POSTGRES_DSN"]["valueFrom"]["secretKeyRef"] == {
        "name": "pig-credentials",
        "key": "migration-dsn",
    }
    assert serving_env["PIG_CUSTOMER_POSTGRES_DSN"] == migration_env["PIG_CUSTOMER_POSTGRES_DSN"]
    assert serving["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert serving["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert serving["startupProbe"]["httpGet"]["path"] == "/healthz"


def test_manual_secret_precedes_migration(worker_values: dict[str, object], tmp_path: Path) -> None:
    """Helm must create the credentials before starting a migration on install or upgrade."""
    worker_values["secrets"] = {
        "create": True,
        "installToken": "test-install-token",
        "customerPostgresDsn": "test-postgres-dsn",
    }
    docs = render("pig-trace-analyzer", worker_values, tmp_path)
    secret = next(doc for doc in docs if doc["kind"] == "Secret")
    job = next(doc for doc in docs if doc["kind"] == "Job")
    secret_hooks = secret["metadata"]["annotations"]
    job_hooks = job["metadata"]["annotations"]
    for hooks in (secret_hooks, job_hooks):
        assert set(hooks["helm.sh/hook"].split(",")) == {"pre-install", "pre-upgrade"}
    assert int(secret_hooks["helm.sh/hook-weight"]) < int(job_hooks["helm.sh/hook-weight"])
    migration = job["spec"]["template"]["spec"]["containers"][0]
    env = {entry["name"]: entry for entry in migration["env"]}
    assert env["PIG_CUSTOMER_POSTGRES_DSN"]["valueFrom"]["secretKeyRef"] == {
        "name": secret["metadata"]["name"],
        "key": "customer-postgres-dsn",
    }


def test_manual_workload_security(worker_values: dict[str, object], tmp_path: Path) -> None:
    """Both workloads run under the image identity with writable scratch space on a read-only root."""
    docs = render("pig-trace-analyzer", worker_values, tmp_path)
    for kind in ("Deployment", "Job"):
        workload = next(doc for doc in docs if doc["kind"] == kind)
        pod = workload["spec"]["template"]["spec"]
        assert pod["securityContext"] == {
            "runAsNonRoot": True,
            "runAsUser": 10001,
            "runAsGroup": 10001,
            "fsGroup": 10001,
            "seccompProfile": {"type": "RuntimeDefault"},
        }
        container = pod["containers"][0]
        assert container["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }
        assert {"name": "tmp", "emptyDir": {}} in pod["volumes"]
        assert {"name": "tmp", "mountPath": "/tmp"} in container["volumeMounts"]


def test_manual_gateway_is_disabled_by_default(worker_values, tmp_path):
    docs = render("pig-trace-analyzer", worker_values, tmp_path)
    assert not any(doc["kind"] == "Ingress" for doc in docs)
    service = next(doc for doc in docs if doc["kind"] == "Service")
    assert service["spec"]["type"] == "ClusterIP"
    assert not any(port["name"].startswith("otlp-") for port in service["spec"]["ports"])


@pytest.mark.parametrize("secret_name", ["pig-tls", None])
def test_manual_https_gateway_uses_exact_collector_routes(worker_values, tmp_path, secret_name):
    tls = {"hosts": ["pig.example.com"]}
    if secret_name:
        tls["secretName"] = secret_name
    worker_values["gateway"] = {
        "enabled": True,
        "className": "nginx" if secret_name else "alb",
        "hosts": [{"host": "pig.example.com"}],
        "tls": [tls],
    }
    docs = render("pig-trace-analyzer", worker_values, tmp_path)
    ingress = next(doc for doc in docs if doc["kind"] == "Ingress")
    assert ingress["spec"]["tls"] == [tls]
    paths = ingress["spec"]["rules"][0]["http"]["paths"]
    assert {path["path"] for path in paths} == {
        "/healthz",
        "/v0/host-enrollment/policy",
        "/v0/host-enrollment/check-ins",
        "/v0/cloud-enrollment/leases",
        "/v0/traces/batches",
    }
    assert all(path["pathType"] == "Exact" for path in paths)


def test_manual_gateway_requires_tls_configuration(worker_values, tmp_path):
    worker_values["gateway"] = {"enabled": True}
    with pytest.raises(subprocess.CalledProcessError) as error:
        render("pig-trace-analyzer", worker_values, tmp_path)
    assert "gateway.tls is required" in (error.value.stdout or "") + (error.value.stderr or "")


@pytest.mark.parametrize(
    "release,override",
    [("acme", None), ("customer-production-us-east-2-pig", None), ("a" * 53, None), ("acme", "x" * 54 + "-suffix")],
)
def test_migration_job_name_reserves_room_for_suffix(worker_values, tmp_path, release, override):
    if override:
        worker_values["fullnameOverride"] = override
    docs = render("pig-trace-analyzer", worker_values, tmp_path, release)
    job = next(doc for doc in docs if doc["kind"] == "Job")
    deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
    name = job["metadata"]["name"]
    assert name == deployment["metadata"]["name"][:55].rstrip("-") + "-migrate"
    assert len(name) <= 63


@pytest.mark.parametrize(
    "backend,storage,expected",
    [
        ("postgres_s3", {"traceObjectS3Bucket": "acme-traces"}, "PIG_TRACE_OBJECT_S3_BUCKET"),
        (
            "postgres_azure_blob",
            {
                "traceObjectAzureAccountUrl": "https://acmetrace.blob.core.windows.net",
                "traceObjectAzureContainer": "traces",
            },
            "PIG_TRACE_OBJECT_AZURE_CONTAINER",
        ),
        ("postgres_gcs", {"traceObjectGcsBucket": "acme-traces"}, "PIG_TRACE_OBJECT_GCS_BUCKET"),
    ],
)
def test_manual_native_identity_ca_and_traffic(backend, storage, expected, tmp_path):
    docs = render(
        "pig-trace-analyzer",
        {
            "image": {"digest": DIGEST},
            "serviceAccount": {"create": False, "name": "pig-analyzer"},
            "podLabels": {"azure.workload.identity/use": "true"},
            "nodeSelector": {"iam.gke.io/gke-metadata-server-enabled": "true"},
            "pig": {
                "configHash": "test",
                "storageBackend": backend,
                "postgresCaConfigMapName": "postgres-ca",
                **storage,
            },
            "secrets": {"existingSecretName": "pig-credentials"},
        },
        tmp_path,
    )
    deployment = next(d for d in docs if d["kind"] == "Deployment")
    job = next(d for d in docs if d["kind"] == "Job")
    service = next(d for d in docs if d["kind"] == "Service")
    for doc in (deployment, job):
        template = doc["spec"]["template"]
        assert template["spec"]["serviceAccountName"] == "pig-analyzer"
        assert template["spec"]["nodeSelector"] == {"iam.gke.io/gke-metadata-server-enabled": "true"}
        assert template["metadata"]["labels"]["azure.workload.identity/use"] == "true"
        container = template["spec"]["containers"][0]
        env = {e["name"]: e for e in container["env"]}
        assert expected in env
        assert env["PIG_RUNTIME_BASE_URL"]["value"] == "https://api.gopromptless.ai"
        assert "PIG_DEPLOYMENT_INSTANCE_ID" not in env
        assert "PIG_DEPLOYMENT_NAME" not in env
        assert env["PIG_INSTALL_TOKEN"]["valueFrom"]["secretKeyRef"]["name"] == "pig-credentials"
        assert env["PGSSLROOTCERT"]["value"] == "/etc/pig/postgres-ca/ca.pem"
        assert container["image"].endswith("@" + DIGEST)
        assert any(v["name"] == "postgres-ca" for v in template["spec"]["volumes"])
    assert service["spec"]["selector"]["app.kubernetes.io/component"] == "analyzer"
    assert job["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/component"] == "maintenance"
    assert deployment["spec"]["strategy"]["type"] == "Recreate"
    assert job["spec"]["backoffLimit"] == 0


def test_manual_runtime_override_reaches_analyzer_and_migration(worker_values, tmp_path):
    worker_values["pig"]["runtimeBaseUrl"] = "https://staging.example.com"
    docs = render("pig-trace-analyzer", worker_values, tmp_path)
    for resource in docs:
        if resource["kind"] not in {"Deployment", "Job"}:
            continue
        env = {entry["name"]: entry for entry in resource["spec"]["template"]["spec"]["containers"][0]["env"]}
        assert env["PIG_RUNTIME_BASE_URL"]["value"] == "https://staging.example.com"


@pytest.mark.parametrize("activation_at", ["", "2026-09-21T00:00:00Z"])
@pytest.mark.parametrize(
    "provider,authentication,base_url",
    [
        ("openai", "api_key", "https://api.openai.com/v1"),
        ("azure_openai", "api_key", "https://acme.openai.azure.com/openai/v1"),
        ("aws_bedrock", "api_key", "https://bedrock-mantle.us-east-1.api.aws/v1"),
        ("aws_bedrock", "aws_sigv4", "https://bedrock-mantle.us-east-1.api.aws/openai/v1"),
    ],
)
def test_manual_model_access_without_repository_configuration(
    activation_at: str, provider: str, authentication: str, base_url: str, tmp_path: Path
) -> None:
    """Analysis and catalog-only operation receive model access and writable mirrors."""
    model = {
        "provider": provider,
        "authentication": authentication,
        "baseUrl": base_url,
        "model": "test-model",
    }
    docs = render(
        "pig-trace-analyzer",
        {
            "image": {"digest": DIGEST},
            "pig": {
                "configHash": "test",
                "traceObjectS3Bucket": "acme-traces",
                "analysis": {
                    "activationAt": activation_at,
                    "catalogEnabled": not activation_at,
                    "mirrorRoot": "/var/lib/pig/custom-mirrors",
                    "modelApi": model,
                },
            },
            "secrets": {
                "create": True,
                "installToken": "test-install-token",
                "customerPostgresDsn": "test-postgres-dsn",
                "analysisModelApiKey": "test-model-key" if authentication == "api_key" else "",
            },
        },
        tmp_path,
    )
    deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    container = pod["containers"][0]
    env = {entry["name"]: entry for entry in container["env"]}
    assert env["PIG_ANALYSIS_MODEL_PROVIDER"]["value"] == provider
    assert env["PIG_ANALYSIS_MODEL_BASE_URL"]["value"] == base_url
    assert env["PIG_ANALYSIS_MODEL_NAME"]["value"] == "test-model"
    assert env["PIG_ANALYSIS_MODEL_AUTHENTICATION"]["value"] == authentication
    assert env["PIG_ANALYSIS_MIRROR_ROOT"]["value"] == "/var/lib/pig/custom-mirrors"
    assert ("PIG_ANALYSIS_ACTIVATION_AT" in env) is bool(activation_at)
    assert not any(name.startswith("PIG_ANALYSIS_REPOSITORY_") for name in env)
    assert {"name": "analysis-mirrors", "mountPath": "/var/lib/pig"} in container["volumeMounts"]
    assert {"name": "analysis-mirrors", "emptyDir": {}} in pod["volumes"]
    secret = next(doc for doc in docs if doc["kind"] == "Secret")
    expected_keys = {"install-token", "customer-postgres-dsn"}
    if authentication == "api_key":
        expected_keys.add("analysis-model-api-key")
        assert env["PIG_ANALYSIS_MODEL_API_KEY"]["valueFrom"]["secretKeyRef"] == {
            "name": secret["metadata"]["name"],
            "key": "analysis-model-api-key",
        }
    else:
        assert "PIG_ANALYSIS_MODEL_API_KEY" not in env
    assert set(secret["stringData"]) == expected_keys


def test_manual_disabled_indexing_omits_model_and_mirrors(worker_values: dict[str, object], tmp_path: Path) -> None:
    """An idle analyzer needs neither model access nor repository storage."""
    docs = render("pig-trace-analyzer", worker_values, tmp_path)
    deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    container = pod["containers"][0]
    env = {entry["name"]: entry for entry in container["env"]}
    assert pod["terminationGracePeriodSeconds"] == 120
    assert env["PIG_TRACE_OBJECT_S3_PREFIX"]["value"] == "trace-objects"
    assert env["PIG_MAX_TRACE_BATCH_BYTES"]["value"] == "268435456"
    assert env["PIG_ANALYSIS_QUIET_WINDOW_HOURS"]["value"] == "0.5"
    assert "PIG_ANALYSIS_ACTIVATION_AT" not in env
    assert "PIG_ANALYSIS_MIRROR_ROOT" not in env
    assert not any(name.startswith("PIG_ANALYSIS_MODEL_") for name in env)
    assert not any(volume["name"] == "analysis-mirrors" for volume in pod.get("volumes") or [])
    assert not any(mount["name"] == "analysis-mirrors" for mount in container.get("volumeMounts") or [])


def test_manual_rejects_sigv4_for_azure(worker_values: dict[str, object], tmp_path: Path) -> None:
    """SigV4 requires a Bedrock model endpoint."""
    worker_values["pig"]["analysis"] = {
        "catalogEnabled": True,
        "modelApi": {
            "provider": "azure_openai",
            "authentication": "aws_sigv4",
            "baseUrl": "https://acme.openai.azure.com/openai/v1",
            "model": "test-model",
        },
    }
    with pytest.raises(subprocess.CalledProcessError) as error:
        render("pig-trace-analyzer", worker_values, tmp_path)
    assert "modelApi" in error.value.stdout + error.value.stderr


def test_manual_requires_published_digest(worker_values: dict[str, object], tmp_path: Path) -> None:
    """A manual installation must use a verified image digest."""
    worker_values.pop("image")
    with pytest.raises(subprocess.CalledProcessError) as error:
        render("pig-trace-analyzer", worker_values, tmp_path)
    assert "digest" in error.value.stdout + error.value.stderr


@pytest.mark.parametrize("enabled", [False, True])
def test_manual_workload_observability(worker_values: dict[str, object], tmp_path: Path, enabled: bool) -> None:
    """The analyzer and migration job use independently selectable telemetry."""
    if enabled:
        worker_values["pig"]["logLevel"] = "DEBUG"
        worker_values["observability"] = {
            "datadog": {"enabled": True, "env": "test"},
            "sentry": {"enabled": True, "existingSecretName": "telemetry", "dsnKey": "worker-dsn"},
        }
    docs = render("pig-trace-analyzer", worker_values, tmp_path)
    for kind in ("Deployment", "Job"):
        resource = next(doc for doc in docs if doc["kind"] == kind)
        template = resource["spec"]["template"]
        container = template["spec"]["containers"][0]
        env = {entry["name"]: entry for entry in container["env"]}
        assert env["PIG_LOG_LEVEL"]["value"] == ("DEBUG" if enabled else "INFO")
        assert "PIG_OTLP_INGEST_TOKEN" not in env
        labels = template["metadata"]["labels"]
        annotations = template["metadata"].get("annotations", {})
        logs_key = f"ad.datadoghq.com/{container['name']}.logs"
        if enabled:
            assert env["DD_TRACE_ENABLED"]["value"] == "true"
            assert labels["tags.datadoghq.com/env"] == "test"
            assert labels["tags.datadoghq.com/service"] == "pig-trace-analyzer"
            assert json.loads(annotations[logs_key]) == [{"source": "python", "service": "pig-trace-analyzer"}]
            assert env["SENTRY_DSN"]["valueFrom"]["secretKeyRef"] == {"name": "telemetry", "key": "worker-dsn"}
        else:
            assert "tags.datadoghq.com/service" not in labels
            assert logs_key not in annotations
            assert "SENTRY_DSN" not in env
            assert "DD_TRACE_ENABLED" not in env


def test_manual_default_migration_uses_preexisting_shared_account(
    worker_values: dict[str, object], tmp_path: Path
) -> None:
    """Pre-install migration must use the same external identity as the analyzer."""
    docs = render("pig-trace-analyzer", worker_values, tmp_path)

    assert not any(doc["kind"] == "ServiceAccount" for doc in docs)
    workloads = [doc for doc in docs if doc["kind"] in {"Deployment", "Job"}]
    assert len(workloads) == 2
    for workload in workloads:
        assert workload["spec"]["template"]["spec"]["serviceAccountName"] == "pig-analyzer"
        assert "nodeSelector" not in workload["spec"]["template"]["spec"]


def test_manual_rejects_chart_created_identity_before_migration(
    worker_values: dict[str, object], tmp_path: Path
) -> None:
    """Reject a pre-install Job that would wait for an account installed after it."""
    worker_values["serviceAccount"] = {"create": True, "name": "pig-analyzer"}

    with pytest.raises(subprocess.CalledProcessError) as error:
        render("pig-trace-analyzer", worker_values, tmp_path)

    assert "pre-existing shared ServiceAccount" in (error.value.stdout or "") + (error.value.stderr or "")


def test_manual_can_create_identity_with_external_migrations(worker_values: dict[str, object], tmp_path: Path) -> None:
    """The chart may own its identity when migrations are managed separately."""
    worker_values["serviceAccount"] = {"create": True, "name": "custom-analyzer"}
    worker_values["migrationJob"] = {"enabled": False}

    docs = render("pig-trace-analyzer", worker_values, tmp_path)

    assert not any(doc["kind"] == "Job" for doc in docs)
    account = next(doc for doc in docs if doc["kind"] == "ServiceAccount")
    deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
    assert account["metadata"]["name"] == "custom-analyzer"
    assert deployment["spec"]["template"]["spec"]["serviceAccountName"] == account["metadata"]["name"]


def test_manual_rejects_separate_migration_identity(worker_values: dict[str, object], tmp_path: Path) -> None:
    """A distinct migration ServiceAccount is outside the shared identity contract."""
    worker_values["migrationJob"] = {"serviceAccountName": "different-account"}

    with pytest.raises(subprocess.CalledProcessError):
        render("pig-trace-analyzer", worker_values, tmp_path)


def test_supervisor_grants_no_identity_secret_ingress_or_rbac_writes(supervisor_values, tmp_path):
    docs = render("pig-supervisor", supervisor_values, tmp_path)
    for doc in docs:
        if doc["kind"] not in ("Role", "ClusterRole"):
            continue
        for rule in doc["rules"]:
            assert "*" not in rule.get("resources", []) + rule["verbs"]
            assert "ingresses" not in rule.get("resources", [])
            if set(rule["verbs"]) - {"get", "list", "watch"}:
                assert not set(rule.get("resources", [])) & {
                    "secrets",
                    "serviceaccounts",
                    "roles",
                    "rolebindings",
                    "clusterroles",
                    "clusterrolebindings",
                }
            if "customresourcedefinitions" in rule.get("resources", []):
                assert rule["resourceNames"] == ["pigdeployments.governance.promptless.ai"]
    controller = next(d for d in docs if d["kind"] == "Deployment")
    assert controller["spec"]["strategy"]["type"] == "Recreate"


@pytest.fixture
def supervisor_values():
    return {
        "image": {"digest": DIGEST},
        "watchNamespace": "pig-customer",
        "ingress": {
            "serviceName": "acme-analyzer",
            "hostname": "pig.example.com",
            "ingressClassName": "nginx",
        },
    }


@pytest.mark.parametrize("secret_name", ["pig-tls", ""])
def test_bootstrap_owns_required_ingress(supervisor_values, tmp_path, secret_name):
    supervisor_values["ingress"].update(
        tlsSecretName=secret_name, annotations={"example.com/certificate": "controller-managed"}
    )
    docs = render("pig-supervisor", supervisor_values, tmp_path)
    ingress = next(doc for doc in docs if doc["kind"] == "Ingress")
    assert ingress["metadata"]["name"] == "acme-analyzer"
    assert ingress["metadata"]["namespace"] == "pig-customer"
    assert "ownerReferences" not in ingress["metadata"]
    assert ingress["metadata"]["annotations"] == {"example.com/certificate": "controller-managed"}
    assert ingress["spec"]["ingressClassName"] == "nginx"
    tls = {"hosts": ["pig.example.com"]}
    if secret_name:
        tls["secretName"] = secret_name
    assert ingress["spec"]["tls"] == [tls]
    assert ingress["spec"]["rules"][0]["host"] == "pig.example.com"
    paths = ingress["spec"]["rules"][0]["http"]["paths"]
    assert {path["path"] for path in paths} == {
        "/healthz",
        "/v0/host-enrollment/policy",
        "/v0/host-enrollment/check-ins",
        "/v0/cloud-enrollment/leases",
        "/v0/traces/batches",
    }
    for path in paths:
        assert path["pathType"] == "Exact"
        assert path["backend"] == {"service": {"name": "acme-analyzer", "port": {"name": "http"}}}


@pytest.mark.parametrize("field", ["serviceName", "hostname", "ingressClassName"])
def test_bootstrap_requires_ingress_settings(supervisor_values, tmp_path, field):
    supervisor_values["ingress"][field] = ""
    with pytest.raises(subprocess.CalledProcessError) as error:
        render("pig-supervisor", supervisor_values, tmp_path)
    assert field in (error.value.stdout or "") + (error.value.stderr or "")


def test_bootstrap_cannot_disable_ingress(supervisor_values, tmp_path):
    supervisor_values["ingress"]["enabled"] = False
    with pytest.raises(subprocess.CalledProcessError) as error:
        render("pig-supervisor", supervisor_values, tmp_path)
    assert "enabled" in (error.value.stdout or "") + (error.value.stderr or "")
