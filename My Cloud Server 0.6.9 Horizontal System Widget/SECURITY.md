# Security notes — My Cloud Server 0.3.0

- The web server binds to `127.0.0.1:8765`; remote entry is intended to be Tailscale Serve.
- Do not expose port 8765 directly to the public internet.
- Do not enable Tailscale Funnel for this private storage instance.
- HTTPS for remote connections is provided by Tailscale Serve.
- The app requires an account login and uses signed, HttpOnly sessions plus CSRF checks.
- Passwords are stored as scrypt hashes with per-account salts; raw passwords are not written to config.
- Admin and user roles are checked server-side; hiding UI controls is not the security boundary.
- Ordinary users cannot manage accounts, change global appearance, delete folders, or delete files uploaded by other accounts.
- The administrator can view the full activity log. Ordinary users can only view their own actions.
- Session version changes invalidate sessions after account deactivation or password changes.
- `config.json` in `%APPDATA%\\MyCloudServer` contains password hashes, signing keys, account metadata and activity metadata. Protect it like private credentials; do not share screenshots of its secrets.
- Storage directories are shared among active accounts. File ownership metadata is attribution/audit data, not filesystem isolation.
- A file uploaded before version 0.3.0 may not have an attributable owner and displays `—`.
- User uploads are limited to 10 GiB per file in this build. Avoid accepting untrusted users onto the tailnet.
