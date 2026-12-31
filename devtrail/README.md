# DevTrail — Auth API

Backend API for the DevTrail hackathon project. Covers user registration with OTP verification, username/password login via JWT, role-based access, and GitHub OAuth connection at the profile level.

---

## Prerequisites

- Docker and Docker Compose
- Python 3.12+ (for running outside Docker)
- A SendGrid account (email OTP)
- A Twilio account (SMS OTP)
- A GitHub OAuth App (profile-level GitHub connection)

---

## First-time Setup

```bash
# 1. Clone and enter the project
cd devtrail

# 2. Copy the example env file
cp .env.example .env

# 3. Fill in .env (see sections below for each service)

# 4. Start the database
docker compose up -d db

# 5. Install dependencies (local dev outside Docker)
pip install -r requirements.txt

# 6. Run migrations
python manage.py migrate --settings=config.settings.local

# 7. Create an admin user
python manage.py createsuperuser --settings=config.settings.local

# 8. Start the development server
python manage.py runserver --settings=config.settings.local
```

Or run everything in Docker:

```bash
docker compose up --build
docker compose exec web python manage.py migrate
docker compose exec web python manage.py createsuperuser
```

---

## Generate a FERNET_KEY

Run this once and paste the output into your `.env`:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

---

## SendGrid Setup

1. Sign up at [sendgrid.com](https://sendgrid.com)
2. Go to **Settings → API Keys → Create API Key** (Full Access or Restricted to Mail Send)
3. Copy the key into `.env` as `SENDGRID_API_KEY`
4. Verify your sender email at **Settings → Sender Authentication**
5. Set that email as `DEFAULT_FROM_EMAIL` in `.env`

In development with `DJANGO_DEBUG=True` and no `SENDGRID_API_KEY` set, OTPs print to the console instead.

---

## Twilio Setup

1. Sign up at [twilio.com](https://www.twilio.com)
2. From the Console Dashboard copy **Account SID** and **Auth Token** into `.env`
3. Buy or use a trial phone number → copy it as `TWILIO_FROM_NUMBER` (format: `+15555555555`)

In development with `DJANGO_DEBUG=True` and no `TWILIO_ACCOUNT_SID` set, SMS OTPs print to the console instead.

---

## GitHub OAuth App Setup

1. Go to **GitHub → Settings → Developer settings → OAuth Apps → New OAuth App**
2. Set **Homepage URL** to `http://localhost:8000`
3. Set **Authorization callback URL** to `http://localhost:8000/api/me/github/callback`
4. Copy **Client ID** → `GITHUB_CLIENT_ID` in `.env`
5. Generate a **Client secret** → `GITHUB_CLIENT_SECRET` in `.env`

For production, update the callback URL to your domain and set `GITHUB_REDIRECT_URI` accordingly.

---

## Assigning Roles in Django Admin

1. Navigate to `http://localhost:8000/admin/`
2. Log in with your superuser account
3. Click **Users** → find the user → change **Role** from `pending` to `developer`, `qa`, or `product`
4. Save

Users cannot change their own role through the API.

---

## Registration Flow

```
POST /api/auth/register/initiate
  Body: { first_name, last_name, email, phone, role }
  → Returns: { session_token }

POST /api/auth/register/verify-otp
  Body: { session_token, email_otp, phone_otp }
  → Returns: { session_token }

POST /api/auth/register/complete
  Body: { session_token, username, password, confirm_password }
  → Returns: { access, refresh, user }
```

If you don't receive an OTP:

```
POST /api/auth/register/resend-otp
  Body: { session_token }
```

---

## API Endpoint Reference

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | `/api/auth/register/initiate` | No | Step 1: collect user info, send OTPs |
| POST | `/api/auth/register/verify-otp` | No | Step 2: verify email + phone OTPs |
| POST | `/api/auth/register/resend-otp` | No | Resend OTPs |
| POST | `/api/auth/register/complete` | No | Step 3: set username + password, create account |
| POST | `/api/auth/login` | No | Login with username + password → JWT |
| POST | `/api/auth/logout` | Yes | Blacklist refresh token |
| POST | `/api/auth/token/refresh` | No | Get new access token using refresh token |
| GET | `/api/me` | Yes | Get current user profile |
| POST | `/api/me/github/authorize` | Yes | Get GitHub OAuth URL |
| GET | `/api/me/github/callback` | Yes | OAuth callback — stores GitHub token |
| DELETE | `/api/me/github/disconnect` | Yes | Remove GitHub connection |
| GET | `/api/docs/` | No | Swagger UI (development) |

---

## How React Calls the API

**Authentication:** All authenticated endpoints require:

```
Authorization: Bearer <access_token>
```

**Login and store tokens:**

```javascript
const response = await fetch('/api/auth/login', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ username, password }),
});
const { access, refresh } = await response.json();
localStorage.setItem('access', access);
localStorage.setItem('refresh', refresh);
```

**Refresh access token when it expires (15 min):**

```javascript
const response = await fetch('/api/auth/token/refresh', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ refresh: localStorage.getItem('refresh') }),
});
const { access } = await response.json();
localStorage.setItem('access', access);
```

**GitHub connect flow:**

```javascript
// 1. Get the auth URL
const { auth_url } = await (await fetch('/api/me/github/authorize', {
  method: 'POST',
  headers: { Authorization: `Bearer ${access}` },
})).json();

// 2. Redirect the user
window.location.href = auth_url;

// 3. GitHub redirects back to /api/me/github/callback?code=...&state=...
//    The backend handles the token exchange automatically.
//    Your React app just needs to listen for the redirect back to your app
//    and reload the profile to see github_connected: true.
```

---

## How Android Calls the API

Same `Authorization: Bearer <access_token>` header on all authenticated requests.

**GitHub connect flow on Android:**

1. Call `POST /api/me/github/authorize` → get `auth_url`
2. Open `auth_url` in a Chrome Custom Tab or external browser
3. Register a deep-link scheme (e.g. `devtrail://github/callback`) in your app's manifest
4. Set `GITHUB_REDIRECT_URI` on the server to your deep-link URL
5. When GitHub redirects back, extract `code` and `state` from the intent
6. Call `GET /api/me/github/callback?code=CODE&state=STATE` with the JWT in the Authorization header
7. The server exchanges the code and stores the token

---

## Running Tests

```bash
python manage.py test tests --settings=config.settings.local
```

Tests mock Twilio and SendGrid — no real credentials required to run the test suite.
