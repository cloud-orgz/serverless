# IdentityHub — Serverless Cloud Functions

Python Cloud Functions (Gen 2) for email verification and AI-powered log analysis.

## Functions

### 1. Verify Email (`main.py`)

**Trigger:** Pub/Sub message on `verify_email` topic
**Entry Point:** `hello_pubsub`

Handles the entire email verification flow when a user registers:

1. Decodes the Pub/Sub message (contains user data + AI risk score)
2. Checks risk score — blocks if ≥ 0.7, logs to `flagged_registrations` table
3. Generates a verification token in Cloud SQL (2-minute expiry)
4. Calls Vertex AI Gemini to generate a personalized welcome email
5. Falls back to static HTML template if AI fails
6. Sends the email via Mailgun API
7. Tracks email delivery in `track_email` table

### 2. Log Analyzer (`log-analyzer/main.py`)

**Trigger:** HTTP POST from Cloud Scheduler (every 5 minutes)
**Entry Point:** `analyze_logs`

AI-powered observability across the entire stack:

1. Queries Cloud Logging for WARNING+ logs from the last 5 minutes
2. Monitors: GCE instances, Cloud Functions, Cloud SQL, Load Balancer
3. Filters out /healthz noise
4. Sends logs to Vertex AI Gemini for incident analysis
5. If system is not HEALTHY, sends alert email to admin via Mailgun

## Project Structure

```
serverless/
├── .gitignore
├── README.md
├── log-analyzer/
│   ├── main.py              # Log analyzer Cloud Function
│   ├── requirements.txt     # Dependencies for log analyzer
│   └── requirements.zip     # Zipped function for Terraform deployment
└── verify-email/
    ├── main.py              # Verify email Cloud Function
    └── requirements.txt     # Dependencies for verify email
```

## Dependencies

**Verify Email** (`requirements.txt`):
```
functions-framework==3.*
requests>=2.28.1
pymysql
google-genai>=1.0.0
```

**Log Analyzer** (`log-analyzer/requirements.txt`):
```
functions-framework==3.*
requests>=2.28.1
google-cloud-logging>=3.5.0
google-genai>=1.0.0
```

We use `google-genai` instead of `google-cloud-aiplatform` — it's a lightweight SDK that avoids pulling in BigQuery, pyarrow, and 100+ transitive dependencies that cause pip backtracking and slow Cloud Function builds.

## Environment Variables

Set by Terraform in the Cloud Function configuration:

**Verify Email:**

| Variable | Description |
|----------|-------------|
| `DB_NAME` | Database name |
| `DB_USER` | Database username |
| `DB_PASS` | Database password |
| `DB_HOST` | Cloud SQL private IP |
| `MAILGUN_API_KEY` | Mailgun API key |
| `DOMAIN_NAME` | Email domain (mukulsai.com) |
| `EXPIRE_MIN` | Token expiry in minutes (2) |
| `GCP_PROJECT_ID` | GCP project ID |
| `VERTEX_AI_LOCATION` | Vertex AI region (us-central1) |

**Log Analyzer:**

| Variable | Description |
|----------|-------------|
| `GCP_PROJECT_ID` | GCP project ID |
| `VERTEX_AI_LOCATION` | Vertex AI region (us-central1) |
| `MAILGUN_API_KEY` | Mailgun API key |
| `DOMAIN_NAME` | Email domain |
| `ALERT_EMAIL` | Admin email for alerts |
| `LOOKBACK_MINUTES` | Log query window (5) |

## Networking

- **Verify Email** connects to Cloud SQL via VPC Connector (`my-vpc-connector`, CIDR 10.169.53.0/28) for private IP access
- **Log Analyzer** doesn't need VPC access — Cloud Logging and Vertex AI are public Google APIs
- Both functions call Mailgun over the public internet
- Both call Vertex AI using the function's service account (`cloud-function-sa`) with `aiplatform.user` role

## Deployment

Functions are deployed via Terraform, not manually. The workflow:

```bash
# 1. Zip each function
cd verify-email
zip verify-email.zip main.py requirements.txt

cd ../log-analyzer
zip log-analyzer.zip main.py requirements.txt

# 2. Place zips in the terraform directory
cp verify-email.zip /path/to/terraform/
cp log-analyzer.zip /path/to/terraform/

# 3. Terraform deploys them
cd /path/to/terraform
terraform apply
```

Terraform uploads the zips to GCS and creates the Cloud Function resources pointing to them.

## Database Tables

The verify email function creates and uses these tables in Cloud SQL:

| Table | Purpose |
|-------|---------|
| `verification_tokens` | Stores token, user_id, expiry_date — looked up when user clicks verify link |
| `track_email` | Records email address, user_id, sent_at — audit trail of sent emails |
| `flagged_registrations` | High-risk registrations blocked by AI — stores email, risk_score, risk_reason |

Note: The `user` table is managed by the Spring Boot app via JPA/Hibernate.

## AI Integration

Both functions use Vertex AI Gemini via the `google-genai` SDK:

```python
client = genai.Client(
    vertexai=True,
    project=project_id,
    location="us-central1",
    http_options=HttpOptions(api_version="v1")
)

response = client.models.generate_content(
    model="gemini-2.0-flash",
    contents=prompt
)
```

- `vertexai=True` routes through Vertex AI (service account auth, not API key)
- Gemini 2.0 Flash is used for speed and low cost
- Both functions clean markdown fences from AI responses before parsing
- Both have fallback behavior if AI fails

## Testing Locally

```bash
# Install dependencies
pip install -r requirements.txt

# Run locally with functions-framework
functions-framework --target=hello_pubsub --signature-type=cloudevent --port=8080
```

Note: Local testing requires setting all environment variables and access to Cloud SQL (via Cloud SQL Proxy) and Vertex AI.