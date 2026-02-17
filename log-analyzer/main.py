import os
import json
import functions_framework
import requests
from google import genai
from google.genai.types import HttpOptions
from google.cloud import logging as cloud_logging
from datetime import datetime, timezone, timedelta


# Configuration
LOOKBACK_MINUTES = int(os.environ.get('LOOKBACK_MINUTES', '5'))
MAX_LOG_ENTRIES = 50


def fetch_recent_logs(project_id):
    """Query Cloud Logging for recent warnings/errors from the webapp, excluding health checks."""
    client = cloud_logging.Client(project=project_id)

    now = datetime.now(timezone.utc)
    lookback = now - timedelta(minutes=LOOKBACK_MINUTES)
    timestamp_str = lookback.strftime('%Y-%m-%dT%H:%M:%SZ')

    # Resource types to monitor
    resource_filter = (
        '(resource.type="gce_instance" '
        'OR resource.type="cloud_function" '
        'OR resource.type="cloud_run_revision" '
        'OR resource.type="cloud_sql_database" '
        'OR resource.type="http_load_balancer")'
    )

    # DEBUG: Count ALL logs in the time window
    all_filter = (
        f'{resource_filter} '
        f'timestamp >= "{timestamp_str}"'
    )
    print(f"[DEBUG] Counting ALL logs since {timestamp_str}")
    all_count = 0
    for entry in client.list_entries(filter_=all_filter, page_size=100):
        all_count += 1
        if all_count <= 5:
            res_type = entry.resource.type if entry.resource else "unknown"
            print(f"[DEBUG] Sample log #{all_count}: resource={res_type}, severity={entry.severity}, payload={str(entry.payload)[:200]}")
        if all_count >= 100:
            break
    print(f"[DEBUG] Total logs (unfiltered): {all_count}")

    # DEBUG: Count logs with just severity filter
    severity_filter = (
        f'{resource_filter} '
        f'severity >= WARNING '
        f'timestamp >= "{timestamp_str}"'
    )
    print(f"[DEBUG] Counting WARNING+ logs")
    severity_count = 0
    for entry in client.list_entries(filter_=severity_filter, page_size=100):
        severity_count += 1
        if severity_count <= 5:
            res_type = entry.resource.type if entry.resource else "unknown"
            print(f"[DEBUG] Warning+ log #{severity_count}: resource={res_type}, severity={entry.severity}, payload={str(entry.payload)[:200]}")
        if severity_count >= 100:
            break
    print(f"[DEBUG] Total WARNING+ logs: {severity_count}")

    # ACTUAL: Full filter with healthz exclusion
    filter_str = (
        f'{resource_filter} '
        f'severity >= WARNING '
        f'timestamp >= "{timestamp_str}" '
        f'NOT jsonPayload.message=~"healthz" '
        f'NOT jsonPayload.message=~"/healthz" '
        f'NOT httpRequest.requestUrl="/healthz"'
    )

    print(f"[DEBUG] Querying with full filter (excluding healthz)")

    entries = []
    for entry in client.list_entries(
        filter_=filter_str,
        order_by=cloud_logging.DESCENDING,
        page_size=MAX_LOG_ENTRIES
    ):
        log_entry = {
            'severity': entry.severity,
            'timestamp': str(entry.timestamp),
            'resource_type': entry.resource.type if entry.resource else 'unknown',
        }

        if isinstance(entry.payload, dict):
            log_entry['message'] = entry.payload.get('message', '')
            log_entry['logger'] = entry.payload.get('logger_name', '')
            log_entry['thread'] = entry.payload.get('thread_name', '')
        elif isinstance(entry.payload, str):
            log_entry['message'] = entry.payload
        else:
            log_entry['message'] = str(entry.payload)

        entries.append(log_entry)

        if len(entries) >= MAX_LOG_ENTRIES:
            break

    print(f"[DEBUG] Final filtered log count: {len(entries)}")
    return entries


def analyze_logs_with_ai(project_id, location, log_entries):
    """Send log entries to Vertex AI Gemini for incident analysis."""
    client = genai.Client(
        vertexai=True,
        project=project_id,
        location=location,
        http_options=HttpOptions(api_version="v1")
    )

    logs_text = json.dumps(log_entries, indent=2, default=str)

    prompt = f"""You are an SRE (Site Reliability Engineer) analyzing application logs from a cloud-native web application running on GCP.
The system consists of:
- Spring Boot webapp running on GCE instances behind a load balancer with auto-scaling (3-6 instances)
- Cloud SQL MySQL database (private IP)
- Cloud Functions (Gen 2) for email verification and log analysis
- HTTPS Load Balancer with Google-managed SSL
- Pub/Sub for async messaging
- Vertex AI for risk scoring and email personalization

Each log entry includes a resource_type field indicating which component generated it:
- gce_instance = webapp VMs
- cloud_function / cloud_run_revision = Cloud Functions
- cloud_sql_database = MySQL database
- http_load_balancer = HTTPS Load Balancer

Here are the recent WARNING and ERROR level logs from the last {LOOKBACK_MINUTES} minutes:

{logs_text}

Analyze these logs and provide:

1. **Incident Summary**: A 1-2 sentence overview of what's happening. If nothing concerning, say "No incidents detected."

2. **Issues Found**: List each distinct issue with:
   - Severity (CRITICAL / HIGH / MEDIUM / LOW)
   - Description of the issue
   - Affected component (DB, Auth, PubSub, VertexAI, Mailgun, etc.)
   - Frequency (how many times it appears)

3. **Root Cause Hints**: For each issue, suggest the most likely root cause based on the log patterns.

4. **Recommended Actions**: Specific steps to investigate or fix each issue.

5. **Risk Assessment**: Overall system health score (HEALTHY / DEGRADED / AT_RISK / DOWN).

If there are NO concerning log entries or the logs are empty, respond with:
{{"status": "HEALTHY", "summary": "No incidents detected in the last {LOOKBACK_MINUTES} minutes.", "issues": []}}

Respond in JSON format ONLY, no markdown fences, with this structure:
{{
    "status": "HEALTHY|DEGRADED|AT_RISK|DOWN",
    "summary": "...",
    "issues": [
        {{
            "severity": "CRITICAL|HIGH|MEDIUM|LOW",
            "description": "...",
            "component": "...",
            "frequency": 0,
            "root_cause": "...",
            "action": "..."
        }}
    ]
}}"""

    response = client.models.generate_content(
        model="gemini-2.0-flash",
        contents=prompt
    )
    response_text = response.text.strip()

    # Clean markdown fences if present
    if response_text.startswith("```"):
        response_text = response_text.split("\n", 1)[1] if "\n" in response_text else response_text
    if response_text.endswith("```"):
        response_text = response_text.rsplit("```", 1)[0]
    response_text = response_text.replace("```json", "").replace("```", "").strip()

    try:
        analysis = json.loads(response_text)
    except json.JSONDecodeError:
        print(f"Failed to parse AI response: {response_text}")
        analysis = {
            "status": "UNKNOWN",
            "summary": "Failed to parse AI analysis.",
            "issues": []
        }

    return analysis


def send_alert_email(analysis, domain_name, mailgun_api_key, alert_email):
    """Send an alert email if issues are found."""
    status = analysis.get('status', 'UNKNOWN')

    if status == 'HEALTHY':
        print("System is healthy. No alert needed.")
        return

    issues_html = ""
    for issue in analysis.get('issues', []):
        severity_color = {
            'CRITICAL': '#FF0000',
            'HIGH': '#FF6600',
            'MEDIUM': '#FFaa00',
            'LOW': '#0066FF'
        }.get(issue.get('severity', 'LOW'), '#0066FF')

        issues_html += f"""
        <tr>
            <td style="padding: 8px; border: 1px solid #ddd;">
                <span style="color: {severity_color}; font-weight: bold;">{issue.get('severity', 'N/A')}</span>
            </td>
            <td style="padding: 8px; border: 1px solid #ddd;">{issue.get('component', 'N/A')}</td>
            <td style="padding: 8px; border: 1px solid #ddd;">{issue.get('description', 'N/A')}</td>
            <td style="padding: 8px; border: 1px solid #ddd;">{issue.get('root_cause', 'N/A')}</td>
            <td style="padding: 8px; border: 1px solid #ddd;">{issue.get('action', 'N/A')}</td>
        </tr>
        """

    status_color = {
        'DEGRADED': '#FF6600',
        'AT_RISK': '#FF3300',
        'DOWN': '#FF0000'
    }.get(status, '#333333')

    html_content = f"""
    <html>
        <body style="font-family: Arial, sans-serif; padding: 20px;">
            <h2 style="color: {status_color};">System Alert: {status}</h2>
            <p><strong>Summary:</strong> {analysis.get('summary', 'No summary available.')}</p>
            <p><strong>Time:</strong> {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}</p>

            <h3>Issues Detected</h3>
            <table style="border-collapse: collapse; width: 100%;">
                <tr style="background-color: #f2f2f2;">
                    <th style="padding: 8px; border: 1px solid #ddd;">Severity</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">Component</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">Description</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">Root Cause</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">Action</th>
                </tr>
                {issues_html}
            </table>

            <p style="margin-top: 20px; color: #666; font-size: 12px;">
                This alert was generated by the AI-powered log analyzer.
            </p>
        </body>
    </html>
    """

    mailgun_api_url = f"https://api.mailgun.net/v3/{domain_name}/messages"

    response = requests.post(
        mailgun_api_url,
        auth=("api", mailgun_api_key),
        data={
            "from": f"System Alert <alerts@{domain_name}>",
            "to": alert_email,
            "subject": f"[{status}] Webapp Incident Alert - {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
            "html": html_content,
        },
    )

    if response.status_code == 200:
        print(f"Alert email sent successfully to {alert_email}")
    else:
        print(f"Failed to send alert email: {response.status_code} - {response.text}")


@functions_framework.http
def analyze_logs(request):
    """HTTP-triggered function called by Cloud Scheduler."""
    project_id = os.environ.get('GCP_PROJECT_ID')
    location = os.environ.get('VERTEX_AI_LOCATION', 'us-central1')
    domain_name = os.environ.get('DOMAIN_NAME', 'mukulsai.com')
    mailgun_api_key = os.environ.get('MAILGUN_API_KEY')
    alert_email = os.environ.get('ALERT_EMAIL', f'admin@{domain_name}')

    print(f"Log analyzer triggered at {datetime.now(timezone.utc).isoformat()}")
    print(f"[DEBUG] Project ID: {project_id}")
    print(f"[DEBUG] Lookback: {LOOKBACK_MINUTES} minutes")

    try:
        # Step 1: Fetch recent logs
        log_entries = fetch_recent_logs(project_id)

        if not log_entries:
            print("No warning/error logs found. System appears healthy.")
            return json.dumps({"status": "HEALTHY", "summary": "No issues found."}), 200

        # Step 2: Analyze with AI
        analysis = analyze_logs_with_ai(project_id, location, log_entries)
        print(f"AI Analysis: {json.dumps(analysis, indent=2)}")

        # Step 3: Send alert if needed
        send_alert_email(analysis, domain_name, mailgun_api_key, alert_email)

        return json.dumps(analysis), 200

    except Exception as e:
        error_msg = f"Log analyzer failed: {str(e)}"
        print(error_msg)
        import traceback
        traceback.print_exc()
        return json.dumps({"error": error_msg}), 500