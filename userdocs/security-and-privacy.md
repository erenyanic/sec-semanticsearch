# Security and privacy

## Data inventory

## Outbound data flows

## Sessions

- A session is a record in the database. The browser holds only a random token in a cookie that scripts cannot read (`HttpOnly`), that is sent only over a secure connection or on `localhost` (`Secure`), and never with a request from another site (`SameSite=Strict`).
- The database holds only a SHA-256 hash of each session token and one-time link, so a copy of it opens no session. Passwords are stored as Argon2id hashes.
- A session has no time limit. It ends when the user signs out, on one browser or everywhere, or sets a new password, and when the account is disabled or deleted. All of these take effect with the next request.
- Every request that changes data must come from the application's own address.
- A refused sign-in or password change is logged with the client's address, never with the username or password that was typed.

## Job history

## Logs

## Audit trail

## Threat model

## Reporting a vulnerability
