# Security

Please report vulnerabilities privately through GitHub's "Report a vulnerability" button on the
Security tab, not in a public issue. You'll get a reply within a week.

## How Bookarr protects you

1. Passwords are hashed with PBKDF2 SHA-256 (240,000 rounds); session tokens are stored hashed.
2. Sessions are HttpOnly, SameSite=Lax cookies (Secure behind HTTPS) that expire after 30 days.
3. POST requests must be JSON from the same origin (CSRF protection), with a Content-Security-Policy,
   HSTS behind HTTPS, and frame blocking.
4. Sign in is rate limited per IP and per account (10 failures locks the account for 15 minutes).
5. Plex sign in is tied to the browser that started it.
6. Secrets in `config.json` are never sent to the browser; the file and database are owner-only.
7. The API key only works for requests that don't come through a reverse proxy.
8. First run setup can only be changed by the admin account it creates. Finish setup before exposing
   Bookarr to the internet.
