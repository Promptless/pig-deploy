# Existing EKS cluster

Follow the [shared workflow](../README.md) with AWS provider 6.10.0. Supply an
existing EKS cluster, its IAM OIDC provider, VPC, two private database subnets in
different availability zones, and the security group used by analyzer traffic.
The module verifies the EKS issuer and binds IRSA to exactly the configured
namespace and ServiceAccount.

The Terraform runner needs the cloud control permissions for the reviewed plan.
The analyzer role gets object read/write under its dedicated S3 prefix and, when
configured, access to the supplied KMS key. It receives no RDS or infrastructure
control permissions. S3 must be reachable through the existing network's gateway
endpoint or approved egress. PostgreSQL ingress is limited to the supplied
workload security group.

Defaults provision private PostgreSQL 16 on `db.t4g.medium`, Multi-AZ, 100 GiB
with a 200 GiB storage growth limit, 14 days of database recovery, and versioned
S3 with 90 days of noncurrent object recovery. Current objects are retained unless
`trace_retention_days` is set. RDS uses encrypted storage and deletion protection;
Terraform prevents database and bucket destruction. Review the full
[inputs](variables.tf) and [module](../../modules/aws/main.tf).

Build the DSN with the output hostname and `sslmode=verify-full`. Download the
[RDS root CA bundle for the database's region](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.SSL.html)
and create a ConfigMap in the analyzer namespace before applying `PIGDeployment`
or installing the manual chart. The [deployment example](../pig-deployment.yaml)
references `pig-postgres-ca` with key `ca.pem` through
`spec.storage.postgres.caConfigMapRef`. For the manual chart, set
`pig.postgresCaConfigMapName` and `pig.postgresCaConfigMapKey`.
The analyzer and maintenance Jobs use the bundle to verify the RDS certificate
and hostname. `sslmode=require` does not satisfy the analyzer's TLS requirement.

AWS state uses the existing encrypted S3 backend with `use_lockfile=true`.
Operators need lock-object permissions as well as state access. Backend and
application KMS keys are separate.

## HTTPS through an Application Load Balancer

Install the [AWS Load Balancer Controller](https://kubernetes-sigs.github.io/aws-load-balancer-controller/latest/deploy/installation/)
with its own IAM role, and provision an ACM certificate for the analyzer hostname
in the ALB's region. These are external prerequisites; this Terraform module does
not provision them. Configure the supervisor bootstrap chart using
[Helm values](../supervisor-values.yaml):

```yaml
ingress:
  serviceName: acme-analyzer # <PIGDeployment name>-analyzer
  hostname: pig.example.com
  ingressClassName: alb
  annotations:
    alb.ingress.kubernetes.io/scheme: internet-facing
    alb.ingress.kubernetes.io/target-type: ip
    alb.ingress.kubernetes.io/certificate-arn: REPLACE_ACM_CERTIFICATE_ARN
    alb.ingress.kubernetes.io/listen-ports: '[{"HTTPS":443}]'
    alb.ingress.kubernetes.io/healthcheck-path: /healthz
```

Omit `tlsSecretName`: ALB terminates TLS using the ACM certificate. Choose an
internal scheme if all enrolled hosts can reach the private endpoint. Claude Tag
needs a public HTTPS endpoint; see [cloud agent ingress](../../CONTRACT.md#https-ingress).
Point the hostname's DNS record at the provisioned ALB after its targets are healthy, then
verify HTTPS with the hostname before enrolling a host.

### PostgreSQL 18 hybrid TLS

Set `postgres_version = "18"` for a new database to prefer X25519MLKEM768 for TLS 1.3. Clients that support only the default classical groups can still connect. The analyzer also needs a hybrid-capable TLS stack. Rehearse with the release image and RDS CA bundle against a disposable PostgreSQL 18 instance offering only X25519MLKEM768. Verify a TLS 1.3 connection with hostname validation and an authenticated trace write/read. The [analyzer acceptance probe](https://github.com/Promptless/promptless/pull/6891) exercises this path. [RDS key exchange groups](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/PostgreSQL.Concepts.General.SSL.html)

For an existing database, first rehearse the upgrade against a restored snapshot, including extension compatibility, the analyzer login and a trace write/read. Check the upgrade target in the deployment region. Inspect RDS `PendingModifiedValues` and include every pending change in the approval. During the approved downtime, set the target version and `apply_major_upgrade_now = true`, inspect the plan, then apply. RDS starts the upgrade immediately, so Terraform can release the old parameter group after the instance finishes switching families. Reset the flag once the instance is available, confirm its engine version and attached group, then repeat the analyzer checks. Major-version recovery requires restoring a separate database and redirecting clients. [RDS modification timing](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_ModifyInstance.ApplyImmediately.html)
