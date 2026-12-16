# Security

## Reporting a problem

Please report security problems privately, not in a public issue: open the repository's
**Security** tab on GitHub and choose **Report a vulnerability**. If you cannot use GitHub,
email contact@bishalregmi.com.

Useful to include: the endpoint, the request you sent (without any real tokens), and what
came back.

## Scope

- The API at api.bishalregmi.com, built from this repository.
- Sign-in at auth.bishalregmi.com is a separate service whose code is private; report
  problems with it through
  [ResearchPortfolio-UI](https://github.com/regmibishal1/ResearchPortfolio-UI/security/policy).

## What the API does with data

- It serves public, read-only data: the World Cup 2026 archive, the stocks signals behind
  a hidden page, and a statistics sampler. It keeps no accounts or profiles of the people who
  call it; the request log below is the only record of a call.
- The `X-API-Key` header is not a secret: the key ships in the site's public code and only
  keeps casual bots out. Cloudflare rate limiting and CORS do the real work.
- Data changes only through two kinds of route. The ingest routes need an admin token that
  never reaches a browser. The two delete routes of the admin dashboard need a signed-in
  admin, and before each delete the sign-in service confirms the session is still open and
  the account is still an admin. The public routes read through a SELECT-only database role;
  only these routes have a connection that can write, and a writer connection is set only
  while writing is needed.
- Each request is logged with its method, path, status, time taken, client IP and a request
  id. Request bodies, tokens and API keys are never logged.
- When a database statement fails, the log records where it failed, the error type and the
  names PostgreSQL reports (SQLSTATE, table, column, constraint). The error text itself is
  left out, because PostgreSQL quotes the offending row in it.
