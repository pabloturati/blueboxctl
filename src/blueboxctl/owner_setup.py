"""The owner's one-time setup, as text. Nothing here runs a command."""

from __future__ import annotations

from .config import Config

# Two live jobs ran with exactly this. The code calls all but three: run.executions.list,
# run.tasks.get and run.operations.get only read, and were kept because the test had them.
SUBMITTER_PERMISSIONS = (
    "run.jobs.create",
    "run.jobs.get",
    "run.jobs.list",
    "run.jobs.run",
    "run.jobs.delete",
    "run.executions.get",
    "run.executions.list",
    "run.executions.cancel",
    "run.tasks.get",
    "run.tasks.list",
    "run.operations.get",
)

_TEMPLATE = """\
# One-time owner setup for blueboxctl. PRINTED ONLY: this tool never runs these commands.
# Read each one first. They create cloud resources and change permissions.
# The project must be new and hold nothing else. Link it to billing yourself.
# Save this to a file, replace YOUR_ACCOUNT, read it, then run it with: bash -e FILE

PROJECT={project}
REGION={region}
BUCKET={bucket}
SUBMITTER={submitter}
WORKER={worker}
OPERATOR=user:YOUR_ACCOUNT

# 1. Services
gcloud services enable run.googleapis.com storage.googleapis.com logging.googleapis.com \\
  iam.googleapis.com iamcredentials.googleapis.com --project="$PROJECT"

# 2. One private bucket in the same region: no soft delete, files gone after 2 days
cat > lifecycle.json <<'JSON'
{{"rule": [{{"action": {{"type": "Delete"}},
            "condition": {{"age": 2, "matchesPrefix": ["runs/"]}}}}]}}
JSON
gcloud storage buckets create "gs://$BUCKET" --project="$PROJECT" --location="$REGION" \\
  --uniform-bucket-level-access --public-access-prevention --soft-delete-duration=0
gcloud storage buckets update "gs://$BUCKET" --lifecycle-file=lifecycle.json

# 3. Two identities, no key files
gcloud iam service-accounts create "${{WORKER%%@*}}" --project="$PROJECT"
gcloud iam service-accounts create "${{SUBMITTER%%@*}}" --project="$PROJECT"

# 4. The worker reaches the one bucket and nothing else
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \\
  --member="serviceAccount:$WORKER" --role=roles/storage.objectUser

# 5. The submitter runs jobs as the worker, uses the bucket and reads logs.
#    A custom role, because roles/run.developer also allows services and a shell in jobs.
#    If the role already exists, use "roles update" with the same values.
gcloud iam roles create blueboxSubmitter --project="$PROJECT" \\
  --title="BlueBox submitter" --stage=GA --permissions="{permissions}"
gcloud projects add-iam-policy-binding "$PROJECT" \\
  --member="serviceAccount:$SUBMITTER" --role="projects/$PROJECT/roles/blueboxSubmitter"
gcloud projects add-iam-policy-binding "$PROJECT" \\
  --member="serviceAccount:$SUBMITTER" --role=roles/logging.viewer
gcloud iam service-accounts add-iam-policy-binding "$WORKER" --project="$PROJECT" \\
  --member="serviceAccount:$SUBMITTER" --role=roles/iam.serviceAccountUser
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \\
  --member="serviceAccount:$SUBMITTER" --role=roles/storage.objectUser
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \\
  --member="serviceAccount:$SUBMITTER" --role=roles/storage.legacyBucketReader

# 6. You act as the submitter with short-lived credentials
gcloud iam service-accounts add-iam-policy-binding "$SUBMITTER" --project="$PROJECT" \\
  --member="$OPERATOR" --role=roles/iam.serviceAccountTokenCreator

# 7. In the console: Billing > Budgets. Create a spend cap budget for this project and the
#    Cloud Run service, plus an alert budget for all services in the project. A spend cap
#    is not instant, and it does not cover Cloud Storage. Keep the alert budget as well.
"""


_NETWORK = """
# The configuration's [workload] lets scripts reach the internet (network = "internet").
# That needs no permission here. The sandbox's network isolation is off for those runs;
# the runner still refuses to start a script that can reach the metadata server.
"""


_SECRETS = """
# 8. Secrets that requests may give the script ([workload.secrets]). Create each secret and
#    its version yourself; a value never goes in this file or in the configuration.
#    Each binding is on ONE secret, for the worker only, and allows every version of it.
#    Anyone who can start jobs as the worker can read these secrets: the submitter too.
gcloud services enable secretmanager.googleapis.com --project="$PROJECT"
"""
_ACCESSOR_BINDING = """\
gcloud secrets add-iam-policy-binding {secret} --project="$PROJECT" \\
  --member="serviceAccount:$WORKER" --role=roles/secretmanager.secretAccessor
"""


def setup_text(config: Config) -> str:
    text = _TEMPLATE.format(
        project=config.project,
        region=config.region,
        bucket=config.bucket,
        permissions=",".join(SUBMITTER_PERMISSIONS),
        worker=config.worker_identity,
        submitter=config.submitter_identity
        or f"bluebox-submitter@{config.project}.iam.gserviceaccount.com",
    )
    if config.workload.network != "none":
        text += _NETWORK
    if secrets := sorted({item.secret for item in config.workload.secrets}):
        text += _SECRETS + "".join(_ACCESSOR_BINDING.format(secret=name) for name in secrets)
    return text
