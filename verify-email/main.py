import base64
import os
import requests
import functions_framework
import json
import pymysql
import pymysql.cursors
from datetime import datetime, timedelta
import uuid
from google import genai
from google.genai.types import HttpOptions


RISK_THRESHOLD = 0.7


def generate_random_id():
    random_id = uuid.uuid4()
    return str(random_id)


def get_db_connection():
    return pymysql.connect(
        db=os.environ['DB_NAME'],
        user=os.environ['DB_USER'],
        password=os.environ['DB_PASS'],
        host=os.environ['DB_HOST'],
        charset='utf8mb4',
        cursorclass=pymysql.cursors.DictCursor
    )


def insert_verification_token(user_id):
    token = None
    user_id_bin = uuid.UUID(user_id).bytes
    conn = get_db_connection()

    with conn.cursor() as cur:
        try:
            # Delete any existing tokens for this user
            cur.execute("DELETE FROM verification_tokens WHERE user_id = %s", (user_id_bin,))

            token_id_bin = generate_random_id()
            token = uuid.uuid4().hex
            min_val = os.environ['EXPIRE_MIN']
            expiry_date = datetime.now() + timedelta(minutes=int(min_val))

            cur.execute("""
                INSERT INTO verification_tokens (id, token, user_id, expiry_date)
                VALUES (%s, %s, %s, %s)
            """, (token_id_bin, token, user_id_bin, expiry_date))

            conn.commit()
            print(f"Inserted verification token {token} for user {user_id}")

        except Exception as e:
            conn.rollback()
            print(f"Error inserting verification token: {e}")
            token = None
        finally:
            cur.close()
            conn.close()

    return token


def track_email_sent(email, user_id):
    track_id = generate_random_id()
    user_id_bin = uuid.UUID(user_id).bytes
    sent_at = datetime.now()
    conn = get_db_connection()

    with conn.cursor() as cur:
        try:
            cur.execute("""
                INSERT INTO track_email (id, email, user_id, sent_at)
                VALUES (%s, %s, %s, %s)
            """, (track_id, email, user_id_bin, sent_at))

            conn.commit()
            print(f"Email sent to {email} tracked successfully with ID {track_id}")

        except Exception as e:
            conn.rollback()
            print(f"Error tracking email sent to {email}: {e}")
        finally:
            cur.close()
            conn.close()


def log_flagged_registration(email, user_id, risk_score, risk_reason):
    """Log high-risk registrations for review."""
    conn = get_db_connection()
    with conn.cursor() as cur:
        try:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS flagged_registrations (
                    id VARCHAR(36) PRIMARY KEY,
                    email VARCHAR(255),
                    user_id BINARY(16),
                    risk_score DOUBLE,
                    risk_reason VARCHAR(500),
                    flagged_at DATETIME
                )
            """)
            cur.execute("""
                INSERT INTO flagged_registrations (id, email, user_id, risk_score, risk_reason, flagged_at)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (generate_random_id(), email, uuid.UUID(user_id).bytes, risk_score, risk_reason, datetime.now()))
            conn.commit()
            print(f"Flagged registration for {email} with risk score {risk_score}")
        except Exception as e:
            conn.rollback()
            print(f"Error logging flagged registration: {e}")
        finally:
            cur.close()
            conn.close()


def generate_personalized_email(username, verification_link):
    """Use Vertex AI Gemini to generate a personalized welcome email body."""
    try:
        project_id = os.environ.get('GCP_PROJECT_ID', '')
        location = os.environ.get('VERTEX_AI_LOCATION', 'us-central1')

        client = genai.Client(
            vertexai=True,
            project=project_id,
            location=location,
            http_options=HttpOptions(api_version="v1")
        )

        prompt = f"""You are writing a welcome verification email for a web application.
The user's first name is: {username}
The verification link is: {verification_link}

Write a short, warm, professional welcome email body in HTML format.
Requirements:
- Greet the user by name
- Welcome them to the platform
- Ask them to verify their email by clicking the verification button
- Include a styled button with the verification link (use bgcolor="#ED2939", white text, padding 8px 12px)
- Include the raw verification link below the button as a fallback
- Add a note that if they didn't request this, they can ignore the email
- Keep it concise - no more than 6 short paragraphs
- Return ONLY the HTML content inside <body> tags, no <html> or <head> tags
- Do not use markdown, return raw HTML only"""

        response = client.models.generate_content(
            model="gemini-2.0-flash",
            contents=prompt
        )
        ai_content = response.text.strip()

        # Clean up any markdown fences
        if ai_content.startswith("```"):
            ai_content = ai_content.split("\n", 1)[1] if "\n" in ai_content else ai_content
        if ai_content.endswith("```"):
            ai_content = ai_content.rsplit("```", 1)[0]
        ai_content = ai_content.replace("```html", "").replace("```", "").strip()

        print(f"AI-generated personalized email for {username}")
        return ai_content

    except Exception as e:
        print(f"Vertex AI email generation failed: {e}. Falling back to static template.")
        return None


def get_static_email_content(username, verification_link):
    """Fallback static email template."""
    return f"""
    <p>Hi {username},</p>
    <p>Please verify your email address by clicking on the button below:</p>
    <table width="100%" cellspacing="0" cellpadding="0">
        <tr>
            <td>
                <table cellspacing="0" cellpadding="0">
                    <tr>
                        <td style="border-radius: 2px;" bgcolor="#ED2939">
                            <a href="{verification_link}" target="_blank" style="padding: 8px 12px; border: 1px solid #ED2939;border-radius: 2px;color: #ffffff; font-family: Helvetica, Arial, sans-serif; font-size: 14px; text-decoration: none; display: inline-block;">
                                Verify Email
                            </a>
                        </td>
                    </tr>
                </table>
            </td>
        </tr>
    </table>
    <p>If you did not request this, please ignore this email.</p>
    <br>
    <p>If you're having trouble with the button above, copy and paste the URL below into your web browser:</p>
    <p><a href="{verification_link}">{verification_link}</a></p>
    """


@functions_framework.cloud_event
def hello_pubsub(cloud_event):
    # Decode the base64-encoded data from Pub/Sub
    message_data = base64.b64decode(cloud_event.data["message"]["data"]).decode('utf-8')
    print(f"Received message: {message_data}")

    message_dict = json.loads(message_data)

    user_id = message_dict.get('id')
    email = message_dict.get('username')
    username = message_dict.get('firstName', 'User')

    # Extract risk score from enriched message (default to 0.0 if not present)
    risk_score = float(message_dict.get('riskScore', 0.0))
    risk_reason = message_dict.get('riskReason', 'No risk data available')

    print(f"Processing registration for {email} | riskScore: {risk_score} | reason: {risk_reason}")

    # Check risk score - skip email for high-risk registrations
    if risk_score >= RISK_THRESHOLD:
        print(f"HIGH RISK registration blocked: {email} | score: {risk_score} | reason: {risk_reason}")
        log_flagged_registration(email, user_id, risk_score, risk_reason)
        return

    # Insert verification token
    token = insert_verification_token(user_id)

    domain_name = os.environ.get('DOMAIN_NAME', 'mukulsai.com')
    verification_link = f"https://{domain_name}/v1/user/verify?token={token}"

    # Generate personalized email with AI, fall back to static template
    email_body = generate_personalized_email(username, verification_link)
    if email_body is None:
        email_body = get_static_email_content(username, verification_link)

    html_content = f"""
    <html>
        <body>
            {email_body}
        </body>
    </html>
    """

    # Send via Mailgun
    mailgun_api_url = f"https://api.mailgun.net/v3/{domain_name}/messages"

    response = requests.post(
        mailgun_api_url,
        auth=("api", os.environ["MAILGUN_API_KEY"]),
        data={
            "from": f"Webapp <noreply@{domain_name}>",
            "to": email,
            "subject": "Please Verify Your Email Address",
            "html": html_content,
        },
    )

    if response.status_code == 200:
        print("Email sent successfully")
        track_email_sent(email, user_id)
    else:
        print(f"Failed to send email, status code: {response.status_code}, response text: {response.text}")